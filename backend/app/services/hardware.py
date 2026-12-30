from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from threading import Lock
from time import monotonic, time
from typing import Protocol

from pydantic import ValidationError

from app.schemas import (
    HardwareCpuInfo,
    HardwareDiskSummary,
    HardwareDriverProvisioning,
    HardwareGpuInfo,
    HardwareMemoryInfo,
    ServerHardwareSnapshot,
)
from app.services.remote_commands import (
    RemoteCommandResult,
    RemoteCommandRunner,
    SSHRemoteCommandRunner,
)
from app.services.sessions import AuthSession, ServerRecord


COLLECTOR_TIMEOUT_SECONDS = 6.0
DRIVER_INSTALL_TIMEOUT_SECONDS = 900.0
INTEL_KERNEL_VERSION = "6.14.11"
INTEL_KERNEL_RELEASE = "6.14.11-061411-generic"
INTEL_MAINLINE_INDEX_URL = (
    "https://kernel.ubuntu.com/mainline/v6.14.11/amd64/"
)
INTEL_FIRMWARE_URL = (
    "https://mirrors.kernel.org/ubuntu/pool/main/l/"
    "linux-firmware-intel-graphics/"
    "linux-firmware-intel-graphics_"
    "20240318.git3b128b60-0ubuntu3.1_all.deb"
)
INTEL_KERNEL_PACKAGE_KEYS = (
    "headers-common",
    "headers-generic",
    "modules",
    "image",
)
# NVIDIA's 575.57.08 README lists GeForce RTX 5060 support.
NVIDIA_MIN_DRIVER_MAJOR = {"2d05": 575}
NVIDIA_OPEN_KERNEL_MODULE_DEVICES = {"2d05"}


@dataclass(frozen=True)
class DriverPackage:
    key: str
    filename: str
    path: Path


@dataclass(frozen=True)
class IntelPackageSet:
    kernel: tuple[DriverPackage, ...]
    firmware: DriverPackage

    @property
    def all(self) -> tuple[DriverPackage, ...]:
        return (*self.kernel, self.firmware)


def _download_file(url: str, destination: Path, timeout: float = 120.0) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "OpsDeck/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as source:
            with open(temporary, "wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 256)
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _driver_package_cache_dir() -> Path:
    configured = os.getenv("OPSDECK_DATA_DIR")
    base = (
        Path(configured)
        if configured
        else Path(__file__).resolve().parents[2] / "data"
    )
    return base / "driver-packages" / ("intel-" + INTEL_KERNEL_VERSION)


def _kernel_package_filenames() -> dict[str, str]:
    request = urllib.request.Request(
        INTEL_MAINLINE_INDEX_URL,
        headers={"User-Agent": "OpsDeck/1.0"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        page = response.read().decode("utf-8", errors="replace")
    selected: dict[str, str] = {}
    for raw_href in re.findall(r'href=["\']([^"\']+)["\']', page):
        href = urllib.parse.unquote(raw_href)
        name = href.rsplit("/", 1)[-1]
        if not name.endswith(".deb"):
            continue
        if (
            name.startswith("linux-headers-" + INTEL_KERNEL_VERSION + "-")
            and name.endswith("_all.deb")
        ):
            selected["headers-common"] = name
        elif (
            name.startswith("linux-headers-" + INTEL_KERNEL_VERSION + "-")
            and name.endswith("_amd64.deb")
        ):
            selected["headers-generic"] = name
        elif (
            name.startswith(
                "linux-image-unsigned-" + INTEL_KERNEL_VERSION + "-"
            )
            and name.endswith("_amd64.deb")
        ):
            selected["image"] = name
        elif (
            name.startswith("linux-modules-" + INTEL_KERNEL_VERSION + "-")
            and name.endswith("_amd64.deb")
        ):
            selected["modules"] = name
    missing = [
        key for key in INTEL_KERNEL_PACKAGE_KEYS if key not in selected
    ]
    if missing:
        raise RuntimeError(
            "mainline package index is incomplete: " + ", ".join(missing)
        )
    return selected


def download_intel_packages() -> IntelPackageSet:
    """Cache the compatible kernel, headers and firmware on the backend."""
    cache = _driver_package_cache_dir()
    filenames = _kernel_package_filenames()
    kernel: list[DriverPackage] = []
    for key in INTEL_KERNEL_PACKAGE_KEYS:
        filename = filenames[key]
        target = cache / filename
        if not target.is_file() or target.stat().st_size <= 0:
            _download_file(
                INTEL_MAINLINE_INDEX_URL
                + urllib.parse.quote(filename),
                target,
            )
        kernel.append(DriverPackage(key=key, filename=filename, path=target))
    firmware_name = INTEL_FIRMWARE_URL.rsplit("/", 1)[-1]
    firmware_path = cache / firmware_name
    if not firmware_path.is_file() or firmware_path.stat().st_size <= 0:
        _download_file(INTEL_FIRMWARE_URL, firmware_path)
    return IntelPackageSet(
        kernel=tuple(kernel),
        firmware=DriverPackage(
            key="firmware",
            filename=firmware_name,
            path=firmware_path,
        ),
    )


class DriverPackageStager(Protocol):
    def stage(
        self,
        session: "AuthSession",
        server_id: str,
        packages: tuple[DriverPackage, ...],
    ) -> str: ...

    def cleanup(
        self,
        session: "AuthSession",
        server_id: str,
        remote_directory: str,
    ) -> None: ...


class SSHDriverPackageStager:
    """Upload backend-cached installers into a private target temp directory."""

    REMOTE_PREFIX = "/tmp/opsdeck-driver-"

    def stage(
        self,
        session: "AuthSession",
        server_id: str,
        packages: tuple[DriverPackage, ...],
    ) -> str:
        connection = session.get_connection(server_id)
        remote_directory = self.REMOTE_PREFIX + token_hex(8)
        sftp = connection.open_sftp()
        uploaded = False
        try:
            sftp.mkdir(remote_directory, 0o700)
            for package in packages:
                remote_path = remote_directory + "/" + package.filename
                sftp.put(str(package.path), remote_path, confirm=True)
                sftp.chmod(remote_path, 0o600)
            uploaded = True
        finally:
            sftp.close()
            if not uploaded:
                self._remove(connection, remote_directory)
        return remote_directory

    def cleanup(
        self,
        session: "AuthSession",
        server_id: str,
        remote_directory: str,
    ) -> None:
        if not remote_directory.startswith(self.REMOTE_PREFIX):
            return
        try:
            connection = session.get_connection(server_id)
        except Exception:
            return
        self._remove(connection, remote_directory)

    def _remove(self, connection, remote_directory: str) -> None:
        try:
            sftp = connection.open_sftp()
        except Exception:
            return
        try:
            for name in sftp.listdir(remote_directory):
                sftp.remove(remote_directory + "/" + name)
            sftp.rmdir(remote_directory)
        except Exception:
            pass
        finally:
            try:
                sftp.close()
            except Exception:
                pass


class HardwareSession(Protocol):
    def get_record(self, server_id: str) -> ServerRecord: ...


_REMOTE_COLLECTOR = r"""
import json
import os
import platform
import re
import shutil
import subprocess
import time

warnings = []


def command_output(arguments, timeout=2):
    fallbacks = {
        "nvidia-smi": (
            "/usr/bin/nvidia-smi",
            "/usr/local/bin/nvidia-smi",
            "/usr/local/nvidia/bin/nvidia-smi",
            "/usr/lib/wsl/lib/nvidia-smi",
        ),
        "lspci": ("/usr/bin/lspci", "/usr/sbin/lspci", "/sbin/lspci"),
    }
    candidates = [shutil.which(arguments[0])]
    candidates.extend(fallbacks.get(arguments[0], ()))
    executable = next(
        (path for path in candidates if path and os.access(path, os.X_OK)),
        None,
    )
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            [executable] + arguments[1:],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def cpu_times():
    with open("/proc/stat", "r", encoding="utf-8") as handle:
        fields = handle.readline().split()
    values = [int(value) for value in fields[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def collect_cpu():
    model = None
    physical = set()
    logical = 0
    physical_id = None
    core_id = None
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    if core_id is not None:
                        physical.add((physical_id, core_id))
                    physical_id = None
                    core_id = None
                    continue
                key, separator, value = line.partition(":")
                if not separator:
                    continue
                key = key.strip().lower()
                value = value.strip()
                if key in ("model name", "hardware", "processor") and model is None:
                    if key != "processor" or not value.isdigit():
                        model = value
                elif key == "physical id":
                    physical_id = value
                elif key == "core id":
                    core_id = value
            if core_id is not None:
                physical.add((physical_id, core_id))
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as handle:
            logical = sum(
                1 for line in handle if line.lower().startswith("processor")
            )
    except OSError as exc:
        warnings.append("无法读取 CPU 详情：%s" % exc)
    usage = None
    try:
        total_before, idle_before = cpu_times()
        time.sleep(0.15)
        total_after, idle_after = cpu_times()
        total_delta = total_after - total_before
        idle_delta = idle_after - idle_before
        if total_delta > 0:
            usage = round(
                max(0.0, min(100.0, (1 - idle_delta / total_delta) * 100)),
                1,
            )
    except (OSError, ValueError, IndexError) as exc:
        warnings.append("无法读取 CPU 使用率：%s" % exc)
    return {
        "model": model,
        "architecture": platform.machine() or None,
        "physical_cores": len(physical) or None,
        "logical_cores": logical or os.cpu_count() or None,
        "usage_percent": usage,
    }


def collect_memory():
    values = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for raw_line in handle:
                key, separator, rest = raw_line.partition(":")
                if not separator:
                    continue
                parts = rest.strip().split()
                if parts:
                    values[key] = int(parts[0]) * 1024
    except (OSError, ValueError) as exc:
        warnings.append("无法读取内存信息：%s" % exc)
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable")
    if available is None:
        available = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
        )
    available = max(0, min(total, available))
    return {
        "total_bytes": total,
        "used_bytes": max(0, total - available),
        "available_bytes": available,
    }


LOCAL_FILESYSTEMS = {
    "btrfs",
    "ext2",
    "ext3",
    "ext4",
    "f2fs",
    "fuseblk",
    "jfs",
    "nilfs2",
    "ntfs",
    "ntfs3",
    "reiserfs",
    "ufs",
    "vfat",
    "xfs",
    "zfs",
}
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


def unescape_mount(value):
    return MOUNT_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


def collect_disks():
    volumes = []
    seen = set()
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as handle:
            mounts = [line.split() for line in handle if line.strip()]
    except OSError as exc:
        warnings.append("无法读取本地存储信息：%s" % exc)
        mounts = []
    for fields in mounts:
        if len(fields) < 3:
            continue
        source, mount_point, filesystem = (
            unescape_mount(fields[0]),
            unescape_mount(fields[1]),
            fields[2].lower(),
        )
        if filesystem not in LOCAL_FILESYSTEMS:
            continue
        if filesystem != "zfs" and not source.startswith("/dev/"):
            continue
        if filesystem == "zfs":
            identity = ("zfs", source.split("/", 1)[0])
        else:
            identity = ("device", os.path.realpath(source))
        if identity in seen:
            continue
        try:
            stats = os.statvfs(mount_point)
        except OSError:
            continue
        total = stats.f_blocks * stats.f_frsize
        if total <= 0:
            continue
        free = stats.f_bfree * stats.f_frsize
        available = stats.f_bavail * stats.f_frsize
        used = max(0, total - free)
        denominator = used + available
        percent = round((used / denominator) * 100, 1) if denominator else 0.0
        seen.add(identity)
        volumes.append(
            {
                "mount_point": mount_point,
                "source": source,
                "filesystem": filesystem,
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": max(0, available),
                "usage_percent": max(0.0, min(100.0, percent)),
            }
        )
    if not volumes and mounts:
        warnings.append("未识别到可统计的本地挂载存储")
    total = sum(item["total_bytes"] for item in volumes)
    used = sum(item["used_bytes"] for item in volumes)
    available = sum(item["available_bytes"] for item in volumes)
    denominator = used + available
    return volumes, {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": available,
        "usage_percent": (
            round(max(0.0, min(100.0, used / denominator * 100)), 1)
            if denominator
            else None
        ),
    }


def number_or_none(value):
    try:
        number = (
            float(value)
            if isinstance(value, (int, float))
            else float(value.strip())
        )
        return round(max(0.0, number), 1)
    except (AttributeError, TypeError, ValueError):
        return None


def kernel_module_supports(module, vendor_id, device_id):
    if not vendor_id or not device_id:
        return False
    executable = shutil.which("modinfo")
    if executable is None:
        return False
    try:
        needle = "v%08xd%08x" % (
            int(vendor_id, 16),
            int(device_id, 16),
        )
        completed = subprocess.run(
            [executable, "-F", "alias", module],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return completed.returncode == 0 and needle in completed.stdout.lower()


def command_capture(arguments, timeout=2):
    fallbacks = {
        "intel_gpu_top": (
            "/usr/bin/intel_gpu_top",
            "/usr/local/bin/intel_gpu_top",
        ),
        "nvidia-smi": (
            "/usr/bin/nvidia-smi",
            "/usr/local/bin/nvidia-smi",
            "/usr/local/nvidia/bin/nvidia-smi",
            "/usr/lib/wsl/lib/nvidia-smi",
        ),
    }
    candidates = [shutil.which(arguments[0])]
    candidates.extend(fallbacks.get(arguments[0], ()))
    executable = next(
        (
            path
            for path in candidates
            if path and os.access(path, os.X_OK)
        ),
        None,
    )
    if executable is None:
        return {"available": False, "ok": False, "stdout": "", "stderr": ""}
    try:
        completed = subprocess.run(
            [executable] + arguments[1:],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "available": True,
            "ok": False,
            "stdout": "",
            "stderr": "执行超时",
        }
    except OSError as exc:
        return {
            "available": True,
            "ok": False,
            "stdout": "",
            "stderr": str(exc),
        }
    return {
        "available": True,
        "ok": completed.returncode == 0,
        "stdout": completed.stdout or "",
        "stderr": completed.stderr or "",
    }


def short_error(result, fallback):
    text = " ".join((result.get("stderr") or "").split())
    return text[-160:] if text else fallback


def pci_key(value):
    parts = (value or "").strip().lower().split(":")
    if len(parts) != 3:
        return value or ""
    return "%s:%s:%s" % (
        parts[0].lstrip("0") or "0",
        parts[1].lstrip("0") or "0",
        parts[2],
    )


def collect_nvidia_metrics():
    result = command_capture(
        [
            "nvidia-smi",
            "--query-gpu="
            "index,pci.bus_id,name,utilization.gpu,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ],
        timeout=1.5,
    )
    if not result["available"]:
        return {"available": False, "status": "needs_driver", "metrics": []}
    if not result["ok"]:
        return {
            "available": True,
            "status": "error",
            "metrics": [],
            "reason": "nvidia-smi 无法读取 GPU 状态：%s"
            % short_error(result, "命令执行失败"),
        }
    metrics = []
    for line in result["stdout"].splitlines():
        fields = [field.strip() for field in line.split(",", 5)]
        if len(fields) != 6:
            continue
        memory_used = number_or_none(fields[4])
        memory_total = number_or_none(fields[5])
        metrics.append(
            {
                "index": number_or_none(fields[0]),
                "pci_address": fields[1].lower() or None,
                "name": fields[2] or None,
                "usage_percent": number_or_none(fields[3]),
                "memory_used_bytes": (
                    int(memory_used * 1024 * 1024)
                    if memory_used is not None
                    else None
                ),
                "memory_total_bytes": (
                    int(memory_total * 1024 * 1024)
                    if memory_total is not None
                    else None
                ),
            }
        )
    return {"available": True, "status": "ok", "metrics": metrics}


def read_number(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return number_or_none(handle.read()), None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, str(exc)


def collect_amd_metrics(gpu):
    base = "/sys/bus/pci/devices/%s" % gpu["pci_address"]
    busy, busy_error = read_number(base + "/gpu_busy_percent")
    if busy_error:
        gpu.update(
            {
                "metrics_status": "error",
                "metrics_reason": "无权限读取 AMD GPU 状态：%s"
                % busy_error[:120],
            }
        )
        return
    if busy is None:
        driver = gpu.get("driver")
        if driver == "amdgpu":
            gpu.update(
                {
                    "metrics_status": "unsupported",
                    "metrics_reason": "当前 amdgpu 驱动未暴露使用率接口，仅展示硬件信息",
                }
            )
        elif driver:
            gpu.update(
                {
                    "metrics_status": "unsupported",
                    "metrics_reason": "当前 %s 驱动不提供实时使用率接口" % driver,
                }
            )
        elif not kernel_module_supports(
            "amdgpu",
            gpu.get("vendor_id"),
            gpu.get("device_id"),
        ):
            gpu.update(
                {
                    "metrics_status": "unsupported",
                    "metrics_reason": "当前系统内核不支持这块 AMD 显卡，仅展示硬件信息",
                }
            )
        else:
            gpu.update(
                {
                    "metrics_status": "needs_driver",
                    "metrics_reason": "未加载 AMD 显卡驱动，安装驱动后可读取实时指标",
                }
            )
        return
    memory_used, _ = read_number(base + "/mem_info_vram_used")
    memory_total, _ = read_number(base + "/mem_info_vram_total")
    gpu.update(
        {
            "usage_percent": round(max(0.0, min(100.0, busy)), 1),
            "memory_used_bytes": (
                int(memory_used) if memory_used is not None else None
            ),
            "memory_total_bytes": (
                int(memory_total) if memory_total is not None else None
            ),
            "metrics_status": "live",
            "metrics_source": "amdgpu-sysfs",
            "metrics_reason": None,
        }
    )


def decode_json_objects(text):
    decoder = json.JSONDecoder()
    objects = []
    offset = 0
    while offset < len(text):
        start = text.find("{", offset)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            offset = start + 1
            continue
        if isinstance(value, dict):
            objects.append(value)
        offset = end
    return objects


def collect_intel_metrics():
    attempts = (
        ["intel_gpu_top", "-J", "-s", "250", "-n", "1"],
        ["intel_gpu_top", "-J", "-s", "250", "1"],
    )
    last_result = {"available": False, "ok": False, "stdout": "", "stderr": ""}
    for arguments in attempts:
        result = command_capture(arguments, timeout=1.5)
        last_result = result
        if not result["available"]:
            return {
                "status": "needs_driver",
                "reason": "已加载 Intel 显卡驱动，但未安装 intel-gpu-tools，安装后可读取实时指标",
            }
        if not result["ok"]:
            continue
        samples = [
            item
            for item in decode_json_objects(result["stdout"])
            if isinstance(item.get("engines"), dict)
        ]
        for sample in reversed(samples):
            busy = []
            for engine in sample["engines"].values():
                if not isinstance(engine, dict):
                    continue
                value = number_or_none(engine.get("busy"))
                if value is not None:
                    busy.append(value)
            if busy:
                # One number is shown in the drawer. The busiest engine is the
                # most useful representation when a GPU has several engines.
                return {
                    "status": "live",
                    "usage_percent": round(
                        max(0.0, min(100.0, max(busy))),
                        1,
                    ),
                }
    return {
        "status": "error",
        "reason": "intel_gpu_top 无法读取 GPU 使用率：%s"
        % short_error(last_result, "没有返回有效数据"),
    }


def collect_pci_gpus():
    output = command_output(["lspci", "-Dnnk"])
    if not output:
        warnings.append("无法执行 lspci，未能识别显卡清单")
        return []
    gpus = []
    blocks = []
    for line in output.splitlines():
        if line and not line[0].isspace():
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line.strip())

    # Old pci.ids databases leave newer devices as "Device xxxx". These
    # entries only cover current verified hardware; live NVIDIA names come
    # from nvidia-smi and every unknown card keeps its PCI identity.
    known_names = {
        ("8086", "7d67"): ("Intel Graphics", "integrated"),
        ("8086", "a780"): ("Intel UHD Graphics 770", "integrated"),
        ("10de", "2882"): ("NVIDIA GeForce RTX 4060", "discrete"),
        ("10de", "2d05"): ("NVIDIA GeForce RTX 5060", "discrete"),
    }
    vendors = {
        "1002": ("AMD", "unknown"),
        "10de": ("NVIDIA", "discrete"),
        "8086": ("Intel", "integrated"),
    }
    for block in blocks:
        headline = block[0]
        lowered = headline.lower()
        if (
            "vga compatible controller" not in lowered
            and "3d controller" not in lowered
            and "display controller" not in lowered
        ):
            continue
        identity = re.search(
            r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]\s*(?:\(rev .*\))?$",
            headline,
        )
        if identity is None:
            continue
        pci_address = headline.split(" ", 1)[0].lower()
        vendor_id, device_id = (
            identity.group(1).lower(),
            identity.group(2).lower(),
        )
        raw_name = headline[:identity.start()].split(": ", 1)[-1].strip()
        vendor_label, guessed_kind = vendors.get(
            vendor_id, ("独立", "unknown")
        )
        for prefix in (
            "Intel Corporation ",
            "NVIDIA Corporation ",
            "Advanced Micro Devices, Inc. [AMD/ATI] ",
            "Advanced Micro Devices, Inc. ",
        ):
            if raw_name.startswith(prefix):
                raw_name = raw_name[len(prefix):]
        known_name = known_names.get((vendor_id, device_id))
        if known_name:
            name, kind = known_name
        elif raw_name.lower().startswith("device "):
            name = "%s GPU [%s:%s]" % (
                vendor_label,
                vendor_id,
                device_id,
            )
            kind = guessed_kind
        else:
            name = raw_name
            kind = guessed_kind
        driver = None
        for detail in block[1:]:
            if detail.startswith("Kernel driver in use:"):
                driver = detail.split(":", 1)[1].strip() or None
                break
        gpus.append(
            {
                "index": len(gpus),
                "pci_address": pci_address,
                "vendor_id": vendor_id,
                "device_id": device_id,
                "name": name or "%s GPU [%s]" % (vendor_label, device_id),
                "kind": kind,
                "driver": driver,
                "metrics_status": None,
                "metrics_source": None,
                "metrics_reason": None,
                "usage_percent": None,
                "memory_used_bytes": None,
                "memory_total_bytes": None,
            }
        )
    return gpus


def collect_gpus():
    pci_gpus = collect_pci_gpus()
    nvidia = collect_nvidia_metrics()
    nvidia_by_pci = {
        pci_key(item.get("pci_address")): item
        for item in nvidia.get("metrics", [])
    }
    used_nvidia = set()
    intel_seen = 0
    for gpu in pci_gpus:
        vendor_id = gpu.get("vendor_id")
        if vendor_id == "10de":
            key = pci_key(gpu.get("pci_address"))
            metrics = nvidia_by_pci.get(key)
            if metrics is None:
                metrics = next(
                    (
                        item
                        for item_key, item in nvidia_by_pci.items()
                        if item_key not in used_nvidia
                    ),
                    None,
                )
                key = pci_key((metrics or {}).get("pci_address"))
            if metrics is not None:
                used_nvidia.add(key)
                gpu.update(
                    {
                        "name": metrics.get("name") or gpu.get("name"),
                        "usage_percent": metrics.get("usage_percent"),
                        "memory_used_bytes": metrics.get(
                            "memory_used_bytes"
                        ),
                        "memory_total_bytes": metrics.get(
                            "memory_total_bytes"
                        ),
                        "metrics_status": "live",
                        "metrics_source": "nvidia-smi",
                        "metrics_reason": None,
                    }
                )
            elif nvidia.get("status") == "error":
                gpu.update(
                    {
                        "metrics_status": "error",
                        "metrics_reason": nvidia.get(
                            "reason", "nvidia-smi 读取失败"
                        ),
                    }
                )
            elif gpu.get("driver") == "nvidia":
                gpu.update(
                    {
                        "metrics_status": "error",
                        "metrics_reason": "驱动已加载，但 nvidia-smi 没有返回这块显卡",
                    }
                )
            else:
                gpu.update(
                    {
                        "metrics_status": "needs_driver",
                        "metrics_reason": "未加载 NVIDIA 官方驱动，安装并加载驱动后可读取实时指标",
                    }
                )
        elif vendor_id == "1002":
            collect_amd_metrics(gpu)
        elif vendor_id == "8086":
            intel_seen += 1
            driver = gpu.get("driver")
            if not driver:
                if any(
                    kernel_module_supports(
                        module,
                        gpu.get("vendor_id"),
                        gpu.get("device_id"),
                    )
                    for module in ("i915", "xe")
                ):
                    gpu.update(
                        {
                            "metrics_status": "needs_driver",
                            "metrics_reason": "内核已支持该 Intel 显卡，但尚未加载显卡驱动",
                        }
                    )
                else:
                    gpu.update(
                        {
                            "metrics_status": "needs_driver",
                            "metrics_reason": "当前系统内核缺少这块 Intel 显卡的驱动支持，需要安装兼容内核及监控工具",
                        }
                    )
            elif driver not in ("i915", "xe"):
                gpu.update(
                    {
                        "metrics_status": "unsupported",
                        "metrics_reason": "当前 Intel 驱动未提供标准使用率接口，仅展示硬件信息",
                    }
                )
            elif intel_seen > 1:
                gpu.update(
                    {
                        "metrics_status": "unsupported",
                        "metrics_reason": "暂不支持自动绑定多块 Intel 显卡的实时指标",
                    }
                )
            else:
                metrics = collect_intel_metrics()
                if metrics.get("status") == "live":
                    gpu.update(
                        {
                            "usage_percent": metrics.get("usage_percent"),
                            "metrics_status": "live",
                            "metrics_source": "intel_gpu_top",
                            "metrics_reason": None,
                        }
                    )
                else:
                    gpu.update(
                        {
                            "metrics_status": metrics.get("status", "error"),
                            "metrics_reason": metrics.get(
                                "reason", "无法读取 Intel GPU 使用率"
                            ),
                        }
                    )
        else:
            gpu.update(
                {
                    "metrics_status": "unsupported",
                    "metrics_reason": "当前系统没有适配该显卡的实时监控接口",
                }
            )

    for item in nvidia.get("metrics", []):
        key = pci_key(item.get("pci_address"))
        if key in used_nvidia:
            continue
        pci_gpus.append(
            {
                "index": len(pci_gpus),
                "pci_address": item.get("pci_address"),
                "vendor_id": "10de",
                "device_id": None,
                "name": item.get("name") or "NVIDIA GPU",
                "kind": "discrete",
                "driver": "nvidia",
                "metrics_status": "live",
                "metrics_source": "nvidia-smi",
                "metrics_reason": None,
                "usage_percent": item.get("usage_percent"),
                "memory_used_bytes": item.get("memory_used_bytes"),
                "memory_total_bytes": item.get("memory_total_bytes"),
            }
        )
    for index, gpu in enumerate(pci_gpus):
        if gpu.get("metrics_status") is None:
            gpu.update(
                {
                    "metrics_status": "unsupported",
                    "metrics_reason": "当前系统没有适配这块显卡的实时监控接口",
                }
            )
        gpu["index"] = index
        if gpu.get("metrics_status") in ("error", "needs_driver") and (
            gpu.get("vendor_id") != "8086" or gpu.get("kind") == "discrete"
        ):
            warnings.append(
                "%s：%s"
                % (gpu.get("name") or "GPU", gpu.get("metrics_reason") or "无法读取实时指标")
            )
    return pci_gpus


result = {}
for key, collector in (
    ("cpu", collect_cpu),
    ("memory", collect_memory),
):
    try:
        result[key] = collector()
    except Exception as exc:
        warnings.append("%s 信息采集失败：%s" % (key, exc))
try:
    _, disk_summary = collect_disks()
except Exception as exc:
    warnings.append("本地存储信息采集失败：%s" % exc)
    disk_summary = {
        "total_bytes": 0,
        "used_bytes": 0,
        "available_bytes": 0,
        "usage_percent": None,
    }
try:
    gpus = collect_gpus()
except Exception as exc:
    warnings.append("GPU 信息采集失败：%s" % exc)
    gpus = []
result.update(
    {
        "disk_summary": disk_summary,
        "gpus": gpus,
        "warnings": warnings,
    }
)
print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
"""


def _python_source_command(source: str, label: str) -> str:
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    launcher = (
        "import base64;"
        f"exec(compile(base64.b64decode('{encoded}'),"
        f"'<{label}>','exec'))"
    )
    return f"python3 -c {shlex.quote(launcher)}"


COLLECTOR_COMMAND = _python_source_command(_REMOTE_COLLECTOR, "opsdeck-hardware")

_HOST_PROBE = r"""
import json
import platform

values = {}
try:
    with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            key, separator, value = raw_line.strip().partition("=")
            if separator:
                values[key] = value.strip().strip('"')
except OSError:
    pass
print(
    json.dumps(
        {
            "id": values.get("ID", "").lower(),
            "version": values.get("VERSION_ID", ""),
            "libc": platform.libc_ver()[1] or "",
        },
        ensure_ascii=True,
        separators=(",", ":"),
    )
)
"""

HOST_PROBE_COMMAND = _python_source_command(_HOST_PROBE, "opsdeck-host")


class PrivilegedCommandRunner(Protocol):
    def run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        *,
        password: str | None,
        timeout: float,
    ) -> RemoteCommandResult: ...


class SSHPrivilegedCommandRunner:
    """Run administrator commands without putting sudo passwords in argv."""

    def run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        *,
        password: str | None,
        timeout: float,
    ) -> RemoteCommandResult:
        try:
            connection = session.get_connection(server_id)
            stdin, stdout, stderr = connection.exec_command(
                command,
                timeout=timeout,
            )
            if password:
                stdin.write(password + "\n")
                stdin.flush()
            stdin.channel.shutdown_write()
            channel = stdout.channel
            channel.settimeout(timeout)
            output = stdout.read()
            error = stderr.read()
            exit_code = channel.recv_exit_status()
        except Exception as exc:
            return RemoteCommandResult(
                None,
                stderr=str(exc) or "无法执行自动安装命令",
            )
        return RemoteCommandResult(
            exit_code,
            stdout=output.decode("utf-8", errors="replace"),
            stderr=error.decode("utf-8", errors="replace"),
        )


_DRIVER_INSTALLER = r"""
import base64
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

payload = json.loads(base64.b64decode(sys.argv[1]).decode("ascii"))
actions = payload.get("actions", [])


def run(arguments, timeout=300):
    environment = os.environ.copy()
    environment.update(
        {
            "LC_ALL": "C",
            "LANG": "C",
            "DEBIAN_FRONTEND": "noninteractive",
        }
    )
    try:
        completed = subprocess.run(
            arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "command timed out"
    except OSError as exc:
        return 127, "", str(exc)


def short(text):
    return " ".join((text or "").split())[-240:]


def emit(status, *, packages=None, needs_restart=False, detail=""):
    print(
        json.dumps(
            {
                "status": status,
                "packages": packages or [],
                "needs_restart": bool(needs_restart),
                "detail": short(detail),
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
    )
    raise SystemExit(0)


def read_sources():
    values = []
    paths = ["/etc/apt/sources.list"]
    source_dir = "/etc/apt/sources.list.d"
    try:
        paths.extend(
            os.path.join(source_dir, name)
            for name in os.listdir(source_dir)
            if name.endswith((".list", ".sources"))
        )
    except OSError:
        pass
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                values.append(handle.read())
        except OSError:
            continue
    return "\n".join(values)


def os_identity():
    values = {}
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as handle:
            for line in handle:
                key, separator, value = line.strip().partition("=")
                if separator:
                    values[key] = value.strip().strip('"')
    except OSError:
        pass
    return values.get("ID", "").lower(), values.get("VERSION_ID", "")


def apt_install(packages):
    code, output, error = run(
        [
            "apt-get",
            "-y",
            "-o",
            "Dpkg::Options::=--force-confdef",
            "-o",
            "Dpkg::Options::=--force-confold",
            "install",
        ]
        + packages,
        timeout=720,
    )
    return code == 0, error or output


def apt_update():
    code, output, error = run(["apt-get", "update"], timeout=300)
    return code == 0, error or output


def package_major(name):
    match = re.search(r"nvidia-driver-([0-9]+)", name)
    return int(match.group(1)) if match else -1


def choose_nvidia_package(minimum_major, prefer_open=False):
    candidates = []
    if shutil.which("ubuntu-drivers"):
        _, output, _ = run(["ubuntu-drivers", "devices"], timeout=60)
        for line in output.splitlines():
            lowered = line.lower()
            if "recommended" not in lowered:
                continue
            for name in re.findall(
                r"nvidia-driver-[0-9]+(?:-server)?(?:-open)?",
                line,
            ):
                candidates.append(name)
    code, output, _ = run(
        ["apt-cache", "search", "nvidia-driver"],
        timeout=60,
    )
    if code == 0:
        candidates.extend(
            line.split(" ", 1)[0]
            for line in output.splitlines()
            if re.fullmatch(
                r"nvidia-driver-[0-9]+(?:-server|-open|-server-open)?",
                line.split(" ", 1)[0],
            )
        )
    valid = [
        name
        for name in dict.fromkeys(candidates)
        if package_major(name) >= minimum_major
        and (
            not prefer_open
            or name.endswith("-open")
        )
    ]
    if not valid:
        return None
    return sorted(
        valid,
        key=lambda name: (
            package_major(name),
            name
            == (
                "nvidia-driver-%d-open" % package_major(name)
                if prefer_open
                else "nvidia-driver-%d" % package_major(name)
            ),
        ),
        reverse=True,
    )[0]


def add_nvidia_cuda_repository():
    distro, version = os_identity()
    digits = re.sub(r"[^0-9]", "", version)
    if (
        distro != "ubuntu"
        or not digits
        or shutil.which("dpkg") is None
    ):
        return False, "unsupported Ubuntu release for NVIDIA repository"
    distro_path = "ubuntu" + digits
    url = (
        "https://developer.download.nvidia.com/compute/cuda/repos/"
        + distro_path
        + "/x86_64/cuda-keyring_1.1-1_all.deb"
    )
    descriptor, path = tempfile.mkstemp(
        prefix="opsdeck-cuda-keyring-",
        suffix=".deb",
    )
    try:
        with os.fdopen(descriptor, "wb") as target:
            with urllib.request.urlopen(url, timeout=60) as source:
                shutil.copyfileobj(source, target)
        code, output, error = run(["dpkg", "-i", path], timeout=120)
        if code != 0:
            return False, error or output
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return apt_update()


def apt_install_repaired(packages):
    installed, detail = apt_install(packages)
    if installed:
        return True, ""
    run(["dpkg", "--configure", "-a"], timeout=180)
    installed, detail = apt_install(packages)
    return installed, detail


def package_installed(name):
    code, output, _ = run(
        ["dpkg-query", "-W", "-f=${Status}", name],
        timeout=30,
    )
    return code == 0 and "install ok installed" in output


def install_intel_firmware(firmware_package, kernel_release=None):
    firmware_root = "/lib/firmware"
    expected = (
        "/i915/mtl_guc_70.bin.zst",
        "/i915/adlp_guc_70.bin.zst",
        "/xe/lnl_guc_70.bin.zst",
    )
    if all(os.path.exists(firmware_root + path) for path in expected):
        return True, ""
    directory = tempfile.mkdtemp(prefix="opsdeck-intel-firmware-")
    extracted = os.path.join(directory, "extracted")
    try:
        code, output, error = run(
            ["dpkg-deb", "-x", firmware_package, extracted],
            timeout=180,
        )
        if code != 0:
            return False, error or output
        source_root = os.path.join(extracted, "lib", "firmware")
        for name in ("i915", "xe"):
            source = os.path.join(source_root, name)
            if not os.path.isdir(source):
                continue
            os.makedirs(firmware_root, exist_ok=True)
            shutil.copytree(
                source,
                os.path.join(firmware_root, name),
                dirs_exist_ok=True,
                symlinks=True,
            )
        if kernel_release:
            run(
                ["update-initramfs", "-u", "-k", kernel_release],
                timeout=240,
            )
        return True, ""
    except OSError as exc:
        return False, str(exc)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def intel_pci_ids():
    code, output, _ = run(["lspci", "-Dnn"], timeout=30)
    if code != 0:
        return []
    identifiers = []
    for line in output.splitlines():
        lowered = line.lower()
        if not any(
            marker in lowered
            for marker in (
                "vga compatible controller",
                "display controller",
                "3d controller",
            )
        ):
            continue
        match = re.search(r"\[8086:([0-9a-f]{4})\]", lowered)
        if match:
            identifiers.append(("8086", match.group(1)))
    return list(dict.fromkeys(identifiers))


def intel_driver_active():
    code, output, _ = run(["lspci", "-Dnnk"], timeout=30)
    if code != 0:
        return False
    return bool(
        re.search(
            r"Kernel driver in use:\s*(?:i915|xe)\s*$",
            output,
            flags=re.IGNORECASE | re.MULTILINE,
        )
    )


def intel_module_aliases(kernel_release=None):
    values = []
    for module in ("i915", "xe"):
        arguments = ["modinfo"]
        if kernel_release:
            arguments.extend(["-k", kernel_release])
        arguments.extend(["-F", "alias", module])
        code, output, _ = run(arguments, timeout=30)
        if code == 0:
            values.append(output)
    return "\n".join(values).lower()


def aliases_support_intel(identifiers, aliases):
    if not identifiers:
        return True
    return all(
        "v%08xd%08x" % (int(vendor, 16), int(device, 16)) in aliases
        for vendor, device in identifiers
    )


def ensure_intel():
    distro, _ = os_identity()
    if distro != "ubuntu" or shutil.which("apt-get") is None:
        emit(
            "unsupported",
            detail="Intel GPU auto-install currently supports Ubuntu apt hosts",
        )
    try:
        libc = tuple(
            int(part)
            for part in (platform.libc_ver()[1] or "0.0").split(".")[:2]
        )
    except ValueError:
        libc = (0, 0)
    if libc < (2, 38):
        emit(
            "unsupported",
            detail="Intel GPU auto-install is unavailable on this host",
        )
    kernel_packages = payload.get("intel_kernel_packages") or []
    firmware_package = payload.get("intel_firmware_package") or ""
    if not kernel_packages or not firmware_package:
        emit("error", detail="missing uploaded Intel driver packages")
    ok, detail = apt_update()
    if not ok:
        emit("error", detail=detail)
    packages = []
    tool_ready = bool(
        package_installed("intel-gpu-tools")
        and shutil.which("intel_gpu_top")
    )
    if not tool_ready:
        ok, detail = apt_install_repaired(["intel-gpu-tools"])
        if not ok:
            emit("error", detail=detail)
    packages.append("intel-gpu-tools")
    for module in ("i915", "xe"):
        run(["modprobe", module], timeout=30)
    identifiers = intel_pci_ids()
    if not identifiers or intel_driver_active():
        return packages, False
    if aliases_support_intel(
        identifiers,
        intel_module_aliases(),
    ):
        ok, detail = install_intel_firmware(firmware_package)
        if not ok:
            emit("error", packages=packages, detail=detail)
        for module in ("i915", "xe"):
            run(["modprobe", module], timeout=30)
        if intel_driver_active():
            return packages, False
        return packages, True
    kernel_release = payload.get("intel_kernel_release") or ""
    if not kernel_release:
        emit("error", packages=packages, detail="missing target kernel release")
    modules_ready = (
        os.path.isdir("/lib/modules/" + kernel_release)
        and os.path.exists("/boot/vmlinuz-" + kernel_release)
    )
    if not modules_ready:
        ok, detail = apt_install_repaired(kernel_packages)
        if not ok:
            emit("error", packages=packages, detail=detail)
        modules_ready = (
            os.path.isdir("/lib/modules/" + kernel_release)
            and os.path.exists("/boot/vmlinuz-" + kernel_release)
        )
        if not modules_ready:
            emit(
                "error",
                packages=packages,
                detail="kernel packages did not install " + kernel_release,
            )
    target_aliases = intel_module_aliases(kernel_release)
    if not aliases_support_intel(identifiers, target_aliases):
        emit(
            "error",
            packages=packages,
            detail=(
                "installed kernel %s still does not declare this Intel GPU"
                % kernel_release
            ),
        )
    ok, detail = install_intel_firmware(firmware_package, kernel_release)
    if not ok:
        emit("error", packages=packages, detail=detail)
    packages.append("linux-image-" + kernel_release)
    return packages, True


def ensure_nvidia():
    distro, _ = os_identity()
    if distro != "ubuntu" or shutil.which("apt-get") is None:
        emit(
            "unsupported",
            detail="NVIDIA auto-install currently supports Ubuntu apt hosts",
        )
    if "graphics-drivers" not in read_sources():
        code, output, error = run(
            ["add-apt-repository", "-y", "-n", "ppa:graphics-drivers/ppa"],
            timeout=180,
        )
        if code != 0:
            code, output, error = run(
                ["add-apt-repository", "-y", "ppa:graphics-drivers/ppa"],
                timeout=240,
            )
        if code != 0:
            emit("error", detail=error or output)
    ok, detail = apt_update()
    if not ok:
        emit("error", detail=detail)
    minimum_major = payload.get("min_nvidia_major", 0)
    prefer_open = bool(payload.get("prefer_open_nvidia"))
    package = choose_nvidia_package(minimum_major, prefer_open)
    if package is None:
        added, detail = add_nvidia_cuda_repository()
        if not added:
            emit(
                "error",
                detail="failed to add NVIDIA driver repository: " + detail,
            )
        package = choose_nvidia_package(minimum_major, prefer_open)
    if package is None:
        emit(
            "error",
            detail="no compatible nvidia-driver package was found",
        )
    installed, detail = apt_install([package])
    if not installed:
        emit("error", detail=detail)
    for module in (
        "nvidia_uvm",
        "nvidia_drm",
        "nvidia_modeset",
        "nvidia",
        "nouveau",
    ):
        run(["modprobe", "-r", module], timeout=30)
    for module in ("nvidia", "nvidia_modeset", "nvidia_uvm"):
        run(["modprobe", module], timeout=30)
    code, output, error = run(["nvidia-smi", "-L"], timeout=30)
    activated = code == 0 and "GPU" in output
    return package, not activated, "" if activated else (error or output)


staging_directory = payload.get("intel_staging_directory") or ""
try:
    packages = []
    needs_restart = False
    if "nvidia" in actions:
        package, restart, detail = ensure_nvidia()
        packages.append(package)
        needs_restart = needs_restart or restart
    if "intel" in actions:
        intel_packages, restart = ensure_intel()
        packages.extend(intel_packages)
        needs_restart = needs_restart or restart
    if "amd" in actions:
        ok, detail = apt_install(["linux-firmware"])
        if not ok:
            emit("error", packages=packages, detail=detail)
        packages.append("linux-firmware")
        run(["modprobe", "amdgpu"], timeout=30)
    emit(
        "ok",
        packages=list(dict.fromkeys(packages)),
        needs_restart=needs_restart,
    )
except SystemExit:
    raise
except Exception as exc:
    emit("error", detail=str(exc))
finally:
    if staging_directory.startswith("/tmp/opsdeck-driver-"):
        shutil.rmtree(staging_directory, ignore_errors=True)
"""


def _driver_installer_command(
    actions: list[str],
    *,
    use_password: bool,
    min_nvidia_major: int = 0,
    prefer_open_nvidia: bool = False,
    intel_kernel_packages: list[str] | None = None,
    intel_firmware_package: str | None = None,
    intel_staging_directory: str | None = None,
) -> str:
    payload = base64.b64encode(
        json.dumps(
            {
                "actions": actions,
                "min_nvidia_major": min_nvidia_major,
                "prefer_open_nvidia": prefer_open_nvidia,
                "intel_kernel_release": INTEL_KERNEL_RELEASE,
                "intel_kernel_packages": intel_kernel_packages or [],
                "intel_firmware_package": intel_firmware_package or "",
                "intel_staging_directory": intel_staging_directory or "",
            },
            separators=(",", ":"),
        ).encode("utf-8")
    ).decode("ascii")
    executable = base64.b64encode(
        _DRIVER_INSTALLER.encode("utf-8")
    ).decode("ascii")
    launcher = (
        "import base64;"
        f"exec(compile(base64.b64decode('{executable}'),"
        "'<opsdeck-driver>','exec'))"
    )
    sudo = "sudo -S -p ''" if use_password else "sudo -n -p ''"
    return (
        f"{sudo} python3 -c {shlex.quote(launcher)} "
        f"{shlex.quote(payload)}"
    )


def _error_message(stderr: str, fallback: str) -> str:
    message = " ".join(stderr.strip().split())
    return message[-240:] if message else fallback


class HardwareService:
    def __init__(
        self,
        runner: RemoteCommandRunner | None = None,
        driver_runner: PrivilegedCommandRunner | None = None,
        package_provider: Callable[[], IntelPackageSet] | None = None,
        package_stager: DriverPackageStager | None = None,
        monotonic_clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        self._runner = runner or SSHRemoteCommandRunner()
        self._driver_runner = driver_runner or SSHPrivilegedCommandRunner()
        self._package_provider = package_provider or download_intel_packages
        self._package_stager = package_stager or SSHDriverPackageStager()
        self._monotonic = monotonic_clock
        self._wall_clock = wall_clock
        self._driver_lock = Lock()
        self._driver_states: dict[
            tuple[str, int, str],
            HardwareDriverProvisioning,
        ] = {}
        self._driver_inflight: set[tuple[str, int, str]] = set()
        self._driver_signatures: dict[
            tuple[str, int, str],
            tuple[tuple[str, ...], int, bool],
        ] = {}

    @staticmethod
    def _driver_key(
        session: HardwareSession,
        server_id: str,
    ) -> tuple[str, int, str]:
        """Share provisioning state across login sessions for one target."""
        record = session.get_record(server_id)
        return (
            record.server.host.strip().casefold(),
            record.server.port,
            record.server.user.strip(),
        )

    def _driver_state(
        self,
        session: HardwareSession,
        server_id: str,
    ) -> HardwareDriverProvisioning | None:
        key = self._driver_key(session, server_id)
        with self._driver_lock:
            return self._driver_states.get(key)

    def _set_driver_state(
        self,
        session: HardwareSession,
        server_id: str,
        state: str,
        message: str,
        packages: list[str] | None = None,
        signature: tuple[tuple[str, ...], int, bool] | None = None,
    ) -> HardwareDriverProvisioning:
        provisioning = HardwareDriverProvisioning(
            state=state,  # type: ignore[arg-type]
            message=message[:240],
            packages=(packages or [])[:8],
            updated_at=round(self._wall_clock() * 1000),
        )
        key = self._driver_key(session, server_id)
        with self._driver_lock:
            self._driver_states[key] = provisioning
            if signature is not None and state in (
                "installed",
                "restart_required",
                "unsupported",
            ):
                self._driver_signatures[key] = signature
            else:
                self._driver_signatures.pop(key, None)
        return provisioning

    def _clear_driver_state(
        self,
        session: HardwareSession,
        server_id: str,
    ) -> None:
        key = self._driver_key(session, server_id)
        with self._driver_lock:
            self._driver_states.pop(key, None)
            self._driver_signatures.pop(key, None)

    def _with_driver_state(
        self,
        snapshot: ServerHardwareSnapshot,
        session: HardwareSession,
        server_id: str,
    ) -> ServerHardwareSnapshot:
        provisioning = self._driver_state(session, server_id)
        if provisioning is None:
            return snapshot
        return snapshot.model_copy(
            update={"driver_provisioning": provisioning}
        )

    @staticmethod
    def _base_snapshot(
        record: ServerRecord,
        *,
        status: str,
        collected_at: int | None,
        latency_ms: int = 0,
        error: str | None = None,
        warnings: list[str] | None = None,
    ) -> ServerHardwareSnapshot:
        return ServerHardwareSnapshot(
            server_id=record.server.id,
            server_name=record.server.name,
            host=record.server.host,
            status=status,  # type: ignore[arg-type]
            collected_at=collected_at,
            latency_ms=latency_ms,
            stale=False,
            warnings=warnings or [],
            error=error,
        )

    def snapshot(
        self,
        session: HardwareSession,
        server_id: str,
    ) -> ServerHardwareSnapshot:
        record = session.get_record(server_id)
        if not record.is_connected():
            return self._with_driver_state(
                self._base_snapshot(
                    record,
                    status="disconnected",
                    collected_at=None,
                    error="服务器当前未连接",
                ),
                session,
                server_id,
            )

        started = self._monotonic()
        result = self._runner.run(
            session,  # type: ignore[arg-type]
            server_id,
            COLLECTOR_COMMAND,
            timeout=COLLECTOR_TIMEOUT_SECONDS,
        )
        latency_ms = max(0, round((self._monotonic() - started) * 1000))
        collected_at = round(self._wall_clock() * 1000)
        if result.exit_code is None:
            return self._with_driver_state(
                self._base_snapshot(
                    record,
                    status=(
                        "error" if "超时" in result.stderr else "disconnected"
                    ),
                    collected_at=None,
                    latency_ms=latency_ms,
                    error=_error_message(result.stderr, "无法连接目标服务器"),
                ),
                session,
                server_id,
            )
        if result.exit_code != 0:
            return self._with_driver_state(
                self._base_snapshot(
                    record,
                    status="error",
                    collected_at=collected_at,
                    latency_ms=latency_ms,
                    error=_error_message(
                        result.stderr,
                        "目标服务器硬件信息采集失败",
                    ),
                ),
                session,
                server_id,
            )
        try:
            payload = json.loads(result.stdout)
            if not isinstance(payload, dict):
                raise ValueError("collector response is not an object")
            warnings = [
                str(item)[:240]
                for item in payload.get("warnings", [])
                if isinstance(item, str)
            ]
            return self._with_driver_state(
                ServerHardwareSnapshot(
                    server_id=record.server.id,
                    server_name=record.server.name,
                    host=record.server.host,
                    status="partial" if warnings else "ok",
                    collected_at=collected_at,
                    latency_ms=latency_ms,
                    stale=False,
                    cpu=HardwareCpuInfo.model_validate(
                        payload.get("cpu") or {}
                    ),
                    memory=HardwareMemoryInfo.model_validate(
                        payload.get("memory") or {}
                    ),
                    disk_summary=HardwareDiskSummary.model_validate(
                        payload.get("disk_summary") or {}
                    ),
                    gpus=[
                        HardwareGpuInfo.model_validate(item)
                        for item in payload.get("gpus", [])
                    ],
                    warnings=warnings,
                ),
                session,
                server_id,
            )
        except (TypeError, ValueError, ValidationError):
            return self._with_driver_state(
                self._base_snapshot(
                    record,
                    status="error",
                    collected_at=collected_at,
                    latency_ms=latency_ms,
                    error="目标服务器返回了无效的硬件信息",
                ),
                session,
                server_id,
            )

    @staticmethod
    def _intel_kernel_host_support(
        session: HardwareSession,
        server_id: str,
        runner: RemoteCommandRunner,
    ) -> bool:
        """Return whether the host can safely install the 6.14 kernel."""
        result = runner.run(
            session,  # type: ignore[arg-type]
            server_id,
            HOST_PROBE_COMMAND,
            timeout=COLLECTOR_TIMEOUT_SECONDS,
        )
        if result.exit_code != 0:
            return True
        try:
            probe = json.loads(result.stdout)
        except (TypeError, ValueError):
            return True
        if not isinstance(probe, dict):
            return True
        if str(probe.get("id") or "").lower() != "ubuntu":
            return True
        match = re.match(r"(\d+)\.(\d+)", str(probe.get("libc") or ""))
        if match is None:
            return True
        libc = (int(match.group(1)), int(match.group(2)))
        return libc >= (2, 38)

    @staticmethod
    def _driver_actions(
        snapshot: ServerHardwareSnapshot,
    ) -> tuple[list[str], int, bool]:
        actions: list[str] = []
        minimum_nvidia_major = 0
        prefer_open_nvidia = False
        for gpu in snapshot.gpus:
            requires_open = gpu.device_id in NVIDIA_OPEN_KERNEL_MODULE_DEVICES
            needs_nvidia = gpu.metrics_status == "needs_driver" or (
                gpu.metrics_status == "error"
                and gpu.driver == "nvidia"
                and requires_open
            )
            if not needs_nvidia and gpu.metrics_status != "needs_driver":
                continue
            if gpu.vendor_id == "10de" and "nvidia" not in actions:
                actions.append("nvidia")
                prefer_open_nvidia = prefer_open_nvidia or requires_open
            if gpu.vendor_id == "10de" and gpu.device_id:
                minimum_nvidia_major = max(
                    minimum_nvidia_major,
                    NVIDIA_MIN_DRIVER_MAJOR.get(gpu.device_id, 0),
                )
            if gpu.vendor_id == "8086" and "intel" not in actions:
                actions.append("intel")
            if gpu.vendor_id == "1002" and "amd" not in actions:
                actions.append("amd")
        return actions, minimum_nvidia_major, prefer_open_nvidia

    def ensure_drivers(
        self,
        session: AuthSession,
        server_id: str,
    ) -> HardwareDriverProvisioning | None:
        record = session.get_record(server_id)
        if not record.is_connected():
            return None
        key = self._driver_key(session, server_id)
        with self._driver_lock:
            if key in self._driver_inflight:
                return self._driver_states.get(key)
            previous = self._driver_states.get(key)
            previous_signature = self._driver_signatures.get(key)
            self._driver_inflight.add(key)
        try:
            self._set_driver_state(
                session,
                server_id,
                "checking",
                "正在检查显卡驱动",
            )
            snapshot = self.snapshot(session, server_id)
            if snapshot.status in ("disconnected", "error"):
                return self._set_driver_state(
                    session,
                    server_id,
                    "error",
                    snapshot.error or "无法检查显卡驱动",
                )
            (
                actions,
                minimum_nvidia_major,
                prefer_open_nvidia,
            ) = self._driver_actions(snapshot)
            if not actions:
                inactive_nvidia = next(
                    (
                        gpu
                        for gpu in snapshot.gpus
                        if gpu.vendor_id == "10de"
                        and gpu.driver == "nvidia"
                        and gpu.metrics_status == "error"
                    ),
                    None,
                )
                if inactive_nvidia is not None:
                    return self._set_driver_state(
                        session,
                        server_id,
                        "restart_required",
                        "NVIDIA 驱动已安装并加载，但显卡尚未激活；请重启服务器后生效",
                        ["NVIDIA 显卡驱动"],
                        (("nvidia", "loaded_but_inactive"), 0, False),
                    )
                self._clear_driver_state(session, server_id)
                return None
            signature = (
                tuple(actions),
                minimum_nvidia_major,
                prefer_open_nvidia,
            )
            if (
                previous is not None
                and previous.state
                in ("installed", "restart_required", "unsupported")
                and previous_signature == signature
            ):
                return self._set_driver_state(
                    session,
                    server_id,
                    previous.state,
                    previous.message,
                    previous.packages,
                    signature,
                )
            if "intel" in actions:
                compatible = self._intel_kernel_host_support(
                    session,
                    server_id,
                    self._runner,
                )
                if not compatible:
                    actions = [
                        action for action in actions if action != "intel"
                    ]
                    if not actions:
                        self._clear_driver_state(session, server_id)
                        return None
            action_labels = {
                "nvidia": "NVIDIA 显卡驱动",
                "intel": "Intel 显卡驱动、兼容内核与监控工具",
                "amd": "AMD 显卡固件",
            }
            message = "正在自动安装：" + "、".join(
                action_labels[action] for action in actions
            )
            self._set_driver_state(
                session,
                server_id,
                "installing",
                message,
            )
            intel_kernel_paths: list[str] = []
            intel_firmware_path: str | None = None
            staging_directory: str | None = None
            if "intel" in actions:
                try:
                    intel_packages = self._package_provider()
                except Exception as exc:
                    return self._set_driver_state(
                        session,
                        server_id,
                        "error",
                        "驱动安装包下载失败："
                        + (str(exc)[:180] or "未知错误"),
                    )
                try:
                    staging_directory = self._package_stager.stage(
                        session,
                        server_id,
                        intel_packages.all,
                    )
                except Exception as exc:
                    return self._set_driver_state(
                        session,
                        server_id,
                        "error",
                        "驱动安装包上传失败："
                        + (str(exc)[:180] or "未知错误"),
                    )
                intel_kernel_paths = [
                    staging_directory + "/" + item.filename
                    for item in intel_packages.kernel
                ]
                intel_firmware_path = (
                    staging_directory
                    + "/"
                    + intel_packages.firmware.filename
                )
            password = record.credentials.password
            try:
                result = self._driver_runner.run(
                    session,
                    server_id,
                    _driver_installer_command(
                        actions,
                        use_password=bool(password),
                        min_nvidia_major=minimum_nvidia_major,
                        prefer_open_nvidia=prefer_open_nvidia,
                        intel_kernel_packages=intel_kernel_paths,
                        intel_firmware_package=intel_firmware_path,
                        intel_staging_directory=staging_directory,
                    ),
                    password=password,
                    timeout=DRIVER_INSTALL_TIMEOUT_SECONDS,
                )
            finally:
                if staging_directory:
                    self._package_stager.cleanup(
                        session,
                        server_id,
                        staging_directory,
                    )
            if result.exit_code is None:
                return self._set_driver_state(
                    session,
                    server_id,
                    "error",
                    "驱动自动安装超时或连接中断"
                    + (
                        f"：{_error_message(result.stderr, '')}"
                        if result.stderr.strip()
                        else ""
                    ),
                )
            if result.exit_code != 0:
                return self._set_driver_state(
                    session,
                    server_id,
                    "error",
                    "驱动自动安装失败："
                    + _error_message(
                        result.stderr or result.stdout,
                        "管理员命令执行失败",
                    ),
                )
            lines = [
                line.strip()
                for line in result.stdout.splitlines()
                if line.strip()
            ]
            try:
                payload = json.loads(lines[-1] if lines else "{}")
                if not isinstance(payload, dict):
                    raise ValueError("installer response is not an object")
            except (ValueError, TypeError):
                return self._set_driver_state(
                    session,
                    server_id,
                    "error",
                    "驱动自动安装返回了无效结果",
                )
            packages = [
                str(item)[:80]
                for item in payload.get("packages", [])
                if isinstance(item, str)
            ]
            installer_status = payload.get("status")
            if installer_status == "unsupported":
                return self._set_driver_state(
                    session,
                    server_id,
                    "unsupported",
                    "当前系统暂不支持自动安装所需显卡驱动",
                    packages,
                    signature,
                )
            if installer_status != "ok":
                detail = str(payload.get("detail") or "软件源或安装命令执行失败")
                return self._set_driver_state(
                    session,
                    server_id,
                    "error",
                    "驱动自动安装失败：" + detail[:180],
                    packages,
                )
            package_text = "、".join(packages) if packages else "显卡驱动"
            if payload.get("needs_restart"):
                result_state = "restart_required"
                result_message = (
                    f"已自动安装 {package_text}，重启服务器后生效"
                )
            else:
                result_state = "installed"
                result_message = f"已自动安装 {package_text}"
            return self._set_driver_state(
                session,
                server_id,
                result_state,
                result_message,
                packages,
                signature,
            )
        except Exception as exc:
            return self._set_driver_state(
                session,
                server_id,
                "error",
                "驱动自动检查失败：" + (str(exc)[:180] or "未知错误"),
            )
        finally:
            with self._driver_lock:
                self._driver_inflight.discard(key)


hardware_service = HardwareService()
