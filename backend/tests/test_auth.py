import os
import socket
import tempfile
import threading
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

import paramiko
from fastapi.testclient import TestClient

from app.core.errors import ApiError, ErrorCode
from app.main import app
from app.services import session_store
from app.services.ssh import connect_ssh


class TestSSHServer(paramiko.ServerInterface):
    def __init__(
        self,
        password: str | None = None,
        public_key: paramiko.PKey | None = None,
    ) -> None:
        self.password = password
        self.public_key = public_key

    def check_auth_password(self, username: str, password: str) -> int:
        if (
            username == "tester"
            and self.password is not None
            and password == self.password
        ):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(
        self,
        username: str,
        key: paramiko.PKey,
    ) -> int:
        if (
            username == "tester"
            and self.public_key is not None
            and key == self.public_key
        ):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username: str) -> str:
        methods: list[str] = []
        if self.password is not None:
            methods.append("password")
        if self.public_key is not None:
            methods.append("publickey")
        return ",".join(methods)


class LocalSSHServer:
    """Minimal loopback SSH server used to verify the real Paramiko handshake."""

    def __init__(self, server: paramiko.ServerInterface) -> None:
        self.server = server
        self._socket: socket.socket | None = None
        self._transport: paramiko.Transport | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._socket is None:
            raise RuntimeError("SSH server is not running")
        return self._socket.getsockname()[1]

    def start(self) -> "LocalSSHServer":
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        if self._socket is None:
            return
        connection, _ = self._socket.accept()
        transport = paramiko.Transport(connection)
        transport.add_server_key(paramiko.RSAKey.generate(2048))
        transport.start_server(server=self.server)
        self._transport = transport

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
        if self._socket is not None:
            self._socket.close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class AuthApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.client = TestClient(app)
        self.config_dir = tempfile.TemporaryDirectory()
        self.config_env = patch.dict(
            os.environ,
            {"OPSDECK_DATA_DIR": self.config_dir.name},
        )
        self.config_env.start()

    def tearDown(self) -> None:
        session_store.close_all()
        self.client.close()
        self.config_env.stop()
        self.config_dir.cleanup()

    def test_real_ssh_login_and_logout(self) -> None:
        server = LocalSSHServer(TestSSHServer(password="correct-password")).start()
        self.addCleanup(server.close)

        response = self.client.post(
            "/api/login",
            json={
                "host": "127.0.0.1",
                "port": server.port,
                "user": "tester",
                "authType": "password",
                "password": "correct-password",
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["code"], 0)
        self.assertNotEqual(payload["data"]["sessionId"], "session-mock-001")
        self.assertNotIn("correct-password", response.text)
        self.assertEqual(payload["data"]["server"]["status"], "connected")

        session_id = payload["data"]["sessionId"]
        logout = self.client.post(
            "/api/logout",
            headers={"Authorization": f"Bearer {session_id}"},
        )
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(logout.json()["data"]["status"], "logged_out")

        reused = self.client.post(
            "/api/logout",
            headers={"Authorization": f"Bearer {session_id}"},
        )
        self.assertEqual(reused.status_code, 400)
        self.assertEqual(
            reused.json(),
            {"code": 1002, "message": "会话已过期", "data": None},
        )

    def test_authentication_failure_is_mapped(self) -> None:
        server = LocalSSHServer(TestSSHServer(password="correct-password")).start()
        self.addCleanup(server.close)

        response = self.client.post(
            "/api/login",
            json={
                "host": "127.0.0.1",
                "port": server.port,
                "user": "tester",
                "authType": "password",
                "password": "wrong-password",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {"code": 1001, "message": "认证失败", "data": None},
        )

    def test_login_uses_custom_main_server_name(self) -> None:
        server = LocalSSHServer(TestSSHServer(password="correct-password")).start()
        self.addCleanup(server.close)

        response = self.client.post(
            "/api/login",
            json={
                "name": "运维主机",
                "host": "127.0.0.1",
                "port": server.port,
                "user": "tester",
                "authType": "password",
                "password": "correct-password",
            },
            headers={"Origin": "http://192.168.10.167"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["server"]["name"], "运维主机")
        session = session_store.get(
            response.json()["data"]["sessionId"]
        )
        self.assertEqual(
            session.page_origin,
            "http://192.168.10.167",
        )

    def test_real_ssh_private_key_login(self) -> None:
        private_key = paramiko.RSAKey.generate(2048)
        private_key_text = StringIO()
        private_key.write_private_key(private_key_text)
        server = LocalSSHServer(
            TestSSHServer(public_key=private_key)
        ).start()
        self.addCleanup(server.close)

        response = self.client.post(
            "/api/login",
            json={
                "host": "127.0.0.1",
                "port": server.port,
                "user": "tester",
                "authType": "key",
                "privateKey": private_key_text.getvalue(),
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["code"], 0)
        self.assertEqual(response.json()["data"]["server"]["status"], "connected")

    def test_logout_requires_session(self) -> None:
        response = self.client.post("/api/logout")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 1002)

    def test_credentials_are_validated_before_connecting(self) -> None:
        response = self.client.post(
            "/api/login",
            json={
                "host": "127.0.0.1",
                "port": 22,
                "user": "tester",
                "authType": "password",
                "password": "",
            },
        )

        self.assertEqual(response.status_code, 422)


class SSHConnectionErrorTests(unittest.TestCase):
    @patch("app.services.ssh.paramiko.SSHClient")
    def test_timeout_is_mapped(self, client_class: MagicMock) -> None:
        client = client_class.return_value
        client.connect.side_effect = socket.timeout()
        request = MagicMock(
            host="127.0.0.1",
            port=22,
            user="tester",
            auth_type="password",
            password="secret",
        )

        with self.assertRaises(ApiError) as raised:
            connect_ssh(request)

        self.assertEqual(raised.exception.code, ErrorCode.SSH_TIMEOUT)
        client.close.assert_called_once()

    @patch("app.services.ssh.paramiko.SSHClient")
    def test_refused_connection_is_mapped(self, client_class: MagicMock) -> None:
        client = client_class.return_value
        client.connect.side_effect = ConnectionRefusedError()
        request = MagicMock(
            host="127.0.0.1",
            port=22,
            user="tester",
            auth_type="password",
            password="secret",
        )

        with self.assertRaises(ApiError) as raised:
            connect_ssh(request)

        self.assertEqual(raised.exception.code, ErrorCode.SSH_REFUSED)
        client.close.assert_called_once()
