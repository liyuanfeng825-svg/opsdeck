import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import paramiko

from app.schemas import LoginReq, ServerInfo
from app.services import SSHCredentials, session_store
from app.services.direct_mesh import (
    DirectMeshService,
    build_identity_command,
    known_hosts_token,
)
from app.services.host_keys import HostKeyMismatchError, HostKeyStore
from app.services.remote_commands import RemoteCommandResult


class FakeTransport:
    def __init__(self) -> None:
        self.active = True

    def is_active(self) -> bool:
        return self.active


class FakeConnection:
    def __init__(self) -> None:
        self.transport = FakeTransport()

    def get_transport(self) -> FakeTransport:
        return self.transport

    def close(self) -> None:
        self.transport.active = False


class RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def run(self, session, server_id, command, *, timeout):
        self.calls.append((server_id, command))
        if "ssh-keygen -q" in command:
            return RemoteCommandResult(
                0,
                stdout=(
                    f"ssh-ed25519 AAAAC3{server_id} "
                    f"opsdeck-direct@{server_id}\n"
                ),
            )
        return RemoteCommandResult(0)


class HostKeyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {"OPSDECK_DATA_DIR": self.temp.name},
        )
        self.env.start()
        self.store = HostKeyStore()
        self.key = paramiko.RSAKey.generate(2048)

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()

    def test_first_connection_is_pinned_and_later_change_is_rejected(self) -> None:
        fingerprint = self.store.verify_or_pin("10.0.0.20", 22, self.key)

        self.assertTrue(fingerprint.startswith("SHA256:"))
        self.assertEqual(
            self.store.verify_or_pin("10.0.0.20", 22, self.key),
            fingerprint,
        )
        replacement = paramiko.RSAKey.generate(2048)
        with self.assertRaises(HostKeyMismatchError):
            self.store.verify_or_pin(
                "10.0.0.20",
                22,
                replacement,
            )
        self.assertEqual(
            self.store.get_fingerprint("10.0.0.20", 22),
            fingerprint,
        )


class DirectMeshTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="password",
            ),
            FakeConnection(),  # type: ignore[arg-type]
        )
        self.secondary = self.session.add_server(
            ServerInfo(
                id="srv-fixed",
                name="fixed",
                host="10.0.0.20",
                port=2222,
                user="receiver",
                status="connected",
            ),
            FakeConnection(),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="password"),
        )

    def tearDown(self) -> None:
        session_store.close_all()

    def test_builds_bidirectional_mesh_with_restricted_authorized_keys(
        self,
    ) -> None:
        runner = RecordingRunner()
        keys = {
            "srv-main": paramiko.RSAKey.generate(2048),
            "srv-fixed": paramiko.RSAKey.generate(2048),
        }
        service = DirectMeshService(
            runner=runner,  # type: ignore[arg-type]
            host_key_reader=lambda connection: keys[
                "srv-main"
                if connection is self.session.get_connection("srv-main")
                else "srv-fixed"
            ],
        )

        identities = service.ensure_session(self.session)

        self.assertEqual(
            {identity.server_id for identity in identities},
            {"srv-main", "srv-fixed"},
        )
        commands = runner.calls
        self.assertEqual(
            sum("ssh-keygen -q" in command for _, command in commands),
            2,
        )
        self.assertEqual(
            sum("command -v rsync" in command for _, command in commands),
            2,
        )
        known_hosts = [
            (server_id, command)
            for server_id, command in commands
            if ".ssh/known_hosts" in command
        ]
        authorized = [
            (server_id, command)
            for server_id, command in commands
            if ".ssh/authorized_keys" in command
        ]
        self.assertEqual(len(known_hosts), 2)
        self.assertEqual(len(authorized), 2)
        fixed_known = next(
            command
            for server_id, command in known_hosts
            if server_id == "srv-main"
        )
        self.assertIn("[10.0.0.20]:2222", fixed_known)
        self.assertTrue(
            "ssh-rsa" in fixed_known
            or "ssh-ed25519" in fixed_known
        )
        self.assertIn("restrict ssh-ed25519", authorized[0][1])
        self.assertNotIn("PRIVATE KEY", " ".join(
            command for _, command in commands
        ))

    def test_known_hosts_uses_bare_default_port_and_brackets_ipv6(self) -> None:
        self.assertEqual(
            known_hosts_token("server.example", 22),
            "server.example",
        )
        self.assertEqual(
            known_hosts_token("server.example", 2222),
            "[server.example]:2222",
        )
        self.assertEqual(
            known_hosts_token("::1", 22),
            "[::1]:22",
        )
        self.assertIn(
            "ssh-keygen -q -t ed25519",
            build_identity_command("srv-fixed"),
        )


if __name__ == "__main__":
    unittest.main()
