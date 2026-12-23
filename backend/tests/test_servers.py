import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq
from app.services import configured_server_store, session_store
from app.services.direct_agent_config import direct_agent_provisioner
from app.services.direct_mesh import direct_mesh_service
from tests.test_files import FakeSFTP


class FakeTransport:
    def __init__(self) -> None:
        self.active = True

    def is_active(self) -> bool:
        return self.active


class FakeConnection:
    def __init__(self, sftp: FakeSFTP) -> None:
        self.sftp = sftp
        self.transport = FakeTransport()
        self.closed = False

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def get_transport(self) -> FakeTransport:
        return self.transport

    def close(self) -> None:
        self.closed = True
        self.transport.active = False


class ServerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.client = TestClient(app)
        self.temp = tempfile.TemporaryDirectory()
        self.config_dir = tempfile.TemporaryDirectory()
        self.config_env = patch.dict(
            os.environ,
            {"OPSDECK_DATA_DIR": self.config_dir.name},
        )
        self.config_env.start()
        self.mesh_patch = patch.object(
            direct_mesh_service,
            "ensure_session",
            return_value=[],
        )
        self.mesh_patch.start()
        self.agent_patch = patch.object(
            direct_agent_provisioner,
            "ensure_server",
            return_value=SimpleNamespace(changed=False),
        )
        self.agent_mock = self.agent_patch.start()
        self.main_root = Path(self.temp.name) / "main"
        self.secondary_root = Path(self.temp.name) / "secondary"
        self.main_root.mkdir()
        self.secondary_root.mkdir()
        (self.secondary_root / "secondary.log").write_text(
            "secondary",
            encoding="utf-8",
        )
        self.main_connection = FakeConnection(FakeSFTP(self.main_root))
        self.secondary_connection = FakeConnection(FakeSFTP(self.secondary_root))
        session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="main-password",
            ),
            self.main_connection,  # type: ignore[arg-type]
        )
        self.headers = {"Authorization": f"Bearer {session.session_id}"}

    def tearDown(self) -> None:
        session_store.close_all()
        self.mesh_patch.stop()
        self.agent_patch.stop()
        self.config_env.stop()
        self.client.close()
        self.config_dir.cleanup()
        self.temp.cleanup()

    def test_server_list_contains_only_real_session_servers(self) -> None:
        response = self.client.get("/api/servers", headers=self.headers)

        self.assertEqual(response.status_code, 200, response.text)
        servers = response.json()["data"]["servers"]
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["id"], "srv-main")
        self.assertEqual(servers[0]["host"], "10.0.0.10")
        self.assertTrue(servers[0]["isMain"])

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_adds_server_with_reused_credentials_and_lists_it(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection

        response = self.client.post(
            "/api/servers",
            json={
                "name": "web-02",
                "host": "10.0.0.20",
                "port": 22,
                "user": "tester",
                "authMode": "reuse",
                "note": "备用节点",
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        server = response.json()["data"]["server"]
        self.assertEqual(server["name"], "web-02")
        self.assertEqual(server["status"], "connected")
        credentials = connect.call_args.args[3]
        self.assertEqual(credentials.auth_type, "password")
        self.assertEqual(credentials.password, "main-password")

        listing = self.client.get("/api/servers", headers=self.headers)
        self.assertEqual(len(listing.json()["data"]["servers"]), 2)
        self.assertEqual(
            [item["name"] for item in listing.json()["data"]["servers"]],
            ["主服务器", "web-02"],
        )

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_rejects_duplicate_server_before_connecting(
        self,
        connect: MagicMock,
    ) -> None:
        response = self.client.post(
            "/api/servers",
            json={
                "name": "重复的生产服务器",
                "host": " 10.0.0.10 ",
                "port": 22,
                "user": "tester",
                "authMode": "reuse",
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], 2004)
        connect.assert_not_called()

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_saves_and_deletes_fixed_server(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection

        response = self.client.post(
            "/api/servers",
            json={
                "name": "fixed-node",
                "host": "10.0.0.20",
                "port": 22,
                "user": "tester",
                "authMode": "reuse",
                "saveAsFixed": True,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        server = response.json()["data"]["server"]
        self.assertTrue(server["isFixed"])
        self.assertIsNotNone(
            configured_server_store.find_by_endpoint(
                "10.0.0.20",
                22,
                "tester",
            )
        )

        deleted = self.client.delete(
            f"/api/servers/{server['id']}",
            headers=self.headers,
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIsNone(
            configured_server_store.find_by_endpoint(
                "10.0.0.20",
                22,
                "tester",
            )
        )

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_added_server_supports_file_operations(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection
        added = self.client.post(
            "/api/servers",
            json={
                "name": "web-02",
                "host": "10.0.0.20",
                "user": "tester",
                "authMode": "reuse",
            },
            headers=self.headers,
        )
        server_id = added.json()["data"]["server"]["id"]

        listing = self.client.get(
            "/api/fs/list",
            params={"source": server_id, "path": "/"},
            headers=self.headers,
        )

        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(
            [entry["name"] for entry in listing.json()["data"]["entries"]],
            ["secondary.log"],
        )

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_connection_test_uses_real_connection_service(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection

        response = self.client.post(
            "/api/servers/test",
            json={
                "host": "10.0.0.20",
                "user": "tester",
                "authMode": "own",
                "privateKey": "-----BEGIN PRIVATE KEY-----\ntest",
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["data"]["ok"])
        credentials = connect.call_args.args[3]
        self.assertEqual(credentials.auth_type, "key")
        self.assertTrue(self.secondary_connection.closed)

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_refresh_and_reconnect_update_real_server(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection
        added = self.client.post(
            "/api/servers",
            json={
                "name": "web-02",
                "host": "10.0.0.20",
                "user": "tester",
                "authMode": "reuse",
            },
            headers=self.headers,
        )
        server_id = added.json()["data"]["server"]["id"]
        self.agent_mock.reset_mock()

        self.secondary_connection.transport.active = False
        refreshed = self.client.post("/api/servers/refresh", headers=self.headers)
        statuses = {
            item["id"]: item["status"]
            for item in refreshed.json()["data"]["servers"]
        }
        self.assertEqual(statuses[server_id], "failed")
        self.assertEqual(
            [call.args[1] for call in self.agent_mock.call_args_list],
            ["srv-main"],
        )
        self.agent_mock.reset_mock()

        replacement = FakeConnection(FakeSFTP(self.secondary_root))
        connect.return_value = replacement
        reconnected = self.client.post(
            f"/api/servers/{server_id}/reconnect",
            headers=self.headers,
        )

        self.assertEqual(reconnected.status_code, 200, reconnected.text)
        self.assertEqual(reconnected.json()["data"]["server"]["status"], "connected")
        self.assertTrue(replacement.transport.active)
        self.assertEqual(
            [call.args[1] for call in self.agent_mock.call_args_list],
            [server_id],
        )

    @patch("app.routers.servers.connect_ssh_credentials")
    def test_refresh_repairs_all_connected_agents_without_dropping_ssh(
        self,
        connect: MagicMock,
    ) -> None:
        connect.return_value = self.secondary_connection
        added = self.client.post(
            "/api/servers",
            json={
                "name": "web-02",
                "host": "10.0.0.20",
                "user": "tester",
                "authMode": "reuse",
            },
            headers=self.headers,
        )
        server_id = added.json()["data"]["server"]["id"]
        self.agent_mock.reset_mock()
        self.agent_mock.side_effect = [
            SimpleNamespace(changed=False),
            RuntimeError("直传端修复失败"),
        ]

        refreshed = self.client.post(
            "/api/servers/refresh",
            headers=self.headers,
        )

        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(
            [call.args[1] for call in self.agent_mock.call_args_list],
            ["srv-main", server_id],
        )
        servers = {
            item["id"]: item
            for item in refreshed.json()["data"]["servers"]
        }
        self.assertEqual(servers["srv-main"]["status"], "connected")
        self.assertIsNone(servers["srv-main"]["error"])
        self.assertEqual(servers[server_id]["status"], "connected")
        self.assertIn(
            "直传端修复失败",
            servers[server_id]["error"],
        )
        self.assertTrue(self.secondary_connection.transport.active)

