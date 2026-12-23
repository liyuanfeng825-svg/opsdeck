from __future__ import annotations

import time
from dataclasses import dataclass, field
from secrets import token_hex
from threading import Event, RLock, Thread
from typing import Literal

from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    ArchiveTask,
    CompressReq,
    ExtractReq,
)
from app.services.files import (
    ArchiveOperationCancelled,
    FileService,
    file_service,
)
from app.services.sessions import AuthSession


ArchiveKind = Literal["compress", "extract"]
FINAL_STATUSES = {"success", "failed", "cancelled"}
TASK_RETENTION_SECONDS = 3600


@dataclass
class ArchiveRun:
    task: ArchiveTask
    session_id: str
    cancel_event: Event = field(default_factory=Event)


class ArchiveTaskService:
    """Run ZIP operations in background threads with byte-level progress."""

    def __init__(self, files: FileService | None = None) -> None:
        self._files = files or file_service
        self._runs: dict[str, ArchiveRun] = {}
        self._lock = RLock()

    def start_compress(
        self,
        session: AuthSession,
        req: CompressReq,
    ) -> ArchiveTask:
        run = self._create_run(session.session_id, "compress")
        thread = Thread(
            target=self._run_compress,
            args=(run, session, req),
            name=f"opsdeck-{run.task.task_id}",
            daemon=True,
        )
        thread.start()
        return self._snapshot(run)

    def start_extract(
        self,
        session: AuthSession,
        req: ExtractReq,
    ) -> ArchiveTask:
        run = self._create_run(session.session_id, "extract")
        thread = Thread(
            target=self._run_extract,
            args=(run, session, req),
            name=f"opsdeck-{run.task.task_id}",
            daemon=True,
        )
        thread.start()
        return self._snapshot(run)

    def get(self, session_id: str, task_id: str) -> ArchiveTask:
        with self._lock:
            run = self._runs.get(task_id)
            if run is None or run.session_id != session_id:
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "归档任务不存在")
            return self._snapshot_locked(run)

    def cancel(self, session_id: str, task_id: str) -> ArchiveTask:
        with self._lock:
            run = self._runs.get(task_id)
            if run is None or run.session_id != session_id:
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "归档任务不存在")
            if run.task.status not in FINAL_STATUSES:
                run.cancel_event.set()
                run.task.status = "cancelling"
                run.task.message = "正在停止，当前数据块写完后保留半成品"
            return self._snapshot_locked(run)

    def _create_run(self, session_id: str, kind: ArchiveKind) -> ArchiveRun:
        task = ArchiveTask(
            task_id=f"archive-{token_hex(10)}",
            kind=kind,
            status="queued",
            stage="queued",
            progress=0,
            done_bytes=0,
            total_bytes=0,
            message="等待开始压缩" if kind == "compress" else "等待开始解压",
            started_at=time.time(),
        )
        run = ArchiveRun(task=task, session_id=session_id)
        with self._lock:
            self._prune_locked()
            self._runs[task.task_id] = run
        return run

    def _run_compress(
        self,
        run: ArchiveRun,
        session: AuthSession,
        req: CompressReq,
    ) -> None:
        self._mark_running(run, "正在计算压缩内容")
        try:
            result = self._files.compress_with_progress(
                req.source,
                req.path,
                req.names,
                req.archive_name,
                session,
                lambda stage, done, total: self._progress(
                    run,
                    stage,
                    done,
                    total,
                ),
                run.cancel_event.is_set,
            )
        except ArchiveOperationCancelled as exc:
            self._mark_cancelled(
                run,
                exc.output_path or None,
                "压缩已停止，已保留半成品"
                if exc.output_path
                else "压缩已停止，尚未生成输出文件",
            )
        except ApiError as exc:
            self._mark_failed(run, exc.message)
        except Exception:
            self._mark_failed(run, "压缩失败")
        else:
            self._mark_success(run, result.path, "压缩完成")

    def _run_extract(
        self,
        run: ArchiveRun,
        session: AuthSession,
        req: ExtractReq,
    ) -> None:
        self._mark_running(run, "正在读取压缩包目录")
        try:
            result = self._files.extract_with_progress(
                req.source,
                req.path,
                req.name,
                req.destination,
                session,
                req.output_name,
                lambda stage, done, total: self._progress(
                    run,
                    stage,
                    done,
                    total,
                ),
                run.cancel_event.is_set,
            )
        except ArchiveOperationCancelled as exc:
            self._mark_cancelled(
                run,
                exc.output_path or None,
                "解压已停止，已保留半成品"
                if exc.output_path
                else "解压已停止，尚未生成输出文件",
            )
        except ApiError as exc:
            self._mark_failed(run, exc.message)
        except Exception:
            self._mark_failed(run, "解压失败")
        else:
            self._mark_success(run, result.destination, "解压完成")

    def _mark_running(self, run: ArchiveRun, message: str) -> None:
        with self._lock:
            if run.task.status in FINAL_STATUSES:
                return
            run.task.status = "running"
            run.task.message = message

    def _progress(
        self,
        run: ArchiveRun,
        stage: str,
        done_bytes: int,
        total_bytes: int,
    ) -> None:
        messages = {
            "scanning": "正在计算文件大小",
            "compressing": "正在压缩文件",
            "extracting": "正在解压文件",
            "finalizing": "正在完成写入",
        }
        with self._lock:
            if run.task.status in FINAL_STATUSES:
                return
            if stage in {"scanning", "compressing", "extracting", "finalizing"}:
                run.task.stage = stage  # type: ignore[assignment]
            run.task.done_bytes = max(run.task.done_bytes, done_bytes)
            run.task.total_bytes = max(run.task.total_bytes, total_bytes)
            if total_bytes > 0 and stage != "scanning":
                value = min(99.9, done_bytes * 100 / total_bytes)
                run.task.progress = max(run.task.progress, round(value, 1))
            run.task.message = messages.get(stage, run.task.message)

    def _mark_success(
        self,
        run: ArchiveRun,
        output_path: str,
        message: str,
    ) -> None:
        with self._lock:
            run.task.status = "success"
            run.task.stage = "finished"
            run.task.progress = 100
            if run.task.total_bytes > 0:
                run.task.done_bytes = run.task.total_bytes
            run.task.output_path = output_path
            run.task.message = message
            run.task.finished_at = time.time()

    def _mark_cancelled(
        self,
        run: ArchiveRun,
        output_path: str | None,
        message: str,
    ) -> None:
        with self._lock:
            run.task.status = "cancelled"
            run.task.stage = "finished"
            run.task.output_path = output_path
            run.task.message = message
            run.task.finished_at = time.time()

    def _mark_failed(self, run: ArchiveRun, message: str) -> None:
        with self._lock:
            run.task.status = "failed"
            run.task.stage = "finished"
            run.task.message = message
            run.task.finished_at = time.time()

    def _snapshot(self, run: ArchiveRun) -> ArchiveTask:
        with self._lock:
            return self._snapshot_locked(run)

    @staticmethod
    def _snapshot_locked(run: ArchiveRun) -> ArchiveTask:
        return run.task.model_copy(deep=True)

    def _prune_locked(self) -> None:
        cutoff = time.time() - TASK_RETENTION_SECONDS
        expired = [
            task_id
            for task_id, run in self._runs.items()
            if run.task.status in FINAL_STATUSES
            and (run.task.finished_at or run.task.started_at) < cutoff
        ]
        for task_id in expired:
            self._runs.pop(task_id, None)


archive_task_service = ArchiveTaskService()
