import base64
import json
import shlex
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import (
    HardwareCpuInfo,
    HardwareDiskSummary,
    HardwareGpuInfo,
    HardwareMemoryInfo,
    LoginReq,
    ServerHardwareSnapshot,
    ServerInfo,
)
from app.services import session_store
from app.services.hardware import (
    DriverPackage,
    HardwareService,
    IntelPackageSet,
    NVIDIA_MIN_DRIVER_MAJOR,
    SSHPrivilegedCommandRunner,
    _DRIVER_INSTALLER,
    _REMOTE_COLLECTOR,
)
from app.services.remote_commands import RemoteCommandResult
from app.services.ssh import SSHCredentials


class FakeRunner:
    def __init__(self, result: RemoteCommandResult) -> None:
        self.result = result
        self.calls = []

    def run(self, session, server_id, command, *, timeout):
        self.calls.append((session, server_id, command, timeout))
        return self.result


class FakeDriverRunner:
    def __init__(self, result: RemoteCommandResult) -> None:
        self.result = result
        self.calls = []

    def run(
        self,
        session,
        server_id,
        command,
        *,
        password,
        timeout,
    ):
        self.calls.append(
            (session, server_id, command, password, timeout)
        )
        return self.result


class FakePackageStager:
    def __init__(self) -> None:
        self.staged = []
        self.cleaned = []

    def stage(self, session, server_id, packages):
        self.staged.append((server_id, packages))
        return "/tmp/opsdeck-driver-test"

    def cleanup(self, session, server_id, remote_directory):
        self.cleaned.append((server_id, remote_directory))


def intel_package_set():
    from pathlib import Path

    kernel = tuple(
        DriverPackage(
            key=key,
            filename=f"linux-{key}-6.14.11.deb",
            path=Path(f"C:/cache/linux-{key}-6.14.11.deb"),
        )
        for key in ("headers-common", "headers-generic", "modules", "image")
    )
    return IntelPackageSet(
        kernel=kernel,
        firmware=DriverPackage(
            key="firmware",
            filename="intel-firmware.deb",
            path=Path("C:/cache/intel-firmware.deb"),
        ),
    )


class FakeTransport:
    def is_active(self) -> bool:
        return True


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    def get_transport(self) -> FakeTransport:
        return FakeTransport()

    def close(self) -> None:
        self.closed = True


def make_record(
    *,
    server_id: str = "srv-main",
    connected: bool = True,
):
    server = ServerInfo(
        id=server_id,
        name="主服务器",
        host="10.0.0.10",
        port=22,
        user="tester",
        status="connected" if connected else "failed",
    )
    return SimpleNamespace(
        server=server,
        is_connected=lambda: connected,
        credentials=SSHCredentials(
            auth_type="password",
            password="test-password",
        ),
    )


def collector_payload(**overrides):
    payload = {
        "id": "ubuntu",
        "version": "24.04",
        "libc": "2.39",
        "cpu": {
            "model": "Example Xeon",
            "architecture": "x86_64",
            "physical_cores": 8,
            "logical_cores": 16,
            "usage_percent": 18.4,
        },
        "memory": {
            "total_bytes": 64 * 1024**3,
            "used_bytes": 21 * 1024**3,
            "available_bytes": 43 * 1024**3,
        },
        "disk_summary": {
            "total_bytes": 5 * 1024**4,
            "used_bytes": 3 * 1024**4,
            "available_bytes": 2 * 1024**4,
            "usage_percent": 60.0,
        },
        "gpus": [
            {
                "index": 0,
                "name": "Example GPU",
                "kind": "discrete",
                "pci_address": "0000:01:00.0",
                "vendor_id": "10de",
                "device_id": "2882",
                "driver": "nvidia",
                "metrics_status": "live",
                "metrics_source": "nvidia-smi",
                "metrics_reason": None,
                "usage_percent": 3.0,
                "memory_used_bytes": 1024**3,
                "memory_total_bytes": 24 * 1024**3,
            }
        ],
        "warnings": [],
    }
    payload.update(overrides)
    return payload


class HardwareServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.record = make_record()
        self.session = SimpleNamespace(
            session_id="test-session",
            get_record=lambda server_id: self.record
        )
        self.monotonic_values = iter((10.0, 10.125) * 8)

    def service(
        self,
        result: RemoteCommandResult,
        driver_result: RemoteCommandResult | None = None,
    ) -> tuple[HardwareService, FakeRunner, FakeDriverRunner]:
        runner = FakeRunner(result)
        driver_runner = FakeDriverRunner(
            driver_result or RemoteCommandResult(0, stdout="{}")
        )
        self.stager = FakePackageStager()
        service = HardwareService(
            runner=runner,
            driver_runner=driver_runner,
            package_provider=intel_package_set,
            package_stager=self.stager,
            monotonic_clock=lambda: next(self.monotonic_values),
            wall_clock=lambda: 1700000000.125,
        )
        return service, runner, driver_runner

    def test_builds_complete_snapshot_from_standard_library_collector(self) -> None:
        result = RemoteCommandResult(
            0,
            stdout=json.dumps(collector_payload(), ensure_ascii=False),
        )
        service, runner, _ = self.service(result)

        snapshot = service.snapshot(self.session, "srv-main")

        self.assertEqual(snapshot.status, "ok")
        self.assertEqual(snapshot.collected_at, 1700000000125)
        self.assertEqual(snapshot.latency_ms, 125)
        self.assertEqual(snapshot.cpu.model, "Example Xeon")
        self.assertEqual(snapshot.cpu.logical_cores, 16)
        self.assertEqual(snapshot.memory.available_bytes, 43 * 1024**3)
        self.assertEqual(snapshot.disk_summary.available_bytes, 2 * 1024**4)
        self.assertEqual(snapshot.gpus[0].name, "Example GPU")
        self.assertEqual(snapshot.gpus[0].kind, "discrete")
        self.assertEqual(snapshot.gpus[0].driver, "nvidia")
        self.assertEqual(snapshot.gpus[0].metrics_status, "live")
        self.assertEqual(snapshot.gpus[0].metrics_source, "nvidia-smi")
        self.assertEqual(snapshot.gpus[0].vendor_id, "10de")
        self.assertEqual(runner.calls[0][1], "srv-main")
        self.assertIn("base64.b64decode", runner.calls[0][2])

    def test_embedded_collector_is_valid_standard_library_python(self) -> None:
        compile(_REMOTE_COLLECTOR, "<opsdeck-hardware>", "exec")
        compile(_DRIVER_INSTALLER, "<opsdeck-driver>", "exec")
        self.assertEqual(NVIDIA_MIN_DRIVER_MAJOR["2d05"], 575)

    def test_privileged_runner_converts_connection_errors(self) -> None:
        class BrokenSession:
            def get_connection(self, server_id):
                raise OSError("connection dropped")

        result = SSHPrivilegedCommandRunner().run(
            BrokenSession(),
            "srv-main",
            "true",
            password=None,
            timeout=1,
        )

        self.assertIsNone(result.exit_code)
        self.assertEqual(result.stderr, "connection dropped")

    def test_marks_snapshot_partial_when_collector_reports_warning(self) -> None:
        result = RemoteCommandResult(
            0,
            stdout=json.dumps(
                collector_payload(warnings=["GPU 实时状态不可用"]),
                ensure_ascii=False,
            ),
        )
        service, _, _ = self.service(result)

        snapshot = service.snapshot(self.session, "srv-main")

        self.assertEqual(snapshot.status, "partial")
        self.assertEqual(snapshot.warnings, ["GPU 实时状态不可用"])

    def test_does_not_execute_collector_for_disconnected_server(self) -> None:
        self.record = make_record(connected=False)
        service, runner, _ = self.service(RemoteCommandResult(0, stdout="{}"))

        snapshot = service.snapshot(self.session, "srv-main")

        self.assertEqual(snapshot.status, "disconnected")
        self.assertEqual(snapshot.error, "服务器当前未连接")
        self.assertEqual(runner.calls, [])

    def test_returns_safe_error_for_invalid_collector_output(self) -> None:
        service, _, _ = self.service(RemoteCommandResult(0, stdout="not-json"))

        snapshot = service.snapshot(self.session, "srv-main")

        self.assertEqual(snapshot.status, "error")
        self.assertEqual(snapshot.error, "目标服务器返回了无效的硬件信息")

    def test_installs_missing_nvidia_driver_during_connection_check(self) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "device_id": "2d05",
                "name": "NVIDIA GeForce RTX 5060",
                "driver": None,
                "metrics_status": "needs_driver",
                "metrics_source": None,
                "metrics_reason": "未加载 NVIDIA 官方驱动",
                "usage_percent": None,
                "memory_used_bytes": None,
                "memory_total_bytes": None,
            }
        )
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            ),
            RemoteCommandResult(
                0,
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "packages": ["nvidia-driver-580"],
                        "needs_restart": False,
                        "detail": "",
                    }
                ),
            ),
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "installed")
        self.assertEqual(provisioning.packages, ["nvidia-driver-580"])
        self.assertEqual(len(driver_runner.calls), 1)
        command = driver_runner.calls[0][2]
        self.assertNotIn("test-password", command)
        self.assertEqual(driver_runner.calls[0][3], "test-password")
        self.assertIn("sudo -S", command)
        driver_payload = json.loads(
            base64.b64decode(shlex.split(command)[-1]).decode("ascii")
        )
        self.assertEqual(driver_payload["min_nvidia_major"], 575)
        self.assertTrue(driver_payload["prefer_open_nvidia"])
        snapshot = service.snapshot(self.session, "srv-main")
        self.assertEqual(
            snapshot.driver_provisioning.state,
            "installed",
        )

    def test_replaces_proprietary_module_required_by_rtx_5060(self) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "device_id": "2d05",
                "name": "NVIDIA GeForce RTX 5060",
                "driver": "nvidia",
                "metrics_status": "error",
                "metrics_reason": "nvidia-smi 无法读取 GPU 状态",
                "usage_percent": None,
            }
        )
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            ),
            RemoteCommandResult(
                0,
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "packages": ["nvidia-driver-580-open"],
                        "needs_restart": False,
                        "detail": "",
                    }
                ),
            ),
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "installed")
        self.assertEqual(
            provisioning.packages,
            ["nvidia-driver-580-open"],
        )
        payload = json.loads(
            base64.b64decode(
                shlex.split(driver_runner.calls[0][2])[-1]
            ).decode("ascii")
        )
        self.assertTrue(payload["prefer_open_nvidia"])

    def test_shares_driver_provisioning_across_login_sessions(self) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "device_id": "2d05",
                "driver": None,
                "metrics_status": "needs_driver",
                "usage_percent": None,
            }
        )
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            ),
            RemoteCommandResult(
                0,
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "packages": ["nvidia-driver-575"],
                        "needs_restart": False,
                        "detail": "",
                    }
                ),
            ),
        )
        second_session = SimpleNamespace(
            session_id="another-login",
            get_record=lambda server_id: self.record,
        )

        first = service.ensure_drivers(self.session, "srv-main")
        second = service.ensure_drivers(second_session, "srv-main")

        self.assertEqual(first.state, "installed")
        self.assertEqual(second.state, "installed")
        self.assertEqual(len(driver_runner.calls), 1)
        snapshot = service.snapshot(second_session, "srv-main")
        self.assertEqual(
            snapshot.driver_provisioning.state,
            "installed",
        )

    def test_marks_restart_required_when_nvidia_cannot_activate(self) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "driver": None,
                "metrics_status": "needs_driver",
                "usage_percent": None,
            }
        )
        service, _, _ = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            ),
            RemoteCommandResult(
                0,
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "packages": ["nvidia-driver-580"],
                        "needs_restart": True,
                        "detail": "",
                    }
                ),
            ),
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "restart_required")
        self.assertIn("重启服务器", provisioning.message)

    def test_installs_intel_kernel_and_monitor_then_requests_restart(
        self,
    ) -> None:
        gpu = {
            "index": 0,
            "name": "Intel UHD Graphics 770",
            "kind": "integrated",
            "pci_address": "0000:00:02.0",
            "vendor_id": "8086",
            "device_id": "a780",
            "driver": None,
            "metrics_status": "needs_driver",
            "metrics_source": None,
            "metrics_reason": "当前系统内核缺少驱动支持",
            "usage_percent": None,
            "memory_used_bytes": None,
            "memory_total_bytes": None,
        }
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            ),
            RemoteCommandResult(
                0,
                stdout=json.dumps(
                    {
                        "status": "ok",
                        "packages": [
                            "intel-gpu-tools",
                            "linux-image-6.14.11-061411-generic",
                        ],
                        "needs_restart": True,
                        "detail": "",
                    }
                ),
            ),
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "restart_required")
        self.assertEqual(
            provisioning.packages,
            [
                "intel-gpu-tools",
                "linux-image-6.14.11-061411-generic",
            ],
        )
        self.assertIn("重启服务器后生效", provisioning.message)
        self.assertEqual(len(driver_runner.calls), 1)
        driver_payload = json.loads(
            base64.b64decode(
                shlex.split(driver_runner.calls[0][2])[-1]
            ).decode("ascii")
        )
        self.assertEqual(driver_payload["actions"], ["intel"])
        self.assertEqual(
            driver_payload["intel_kernel_release"],
            "6.14.11-061411-generic",
        )
        self.assertEqual(
            driver_payload["intel_kernel_packages"],
            [
                "/tmp/opsdeck-driver-test/linux-headers-common-6.14.11.deb",
                "/tmp/opsdeck-driver-test/linux-headers-generic-6.14.11.deb",
                "/tmp/opsdeck-driver-test/linux-modules-6.14.11.deb",
                "/tmp/opsdeck-driver-test/linux-image-6.14.11.deb",
            ],
        )
        self.assertEqual(
            driver_payload["intel_firmware_package"],
            "/tmp/opsdeck-driver-test/intel-firmware.deb",
        )
        self.assertEqual(
            driver_payload["intel_staging_directory"],
            "/tmp/opsdeck-driver-test",
        )
        self.assertEqual(len(self.stager.staged), 1)
        self.assertEqual(
            self.stager.cleaned,
            [("srv-main", "/tmp/opsdeck-driver-test")],
        )

    def test_reports_package_download_failure_without_running_installer(
        self,
    ) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "vendor_id": "8086",
                "device_id": "a780",
                "name": "Intel UHD Graphics 770",
                "kind": "integrated",
                "driver": None,
                "metrics_status": "needs_driver",
                "usage_percent": None,
            }
        )
        runner = FakeRunner(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            )
        )
        driver_runner = FakeDriverRunner(
            RemoteCommandResult(0, stdout="{}")
        )
        stager = FakePackageStager()

        def broken_provider():
            raise OSError("mirror unreachable")

        service = HardwareService(
            runner=runner,
            driver_runner=driver_runner,
            package_provider=broken_provider,
            package_stager=stager,
            monotonic_clock=lambda: 10.0,
            wall_clock=lambda: 1700000000.125,
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "error")
        self.assertIn("下载失败", provisioning.message)
        self.assertIn("mirror unreachable", provisioning.message)
        self.assertEqual(driver_runner.calls, [])
        self.assertEqual(stager.staged, [])

    def test_old_ubuntu_does_not_install_mainline_kernel_or_break_nvidia(
        self,
    ) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "vendor_id": "8086",
                "device_id": "7d67",
                "name": "Intel Graphics",
                "kind": "integrated",
                "driver": None,
                "metrics_status": "needs_driver",
                "usage_percent": None,
            }
        )
        payload = collector_payload(
            version="20.04",
            libc="2.31",
            gpus=[gpu],
        )
        service, runner, driver_runner = self.service(
            RemoteCommandResult(0, stdout=json.dumps(payload))
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertIsNone(provisioning)
        self.assertIsNone(service._driver_state(self.session, "srv-main"))
        self.assertEqual(driver_runner.calls, [])
        self.assertEqual(self.stager.staged, [])
        probe = runner.calls[-1]
        self.assertIn("opsdeck-host", probe[2])

    def test_marks_loaded_but_inactive_nvidia_driver_as_restart_required(
        self,
    ) -> None:
        gpu = collector_payload()["gpus"][0]
        gpu.update(
            {
                "driver": "nvidia",
                "metrics_status": "error",
                "usage_percent": None,
                "metrics_reason": "nvidia-smi 无法读取 GPU 状态",
            }
        )
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload(gpus=[gpu])),
            )
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertEqual(provisioning.state, "restart_required")
        self.assertIn("重启服务器", provisioning.message)
        self.assertEqual(driver_runner.calls, [])

    def test_skips_driver_install_when_gpu_already_has_live_metrics(self) -> None:
        service, _, driver_runner = self.service(
            RemoteCommandResult(
                0,
                stdout=json.dumps(collector_payload()),
            )
        )

        provisioning = service.ensure_drivers(self.session, "srv-main")

        self.assertIsNone(provisioning)
        self.assertEqual(driver_runner.calls, [])


class CollectorProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        definitions, execution = _REMOTE_COLLECTOR.split("\nresult = {}\n", 1)
        self.collector = {}
        exec(compile(definitions, "<opsdeck-hardware>", "exec"), self.collector)
        self.execution = "result = {}\n" + execution

    def test_nvidia_live_metrics_are_matched_by_pci_address(self) -> None:
        lspci = "\n".join(
            [
                "0000:00:02.0 VGA compatible controller [0300]: "
                "Intel Corporation Device [8086:7d67] (rev 06)",
                "0000:01:00.0 VGA compatible controller [0300]: "
                "NVIDIA Corporation Device [10de:2882] (rev a1)",
                "\tKernel driver in use: nvidia",
            ]
        )
        nvidia = (
            "0, 00000000:01:00.0, NVIDIA GeForce RTX 4060, "
            "0, 36, 8188\n"
        )
        self.collector["command_output"] = lambda arguments: (
            lspci if arguments[0] == "lspci" else None
        )
        self.collector["command_capture"] = lambda arguments, timeout=2: {
            "available": True,
            "ok": True,
            "stdout": nvidia,
            "stderr": "",
        }

        gpus = self.collector["collect_gpus"]()

        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[0]["name"], "Intel Graphics")
        self.assertEqual(gpus[0]["metrics_status"], "needs_driver")
        self.assertIn("缺少这块 Intel 显卡的驱动支持", gpus[0]["metrics_reason"])
        self.assertEqual(gpus[1]["name"], "NVIDIA GeForce RTX 4060")
        self.assertEqual(gpus[1]["metrics_status"], "live")
        self.assertEqual(gpus[1]["metrics_source"], "nvidia-smi")
        self.assertEqual(gpus[1]["usage_percent"], 0.0)
        self.assertEqual(gpus[1]["memory_used_bytes"], 36 * 1024**2)
        self.assertEqual(gpus[1]["memory_total_bytes"], 8188 * 1024**2)
        self.assertEqual(self.collector["warnings"], [])

    def test_driverless_discrete_gpu_is_reported_without_hiding_hardware(self) -> None:
        lspci = "\n".join(
            [
                "0000:00:02.0 VGA compatible controller [0300]: "
                "Intel Corporation Device [8086:7d67] (rev 06)",
                "0000:01:00.0 VGA compatible controller [0300]: "
                "NVIDIA Corporation Device [10de:2d05] (rev a1)",
                "\tKernel driver in use: nouveau",
            ]
        )
        self.collector["command_output"] = lambda arguments: (
            lspci if arguments[0] == "lspci" else None
        )
        self.collector["command_capture"] = lambda arguments, timeout=2: {
            "available": False,
            "ok": False,
            "stdout": "",
            "stderr": "",
        }

        gpus = self.collector["collect_gpus"]()

        self.assertEqual(gpus[0]["name"], "Intel Graphics")
        self.assertEqual(gpus[1]["name"], "NVIDIA GeForce RTX 5060")
        self.assertEqual(gpus[0]["metrics_status"], "needs_driver")
        self.assertEqual(gpus[1]["metrics_status"], "needs_driver")
        self.assertEqual(gpus[1]["driver"], "nouveau")
        self.assertIsNone(gpus[1]["usage_percent"])
        self.assertEqual(len(self.collector["warnings"]), 1)
        self.assertIn("NVIDIA GeForce RTX 5060", self.collector["warnings"][0])
        self.assertIn("未加载 NVIDIA 官方驱动", self.collector["warnings"][0])

    def test_intel_gpu_requires_driver_only_when_kernel_alias_exists(self) -> None:
        lspci = (
            "0000:00:02.0 VGA compatible controller [0300]: "
            "Intel Corporation Device [8086:a780] (rev 04)"
        )
        self.collector["command_output"] = lambda arguments: (
            lspci if arguments[0] == "lspci" else None
        )
        self.collector["command_capture"] = lambda arguments, timeout=2: {
            "available": False,
            "ok": False,
            "stdout": "",
            "stderr": "",
        }
        self.collector["kernel_module_supports"] = (
            lambda module, vendor, device: module == "i915"
            and vendor == "8086"
            and device == "a780"
        )

        gpus = self.collector["collect_gpus"]()

        self.assertEqual(gpus[0]["metrics_status"], "needs_driver")
        self.assertIn("尚未加载", gpus[0]["metrics_reason"])

    def test_amd_sysfs_provider_reads_usage_and_vram(self) -> None:
        values = {
            "/gpu_busy_percent": 37.0,
            "/mem_info_vram_used": 2 * 1024**3,
            "/mem_info_vram_total": 16 * 1024**3,
        }
        self.collector["read_number"] = lambda path: (
            values.get(path[path.rfind("/") :]),
            None,
        )
        gpu = {
            "pci_address": "0000:03:00.0",
            "driver": "amdgpu",
        }

        self.collector["collect_amd_metrics"](gpu)

        self.assertEqual(gpu["metrics_status"], "live")
        self.assertEqual(gpu["metrics_source"], "amdgpu-sysfs")
        self.assertEqual(gpu["usage_percent"], 37.0)
        self.assertEqual(gpu["memory_used_bytes"], 2 * 1024**3)
        self.assertEqual(gpu["memory_total_bytes"], 16 * 1024**3)

    def test_intel_json_provider_uses_busiest_engine(self) -> None:
        output = json.dumps(
            {
                "engines": {
                    "Render/3D/0": {"busy": 42.5},
                    "Video/0": {"busy": 8.0},
                }
            }
        )
        self.collector["command_capture"] = lambda arguments, timeout=2: {
            "available": True,
            "ok": True,
            "stdout": output,
            "stderr": "",
        }

        metrics = self.collector["collect_intel_metrics"]()

        self.assertEqual(metrics["status"], "live")
        self.assertEqual(metrics["usage_percent"], 42.5)

    def test_intel_provider_without_tool_is_installable(self) -> None:
        self.collector["command_capture"] = lambda arguments, timeout=2: {
            "available": False,
            "ok": False,
            "stdout": "",
            "stderr": "",
        }

        metrics = self.collector["collect_intel_metrics"]()

        self.assertEqual(metrics["status"], "needs_driver")
        self.assertIn("intel-gpu-tools", metrics["reason"])

    def test_wire_payload_is_ascii_safe_for_any_remote_locale(self) -> None:
        self.collector["collect_cpu"] = lambda: {
            "model": "中文 CPU 型号",
            "architecture": "x86_64",
            "physical_cores": 1,
            "logical_cores": 2,
            "usage_percent": 0.0,
        }
        self.collector["collect_memory"] = lambda: {
            "total_bytes": 1024,
            "used_bytes": 512,
            "available_bytes": 512,
        }
        self.collector["collect_disks"] = lambda: (
            [],
            {
                "total_bytes": 2048,
                "used_bytes": 1024,
                "available_bytes": 1024,
                "usage_percent": 50.0,
            },
        )
        self.collector["collect_gpus"] = lambda: []
        self.collector["warnings"] = ["需要驱动"]
        output = StringIO()

        with redirect_stdout(output):
            exec(
                compile(
                    self.execution,
                    "<opsdeck-hardware>",
                    "exec",
                ),
                self.collector,
            )

        wire_payload = output.getvalue().strip()
        self.assertTrue(wire_payload.isascii())
        payload = json.loads(wire_payload)
        self.assertEqual(payload["cpu"]["model"], "中文 CPU 型号")
        self.assertEqual(payload["warnings"], ["需要驱动"])


class HardwareApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.connection = FakeConnection()
        session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="test-password",
            ),
            self.connection,
        )
        self.headers = {"Authorization": f"Bearer {session.session_id}"}
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        session_store.close_all()

    def test_get_hardware_uses_single_server_contract(self) -> None:
        snapshot = ServerHardwareSnapshot(
            server_id="srv-main",
            server_name="主服务器",
            host="10.0.0.10",
            status="ok",
            collected_at=1700000000125,
            latency_ms=32,
            cpu=HardwareCpuInfo(
                model="Example Xeon",
                architecture="x86_64",
                physical_cores=8,
                logical_cores=16,
                usage_percent=18.4,
            ),
            memory=HardwareMemoryInfo(
                total_bytes=64 * 1024**3,
                used_bytes=21 * 1024**3,
                available_bytes=43 * 1024**3,
            ),
            disk_summary=HardwareDiskSummary(
                total_bytes=5 * 1024**4,
                used_bytes=3 * 1024**4,
                available_bytes=2 * 1024**4,
                usage_percent=60.0,
            ),
            gpus=[HardwareGpuInfo(index=0, name="Example GPU")],
        )

        with patch(
            "app.routers.servers.hardware_service.snapshot",
            return_value=snapshot,
        ) as collect:
            response = self.client.get(
                "/api/servers/srv-main/hardware",
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["serverId"], "srv-main")
        self.assertEqual(data["cpu"]["physicalCores"], 8)
        self.assertEqual(data["diskSummary"]["availableBytes"], 2 * 1024**4)
        self.assertEqual(data["gpus"][0]["memoryTotalBytes"], None)
        self.assertEqual(collect.call_args.args[1], "srv-main")


if __name__ == "__main__":
    unittest.main()
