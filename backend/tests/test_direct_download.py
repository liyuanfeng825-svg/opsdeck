import shlex
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq
from app.services import direct_download_service, session_store
from app.services.direct_downloads import (
    DirectDownloadGrant,
    DirectDownloadProgress,
    DirectDownloadService,
)
from app.services.remote_commands import RemoteCommandResult
from tests.test_transfer import (
    RecordingDirectExecutor,
    TransferFakeConnection,
    TransferFakeSFTP,
)


class DirectDownloadServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "one.txt").write_text("one", encoding="utf-8")
        course = self.root / "course"
        course.mkdir()
        (course / "lesson.txt").write_text("lesson", encoding="utf-8")
        self.session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="password",
            ),
            TransferFakeConnection(TransferFakeSFTP(self.root)),  # type: ignore[arg-type]
        )

    def tearDown(self) -> None:
        session_store.close_all()
        self.temp.cleanup()

    def _status(self) -> dict:
        return {
            "ok": True,
            "protocol": 1,
            "downloadsSupported": True,
            "resumableDownloadsSupported": True,
            "downloadProgressSupported": True,
            "downloadCancellationSupported": True,
            "publicUrl": "https://upload.example.test",
            "downloadStagingDirectory": "/state/downloads",
        }

    def test_single_file_is_registered_without_copying_it_through_backend(
        self,
    ) -> None:
        service = DirectDownloadService()
        with patch.object(
            service,
            "_control",
            side_effect=[
                self._status(),
                {
                    "ok": True,
                    "downloadId": "dd-1",
                    "ticket": "secret-ticket",
                    "filename": "one.txt",
                    "size": 3,
                    "expiresAt": 123.0,
                },
            ],
        ) as control:
            grant = service.create(
                self.session,
                "srv-main",
                "/",
                ["one.txt"],
            )

        self.assertEqual(grant.filename, "one.txt")
        self.assertEqual(grant.ticket, "secret-ticket")
        create_payload = control.call_args_list[1].args[2]
        self.assertEqual(create_payload["sourcePath"], "/one.txt")
        self.assertFalse(create_payload["deleteAfter"])

    def test_multiple_items_are_packed_on_server_before_direct_download(
        self,
    ) -> None:
        def execute(command: str, **kwargs) -> RemoteCommandResult:
            arguments = shlex.split(command)
            archive = self.root / arguments[
                arguments.index("-cf") + 1
            ].lstrip("/")
            archive.parent.mkdir(parents=True, exist_ok=True)
            parent = self.root / arguments[
                arguments.index("-C") + 1
            ].lstrip("/")
            names = arguments[arguments.index("--") + 1 :]
            with tarfile.open(archive, "w:gz") as output:
                for name in names:
                    output.add(parent / name, arcname=name)
            return RemoteCommandResult(0)

        executor = RecordingDirectExecutor(command_action=execute)
        service = DirectDownloadService(executor=executor)  # type: ignore[arg-type]
        with patch.object(
            service,
            "_control",
            side_effect=[
                self._status(),
                {
                    "ok": True,
                    "downloadId": "dd-2",
                    "ticket": "ticket",
                    "filename": "opsdeck-files.tar.gz",
                    "size": 100,
                    "expiresAt": 123.0,
                },
            ],
        ) as control:
            grant = service.create(
                self.session,
                "srv-main",
                "/",
                ["one.txt", "course"],
            )

        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][1], "srv-main")
        self.assertEqual(grant.filename, "opsdeck-files.tar.gz")
        payload = control.call_args_list[1].args[2]
        self.assertTrue(payload["deleteAfter"])
        archive = self.root / payload["sourcePath"].lstrip("/")
        self.assertTrue(archive.exists())
        with tarfile.open(archive, "r:gz") as packed:
            self.assertEqual(
                set(packed.getnames()),
                {"one.txt", "course", "course/lesson.txt"},
            )

    def test_download_progress_and_cancel_use_agent_control(self) -> None:
        def progress(status: str, done: int) -> dict:
            return {
                "ok": True,
                "downloadId": "dd-progress",
                "filename": "one.txt",
                "status": status,
                "doneBytes": done,
                "totalBytes": 10,
                "expiresAt": 123.0,
            }

        service = DirectDownloadService()
        with patch.object(
            service,
            "_control",
            side_effect=[
                progress("transferring", 4),
                progress("cancelled", 6),
            ],
        ) as control:
            current = service.get_status(
                self.session,
                "srv-main",
                "dd-progress",
            )
            cancelled = service.cancel(
                self.session,
                "srv-main",
                "dd-progress",
            )

        self.assertEqual(current.status, "transferring")
        self.assertEqual(current.done_bytes, 4)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(cancelled.done_bytes, 6)
        self.assertEqual(
            control.call_args_list[0].args[2]["action"],
            "get_download",
        )
        self.assertEqual(
            control.call_args_list[1].args[2]["action"],
            "cancel_download",
        )


class DirectDownloadApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.session = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="password",
            ),
            TransferFakeConnection(TransferFakeSFTP(Path("."))),  # type: ignore[arg-type]
        )
        self.headers = {
            "Authorization": f"Bearer {self.session.session_id}"
        }
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        session_store.close_all()

    def test_init_returns_browser_direct_download_grant(self) -> None:
        grant = DirectDownloadGrant(
            agent_url="https://upload.example.test",
            ticket="one-time-value",
            filename="opsdeck-files.tar.gz",
            size=123,
            expires_at=456.0,
            download_id="dd-test",
        )
        with patch.object(
            direct_download_service,
            "create",
            return_value=grant,
        ):
            response = self.client.post(
                "/api/transfer/download/init",
                json={
                    "source": "srv-main",
                    "path": "/",
                    "names": ["one.txt", "two.txt"],
                },
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(
            data["agentUrl"],
            "https://upload.example.test",
        )
        self.assertEqual(data["ticket"], "one-time-value")
        self.assertNotIn("token", data)

    def test_legacy_backend_download_endpoint_is_disabled(self) -> None:
        response = self.client.post(
            "/api/transfer/download",
            json={
                "source": "srv-main",
                "path": "/",
                "names": ["one.txt"],
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 5001)

    def test_download_status_and_cancel_routes_return_progress(self) -> None:
        progress = DirectDownloadProgress(
            download_id="dd-test",
            filename="opsdeck-files.tar.gz",
            status="transferring",
            done_bytes=40,
            total_bytes=100,
            expires_at=456.0,
        )
        with patch.object(
            direct_download_service,
            "get_status",
            return_value=progress,
        ) as get_status:
            response = self.client.get(
                "/api/transfer/download/dd-test",
                params={"source": "srv-main"},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["status"], "transferring")
        self.assertEqual(data["doneBytes"], 40)
        self.assertEqual(data["totalBytes"], 100)
        self.assertEqual(get_status.call_args.args[1:], ("srv-main", "dd-test"))

        cancelled = DirectDownloadProgress(
            download_id="dd-test",
            filename="opsdeck-files.tar.gz",
            status="cancelled",
            done_bytes=60,
            total_bytes=100,
            expires_at=456.0,
        )
        with patch.object(
            direct_download_service,
            "cancel",
            return_value=cancelled,
        ) as cancel:
            response = self.client.post(
                "/api/transfer/download/dd-test/cancel",
                json={"source": "srv-main"},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["status"], "cancelled")
        self.assertEqual(cancel.call_args.args[1:], ("srv-main", "dd-test"))


if __name__ == "__main__":
    unittest.main()
