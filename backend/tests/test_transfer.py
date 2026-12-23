import io
import shlex
import shutil
import stat
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import (
    LoginReq,
    ServerInfo,
    TransferEndpoint,
    TransferReq,
)
from app.services import (
    SSHCredentials,
    session_store,
    transfer_service,
)
from app.services.remote_commands import RemoteCommandResult
from app.services.transfer_routes import DirectTransferReadiness
from app.services.transfers import CHUNK_SIZE, TransferService


class TransferFakeSFTP:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.opens: list[tuple[str, str]] = []

    def _path(self, path: str) -> Path:
        return self.root.joinpath(*[part for part in path.split("/") if part])

    def stat(self, path: str) -> SimpleNamespace:
        info = self._path(path).stat()
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_size=info.st_size,
        )

    def lstat(self, path: str) -> SimpleNamespace:
        info = self._path(path).lstat()
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_size=info.st_size,
        )

    def listdir_attr(self, path: str) -> list[SimpleNamespace]:
        entries = []
        for child in self._path(path).iterdir():
            info = child.stat()
            entries.append(
                SimpleNamespace(
                    filename=child.name,
                    st_mode=info.st_mode,
                    st_size=info.st_size,
                )
            )
        return entries

    def open(self, path: str, mode: str):
        self.opens.append((path, mode))
        return self._path(path).open(mode)

    def mkdir(self, path: str) -> None:
        self._path(path).mkdir()

    def remove(self, path: str) -> None:
        self._path(path).unlink()

    def rmdir(self, path: str) -> None:
        self._path(path).rmdir()

    def rename(self, source: str, destination: str) -> None:
        self._path(source).rename(self._path(destination))

    def close(self) -> None:
        return None


class TransferFakeConnection:
    def __init__(self, sftp: TransferFakeSFTP) -> None:
        self.sftp = sftp

    def open_sftp(self) -> TransferFakeSFTP:
        return self.sftp

    def exec_command(self, command: str, **kwargs):
        raise OSError("command execution is not available in this fake")

    def close(self) -> None:
        return None


class RecordingDirectExecutor:
    def __init__(self, action=None, command_action=None) -> None:
        self.action = action
        self.command_action = command_action
        self.calls: list[tuple[str, str, str]] = []

    def run(self, session, source_id, command, **kwargs):
        self.calls.append((session.session_id, source_id, command))
        if self.command_action is not None:
            return self.command_action(command, **kwargs)
        if self.action is not None:
            return self.action()
        return RemoteCommandResult(0)


class CancelAfterFirstChunkTransferService(TransferService):
    def _advance_byte_progress(self, task, written) -> None:
        super()._advance_byte_progress(task, written)
        with self._lock:
            cancel_event = self._transfer_cancel_events.get(task.task_id)
        if cancel_event is not None and task.done_bytes > 0:
            cancel_event.set()


class TransferApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.remote_root = self.root / "remote"
        self.remote_root.mkdir()
        (self.remote_root / "app.log").write_text(
            "remote",
            encoding="utf-8",
        )
        self.connection = TransferFakeConnection(
            TransferFakeSFTP(self.remote_root)
        )
        self.session = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="test-password",
            ),
            self.connection,  # type: ignore[arg-type]
        )
        self.headers = {
            "Authorization": f"Bearer {self.session.session_id}"
        }
        self.client = TestClient(app)
        self.local_patch = patch.object(
            transfer_service,
            "local_root",
            self.root,
        )
        self.local_patch.start()

    def tearDown(self) -> None:
        self.local_patch.stop()
        self.client.close()
        session_store.close_all()
        self.temp.cleanup()

    def _task(self, task_id: str) -> dict:
        response = self.client.get(
            f"/api/transfer/{task_id}",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def test_local_copy_and_move_files_and_directories(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        moved = self.root / "moved"
        source.mkdir()
        target.mkdir()
        moved.mkdir()
        (source / "app.log").write_text("copy", encoding="utf-8")
        nested = source / "nested"
        nested.mkdir()
        (nested / "child.txt").write_text("child", encoding="utf-8")

        copied = self.client.post(
            "/api/transfer",
            json={
                "type": "local_copy",
                "operation": "copy",
                "from": {
                    "source": "local",
                    "path": "/source",
                    "paths": ["app.log", "nested"],
                },
                "to": {"source": "local", "path": "/target"},
                "overwrite": False,
            },
            headers=self.headers,
        )
        self.assertEqual(copied.status_code, 200, copied.text)
        copied_task = self._task(copied.json()["data"]["taskId"])
        self.assertEqual(copied_task["status"], "success")
        self.assertEqual((target / "app.log").read_text(), "copy")
        self.assertEqual(
            (target / "nested" / "child.txt").read_text(),
            "child",
        )

        moved_response = self.client.post(
            "/api/transfer",
            json={
                "type": "local_copy",
                "operation": "move",
                "from": {
                    "source": "local",
                    "path": "/source",
                    "paths": ["app.log"],
                },
                "to": {"source": "local", "path": "/moved"},
                "overwrite": False,
            },
            headers=self.headers,
        )
        self.assertEqual(moved_response.status_code, 200, moved_response.text)
        moved_task = self._task(moved_response.json()["data"]["taskId"])
        self.assertEqual(moved_task["status"], "success")
        self.assertEqual(moved_task["operation"], "move")
        self.assertTrue((moved / "app.log").exists())
        self.assertFalse((source / "app.log").exists())

    @unittest.skip("旧 multipart 中转入口已停用，仅保留下层代码")
    def test_upload_uses_multipart_and_reports_task_result(self) -> None:
        upload_dir = self.root / "uploads"
        upload_dir.mkdir()

        response = self.client.post(
            "/api/transfer/upload",
            data={"to_source": "local", "to_path": "/uploads"},
            files=[
                ("files", ("first.txt", b"first", "text/plain")),
                ("files", ("second.log", b"second", "text/plain")),
            ],
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        task = self._task(response.json()["data"]["taskId"])
        self.assertEqual(task["status"], "success")
        self.assertEqual(task["type"], "upload")
        self.assertEqual(task["totalBytes"], len(b"first") + len(b"second"))
        self.assertEqual(task["doneBytes"], len(b"first") + len(b"second"))
        self.assertEqual(task["progress"], 100)
        self.assertEqual(
            (upload_dir / "first.txt").read_bytes(),
            b"first",
        )
        self.assertEqual(
            (upload_dir / "second.log").read_bytes(),
            b"second",
        )

    def test_upload_reports_written_bytes_while_task_is_running(self) -> None:
        upload_dir = self.root / "uploads-progress"
        upload_dir.mkdir()
        payload = b"a" * CHUNK_SIZE + b"b" * CHUNK_SIZE + b"tail"
        second_read = threading.Event()
        release = threading.Event()

        class PausingStream(io.BytesIO):
            def __init__(self, data: bytes) -> None:
                super().__init__(data)
                self.reads = 0

            def read(self, size: int = -1) -> bytes:
                self.reads += 1
                if self.reads > 1:
                    second_read.set()
                    release.wait(timeout=2)
                return super().read(size)

        job = transfer_service.prepare_upload(
            self.session.session_id,
            "local",
            "/uploads-progress",
            [("progress.bin", PausingStream(payload))],
            sizes=[len(payload)],
        )
        thread = threading.Thread(
            target=transfer_service.run_upload,
            args=(self.session, job),
        )
        thread.start()
        try:
            self.assertTrue(second_read.wait(timeout=2))
            running = self._task(job.task_id)
            self.assertEqual(running["status"], "transferring")
            self.assertEqual(running["totalBytes"], len(payload))
            self.assertEqual(running["doneBytes"], CHUNK_SIZE)
            self.assertGreater(running["progress"], 0)
            self.assertLess(running["progress"], 100)
        finally:
            release.set()
            thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        completed = self._task(job.task_id)
        self.assertEqual(completed["status"], "success")
        self.assertEqual(completed["doneBytes"], len(payload))
        self.assertEqual(completed["totalBytes"], len(payload))
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(
            (upload_dir / "progress.bin").read_bytes(),
            payload,
        )

    @unittest.skip("旧 SFTP 分片上传入口已停用，仅保留下层代码")
    def test_chunked_folder_upload_reports_bytes_and_retries_safely(
        self,
    ) -> None:
        upload_dir = self.root / "chunked"
        upload_dir.mkdir()
        first = b"first-part-"
        second = b"second-part"
        content = first + second
        init = self.client.post(
            "/api/transfer/upload/init",
            json={
                "toSource": "local",
                "toPath": "/chunked",
                "overwrite": False,
                "files": [
                    {"relativePath": "bundle/data.bin", "size": len(content)},
                    {"relativePath": "bundle/empty.txt", "size": 0},
                ],
            },
            headers=self.headers,
        )
        self.assertEqual(init.status_code, 200, init.text)
        initial = init.json()["data"]
        upload_id = initial["uploadId"]
        self.assertEqual(initial["totalBytes"], len(content))

        url = f"/api/transfer/upload/{upload_id}/chunk"
        chunk = self.client.post(
            f"{url}?file_index=0&offset=0",
            content=first,
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(chunk.status_code, 200, chunk.text)
        running = chunk.json()["data"]
        self.assertEqual(running["status"], "transferring")
        self.assertEqual(running["doneBytes"], len(first))
        self.assertEqual(running["totalBytes"], len(content))

        retried = self.client.post(
            f"{url}?file_index=0&offset=0",
            content=first,
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["data"]["doneBytes"], len(first))

        gap = self.client.post(
            f"{url}?file_index=0&offset={len(content)}",
            content=b"x",
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(gap.status_code, 400)
        self.assertEqual(gap.json()["code"], 3002)

        finished_file = self.client.post(
            f"{url}?file_index=0&offset={len(first)}",
            content=second,
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(finished_file.status_code, 200, finished_file.text)
        self.assertEqual(
            finished_file.json()["data"]["items"][0]["status"],
            "success",
        )

        empty_file = self.client.post(
            f"{url}?file_index=1&offset=0",
            content=b"",
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(empty_file.status_code, 200, empty_file.text)
        completed = empty_file.json()["data"]
        self.assertEqual(completed["status"], "success")
        self.assertEqual(completed["doneBytes"], len(content))
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(
            (upload_dir / "bundle" / "data.bin").read_bytes(),
            content,
        )
        self.assertEqual(
            (upload_dir / "bundle" / "empty.txt").read_bytes(),
            b"",
        )

        incoming = self.remote_root / "chunked-remote"
        incoming.mkdir()
        remote_init = self.client.post(
            "/api/transfer/upload/init",
            json={
                "toSource": "srv-main",
                "toPath": "/chunked-remote",
                "files": [{"relativePath": "nested/a.bin", "size": 5}],
            },
            headers=self.headers,
        ).json()["data"]
        remote_url = (
            f"/api/transfer/upload/{remote_init['uploadId']}/chunk"
        )
        self.connection.sftp.opens.clear()
        for offset, chunk_data in [(0, b"he"), (2, b"llo")]:
            response = self.client.post(
                f"{remote_url}?file_index=0&offset={offset}",
                content=chunk_data,
                headers={
                    **self.headers,
                    "Content-Type": "application/octet-stream",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["status"], "success")
        self.assertEqual(
            (incoming / "nested" / "a.bin").read_bytes(),
            b"hello",
        )
        self.assertEqual(
            self.connection.sftp.opens,
            [("/chunked-remote/nested/a.bin", "wb")],
        )

    @unittest.skip("旧 SFTP 分片上传入口已停用，仅保留下层代码")
    def test_cancelled_chunked_upload_cleans_partial_files(self) -> None:
        upload_dir = self.root / "cancel-upload"
        upload_dir.mkdir()
        init = self.client.post(
            "/api/transfer/upload/init",
            json={
                "toSource": "local",
                "toPath": "/cancel-upload",
                "files": [{"relativePath": "nested/data.bin", "size": 10}],
            },
            headers=self.headers,
        ).json()["data"]
        upload_id = init["uploadId"]
        url = f"/api/transfer/upload/{upload_id}/chunk"
        chunk = self.client.post(
            f"{url}?file_index=0&offset=0",
            content=b"12345",
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(chunk.status_code, 200, chunk.text)
        partial = upload_dir / "nested" / "data.bin"
        self.assertEqual(partial.read_bytes(), b"12345")

        cancelled = self.client.post(
            f"/api/transfer/upload/{upload_id}/cancel",
            headers=self.headers,
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        task = cancelled.json()["data"]
        self.assertEqual(task["status"], "cancelled")
        self.assertFalse(partial.exists())

        after_cancel = self.client.post(
            f"{url}?file_index=0&offset=5",
            content=b"67890",
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(after_cancel.status_code, 400)
        self.assertEqual(after_cancel.json()["code"], 4001)

    @unittest.skip("旧 multipart 中转入口已停用，仅保留下层代码")
    def test_folder_upload_preserves_nested_paths_locally_and_over_sftp(
        self,
    ) -> None:
        upload_dir = self.root / "uploads"
        upload_dir.mkdir()
        response = self.client.post(
            "/api/transfer/upload",
            data={
                "to_source": "local",
                "to_path": "/uploads",
                "relative_paths": [
                    "release/docs/readme.txt",
                    "release/bin/run.sh",
                    "root.txt",
                ],
            },
            files=[
                ("files", ("readme.txt", b"guide", "text/plain")),
                ("files", ("run.sh", b"#!/bin/sh\n", "text/plain")),
                ("files", ("root.txt", b"root", "text/plain")),
            ],
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        task = self._task(response.json()["data"]["taskId"])
        self.assertEqual(task["status"], "success")
        self.assertEqual(
            [item["name"] for item in task["items"]],
            [
                "release/docs/readme.txt",
                "release/bin/run.sh",
                "root.txt",
            ],
        )
        self.assertEqual(
            (upload_dir / "release" / "docs" / "readme.txt").read_bytes(),
            b"guide",
        )
        self.assertEqual(
            (upload_dir / "release" / "bin" / "run.sh").read_bytes(),
            b"#!/bin/sh\n",
        )
        self.assertEqual((upload_dir / "root.txt").read_bytes(), b"root")

        incoming = self.remote_root / "incoming"
        incoming.mkdir()
        remote_response = self.client.post(
            "/api/transfer/upload",
            data={
                "to_source": "srv-main",
                "to_path": "/incoming",
                "relative_paths": ["bundle/lib/config.toml"],
            },
            files=[
                ("files", ("config.toml", b"enabled = true\n", "text/plain")),
            ],
            headers=self.headers,
        )
        self.assertEqual(
            remote_response.status_code,
            200,
            remote_response.text,
        )
        remote_task = self._task(remote_response.json()["data"]["taskId"])
        self.assertEqual(remote_task["status"], "success")
        self.assertEqual(
            (incoming / "bundle" / "lib" / "config.toml").read_bytes(),
            b"enabled = true\n",
        )

    @unittest.skip("旧 multipart 中转入口已停用，仅保留下层代码")
    def test_folder_upload_rejects_path_traversal(self) -> None:
        upload_dir = self.root / "uploads"
        upload_dir.mkdir()
        response = self.client.post(
            "/api/transfer/upload",
            data={
                "to_source": "local",
                "to_path": "/uploads",
                "relative_paths": ["../escape.txt"],
            },
            files=[("files", ("escape.txt", b"bad", "text/plain"))],
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 3002)
        self.assertFalse((self.root / "escape.txt").exists())

    @unittest.skip("旧后端下载中转入口已停用，仅保留下层代码")
    def test_downloads_a_real_file(self) -> None:
        source = self.root / "downloads"
        source.mkdir()
        (source / "report.txt").write_text("downloaded", encoding="utf-8")

        response = self.client.post(
            "/api/transfer/download",
            json={
                "source": "local",
                "path": "/downloads",
                "names": ["report.txt"],
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"downloaded")
        self.assertIn(
            "report.txt",
            response.headers.get("content-disposition", ""),
        )

    def test_api_never_replays_failed_server_copy_through_relay(self) -> None:
        secondary_root = self.root / "secondary"
        secondary_root.mkdir()
        secondary_connection = TransferFakeConnection(
            TransferFakeSFTP(secondary_root)
        )
        secondary = self.session.add_server(
            ServerInfo(
                id="srv-secondary",
                name="secondary",
                host="127.0.0.2",
                port=22,
                user="tester",
                status="connected",
            ),
            secondary_connection,  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )

        copied = self.client.post(
            "/api/transfer",
            json={
                "type": "server_copy",
                "operation": "copy",
                "from": {
                    "source": "srv-main",
                    "path": "/",
                    "paths": ["app.log"],
                },
                "to": {
                    "source": secondary.server.id,
                    "path": "/",
                },
                "overwrite": False,
            },
            headers=self.headers,
        )
        self.assertEqual(copied.status_code, 200, copied.text)
        copy_task = self._task(copied.json()["data"]["taskId"])
        self.assertEqual(copy_task["status"], "failed")
        self.assertEqual(copy_task["route"], "direct")
        self.assertFalse((secondary_root / "app.log").exists())

        moved = self.client.post(
            "/api/transfer",
            json={
                "type": "server_copy",
                "operation": "move",
                "from": {
                    "source": secondary.server.id,
                    "path": "/",
                    "paths": ["app.log"],
                },
                "to": {
                    "source": "srv-main",
                    "path": "/",
                },
                "overwrite": True,
            },
            headers=self.headers,
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        move_task = self._task(moved.json()["data"]["taskId"])
        self.assertEqual(move_task["status"], "failed")
        self.assertEqual(move_task["route"], "direct")
        self.assertEqual(
            (self.remote_root / "app.log").read_text(),
            "remote",
        )

    def test_direct_server_copy_runs_on_source_and_verifies_target(
        self,
    ) -> None:
        secondary_root = self.root / "direct-secondary"
        secondary_root.mkdir()
        secondary = self.session.add_server(
            ServerInfo(
                id="srv-direct",
                name="direct",
                host="127.0.0.2",
                port=2222,
                user="receiver",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        executor = RecordingDirectExecutor(
            lambda: (
                (secondary_root / "app.log").write_bytes(
                    (self.remote_root / "app.log").read_bytes()
                ),
                RemoteCommandResult(0),
            )[1]
        )
        service = TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=True,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                operation="copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(
                    source=secondary.server.id,
                    path="/",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "success")
        self.assertEqual(task.route, "direct")
        self.assertEqual(task.done_bytes, len("remote"))
        self.assertEqual(task.progress, 100)
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][1], "srv-main")
        self.assertIn("--archive", executor.calls[0][2])
        self.assertIn(
            "receiver@127.0.0.2:/app.log",
            executor.calls[0][2],
        )
        self.assertEqual(
            (secondary_root / "app.log").read_text(),
            "remote",
        )

    def test_direct_server_copy_packs_and_extracts_a_directory(self) -> None:
        source_directory = self.remote_root / "course"
        (source_directory / "lesson-1").mkdir(parents=True)
        (source_directory / "lesson-1" / "notes.txt").write_bytes(
            b"direct directory copy"
        )
        (source_directory / "empty").mkdir()
        secondary_root = self.root / "direct-directory-secondary"
        secondary_root.mkdir()
        secondary = self.session.add_server(
            ServerInfo(
                id="srv-direct-directory",
                name="direct-directory",
                host="127.0.0.3",
                port=22,
                user="receiver",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        observed_stages: list[str | None] = []
        observed_progress: list[tuple[str | None, int, float, str]] = []

        def execute_command(command: str, **kwargs) -> RemoteCommandResult:
            observed_stages.append(task_holder["task"].stage)
            arguments = shlex.split(command)
            progress_kind = kwargs.get("progress_kind", "rsync")
            on_progress = kwargs["on_progress"]

            def report(processed: int) -> None:
                on_progress(processed)
                task = task_holder["task"]
                observed_progress.append(
                    (
                        task.stage,
                        task.done_bytes,
                        task.progress,
                        progress_kind,
                    )
                )

            if arguments[0] == "tar" and "-cf" in arguments:
                archive = self.remote_root / arguments[
                    arguments.index("-cf") + 1
                ].lstrip("/")
                archive.parent.mkdir(parents=True, exist_ok=True)
                source_parent = self.remote_root / arguments[
                    arguments.index("-C") + 1
                ].lstrip("/")
                names = arguments[arguments.index("--") + 1 :]
                with tarfile.open(archive, "w:gz") as packed:
                    for name in names:
                        packed.add(source_parent / name, arcname=name)
                total = len(b"direct directory copy")
                report(total // 2)
                report(total)
            elif arguments[0] == "rsync":
                source_archive = self.remote_root / arguments[-2].lstrip("/")
                destination = arguments[-1]
                _, target_path = destination.split(":", 1)
                target_archive = secondary_root / target_path.lstrip("/")
                target_archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_archive, target_archive)
                total = target_archive.stat().st_size
                report(max(1, total // 2))
                report(total)
            elif arguments[0] == "tar" and "--extract" in arguments:
                source_archive = secondary_root / arguments[
                    arguments.index("--file") + 1
                ].lstrip("/")
                destination = secondary_root / arguments[
                    arguments.index("--directory") + 1
                ].lstrip("/")
                destination.mkdir(parents=True, exist_ok=True)
                with tarfile.open(source_archive, "r:gz") as packed:
                    packed.extractall(destination)
                total = len(b"direct directory copy")
                report(total // 2)
                report(total)
            else:
                self.fail(f"unexpected command: {command}")
            return RemoteCommandResult(0)

        task_holder: dict[str, object] = {}
        executor = RecordingDirectExecutor(command_action=execute_command)
        service = TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=True,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                operation="copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["course"],
                ),
                to_info=TransferEndpoint(
                    source=secondary.server.id,
                    path="/",
                ),
            ),
        )
        task_holder["task"] = service._task_reference(
            self.session.session_id,
            job.task_id,
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "success")
        self.assertEqual(task.route, "direct")
        self.assertEqual(task.done_bytes, len(b"direct directory copy"))
        self.assertEqual(task.progress, 100)
        self.assertIsNone(task.stage)
        self.assertEqual(
            observed_stages,
            ["packing", "transferring", "unpacking"],
        )
        self.assertEqual(len(executor.calls), 3)
        self.assertEqual(executor.calls[0][1], "srv-main")
        self.assertIn("tar", executor.calls[0][2])
        self.assertIn("gzip", executor.calls[0][2])
        self.assertIn("--checkpoint=1024", executor.calls[0][2])
        self.assertIn("OPSDECK_PACK", executor.calls[0][2])
        self.assertIn("/tmp/opsdeck-transfer-", executor.calls[0][2])
        self.assertIn("rsync", executor.calls[1][2])
        self.assertIn("receiver@127.0.0.3", executor.calls[1][2])
        self.assertIn("/tmp/opsdeck-transfer-", executor.calls[1][2])
        self.assertEqual(executor.calls[2][1], secondary.server.id)
        self.assertIn("--extract", executor.calls[2][2])
        self.assertIn("--checkpoint=1024", executor.calls[2][2])
        self.assertIn("OPSDECK_UNPACK", executor.calls[2][2])
        self.assertEqual(
            [entry[3] for entry in observed_progress[::2]],
            ["pack", "rsync", "unpack"],
        )
        self.assertEqual(
            [entry[0] for entry in observed_progress[::2]],
            ["packing", "transferring", "unpacking"],
        )
        for stage, done_bytes, progress, _ in observed_progress[::2]:
            self.assertGreater(done_bytes, 0, stage)
            self.assertGreater(progress, 0, stage)
            self.assertLess(progress, 100, stage)
        archive_name = f"opsdeck-transfer-{job.task_id}.tar.gz"
        self.assertFalse(
            (self.remote_root / "tmp" / archive_name).exists()
        )
        self.assertFalse(
            (secondary_root / "tmp" / archive_name).exists()
        )
        self.assertEqual(
            (secondary_root / "course" / "lesson-1" / "notes.txt").read_bytes(),
            b"direct directory copy",
        )
        self.assertTrue((secondary_root / "course" / "empty").is_dir())
        self.assertFalse(
            (
                secondary_root
                / f".opsdeck-transfer-{job.task_id}"
            ).exists()
        )

    def test_server_copy_fails_without_falling_back_when_direct_is_not_ready(
        self,
    ) -> None:
        secondary_root = self.root / "relay-secondary"
        secondary_root.mkdir()
        self.session.add_server(
            ServerInfo(
                id="srv-relay",
                name="relay",
                host="127.0.0.2",
                port=22,
                user="tester",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        executor = RecordingDirectExecutor(
            lambda: self.fail("direct executor must not run")
        )
        service = TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=False,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(
                    source="srv-relay",
                    path="/",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.route, "direct")
        self.assertIn("源服务器未安装 rsync", task.items[0].error)
        self.assertEqual(executor.calls, [])
        self.assertFalse((secondary_root / "app.log").exists())

    def test_direct_copy_does_not_replace_an_existing_target(self) -> None:
        secondary_root = self.root / "existing-direct"
        secondary_root.mkdir()
        (secondary_root / "app.log").write_text(
            "old",
            encoding="utf-8",
        )
        self.session.add_server(
            ServerInfo(
                id="srv-existing",
                name="existing",
                host="127.0.0.2",
                port=22,
                user="tester",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        executor = RecordingDirectExecutor(
            lambda: self.fail("direct executor must not run")
        )
        service = TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=True,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(
                    source="srv-existing",
                    path="/",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.route, "direct")
        self.assertIn("目标已存在同名项目", task.items[0].error)
        self.assertEqual(executor.calls, [])
        self.assertEqual(
            (secondary_root / "app.log").read_text(),
            "old",
        )

    def test_direct_copy_failure_is_not_replayed_through_relay(self) -> None:
        secondary_root = self.root / "failed-direct"
        secondary_root.mkdir()
        self.session.add_server(
            ServerInfo(
                id="srv-failed",
                name="failed",
                host="127.0.0.2",
                port=22,
                user="tester",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        executor = RecordingDirectExecutor(
            lambda: RemoteCommandResult(
                23,
                stdout="permission denied",
            )
        )
        service = TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=True,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(
                    source="srv-failed",
                    path="/",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.route, "direct")
        self.assertIn("退出码 23", task.items[0].error)
        self.assertFalse((secondary_root / "app.log").exists())
        self.assertEqual(len(executor.calls), 1)

    def test_cancel_without_direct_ready_never_starts_relay(self) -> None:
        large_file = self.remote_root / "large.bin"
        large_file.write_bytes(b"x" * (CHUNK_SIZE * 2 + 17))
        secondary_root = self.root / "cancel-secondary"
        secondary_root.mkdir()
        self.session.add_server(
            ServerInfo(
                id="srv-cancel",
                name="cancel",
                host="127.0.0.2",
                port=22,
                user="tester",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        )
        service = CancelAfterFirstChunkTransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=False,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=RecordingDirectExecutor(),  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["large.bin"],
                ),
                to_info=TransferEndpoint(
                    source="srv-cancel",
                    path="/",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.route, "direct")
        self.assertIn("源服务器未安装 rsync", task.items[0].error)
        self.assertFalse((secondary_root / "large.bin").exists())

    def test_cancel_endpoint_accepts_a_task_before_the_worker_starts(
        self,
    ) -> None:
        job = transfer_service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="local_copy",
                from_info=TransferEndpoint(
                    source="local",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(source="local", path="/"),
            ),
        )

        response = self.client.post(
            f"/api/transfer/{job.task_id}/cancel",
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        transfer_service.run_transfer(self.session, job)
        task = transfer_service._task_reference(
            self.session.session_id,
            job.task_id,
        )
        self.assertEqual(task.status, "cancelled")

    def test_transfer_preparation_reports_total_bytes_before_copy(self) -> None:
        (self.remote_root / "transfer-progress").mkdir()
        job = transfer_service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["app.log"],
                ),
                to_info=TransferEndpoint(
                    source="srv-main",
                    path="/transfer-progress",
                ),
            ),
        )
        task = self._task(job.task_id)
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["totalBytes"], len("remote"))
        self.assertEqual(task["doneBytes"], 0)

        transfer_service.run_transfer(self.session, job)
        completed = self._task(job.task_id)
        self.assertEqual(completed["status"], "failed")
        self.assertEqual(completed["route"], "direct")
        self.assertEqual(completed["doneBytes"], 0)
        self.assertEqual(completed["totalBytes"], len("remote"))
        self.assertEqual(completed["progress"], 0)

    def test_does_not_overwrite_without_permission(self) -> None:
        source = self.root / "conflict-source"
        target = self.root / "conflict-target"
        source.mkdir()
        target.mkdir()
        (source / "same.txt").write_text("new", encoding="utf-8")
        (target / "same.txt").write_text("old", encoding="utf-8")

        response = self.client.post(
            "/api/transfer",
            json={
                "type": "local_copy",
                "operation": "copy",
                "from": {
                    "source": "local",
                    "path": "/conflict-source",
                    "paths": ["same.txt"],
                },
                "to": {
                    "source": "local",
                    "path": "/conflict-target",
                },
                "overwrite": False,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        task = self._task(response.json()["data"]["taskId"])
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["items"][0]["status"], "failed")
        self.assertEqual(
            (target / "same.txt").read_text(),
            "old",
        )


if __name__ == "__main__":
    unittest.main()
