import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq
from app.services import direct_upload_service, session_store
from app.services.direct_uploads import DirectUploadGrant


class DirectUploadApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.session = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="test",
            ),
            SimpleNamespace(close=lambda: None),  # type: ignore[arg-type]
        )
        self.headers = {
            "Authorization": f"Bearer {self.session.session_id}"
        }
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        session_store.close_all()

    def test_init_returns_direct_grant_and_control_drops_after_server_sets_it(self) -> None:
        expires = time.time() + 60
        grant = DirectUploadGrant(
            agent_url="https://upload.example.test",
            ticket="first-ticket",
            file_index=0,
            offset=0,
            length=1024,
            expires_at=expires,
            lease_seconds=120,
            ticket_seconds=60,
            part_bytes=1024,
        )
        with patch.object(
            direct_upload_service,
            "create",
            return_value=("du-1", "task-1", 2048, grant),
        ):
            response = self.client.post(
                "/api/transfer/upload/init",
                json={
                    "toSource": "srv-main",
                    "toPath": "/tmp",
                    "overwrite": False,
                    "files": [{"relativePath": "a.bin", "size": 2048}],
                },
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["uploadId"], "du-1")
        self.assertEqual(data["direct"]["agentUrl"], "https://upload.example.test")
        self.assertEqual(data["direct"]["length"], 1024)
        self.assertEqual(
            data["direct"]["segments"],
            [{"fileIndex": 0, "offset": 0, "length": 1024}],
        )

        state = {
            "uploadId": "du-1",
            "taskId": "task-1",
            "status": "transferring",
            "totalBytes": 2048,
            "doneBytes": 1024,
            "progress": 50,
            "speed": 10,
            "startedAt": time.time(),
            "files": [
                {
                    "relativePath": "a.bin",
                    "size": 2048,
                    "offset": 1024,
                    "error": None,
                }
            ],
            "ticket": {
                "value": "second-ticket",
                "fileIndex": 0,
                "offset": 1024,
                "length": 1024,
                "expiresAt": expires,
            },
            "receipt": {
                "fileIndex": 0,
                "offset": 0,
                "length": 1024,
                "sha256": "a" * 64,
            },
        }
        with patch.object(
            direct_upload_service,
            "recover",
            return_value=state,
        ):
            recovered = self.client.post(
                "/api/transfer/direct/du-1/recover",
                json={"source": "srv-main"},
                headers=self.headers,
            )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        control = recovered.json()["data"]
        self.assertEqual(control["task"]["doneBytes"], 1024)
        self.assertEqual(control["ticket"]["length"], 1024)
        self.assertEqual(
            control["ticket"]["segments"],
            [{"fileIndex": 0, "offset": 1024, "length": 1024}],
        )
        self.assertEqual(control["receipt"]["sha256"], "a" * 64)
        self.assertEqual(
            control["receipt"]["segments"],
            [{"fileIndex": 0, "offset": 0, "length": 1024}],
        )

    def test_init_fails_without_fallback_when_direct_is_unavailable(
        self,
    ) -> None:
        with patch.object(
            direct_upload_service,
            "create",
            return_value=None,
        ):
            response = self.client.post(
                "/api/transfer/upload/init",
                json={
                    "toSource": "srv-main",
                    "toPath": "/tmp",
                    "files": [{"relativePath": "a.bin", "size": 10}],
                    "allowDirect": False,
                },
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 5001)
        self.assertIn("直传端未就绪", response.json()["message"])
        self.assertIn("不会回退到旧 SFTP 中转", response.json()["message"])

    def test_legacy_backend_chunk_upload_entry_stays_disabled(self) -> None:
        response = self.client.post(
            "/api/transfer/upload/upload-legacy/chunk?file_index=0&offset=0",
            content=b"legacy",
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 5001)
        self.assertIn("不会使用旧中转上传", response.json()["message"])


if __name__ == "__main__":
    unittest.main()
