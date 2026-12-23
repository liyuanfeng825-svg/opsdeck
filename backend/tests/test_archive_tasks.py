import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.schemas import CompressReq, ExtractReq
from app.services.archive_tasks import ArchiveTaskService
from app.services.files import (
    ArchiveOperationCancelled,
    FileService,
)


def wait_for_terminal(
    service: ArchiveTaskService,
    session_id: str,
    task_id: str,
):
    deadline = time.time() + 5
    while time.time() < deadline:
        task = service.get(session_id, task_id)
        if task.status in {"success", "failed", "cancelled"}:
            return task
        time.sleep(0.01)
    raise AssertionError("archive task did not finish in time")


class ArchiveTaskServiceTests(unittest.TestCase):
    def test_background_compress_and_extract_report_real_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "large.bin").write_bytes(b"x" * 700_000)
            service = ArchiveTaskService(FileService(local_root=root))
            session = SimpleNamespace(session_id="session-test")

            compressed = service.start_compress(
                session,  # type: ignore[arg-type]
                CompressReq(
                    source="local",
                    path="/",
                    names=["large.bin"],
                    archive_name="complete.zip",
                ),
            )
            compressed = wait_for_terminal(
                service,
                session.session_id,
                compressed.task_id,
            )
            self.assertEqual(compressed.status, "success")
            self.assertEqual(compressed.progress, 100)
            self.assertEqual(compressed.output_path, "/complete.zip")
            self.assertGreater(compressed.total_bytes, 0)
            self.assertTrue((root / "complete.zip").is_file())

            extracted = service.start_extract(
                session,  # type: ignore[arg-type]
                ExtractReq(
                    source="local",
                    path="/",
                    name="complete.zip",
                    destination="/restored",
                    output_name="output",
                ),
            )
            extracted = wait_for_terminal(
                service,
                session.session_id,
                extracted.task_id,
            )
            self.assertEqual(extracted.status, "success")
            self.assertEqual(extracted.progress, 100)
            self.assertEqual(extracted.output_path, "/restored/output")
            self.assertTrue(
                (root / "restored" / "output" / "large.bin").is_file()
            )

    def test_cancel_marks_task_cancelled_and_keeps_partial_output(self) -> None:
        started = threading.Event()

        class BlockingFiles:
            def compress_with_progress(
                self,
                _source,
                _path,
                _names,
                _archive_name,
                _session,
                on_progress,
                is_cancelled,
            ):
                on_progress("compressing", 50, 100)
                started.set()
                while not is_cancelled():
                    time.sleep(0.005)
                raise ArchiveOperationCancelled("/partial.zip")

        service = ArchiveTaskService(BlockingFiles())  # type: ignore[arg-type]
        session = SimpleNamespace(session_id="session-cancel")
        created = service.start_compress(
            session,  # type: ignore[arg-type]
            CompressReq(
                source="local",
                path="/",
                names=["large.bin"],
                archive_name="partial.zip",
            ),
        )
        self.assertTrue(started.wait(timeout=2))
        cancelling = service.cancel(
            session.session_id,
            created.task_id,
        )
        self.assertEqual(cancelling.status, "cancelling")
        cancelled = wait_for_terminal(
            service,
            session.session_id,
            created.task_id,
        )
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(cancelled.output_path, "/partial.zip")
        self.assertIn("保留半成品", cancelled.message)

    def test_failed_task_exposes_operation_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "broken.zip").write_bytes(b"not a zip")
            service = ArchiveTaskService(FileService(local_root=root))
            session = SimpleNamespace(session_id="session-failed")
            created = service.start_extract(
                session,  # type: ignore[arg-type]
                ExtractReq(
                    source="local",
                    path="/",
                    name="broken.zip",
                    destination="/restored",
                ),
            )
            failed = wait_for_terminal(
                service,
                session.session_id,
                created.task_id,
            )
            self.assertEqual(failed.status, "failed")
            self.assertEqual(failed.message, "压缩包损坏或不是有效的 ZIP 文件")


if __name__ == "__main__":
    unittest.main()
