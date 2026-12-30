import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq, ServerInfo
from app.services import session_store
from app.services.configured_servers import (
    AutoConnectService,
    ConfiguredServerStore,
    auto_connect_service,
)
from app.services.direct_agent_config import direct_agent_provisioner
from app.services.ssh import SSHCredentials


class FakeTransport:
    def __init__(self) -> None:
        self.active = True

    def is_active(self) -> bool:
        return self.active


class FakeConnection:
    def __init__(self) -> None:
        self.transport = FakeTransport()
        self.closed = False

    def get_transport(self) -> FakeTransport:
        return self.transport

    def close(self) -> None:
        self.closed = True
        self.transport.active = False


class ConfiguredServerTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {"OPSDECK_DATA_DIR": self.temp.name},
        )
        self.env.start()
        self.store = ConfiguredServerStore()
        self.agent_calls: list[tuple[str, str, str | None]] = []
        self.agent_patch = patch.object(
            direct_agent_provisioner,
            "ensure_server",
            side_effect=lambda session, server_id, page_origin: (
                self.agent_calls.append(
                    (session.session_id, server_id, page_origin)
                )
            ),
        )
        self.agent_patch.start()
        self.hardware_calls: list[tuple[str, str]] = []
        self.hardware = SimpleNamespace(
            ensure_drivers=lambda session, server_id: (
                self.hardware_calls.append(
                    (session.session_id, server_id)
                )
            )
        )
        self.hardware_patch = patch.object(
            auto_connect_service,
            "_hardware",
            self.hardware,
        )
        self.hardware_patch.start()

    def tearDown(self) -> None:
        session_store.close_all()
        self.hardware_patch.stop()
        self.agent_patch.stop()
        self.env.stop()
        self.temp.cleanup()

    def test_encrypts_independent_credentials_at_rest(self) -> None:
        configured = self.store.create(
            name="private-node",
            host="10.0.0.20",
            port=22,
            user="tester",
            auth_mode="own",
            credentials=SSHCredentials(
                auth_type="password",
                password="secret-value",
            ),
            note=None,
        )

        database = Path(self.temp.name, "servers.db").read_bytes()
        self.assertNotIn(b"secret-value", database)
        self.assertTrue(Path(self.temp.name, "credential.key").exists())

        restored = self.store.list_enabled()[0]
        self.assertEqual(restored.id, configured.id)
        credentials = self.store.credentials_for(
            restored,
            SSHCredentials(auth_type="password", password="main-password"),
        )
        self.assertEqual(credentials.password, "secret-value")

    def test_auto_connect_loads_fixed_servers_only(self) -> None:
        configured = self.store.create(
            name="fixed-node",
            host="10.0.0.20",
            port=22,
            user="tester",
            auth_mode="reuse",
            credentials=SSHCredentials(
                auth_type="password",
                password="main-password",
            ),
            note=None,
        )
        main_connection = FakeConnection()
        session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="main-password",
            ),
            main_connection,  # type: ignore[arg-type]
        )
        temporary_connection = FakeConnection()
        session.add_server(
            ServerInfo(
                id="srv-temporary",
                name="temporary",
                host="10.0.0.30",
                port=22,
                user="tester",
                status="connected",
            ),
            temporary_connection,  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="main-password"),
        )

        auto_connection = FakeConnection()
        service = AutoConnectService(self.store, hardware=self.hardware)
        with patch(
            "app.services.configured_servers.connect_ssh_credentials",
            return_value=auto_connection,
        ):
            service.start(session)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                fixed = next(
                    item
                    for item in session.list_servers()
                    if item.id == configured.id
                )
                if (
                    fixed.status != "connecting"
                    and {
                        "srv-main",
                        configured.id,
                    }
                    <= {
                        server_id
                        for _, server_id in self.hardware_calls
                    }
                ):
                    break
                time.sleep(0.01)

        fixed = next(
            item for item in session.list_servers() if item.id == configured.id
        )
        temporary = next(
            item
            for item in session.list_servers()
            if item.id == "srv-temporary"
        )
        self.assertEqual(fixed.status, "connected")
        self.assertTrue(fixed.is_fixed)
        self.assertEqual(temporary.status, "connected")
        self.assertFalse(temporary.is_fixed)
        self.assertEqual(
            [item.id for item in self.store.list_enabled()],
            [configured.id],
        )
        self.assertTrue(
            {"srv-main", configured.id}
            <= {server_id for _, server_id in self.hardware_calls}
        )

    def test_login_starts_fixed_server_connections(self) -> None:
        configured = self.store.create(
            name="fixed-node",
            host="10.0.0.20",
            port=22,
            user="tester",
            auth_mode="reuse",
            credentials=SSHCredentials(
                auth_type="password",
                password="main-password",
            ),
            note=None,
        )
        main_connection = FakeConnection()
        auto_connection = FakeConnection()
        client = TestClient(app)
        self.addCleanup(client.close)

        with (
            patch(
                "app.routers.auth.connect_ssh",
                return_value=main_connection,
            ),
            patch(
                "app.services.configured_servers.connect_ssh_credentials",
                return_value=auto_connection,
            ),
        ):
            response = client.post(
                "/api/login",
                json={
                    "host": "10.0.0.10",
                    "port": 22,
                    "user": "tester",
                    "authType": "password",
                    "password": "main-password",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            token = response.json()["data"]["sessionId"]
            headers = {"Authorization": f"Bearer {token}"}

            deadline = time.monotonic() + 2
            fixed = None
            while time.monotonic() < deadline:
                listing = client.get("/api/servers", headers=headers)
                fixed = next(
                    (
                        server
                        for server in listing.json()["data"]["servers"]
                        if server["id"] == configured.id
                    ),
                    None,
                )
                if fixed and fixed["status"] != "connecting":
                    break
                time.sleep(0.01)

        self.assertIsNotNone(fixed)
        self.assertEqual(fixed["status"], "connected")
        self.assertTrue(fixed["isFixed"])

    def test_fixed_server_is_reconnected_and_mesh_is_restored(self) -> None:
        configured = self.store.create(
            name="fixed-node",
            host="10.0.0.20",
            port=22,
            user="tester",
            auth_mode="reuse",
            credentials=SSHCredentials(
                auth_type="password",
                password="main-password",
            ),
            note=None,
        )
        session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="main-password",
            ),
            FakeConnection(),  # type: ignore[arg-type]
        )
        first = FakeConnection()
        replacement = FakeConnection()
        mesh_calls: list[str] = []
        service = AutoConnectService(
            self.store,
            mesh=SimpleNamespace(
                ensure_session=lambda current: mesh_calls.append(
                    current.session_id
                )
            ),
            hardware=self.hardware,
            reconnect_interval=0.01,
        )
        with patch(
            "app.services.configured_servers.connect_ssh_credentials",
            side_effect=[first, replacement],
        ):
            service.start(session)

            def wait_for(predicate) -> None:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if predicate():
                        return
                    time.sleep(0.01)
                self.fail("固定服务器没有按预期完成自动重连")

            wait_for(
                lambda: session.get_record(configured.id).connection is first
            )
            first.transport.active = False
            wait_for(
                lambda: session.get_record(configured.id).connection
                is replacement
            )
            wait_for(
                lambda: sum(
                    server_id == configured.id
                    for _, server_id, _ in self.agent_calls
                )
                >= 2
            )

        self.assertTrue(replacement.transport.active)
        self.assertGreaterEqual(mesh_calls.count(session.session_id), 3)
        self.assertLessEqual(
            {
                "srv-main",
                configured.id,
            },
            {server_id for _, server_id, _ in self.agent_calls},
        )

    def test_main_server_is_reconnected_and_mesh_is_restored(self) -> None:
        original = FakeConnection()
        replacement = FakeConnection()
        session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="main-password",
            ),
            original,  # type: ignore[arg-type]
        )
        mesh_calls: list[str] = []
        service = AutoConnectService(
            self.store,
            mesh=SimpleNamespace(
                ensure_session=lambda current: mesh_calls.append(
                    current.session_id
                )
            ),
            hardware=self.hardware,
            reconnect_interval=0.01,
        )
        with patch(
            "app.services.configured_servers.connect_ssh_credentials",
            return_value=replacement,
        ):
            service.start(session)

            def wait_for(predicate) -> None:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if predicate():
                        return
                    time.sleep(0.01)
                self.fail("主服务器没有按预期完成自动重连")

            original.transport.active = False
            wait_for(
                lambda: session.get_record("srv-main").connection is replacement
            )
            wait_for(
                lambda: sum(
                    server_id == "srv-main"
                    for _, server_id, _ in self.agent_calls
                )
                >= 2
            )

        self.assertTrue(replacement.transport.active)
        self.assertGreaterEqual(mesh_calls.count(session.session_id), 2)
        self.assertTrue(
            all(
                origin == "http://10.0.0.10"
                for _, _, origin in self.agent_calls
                if origin is not None
            )
        )


if __name__ == "__main__":
    unittest.main()
