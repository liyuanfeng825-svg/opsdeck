import shlex
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

from app.schemas import (
    LoginReq,
    ServerInfo,
    TransferEndpoint,
    TransferReq,
)
from app.services import SSHCredentials, session_store
from app.services.remote_commands import RemoteCommandResult
from app.services.transfer_capabilities import DirectTransferReadiness
from app.services.transfers import TransferService
from tests.test_transfer import (
    RecordingDirectExecutor,
    TransferFakeConnection,
    TransferFakeSFTP,
)


class DirectBatchTransferTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source_root = self.root / "source"
        self.target_root = self.root / "target"
        self.source_root.mkdir()
        self.target_root.mkdir()
        self.main_connection = TransferFakeConnection(
            TransferFakeSFTP(self.source_root)
        )
        self.session = session_store.create(
            LoginReq(
                host="10.0.0.10",
                user="tester",
                password="password",
            ),
            self.main_connection,  # type: ignore[arg-type]
        )
        self.secondary = self.session.add_server(
            ServerInfo(
                id="srv-target",
                name="target",
                host="10.0.0.20",
                port=2222,
                user="receiver",
                status="connected",
            ),
            TransferFakeConnection(TransferFakeSFTP(self.target_root)),  # type: ignore[arg-type]
            SSHCredentials(auth_type="password", password="password"),
        )

    def tearDown(self) -> None:
        session_store.close_all()
        self.temp.cleanup()

    @staticmethod
    def _ready(*_: object) -> DirectTransferReadiness:
        return DirectTransferReadiness(
            source_has_rsync=True,
            target_has_rsync=True,
            source_can_reach_target=True,
            credentials_ready=True,
        )

    def _remote_direct_executor(self) -> RecordingDirectExecutor:
        task_holder: dict[str, object] = {}

        def execute(command: str, **kwargs) -> RemoteCommandResult:
            arguments = shlex.split(command)
            progress_kind = kwargs.get("progress_kind", "rsync")
            on_progress = kwargs["on_progress"]

            def report(processed: int) -> None:
                on_progress(processed)
                task = task_holder["task"]
                self.observed_progress.append(
                    (
                        task.stage,
                        task.done_bytes,
                        task.progress,
                        progress_kind,
                    )
                )

            self.assertEqual(arguments[0], "rsync")
            separator = arguments.index("--")
            source_arguments = arguments[separator + 1 : -1]
            destination = arguments[-1]
            _, target_path = destination.split(":", 1)
            target_directory = (
                self.target_root / target_path.lstrip("/")
            )
            target_directory.mkdir(parents=True, exist_ok=True)
            total = 0
            for source_argument in source_arguments:
                source = self.source_root / source_argument.lstrip("/")
                destination_item = target_directory / source.name
                if source.is_dir():
                    shutil.copytree(source, destination_item)
                else:
                    shutil.copy2(source, destination_item)
                total += source.stat().st_size
            report(max(1, total // 2))
            report(total)
            return RemoteCommandResult(0)

        executor = RecordingDirectExecutor(command_action=execute)
        self.task_holder = task_holder
        self.observed_progress = []
        self.executor = executor
        return executor

    def test_multiple_files_are_staged_with_resumable_rsync_and_moved(self) -> None:
        (self.source_root / "one.txt").write_text("one", encoding="utf-8")
        (self.source_root / "two.log").write_text("two-two", encoding="utf-8")
        executor = self._remote_direct_executor()
        service = TransferService(
            local_root=self.root,
            direct_probe=self._ready,
            direct_executor=executor,  # type: ignore[arg-type]
        )
        job = service.prepare_transfer(
            self.session.session_id,
            self.session,
            TransferReq(
                type="server_copy",
                operation="move",
                from_info=TransferEndpoint(
                    source="srv-main",
                    path="/",
                    paths=["one.txt", "two.log"],
                ),
                to_info=TransferEndpoint(
                    source=self.secondary.server.id,
                    path="/",
                ),
            ),
        )
        self.task_holder["task"] = service._task_reference(
            self.session.session_id,
            job.task_id,
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(self.session.session_id, job.task_id)
        self.assertEqual(task.status, "success", task.items)
        self.assertEqual(task.route, "direct")
        self.assertEqual(task.done_bytes, len("one") + len("two-two"))
        self.assertEqual(task.progress, 100)
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][1], "srv-main")
        command = executor.calls[0][2]
        self.assertIn("--partial", command)
        self.assertIn("--append-verify", command)
        self.assertIn("receiver@10.0.0.20", command)
        self.assertIn(".opsdeck-transfer-", command)
        self.assertNotIn("/tmp/", command)
        self.assertEqual(
            [entry[3] for entry in self.observed_progress[::2]],
            ["rsync"],
        )
        self.assertEqual(
            [entry[0] for entry in self.observed_progress[::2]],
            ["transferring"],
        )
        for stage, _, progress, _ in self.observed_progress[::2]:
            self.assertGreater(progress, 0, stage)
            self.assertLess(progress, 100, stage)
        self.assertEqual(list((self.source_root / "tmp").glob("opsdeck-*")) if (self.source_root / "tmp").exists() else [], [])
        self.assertEqual(list((self.target_root / "tmp").glob("opsdeck-*")) if (self.target_root / "tmp").exists() else [], [])
        self.assertEqual(
            (self.target_root / "one.txt").read_text(encoding="utf-8"),
            "one",
        )
        self.assertEqual(
            (self.target_root / "two.log").read_text(encoding="utf-8"),
            "two-two",
        )
        self.assertFalse((self.source_root / "one.txt").exists())
        self.assertFalse((self.source_root / "two.log").exists())

    def test_same_server_copy_runs_locally_without_reading_content_over_sftp(
        self,
    ) -> None:
        (self.source_root / "one.txt").write_text("one", encoding="utf-8")
        (self.source_root / "course").mkdir()
        (self.source_root / "course" / "note.txt").write_text(
            "note",
            encoding="utf-8",
        )
        (self.source_root / "same-target").mkdir()

        def execute(command: str, **kwargs) -> RemoteCommandResult:
            arguments = shlex.split(command)
            self.assertEqual(arguments[0], "rsync")
            separator = arguments.index("--")
            sources = arguments[separator + 1 : -1]
            destination = self.source_root / arguments[-1].lstrip("/")
            total = 0
            for source_path in sources:
                source = self.source_root / source_path.lstrip("/")
                if source.is_dir():
                    shutil.copytree(source, destination / source.name)
                    total += sum(
                        path.stat().st_size
                        for path in source.rglob("*")
                        if path.is_file()
                    )
                else:
                    shutil.copy2(source, destination / source.name)
                    total += source.stat().st_size
            callback = kwargs.get("on_progress")
            if callback is not None:
                callback(total)
            return RemoteCommandResult(0)

        executor = RecordingDirectExecutor(command_action=execute)
        service = TransferService(
            local_root=self.root,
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
                    paths=["one.txt", "course"],
                ),
                to_info=TransferEndpoint(
                    source="srv-main",
                    path="/same-target",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(self.session.session_id, job.task_id)
        self.assertEqual(task.status, "success", task.items)
        self.assertEqual(task.route, "direct")
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][1], "srv-main")
        self.assertNotIn("--rsh", executor.calls[0][2])
        self.assertEqual(
            (self.source_root / "same-target" / "one.txt").read_text(
                encoding="utf-8"
            ),
            "one",
        )
        self.assertEqual(
            (
                self.source_root
                / "same-target"
                / "course"
                / "note.txt"
            ).read_text(encoding="utf-8"),
            "note",
        )
        self.assertEqual(self.main_connection.sftp.opens, [])

    def test_same_server_copy_rejects_target_inside_source_directory(
        self,
    ) -> None:
        (self.source_root / "course").mkdir()
        (self.source_root / "course" / "note.txt").write_text(
            "note",
            encoding="utf-8",
        )
        (self.source_root / "course" / "nested").mkdir()
        executor = RecordingDirectExecutor(
            lambda: self.fail("recursive copy must not start")
        )
        service = TransferService(
            local_root=self.root,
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
                    paths=["course"],
                ),
                to_info=TransferEndpoint(
                    source="srv-main",
                    path="/course/nested",
                ),
            ),
        )

        service.run_transfer(self.session, job)

        task = service._task_reference(self.session.session_id, job.task_id)
        self.assertEqual(task.status, "failed")
        self.assertIn("不能把文件夹复制到自身内部", task.items[0].error)
        self.assertEqual(executor.calls, [])


if __name__ == "__main__":
    unittest.main()
