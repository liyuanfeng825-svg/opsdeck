import tempfile
import threading
import unittest
from queue import Empty, Queue
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq
from app.services import execution_service, session_store, terminal_session_store
from app.services.terminals import TerminalMarker, TerminalSession


class FakeSFTPHandle:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> "FakeSFTPHandle":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("wb")
        return self

    def __exit__(self, *args: object) -> None:
        self.handle.close()

    def write(self, content: bytes) -> None:
        self.handle.write(content)


class FakeSFTP:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def mkdir(self, path: str) -> None:
        self._path(path).mkdir(parents=True)

    def file(self, path: str, mode: str) -> FakeSFTPHandle:
        if mode != "wb":
            raise AssertionError(f"Unexpected SFTP mode: {mode}")
        return FakeSFTPHandle(self._path(path))

    def close(self) -> None:
        return None


class FakeConnection:
    closed = False

    def __init__(self, root: Path) -> None:
        self.sftp = FakeSFTP(root)

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


class InteractiveConnection(FakeConnection):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.shell = InteractiveChannel()

    def invoke_shell(
        self,
        term: str,
        width: int,
        height: int,
    ) -> "InteractiveChannel":
        return self.shell


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[bytes | str] = []
        self.resized: list[tuple[int, int]] = []
        self.closed = False

    def sendall(self, data: bytes | str) -> None:
        self.sent.append(data)

    def recv(self, size: int = 8192) -> bytes:
        return b""

    def resize_pty(self, width: int, height: int) -> None:
        self.resized.append((width, height))

    def close(self) -> None:
        self.closed = True


class InteractiveChannel(FakeChannel):
    def __init__(self) -> None:
        super().__init__()
        self.closed_event = threading.Event()
        self.received: Queue[bytes] = Queue()

    def feed(self, data: bytes) -> None:
        self.received.put(data)

    def recv(self, size: int = 8192) -> bytes:
        while not self.closed_event.is_set():
            try:
                return self.received.get(timeout=0.05)
            except Empty:
                continue
        return b""

    def close(self) -> None:
        self.closed = True
        self.closed_event.set()


class ExecutionApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        terminal_session_store.close_all()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.connection = FakeConnection(self.root)
        self.auth = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="test-password",
            ),
            self.connection,  # type: ignore[arg-type]
        )
        self.channel = FakeChannel()
        self.terminal = terminal_session_store.register(
            TerminalSession(
                terminal_id="term-main",
                auth_session_id=self.auth.session_id,
                server_id="srv-main",
                channel=self.channel,
            )
        )
        self.client = TestClient(app)
        self.headers = {
            "Authorization": f"Bearer {self.auth.session_id}"
        }

    def tearDown(self) -> None:
        self.client.close()
        terminal_session_store.close_all()
        session_store.close_all()
        self.temp_dir.cleanup()

    def test_normalizes_ordered_scripts_and_reports_completion(self) -> None:
        response = self.client.post(
            "/api/exec/batch",
            json={
                "targets": [
                    {
                        "serverId": "srv-main",
                        "terminalId": "term-main",
                    }
                ],
                "mode": "script",
                "scripts": [
                    {"name": "01-check.sh", "content": "echo check\r\n"},
                    {"name": "02-deploy.sh", "content": "echo deploy\r"},
                ],
                "timeoutSec": 30,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        batch_id = response.json()["data"]["batchId"]
        self.assertTrue(self.channel.sent)
        self.assertIn("bash /tmp/opsdeck-exec-", self.channel.sent[0])

        work_dir = next((self.root / "tmp").glob("opsdeck-exec-*"))
        self.assertEqual(
            (work_dir / "01.sh").read_text(encoding="utf-8"),
            "echo check\n",
        )
        self.assertEqual(
            (work_dir / "02.sh").read_text(encoding="utf-8"),
            "echo deploy\n",
        )
        runner = (work_dir / "runner.sh").read_text(encoding="utf-8")
        self.assertLess(runner.index("01.sh"), runner.index("02.sh"))

        task = execution_service._tasks[batch_id]
        for index in (1, 2):
            execution_service.handle_marker(
                "term-main",
                TerminalMarker(
                    nonce=task.nonce,
                    batch_id=batch_id,
                    event="script_start",
                    index=index,
                    exit_code=0,
                ),
            )
            execution_service.handle_marker(
                "term-main",
                TerminalMarker(
                    nonce=task.nonce,
                    batch_id=batch_id,
                    event="script_result",
                    index=index,
                    exit_code=0,
                ),
            )
        execution_service.handle_marker(
            "term-main",
            TerminalMarker(
                nonce=task.nonce,
                batch_id=batch_id,
                event="server_done",
                index=0,
                exit_code=0,
            ),
        )

        result = self.client.get(
            f"/api/exec/batch/{batch_id}",
            headers=self.headers,
        )
        self.assertEqual(result.status_code, 200, result.text)
        payload = result.json()["data"]
        self.assertEqual(payload["status"], "finished")
        self.assertEqual(payload["results"][0]["status"], "success")
        self.assertEqual(
            [script["name"] for script in payload["results"][0]["scripts"]],
            ["01-check.sh", "02-deploy.sh"],
        )

    def test_runner_stops_remaining_scripts_inside_loop(self) -> None:
        response = self.client.post(
            "/api/exec/batch",
            json={
                "targets": [
                    {
                        "serverId": "srv-main",
                        "terminalId": "term-main",
                    }
                ],
                "mode": "script",
                "scripts": [
                    {"name": "01-check.sh", "content": "exit 7\n"},
                    {"name": "02-deploy.sh", "content": "echo deploy\n"},
                ],
                "timeoutSec": 30,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        work_dir = next((self.root / "tmp").glob("opsdeck-exec-*"))
        runner = (work_dir / "runner.sh").read_text(encoding="utf-8")
        loop_start = runner.index('for slot in "${!script_indices[@]}"; do')
        loop_end = runner.index("done\nmarker server_done")
        failure_branch = runner.index('if [ "$rc" -ne 0 ]; then')
        self.assertLess(loop_start, failure_branch)
        self.assertLess(runner.index("    break", failure_branch), loop_end)

    def test_rejects_non_bash_files(self) -> None:
        response = self.client.post(
            "/api/exec/batch",
            json={
                "targets": [
                    {
                        "serverId": "srv-main",
                        "terminalId": "term-main",
                    }
                ],
                "mode": "script",
                "scripts": [{"name": "deploy.txt", "content": "echo no\n"}],
                "timeoutSec": 30,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 3002)


class TerminalOutputTests(unittest.TestCase):
    def test_filters_execution_markers_from_visible_output(self) -> None:
        channel = FakeChannel()
        session = TerminalSession(
            terminal_id="term-1",
            auth_session_id="auth-1",
            server_id="srv-main",
            channel=channel,
        )
        marker = (
            "\x1eOPSDK:nonce|batch-1|script_start|1|0\x1f\r\n"
        )

        visible, markers = session.filter_output(
            f"before{marker}after".encode()
        )

        self.assertEqual(visible, b"beforeafter")
        self.assertEqual(len(markers), 1)
        self.assertEqual(markers[0].event, "script_start")
        self.assertEqual(markers[0].index, 1)

    def test_preserves_ansi_and_split_utf8_bytes(self) -> None:
        session = TerminalSession(
            terminal_id="term-bytes",
            auth_session_id="auth-1",
            server_id="srv-main",
            channel=FakeChannel(),
        )
        raw = b"\x1b[31mred\x1b[0m \xe4\xb8\xad\xe6\x96\x87"

        first, markers = session.filter_output(raw[:5])
        second, more_markers = session.filter_output(raw[5:])

        self.assertEqual(first + second, raw)
        self.assertEqual(markers + more_markers, [])

    def test_detects_marker_split_between_chunks(self) -> None:
        session = TerminalSession(
            terminal_id="term-split",
            auth_session_id="auth-1",
            server_id="srv-main",
            channel=FakeChannel(),
        )
        marker = b"\x1eOPSDK:nonce|batch-1|server_done|0|7\x1f\r\n"
        raw = b"before" + marker + b"after"
        cut = raw.index(b"OPSDK") + 2

        visible_one, markers_one = session.filter_output(raw[:cut])
        visible_two, markers_two = session.filter_output(raw[cut:])

        self.assertEqual(visible_one + visible_two, b"beforeafter")
        self.assertEqual(len(markers_one + markers_two), 1)
        self.assertEqual((markers_one + markers_two)[0].exit_code, 7)


class TerminalWebSocketTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        terminal_session_store.close_all()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.connection = InteractiveConnection(Path(self.temp_dir.name))
        self.auth = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="test-password",
            ),
            self.connection,  # type: ignore[arg-type]
        )
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        terminal_session_store.close_all()
        session_store.close_all()
        self.temp_dir.cleanup()

    def test_terminal_forwards_keyboard_input(self) -> None:
        query = (
            "serverId=srv-main"
            "&sessionId=term-ws"
            "&cwd=%2Froot"
            "&cols=100"
            "&rows=24"
        )
        with self.client.websocket_connect(f"/ws/terminal?{query}") as socket:
            socket.send_json(
                {"type": "auth", "token": self.auth.session_id}
            )
            self.assertEqual(socket.receive_json()["type"], "ready")
            socket.send_bytes(b"pwd\r")

        self.assertTrue(
            any(
                data in (b"pwd\r", "pwd\r")
                for data in self.connection.shell.sent
            )
        )

    def test_terminal_keeps_raw_keyboard_resize_and_output_bytes(self) -> None:
        query = (
            "serverId=srv-main"
            "&sessionId=term-raw"
            "&cwd=%2Froot"
            "&cols=100"
            "&rows=24"
        )
        raw_output = (
            b"\x1b[32m\xe6\xad\xa3\xe5\xb8\xb8\x1b[0m "
            b"\xe4\xb8\xad\xe6\x96\x87\r\n"
        )
        with self.client.websocket_connect(f"/ws/terminal?{query}") as socket:
            socket.send_json(
                {"type": "auth", "token": self.auth.session_id}
            )
            self.assertEqual(socket.receive_json()["type"], "ready")
            socket.send_bytes(b"\t\xc3\xa9")
            socket.send_json({"type": "resize", "cols": 143, "rows": 37})
            self.connection.shell.feed(raw_output)
            self.assertEqual(socket.receive_bytes(), raw_output)

        self.assertIn(b"\t\xc3\xa9", self.connection.shell.sent)
        self.assertIn((143, 37), self.connection.shell.resized)

    def test_terminal_rejects_query_token_without_auth_message(self) -> None:
        query = (
            f"token={self.auth.session_id}"
            "&serverId=srv-main"
            "&sessionId=term-query-token"
            "&cwd=%2Froot"
            "&cols=100"
            "&rows=24"
        )
        with self.client.websocket_connect(f"/ws/terminal?{query}") as socket:
            socket.send_json({"type": "input", "data": "pwd\r"})
            response = socket.receive_json()

        self.assertEqual(response["type"], "error")
        self.assertEqual(response["code"], 1001)
