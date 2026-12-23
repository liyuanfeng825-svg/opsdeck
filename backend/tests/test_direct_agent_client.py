import json
import unittest
from io import BytesIO
from types import SimpleNamespace

from app.core.errors import ApiError, ErrorCode
from app.services.direct_agent_client import (
    call_agent_control,
    is_supported_agent_url,
    probe_agent_status,
)


class FakeStream:
    def __init__(self, data: bytes, exit_code: int = 0) -> None:
        self._buf = BytesIO(data)
        self.channel = SimpleNamespace(
            settimeout=lambda _timeout: None,
            recv_exit_status=lambda: exit_code,
            shutdown_write=lambda: None,
        )

    def read(self) -> bytes:
        return self._buf.read()


class FakeStdin:
    def __init__(self) -> None:
        self.written = ""
        self.channel = SimpleNamespace(shutdown_write=lambda: None)

    def write(self, data: str) -> int:
        self.written += data
        return len(data)


class FakeSession:
    def __init__(self, connection: object) -> None:
        self._connection = connection

    def get_connection(self, _source: str) -> object:
        return self._connection


class DirectAgentClientTests(unittest.TestCase):
    def test_is_supported_agent_url_requires_https_or_explicit_http(self) -> None:
        self.assertTrue(
            is_supported_agent_url({"publicUrl": "https://upload.example.test"})
        )
        self.assertFalse(
            is_supported_agent_url({"publicUrl": "http://192.168.1.2:18443"})
        )
        self.assertTrue(
            is_supported_agent_url(
                {
                    "publicUrl": "http://192.168.1.2:18443",
                    "insecureHttp": True,
                }
            )
        )

    def test_call_agent_control_returns_parsed_json_and_writes_payload(self) -> None:
        stdin = FakeStdin()
        stdout = FakeStream(json.dumps({"ok": True, "protocol": 1}).encode())
        stderr = FakeStream(b"")
        conn = SimpleNamespace(
            exec_command=lambda _cmd, timeout=20: (stdin, stdout, stderr)
        )

        result = call_agent_control(
            FakeSession(conn),  # type: ignore[arg-type]
            "srv-main",
            {"version": 1, "action": "status"},
        )

        self.assertEqual(result, {"ok": True, "protocol": 1})
        self.assertEqual(
            json.loads(stdin.written),
            {"version": 1, "action": "status"},
        )

    def test_call_agent_control_maps_errors_unless_probing(self) -> None:
        broken_conn = SimpleNamespace(
            exec_command=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("boom")
            )
        )
        self.assertIsNone(
            call_agent_control(
                FakeSession(broken_conn),  # type: ignore[arg-type]
                "srv-main",
                {"action": "status"},
                probe=True,
            )
        )
        with self.assertRaises(ApiError) as exc:
            call_agent_control(
                FakeSession(broken_conn),  # type: ignore[arg-type]
                "srv-main",
                {"action": "status"},
                connect_error="连接失败",
            )
        self.assertEqual(exc.exception.code, ErrorCode.SERVER_NOT_CONNECTED)
        self.assertEqual(exc.exception.message, "连接失败")

    def test_call_agent_control_extracts_nonzero_json_or_stderr_error(self) -> None:
        stdin = FakeStdin()
        stdout = FakeStream(
            json.dumps({"ok": False, "message": "票据无效"}).encode(),
            exit_code=1,
        )
        stderr = FakeStream(b"raw stderr")
        conn = SimpleNamespace(
            exec_command=lambda *_args, **_kwargs: (stdin, stdout, stderr)
        )
        with self.assertRaises(ApiError) as exc:
            call_agent_control(
                FakeSession(conn),  # type: ignore[arg-type]
                "srv-main",
                {"action": "renew"},
            )
        self.assertEqual(exc.exception.code, ErrorCode.INTERNAL_ERROR)
        self.assertEqual(exc.exception.message, "票据无效")

        bad_stdout = FakeStream(b"not-json")
        conn_bad = SimpleNamespace(
            exec_command=lambda *_args, **_kwargs: (
                FakeStdin(),
                bad_stdout,
                FakeStream(b""),
            )
        )
        self.assertIsNone(
            call_agent_control(
                FakeSession(conn_bad),  # type: ignore[arg-type]
                "srv-main",
                {"action": "status"},
                probe=True,
            )
        )

    def test_probe_agent_status_validates_protocol_and_downloads_flag(self) -> None:
        def make_control(payload: dict | None):
            return lambda *_args, **_kwargs: payload

        self.assertIsNone(
            probe_agent_status(
                make_control({"ok": True, "protocol": 2, "publicUrl": "https://a"}),
                None,  # type: ignore[arg-type]
                "srv-main",
            )
        )
        self.assertIsNone(
            probe_agent_status(
                make_control(
                    {
                        "ok": True,
                        "protocol": 1,
                        "publicUrl": "https://a",
                        "downloadsSupported": False,
                    }
                ),
                None,  # type: ignore[arg-type]
                "srv-main",
                require_downloads=True,
            )
        )
        valid = {
            "ok": True,
            "protocol": 1,
            "publicUrl": "https://a",
            "downloadsSupported": True,
            "resumableDownloadsSupported": True,
            "downloadProgressSupported": True,
            "downloadCancellationSupported": True,
        }
        self.assertEqual(
            probe_agent_status(
                make_control(valid),
                None,  # type: ignore[arg-type]
                "srv-main",
                require_downloads=True,
            ),
            valid,
        )


if __name__ == "__main__":
    unittest.main()
