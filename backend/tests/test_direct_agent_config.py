import errno
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from app.schemas import LoginReq
from app.services import session_store
from app.services.direct_agent_config import (
    AGENT_RELATIVE_PATH,
    CONFIG_RELATIVE_PATH,
    UNIT_RELATIVE_PATH,
    DirectAgentConfigError,
    DirectAgentProvisioner,
    build_desired_agent_config,
)
from app.services.remote_commands import RemoteCommandResult


class FakeTransport:
    def is_active(self) -> bool:
        return True


class MemorySFTP:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.modes: dict[str, int] = {}

    def normalize(self, path: str) -> str:
        return "/home/tester"

    def open(self, path: str, mode: str):
        if "r" in mode and "w" not in mode:
            if path not in self.files:
                raise FileNotFoundError(errno.ENOENT, path)
            return BytesIO(self.files[path])
        return self._WriteHandle(self, path)

    class _WriteHandle:
        def __init__(self, parent: "MemorySFTP", path: str) -> None:
            self.parent = parent
            self.path = path
            self.data = bytearray()

        def write(self, value: bytes) -> int:
            self.data.extend(value)
            return len(value)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            self.parent.files[self.path] = bytes(self.data)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()
            return False

    def chmod(self, path: int | str, mode: int | None = None) -> None:
        if isinstance(path, str) and mode is not None:
            self.modes[path] = mode

    def posix_rename(self, source: str, target: str) -> None:
        self.files[target] = self.files.pop(source)
        if source in self.modes:
            self.modes[target] = self.modes.pop(source)

    def rename(self, source: str, target: str) -> None:
        self.posix_rename(source, target)

    def remove(self, path: str) -> None:
        if path not in self.files:
            raise FileNotFoundError(errno.ENOENT, path)
        del self.files[path]


class FakeConnection:
    def __init__(self) -> None:
        self.sftp = MemorySFTP()

    def open_sftp(self) -> MemorySFTP:
        return self.sftp

    def get_transport(self):
        return FakeTransport()

    def close(self) -> None:
        return None


class AgentRunner:
    def __init__(self, sftp: MemorySFTP) -> None:
        self.sftp = sftp
        self.listening = False
        self.systemd_available = True
        self.service_actions = 0
        self.commands: list[str] = []

    def run(self, session, server_id, command, *, timeout):
        self.commands.append(command)
        if "| python3" in command and " control" in command:
            path = f"/home/tester/{CONFIG_RELATIVE_PATH}"
            config = json.loads(self.sftp.files[path])
            return RemoteCommandResult(
                0,
                json.dumps(
                    {
                        "ok": True,
                        "protocol": 1,
                        "publicUrl": config["publicUrl"],
                        "insecureHttp": config["allowInsecureHttp"],
                        "batchUploadsSupported": True,
                        "downloadsSupported": True,
                        "resumableDownloadsSupported": True,
                        "downloadProgressSupported": True,
                        "downloadCancellationSupported": True,
                        "downloadStagingDirectory": "/state/downloads",
                    }
                ),
            )
        if "socket.create_connection" in command:
            return RemoteCommandResult(
                0 if self.listening else 1
            )
        if "mkdir -p" in command:
            return RemoteCommandResult(0)
        if "systemctl --user daemon-reload" in command:
            self.service_actions += 1
            self.listening = True
            if self.systemd_available:
                return RemoteCommandResult(0, "systemd\n")
            return RemoteCommandResult(0, "standalone:123\n")
        raise AssertionError(f"unexpected command: {command}")


class DirectAgentConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.connection = FakeConnection()
        self.session = session_store.create(
            LoginReq(
                host="192.168.10.167",
                user="tester",
                password="secret",
            ),
            self.connection,  # type: ignore[arg-type]
            page_origin="http://192.168.10.167",
        )
        self.runner = AgentRunner(self.connection.sftp)
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name, "agent.py")
        self.source.write_bytes(b"current agent source\n")

    def tearDown(self) -> None:
        session_store.close_all()
        self.temp.cleanup()

    def test_builds_http_config_with_required_origins(self) -> None:
        desired = build_desired_agent_config(
            None,
            server_host="192.168.10.168",
            page_origin="http://192.168.10.167",
            main_host="192.168.10.167",
            home="/home/tester",
        )

        self.assertEqual(
            desired["publicUrl"],
            "http://192.168.10.168:18443",
        )
        self.assertTrue(desired["allowInsecureHttp"])
        self.assertFalse(desired["proxyMode"])
        self.assertEqual(desired["listenHost"], "0.0.0.0")
        self.assertIn(
            "http://192.168.10.167",
            desired["allowedOrigins"],
        )
        self.assertEqual(desired["maxTicketSegments"], 256)

    def test_preserves_existing_https_config_and_origin_extensions(
        self,
    ) -> None:
        desired = build_desired_agent_config(
            {
                "publicUrl": "https://files.example.com",
                "allowedOrigins": ["https://old.example.com"],
                "listenHost": "127.0.0.1",
                "listenPort": 19443,
                "proxyMode": True,
                "tlsCert": "/cert.pem",
                "tlsKey": "/key.pem",
            },
            server_host="192.168.10.168",
            page_origin="https://ops.example.com",
            main_host="192.168.10.167",
            home="/home/tester",
        )

        self.assertEqual(
            desired["publicUrl"],
            "https://files.example.com",
        )
        self.assertFalse(desired["allowInsecureHttp"])
        self.assertTrue(desired["proxyMode"])
        self.assertEqual(desired["listenPort"], 19443)
        self.assertEqual(desired["listenHost"], "127.0.0.1")
        self.assertIn(
            "https://old.example.com",
            desired["allowedOrigins"],
        )
        self.assertIn(
            "https://ops.example.com",
            desired["allowedOrigins"],
        )
        self.assertNotIn(
            "http://192.168.10.167",
            desired["allowedOrigins"],
        )

    def test_https_page_never_downgrades_or_invents_a_certificate(
        self,
    ) -> None:
        with self.assertRaises(DirectAgentConfigError):
            build_desired_agent_config(
                None,
                server_host="192.168.10.168",
                page_origin="https://ops.example.com",
                main_host="192.168.10.167",
                home="/home/tester",
            )
        with self.assertRaises(DirectAgentConfigError):
            build_desired_agent_config(
                {
                    "publicUrl": "http://192.168.10.168:18443",
                    "allowInsecureHttp": True,
                },
                server_host="192.168.10.168",
                page_origin="https://ops.example.com",
                main_host="192.168.10.167",
                home="/home/tester",
            )

    def test_missing_agent_is_installed_once_and_then_repaired(
        self,
    ) -> None:
        provisioner = DirectAgentProvisioner(
            runner=self.runner,  # type: ignore[arg-type]
            source_path=self.source,
        )

        installed = provisioner.ensure_server(
            self.session,
            "srv-main",
        )

        binary_path = f"/home/tester/{AGENT_RELATIVE_PATH}"
        config_path = f"/home/tester/{CONFIG_RELATIVE_PATH}"
        unit_path = f"/home/tester/{UNIT_RELATIVE_PATH}"
        self.assertTrue(installed.changed)
        self.assertTrue(installed.restarted)
        self.assertEqual(
            installed.public_url,
            "http://192.168.10.167:18443",
        )
        self.assertEqual(
            self.connection.sftp.files[binary_path],
            b"current agent source\n",
        )
        self.assertEqual(
            self.connection.sftp.modes[binary_path],
            0o755,
        )
        self.assertEqual(
            self.connection.sftp.modes[config_path],
            0o600,
        )
        self.assertIn(unit_path, self.connection.sftp.files)
        config = json.loads(
            self.connection.sftp.files[config_path]
        )
        self.assertIn(
            "http://192.168.10.167",
            config["allowedOrigins"],
        )
        self.assertEqual(self.runner.service_actions, 1)

        unchanged = provisioner.ensure_server(
            self.session,
            "srv-main",
        )
        self.assertFalse(unchanged.changed)
        self.assertFalse(unchanged.restarted)
        self.assertEqual(self.runner.service_actions, 1)

        self.runner.listening = False
        repaired = provisioner.ensure_server(
            self.session,
            "srv-main",
        )
        self.assertFalse(repaired.changed)
        self.assertTrue(repaired.restarted)
        self.assertEqual(self.runner.service_actions, 2)
        self.assertTrue(self.runner.listening)

    def test_standalone_start_uses_python_for_crlf_agent(self) -> None:
        self.source.write_bytes(
            b"#!/usr/bin/env python3\r\n"
            b"print('agent')\r\n"
        )
        self.runner.systemd_available = False
        provisioner = DirectAgentProvisioner(
            runner=self.runner,  # type: ignore[arg-type]
            source_path=self.source,
        )

        result = provisioner.ensure_server(
            self.session,
            "srv-main",
        )

        self.assertTrue(result.changed)
        action = next(
            command
            for command in self.runner.commands
            if "systemctl --user daemon-reload" in command
        )
        binary_path = f"/home/tester/{AGENT_RELATIVE_PATH}"
        self.assertIn(
            f"nohup setsid python3 {binary_path} serve",
            action,
        )
        self.assertIn(
            f"nohup python3 {binary_path} serve",
            action,
        )


if __name__ == "__main__":
    unittest.main()
