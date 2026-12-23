import shlex
import shutil
import stat
import tarfile
import tempfile
import threading
import time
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
from app.services.transfer_capabilities import DirectTransferReadiness
from app.services.transfer_journal import TransferJournal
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
        self.journal = TransferJournal(self.root / "transfer_jobs.db")
        self.journal_patch = patch.object(
            transfer_service,
            "_journal",
            self.journal,
        )
        self.journal_path_patch = patch.object(
            transfer_service,
            "_journal_path",
            None,
        )
        self.detacher_patch = patch.object(
            transfer_service,
            "_session_detacher",
            lambda session, _server_ids: session,
        )
        self.journal_patch.start()
        self.journal_path_patch.start()
        self.detacher_patch.start()

    def tearDown(self) -> None:
        self.detacher_patch.stop()
        self.journal_path_patch.stop()
        self.journal_patch.stop()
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

    def _completed_task(self, task_id: str) -> dict:
        deadline = time.monotonic() + 5
        while True:
            data = self._task(task_id)
            if data["status"] in {"success", "failed", "cancelled"}:
                transfer_service._queue.join()
                return data
            if time.monotonic() >= deadline:
                self.fail(f"transfer task did not finish: {data}")
            time.sleep(0.01)

    def _add_direct_secondary(
        self,
        server_id: str,
        root_name: str,
    ) -> tuple[ServerInfo, Path]:
        secondary_root = self.root / root_name
        secondary_root.mkdir()
        secondary = self.session.add_server(
            ServerInfo(
                id=server_id,
                name=server_id,
                host="127.0.0.2",
                port=2222,
                user="receiver",
                status="connected",
            ),
            TransferFakeConnection(
                TransferFakeSFTP(secondary_root)
            ),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="test-password"),
        ).server
        return secondary, secondary_root

    def _journal_direct_copy_service(
        self,
        secondary_root: Path,
        *,
        session_detacher=None,
        space_probe=None,
    ) -> TransferService:
        def execute_command(command: str, **kwargs) -> RemoteCommandResult:
            arguments = shlex.split(command)
            destination = arguments[-1].split(":", 1)[1]
            staging = secondary_root / destination.lstrip("/")
            staging.mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                self.remote_root / "app.log",
                staging / "app.log",
            )
            on_progress = kwargs.get("on_progress")
            if on_progress is not None:
                on_progress(len("remote"))
            return RemoteCommandResult(0)

        return TransferService(
            local_root=self.root,
            direct_probe=lambda *args: DirectTransferReadiness(
                source_has_rsync=True,
                target_has_rsync=True,
                source_can_reach_target=True,
                credentials_ready=True,
            ),
            direct_executor=RecordingDirectExecutor(
                command_action=execute_command
            ),  # type: ignore[arg-type]
            space_probe=space_probe,
            journal=self.journal,
            session_detacher=session_detacher,
        )

    def _server_copy_request(
        self,
        target_id: str,
        *,
        overwrite: bool = False,
    ) -> TransferReq:
        return TransferReq(
            type="server_copy",
            overwrite=overwrite,
            from_info=TransferEndpoint(
                source="srv-main",
                path="/",
                paths=["app.log"],
            ),
            to_info=TransferEndpoint(
                source=target_id,
                path="/",
            ),
        )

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
        copied_task = self._completed_task(copied.json()["data"]["taskId"])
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
        moved_task = self._completed_task(
            moved_response.json()["data"]["taskId"]
        )
        self.assertEqual(moved_task["status"], "success")
        self.assertEqual(moved_task["operation"], "move")
        self.assertTrue((moved / "app.log").exists())
        self.assertFalse((source / "app.log").exists())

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
        copy_task = self._completed_task(copied.json()["data"]["taskId"])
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
        move_task = self._completed_task(moved.json()["data"]["taskId"])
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
        def execute_command(command: str, **kwargs) -> RemoteCommandResult:
            arguments = shlex.split(command)
            destination = arguments[-1].split(":", 1)[1]
            staging = secondary_root / destination.lstrip("/")
            staging.mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                self.remote_root / "app.log",
                staging / "app.log",
            )
            return RemoteCommandResult(0)

        executor = RecordingDirectExecutor(
            command_action=execute_command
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
        self.assertIn("--partial", executor.calls[0][2])
        self.assertIn("receiver@127.0.0.2:", executor.calls[0][2])
        self.assertIn(".opsdeck-transfer-", executor.calls[0][2])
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

            self.assertEqual(arguments[0], "rsync")
            separator = arguments.index("--")
            sources = arguments[separator + 1 : -1]
            destination = arguments[-1].split(":", 1)[1]
            staging = secondary_root / destination.lstrip("/")
            staging.mkdir(parents=True, exist_ok=True)
            total = 0
            for source_argument in sources:
                source = self.remote_root / source_argument.lstrip("/")
                shutil.copytree(source, staging / source.name)
                total += sum(
                    path.stat().st_size
                    for path in source.rglob("*")
                    if path.is_file()
                )
            report(max(1, total // 2))
            report(total)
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
            ["transferring"],
        )
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][1], "srv-main")
        self.assertIn("rsync", executor.calls[0][2])
        self.assertIn("--partial", executor.calls[0][2])
        self.assertIn("receiver@127.0.0.3", executor.calls[0][2])
        self.assertIn(".opsdeck-transfer-", executor.calls[0][2])
        self.assertNotIn("/tmp/", executor.calls[0][2])
        self.assertEqual(
            [entry[3] for entry in observed_progress[::2]],
            ["rsync"],
        )
        self.assertEqual(
            [entry[0] for entry in observed_progress[::2]],
            ["transferring"],
        )
        for stage, done_bytes, progress, _ in observed_progress[::2]:
            self.assertGreater(done_bytes, 0, stage)
            self.assertGreater(progress, 0, stage)
            self.assertLess(progress, 100, stage)
        self.assertFalse((self.remote_root / "tmp").exists())
        self.assertFalse((secondary_root / "tmp").exists())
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

    def test_server_copy_journals_queued_and_completed_states(self) -> None:
        secondary, secondary_root = self._add_direct_secondary(
            "srv-journal",
            "journal-secondary",
        )
        service = self._journal_direct_copy_service(secondary_root)
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            self._server_copy_request(secondary.id),
        )

        queued = self.journal.get(job.task_id)
        self.assertIsNotNone(queued)
        assert queued is not None
        self.assertEqual(queued.status, "queued")

        service.run_transfer(self.session, job)

        task = service.get_task(self.session.session_id, job.task_id)
        completed = self.journal.get(job.task_id)
        self.assertEqual(task.status, "success")
        self.assertIsNotNone(completed)
        assert completed is not None
        self.assertEqual(completed.status, "success")
        self.assertEqual(
            self.journal.incomplete_for_owner(queued.owner_key),
            [],
        )

    def test_server_copy_counts_existing_staging_bytes_once(self) -> None:
        secondary, secondary_root = self._add_direct_secondary(
            "srv-space",
            "space-secondary",
        )
        available = 64 * 1024 * 1024 + len("remote") - 2
        service = self._journal_direct_copy_service(
            secondary_root,
            space_probe=lambda *args: available,
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            self._server_copy_request(secondary.id),
        )
        staging = (
            secondary_root
            / f".opsdeck-transfer-{job.task_id}"
        )
        staging.mkdir()
        (staging / "app.log").write_text("re", encoding="utf-8")

        service.run_transfer(self.session, job)

        task = service.get_task(self.session.session_id, job.task_id)
        self.assertEqual(task.status, "success", task.items)
        self.assertEqual(
            (secondary_root / "app.log").read_text(encoding="utf-8"),
            "remote",
        )

    def test_recovery_rolls_back_an_interrupted_publish_before_resuming(
        self,
    ) -> None:
        secondary, secondary_root = self._add_direct_secondary(
            "srv-publish-recovery",
            "publish-recovery-secondary",
        )
        (secondary_root / "app.log").write_text(
            "published-before-crash",
            encoding="utf-8",
        )
        service = self._journal_direct_copy_service(secondary_root)
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            self._server_copy_request(
                secondary.id,
                overwrite=True,
            ),
        )
        staging = (
            secondary_root
            / f".opsdeck-transfer-{job.task_id}"
        )
        backup = secondary_root / f".opsdeck-backup-{job.task_id}"
        staging.mkdir()
        backup.mkdir()
        (backup / "app.log").write_text("old", encoding="utf-8")

        service.run_transfer(self.session, job)

        task = service.get_task(self.session.session_id, job.task_id)
        self.assertEqual(task.status, "success", task.items)
        self.assertEqual(
            (secondary_root / "app.log").read_text(encoding="utf-8"),
            "remote",
        )
        self.assertFalse(staging.exists())
        self.assertFalse(backup.exists())

    def test_direct_copy_retries_transient_rsync_failures(self) -> None:
        responses = iter(
            (
                RemoteCommandResult(255, stderr="Connection reset"),
                RemoteCommandResult(30, stderr="timeout"),
                RemoteCommandResult(0),
            )
        )
        executor = RecordingDirectExecutor(
            command_action=lambda *_args, **_kwargs: next(responses)
        )
        service = TransferService(
            local_root=self.root,
            direct_executor=executor,  # type: ignore[arg-type]
            direct_retry_delays=(0, 0, 0),
        )

        result = service._run_direct_copy(
            self.session,
            "srv-main",
            "rsync source target",
            cancel_event=threading.Event(),
            on_progress=lambda _copied: None,
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(len(executor.calls), 3)
        self.assertEqual(
            {call[2] for call in executor.calls},
            {"rsync source target"},
        )

    def test_direct_copy_does_not_retry_deterministic_failure(self) -> None:
        executor = RecordingDirectExecutor(
            lambda: RemoteCommandResult(
                23,
                stderr="Permission denied",
            )
        )
        service = TransferService(
            local_root=self.root,
            direct_executor=executor,  # type: ignore[arg-type]
            direct_retry_delays=(0, 0, 0),
        )

        result = service._run_direct_copy(
            self.session,
            "srv-main",
            "rsync source target",
            cancel_event=threading.Event(),
            on_progress=lambda _copied: None,
        )

        self.assertEqual(result.exit_code, 23)
        self.assertEqual(len(executor.calls), 1)

    def test_new_transfer_service_recovers_incomplete_server_copy(
        self,
    ) -> None:
        secondary, secondary_root = self._add_direct_secondary(
            "srv-recover",
            "recover-secondary",
        )
        crashed_service = self._journal_direct_copy_service(secondary_root)
        job = crashed_service.prepare_transfer(
            self.session.session_id,
            self.session,
            self._server_copy_request(secondary.id),
        )
        recovered_service = self._journal_direct_copy_service(
            secondary_root,
            session_detacher=lambda session, _server_ids: session,
        )

        recovered_service.recover_for_session(self.session)

        deadline = time.monotonic() + 5
        while True:
            task = recovered_service.get_task(
                self.session.session_id,
                job.task_id,
            )
            if task.status == "success":
                recovered_service._queue.join()
                break
            if task.status in {"failed", "cancelled"}:
                self.fail(f"recovered transfer failed: {task}")
            if time.monotonic() >= deadline:
                self.fail(f"recovered transfer did not finish: {task}")
            time.sleep(0.01)

        self.assertEqual(
            (secondary_root / "app.log").read_text(encoding="utf-8"),
            "remote",
        )
        persisted = self.journal.get(job.task_id)
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(persisted.status, "success")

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
        task = self._completed_task(response.json()["data"]["taskId"])
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["items"][0]["status"], "failed")
        self.assertEqual(
            (target / "same.txt").read_text(),
            "old",
        )


if __name__ == "__main__":
    unittest.main()
