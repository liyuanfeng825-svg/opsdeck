from __future__ import annotations

import errno
import os
import posixpath
import shlex
import stat
import time
from queue import Empty, Queue
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from secrets import token_urlsafe
from threading import Event, Lock, RLock, Thread
from typing import BinaryIO, Callable

import paramiko

from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    TransferItem,
    TransferReq,
    TransferTask,
    TransferType,
)
from app.services.direct_rsync import (
    DirectRsyncExecutor,
    build_local_stage_copy_command,
    build_stage_copy_command,
)
from app.services.files import join_path, normalize_path, validate_name
from app.services.remote_commands import (
    RemoteCommandResult,
    SSHRemoteCommandRunner,
)
from app.services.sessions import AuthSession
from app.services.transfer_capabilities import (
    DirectTransferReadiness,
    probe_direct_transfer_readiness,
)
from app.services.transfer_journal import (
    JournaledTransfer,
    TransferJournal,
    decode_transfer_names,
    encode_transfer_names,
    transfer_owner_key,
)


CHUNK_SIZE = 256 * 1024
DIRECT_RETRY_DELAYS = (1.0, 2.0, 4.0)
DIRECT_RETRYABLE_EXIT_CODES = {10, 12, 20, 23, 24, 30, 35, 255, None}
_DIRECT_NON_RETRYABLE_DETAILS = (
    "no space left on device",
    "permission denied",
    "read-only file system",
    "no such file or directory",
    "disk quota exceeded",
)


class _TransferCancelled(Exception):
    pass


@dataclass(frozen=True)
class FileInfo:
    is_dir: bool
    size: int = 0


@dataclass(frozen=True)
class TransferJob:
    session_id: str
    task_id: str
    req: TransferReq
    from_path: str
    to_path: str
    names: list[str]


def probe_remote_available_bytes(
    session: AuthSession,
    server_id: str,
    path: str,
) -> int | None:
    """Return available bytes for a remote directory when df is available."""

    command = shlex.join(
        (
            "sh",
            "-c",
            'df -Pk "$1" | awk \'NR == 2 { print $4 }\'',
            "opsdeck-space-check",
            path,
        )
    )
    result = SSHRemoteCommandRunner().run(
        session,
        server_id,
        command,
        timeout=10,
    )
    if result.exit_code != 0:
        return None
    try:
        return int(result.stdout.strip().splitlines()[-1]) * 1024
    except (IndexError, ValueError):
        return None


def _file_error(exc: BaseException) -> ApiError:
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return ApiError(ErrorCode.PATH_NOT_FOUND)
    if isinstance(exc, PermissionError) or getattr(exc, "errno", None) in {
        errno.EACCES,
        errno.EPERM,
    }:
        return ApiError(ErrorCode.PERMISSION_DENIED)
    if isinstance(exc, (EOFError, paramiko.SSHException)):
        return ApiError(ErrorCode.SERVER_NOT_CONNECTED)
    if isinstance(exc, OSError):
        return ApiError(ErrorCode.INTERNAL_ERROR)
    return ApiError(ErrorCode.INTERNAL_ERROR)


class _LocalBackend:
    def __init__(self, local_root: Path | None) -> None:
        self.local_root = local_root

    def _path(self, path: str) -> Path:
        if self.local_root is None:
            return Path(path)
        parts = PurePosixPath(path).parts[1:]
        return self.local_root.joinpath(*parts)

    def stat(self, path: str) -> FileInfo:
        try:
            info = self._path(path).stat()
        except OSError as exc:
            raise _file_error(exc) from None
        return FileInfo(
            stat.S_ISDIR(info.st_mode),
            0 if stat.S_ISDIR(info.st_mode) else info.st_size,
        )

    def is_regular_file(self, path: str) -> bool:
        try:
            mode = self._path(path).lstat().st_mode
        except OSError as exc:
            raise _file_error(exc) from None
        return stat.S_ISREG(mode)

    def is_directory(self, path: str) -> bool:
        try:
            mode = self._path(path).lstat().st_mode
        except OSError as exc:
            raise _file_error(exc) from None
        return stat.S_ISDIR(mode)

    def rename(self, source: str, destination: str) -> None:
        try:
            self._path(source).rename(self._path(destination))
        except OSError as exc:
            raise _file_error(exc) from None

    def listdir(self, path: str) -> list[str]:
        try:
            return [item.name for item in self._path(path).iterdir()]
        except OSError as exc:
            raise _file_error(exc) from None

    def exists(self, path: str) -> bool:
        return self._path(path).exists()

    def open_read(self, path: str) -> BinaryIO:
        try:
            return self._path(path).open("rb")
        except OSError as exc:
            raise _file_error(exc) from None

    def open_write(self, path: str) -> BinaryIO:
        try:
            return self._path(path).open("wb")
        except OSError as exc:
            raise _file_error(exc) from None

    def open_write_at(self, path: str, offset: int) -> BinaryIO:
        try:
            if offset == 0:
                return self._path(path).open("wb")
            handle = self._path(path).open("r+b")
            handle.seek(offset)
            return handle
        except OSError as exc:
            raise _file_error(exc) from None

    def mkdir(self, path: str) -> None:
        try:
            self._path(path).mkdir()
        except OSError as exc:
            raise _file_error(exc) from None

    def remove(self, path: str) -> None:
        try:
            self._path(path).unlink()
        except OSError as exc:
            raise _file_error(exc) from None

    def rmdir(self, path: str) -> None:
        try:
            self._path(path).rmdir()
        except OSError as exc:
            raise _file_error(exc) from None

    def close(self) -> None:
        return None


class _SFTPBackend:
    def __init__(self, sftp: paramiko.SFTPClient) -> None:
        self.sftp = sftp

    def stat(self, path: str) -> FileInfo:
        try:
            info = self.sftp.stat(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None
        mode = info.st_mode or stat.S_IFREG
        return FileInfo(
            stat.S_ISDIR(mode),
            0 if stat.S_ISDIR(mode) else info.st_size or 0,
        )

    def is_regular_file(self, path: str) -> bool:
        try:
            mode = self.sftp.lstat(path).st_mode or 0
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None
        return stat.S_ISREG(mode)

    def is_directory(self, path: str) -> bool:
        try:
            mode = self.sftp.lstat(path).st_mode or 0
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None
        return stat.S_ISDIR(mode)

    def rename(self, source: str, destination: str) -> None:
        try:
            self.sftp.rename(source, destination)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def listdir(self, path: str) -> list[str]:
        try:
            return [entry.filename for entry in self.sftp.listdir_attr(path)]
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except OSError as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                return False
            raise _file_error(exc) from None
        except (EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def open_read(self, path: str) -> BinaryIO:
        try:
            return self.sftp.open(path, "rb")
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def open_write(self, path: str) -> BinaryIO:
        try:
            return self.sftp.open(path, "wb")
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def open_write_at(self, path: str, offset: int) -> BinaryIO:
        try:
            if offset == 0:
                handle = self.sftp.open(path, "wb")
            else:
                handle = self.sftp.open(path, "r+b")
            if hasattr(handle, "set_pipelined"):
                handle.set_pipelined(True)
            handle.seek(offset)
            return handle
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def mkdir(self, path: str) -> None:
        try:
            self.sftp.mkdir(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def remove(self, path: str) -> None:
        try:
            self.sftp.remove(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def rmdir(self, path: str) -> None:
        try:
            self.sftp.rmdir(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def close(self) -> None:
        self.sftp.close()


class TransferService:
    def __init__(
        self,
        local_root: Path | None = None,
        *,
        direct_probe: Callable[
            [AuthSession, str, str],
            DirectTransferReadiness,
        ]
        | None = None,
        direct_executor: DirectRsyncExecutor | None = None,
        space_probe: Callable[[AuthSession, str, str], int | None]
        | None = None,
        direct_retry_delays: tuple[float, ...] = DIRECT_RETRY_DELAYS,
        journal: TransferJournal | None = None,
        journal_path: Path | None = None,
        worker_count: int = 2,
        session_detacher: Callable[
            [AuthSession, list[str]],
            AuthSession,
        ]
        | None = None,
    ) -> None:
        self.local_root = local_root
        self._tasks: dict[str, tuple[str, TransferTask]] = {}
        self._transfer_cancel_events: dict[str, Event] = {}
        self._lock = RLock()
        self._direct_probe = (
            direct_probe or probe_direct_transfer_readiness
        )
        self._direct_executor = (
            direct_executor or DirectRsyncExecutor()
        )
        self._space_probe = (
            space_probe or probe_remote_available_bytes
        )
        self._direct_retry_delays = direct_retry_delays
        self._journal = journal
        self._journal_path = journal_path
        self._session_detacher = session_detacher
        self._journal_context: dict[
            str,
            tuple[str, TransferJob],
        ] = {}
        self._progress_saved_at: dict[str, float] = {}
        self._active_jobs: set[str] = set()
        self._worker_count = max(1, worker_count)
        self._queue: Queue[
            tuple[AuthSession, TransferJob, bool]
            | None
        ] = Queue()
        self._workers: list[Thread] = []
        self._workers_lock = Lock()

    def create(
        self,
        session_id: str,
        session: AuthSession,
        req: TransferReq,
    ) -> str:
        job = self.prepare_transfer(session_id, session, req)
        self.run_transfer(session, job)
        return job.task_id

    def submit_transfer(
        self,
        session: AuthSession,
        job: TransferJob,
    ) -> None:
        """Run a transfer on a task-owned connection and worker thread."""

        server_ids = [
            source
            for source in (
                job.req.from_info.source,
                job.req.to_info.source,
            )
            if source != "local"
        ]
        detached = bool(server_ids)
        execution_session = self._detached_session(session, server_ids)
        close_session = detached and execution_session is not session
        self._enqueue_transfer(
            execution_session,
            job,
            close_session=close_session,
        )

    def recover_for_session(self, session: AuthSession) -> None:
        """Resume journaled transfers owned by the newly logged-in server."""

        if (
            self._journal is None
            and (
                self._journal_path is None
                or not self._journal_path.exists()
            )
        ):
            return
        journal = self._get_journal()
        if journal is None:
            return
        owner = transfer_owner_key(session.server)
        for stored in journal.incomplete_for_owner(owner):
            with self._lock:
                existing = self._tasks.get(stored.task_id)
                active = stored.task_id in self._active_jobs
            if active:
                continue
            if (
                existing is not None
                and existing[1].status
                in {"success", "failed", "cancelled"}
            ):
                self._persist_task(existing[1], force=True)
                continue
            try:
                req = TransferReq.model_validate_json(stored.request_json)
                task = TransferTask.model_validate_json(stored.task_json)
                job = TransferJob(
                    session_id=session.session_id,
                    task_id=stored.task_id,
                    req=req,
                    from_path=stored.from_path,
                    to_path=stored.to_path,
                    names=decode_transfer_names(stored.names_json),
                )
            except Exception:
                continue
            task.status = "queued"
            task.stage = None
            task.speed = 0
            with self._lock:
                self._tasks[stored.task_id] = (
                    session.session_id,
                    task,
                )
                self._journal_context[stored.task_id] = (owner, job)
                self._transfer_cancel_events.setdefault(
                    stored.task_id,
                    Event(),
                )
            self._persist_task(task, force=True)
            Thread(
                target=self._recover_transfer,
                args=(session, job),
                name=f"opsdeck-recover-{stored.task_id[:12]}",
                daemon=True,
            ).start()

    def _recover_transfer(
        self,
        session: AuthSession,
        job: TransferJob,
    ) -> None:
        required = {
            source
            for source in (
                job.req.from_info.source,
                job.req.to_info.source,
            )
            if source != "local"
        }
        deadline = time.monotonic() + 60
        while not session.is_closed and time.monotonic() < deadline:
            try:
                for source in required:
                    session.get_connection(source)
                detached = self._detached_session(
                    session,
                    list(required),
                )
                self._enqueue_transfer(
                    detached,
                    job,
                    close_session=detached is not session,
                )
                return
            except Exception:
                session.closed_event.wait(0.5)
        # Keep the journal entry incomplete. The next login can try again.

    def _enqueue_transfer(
        self,
        session: AuthSession,
        job: TransferJob,
        *,
        close_session: bool,
    ) -> None:
        with self._lock:
            if job.task_id in self._active_jobs:
                if close_session:
                    session.close()
                return
            self._active_jobs.add(job.task_id)
        try:
            self._start_workers()
            self._queue.put((session, job, close_session))
        except Exception:
            with self._lock:
                self._active_jobs.discard(job.task_id)
            if close_session:
                session.close()
            raise

    def _detached_session(
        self,
        session: AuthSession,
        server_ids: list[str],
    ) -> AuthSession:
        if not server_ids:
            return session
        if self._session_detacher is not None:
            return self._session_detacher(session, server_ids)
        return session.detached_for_transfer(server_ids)

    def _start_workers(self) -> None:
        with self._workers_lock:
            while len(self._workers) < self._worker_count:
                worker = Thread(
                    target=self._transfer_worker,
                    name=f"opsdeck-transfer-{len(self._workers) + 1}",
                    daemon=True,
                )
                self._workers.append(worker)
                worker.start()

    def _transfer_worker(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=1)
            except Empty:
                continue
            if item is None:
                return
            session, job, close_session = item
            try:
                self.run_transfer(session, job)
            finally:
                with self._lock:
                    self._active_jobs.discard(job.task_id)
                if close_session:
                    session.close()
                self._queue.task_done()

    def prepare_transfer(
        self,
        session_id: str,
        session: AuthSession,
        req: TransferReq,
    ) -> TransferJob:
        from_path = normalize_path(req.from_info.path or "")
        to_path = normalize_path(req.to_info.path or "")
        names = list(dict.fromkeys(req.from_info.files or req.from_info.paths))
        if not names:
            raise ApiError(ErrorCode.PATH_INVALID, "未选择文件")
        for name in names:
            validate_name(name)

        task = self._new_task(
            session_id,
            req.type,
            req.operation,
            names,
        )
        with self._lock:
            self._transfer_cancel_events[task.task_id] = Event()
        source: _LocalBackend | _SFTPBackend | None = None
        target: _LocalBackend | _SFTPBackend | None = None
        try:
            source = self._open_backend(req.from_info.source, session)
            target = (
                source
                if req.to_info.source == req.from_info.source
                else self._open_backend(req.to_info.source, session)
            )
            if not target.stat(to_path).is_dir:
                raise ApiError(ErrorCode.PATH_INVALID, "目标路径不是目录")

            total_bytes = 0
            for name in names:
                try:
                    total_bytes += self._measure_tree(
                        source,
                        join_path(from_path, name),
                    )
                except Exception:
                    continue
            task.total_bytes = total_bytes
            job = TransferJob(
                session_id=session_id,
                task_id=task.task_id,
                req=req,
                from_path=from_path,
                to_path=to_path,
                names=names,
            )
            with self._lock:
                self._journal_context[task.task_id] = (
                    transfer_owner_key(session.server),
                    job,
                )
            self._persist_task(task, force=True)
            return job
        except Exception:
            task.status = "failed"
            task.finished_at = datetime.now(timezone.utc)
            with self._lock:
                self._transfer_cancel_events.pop(task.task_id, None)
            raise
        finally:
            if target is not source and target is not None:
                target.close()
            if source is not None:
                source.close()

    def run_transfer(
        self,
        session: AuthSession,
        job: TransferJob,
    ) -> None:
        task = self._task_reference(job.session_id, job.task_id)
        req = job.req
        with self._lock:
            cancel_event = self._transfer_cancel_events.setdefault(
                job.task_id,
                Event(),
            )
        if cancel_event.is_set():
            self._finish_transfer_cancelled(task)
            with self._lock:
                self._transfer_cancel_events.pop(job.task_id, None)
            self._persist_task(task, force=True)
            return

        source: _LocalBackend | _SFTPBackend | None = None
        target: _LocalBackend | _SFTPBackend | None = None
        try:
            source = self._open_backend(req.from_info.source, session)
            target = (
                source
                if req.to_info.source == req.from_info.source
                else self._open_backend(req.to_info.source, session)
            )
            if not target.stat(job.to_path).is_dir:
                raise ApiError(ErrorCode.PATH_INVALID, "目标路径不是目录")

            task.status = "transferring"
            if req.type == "server_copy":
                self._run_direct_server_transfer(
                    session,
                    job,
                    source,
                    target,
                    task,
                    cancel_event,
                )
            elif req.type == "local_copy":
                self._run_local_filesystem_transfer(
                    job,
                    source,
                    target,
                    task,
                    cancel_event,
                )
            else:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "上传和下载必须使用各自的浏览器直传接口",
                )
            if task.status == "cancelled":
                self._finish_transfer_cancelled(task)
            else:
                task.status = "success"
            task.finished_at = datetime.now(timezone.utc)
            if task.total_bytes == 0 and task.status == "success":
                task.progress = 100
            elapsed = max(
                (task.finished_at - task.started_at).total_seconds(),
                0.001,
            )
            task.speed = round(task.done_bytes / elapsed, 2)
        except _TransferCancelled:
            self._finish_transfer_cancelled(task)
            elapsed = max(
                (
                    datetime.now(timezone.utc) - task.started_at
                ).total_seconds(),
                0.001,
            )
            task.speed = round(task.done_bytes / elapsed, 2)
        except Exception as exc:
            error = _file_error(exc)
            task.status = "failed"
            task.finished_at = datetime.now(timezone.utc)
            for item in task.items:
                if item.status != "success":
                    item.status = "failed"
                    item.error = item.error or error.message
        finally:
            self._persist_task(task, force=True)
            with self._lock:
                self._transfer_cancel_events.pop(job.task_id, None)
            if target is not source and target is not None:
                target.close()
            if source is not None:
                source.close()

    def _run_local_filesystem_transfer(
        self,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        task: TransferTask,
        cancel_event: Event,
    ) -> None:
        """本机文件操作直接读写同一台电脑，不涉及任何网络内容转发。"""

        failed = 0
        for index, name in enumerate(job.names):
            item = task.items[index]
            item.status = "transferring"
            try:
                self._check_transfer_cancel(cancel_event)
                self._copy_item(
                    source,
                    job.from_path,
                    target,
                    job.to_path,
                    name,
                    job.req.overwrite,
                    on_chunk=lambda written: self._advance_byte_progress(
                        task,
                        written,
                    ),
                    cancelled=cancel_event.is_set,
                )
                if job.req.operation == "move":
                    self._check_transfer_cancel(cancel_event)
                    self._remove_tree(
                        source,
                        join_path(job.from_path, name),
                    )
                item.status = "success"
            except _TransferCancelled:
                item.status = "cancelled"
                item.error = "传输已取消"
                task.status = "cancelled"
                return
            except Exception as exc:
                error = _file_error(exc)
                item.status = "failed"
                item.error = error.message
                failed += 1
            if task.total_bytes > 0:
                task.progress = round(
                    min(100.0, task.done_bytes / task.total_bytes * 100),
                    2,
                )
        if failed:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                f"{failed} 个项目未能完成",
            )

    def _run_direct_server_transfer(
        self,
        session: AuthSession,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        task: TransferTask,
        cancel_event: Event,
    ) -> None:
        """整批服务器复制只走直传；失败时绝不改用旧 SFTP 中转。"""

        req = job.req
        task.route = "direct"
        task.route_reason = None
        for item in task.items:
            item.status = "transferring"
        same_server = req.from_info.source == req.to_info.source

        source_paths = [
            join_path(job.from_path, name)
            for name in job.names
        ]
        target_paths = [
            join_path(job.to_path, name)
            for name in job.names
        ]
        source_items: dict[str, tuple[FileInfo, int]] = {}
        for name, source_path, target_path in zip(
            job.names,
            source_paths,
            target_paths,
            strict=True,
        ):
            if same_server and source_path == target_path:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "源路径和目标路径不能相同",
                )
            info = source.stat(source_path)
            if not info.is_dir and not source.is_regular_file(source_path):
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"{name} 不是普通文件或文件夹",
                )
            if (
                same_server
                and info.is_dir
                and self._path_is_within(job.to_path, source_path)
            ):
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"不能把文件夹复制到自身内部：{name}",
                )
            if target.exists(target_path) and not req.overwrite:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"目标已存在同名项目：{name}",
                )
            source_items[name] = (
                FileInfo(is_dir=info.is_dir, size=info.size),
                self._measure_tree(source, source_path),
            )

        self._check_transfer_cancel(cancel_event)

        if not same_server:
            self._direct_cross_server_batch(
                session,
                job,
                target,
                source_paths,
                source_items,
                task,
                cancel_event,
            )
        else:
            self._direct_same_server_batch(
                session,
                job,
                target,
                source_paths,
                target_paths,
                source_items,
                task,
                cancel_event,
            )

        self._check_transfer_cancel(cancel_event)
        if req.operation == "move":
            # 只有整批已经校验并发布成功，才允许删除源项目。
            for source_path in source_paths:
                self._check_transfer_cancel(cancel_event)
                self._remove_tree(source, source_path)
        for item in task.items:
            item.status = "success"
        task.stage = None
        task.total_bytes = sum(
            logical for _, logical in source_items.values()
        )
        task.done_bytes = task.total_bytes
        task.progress = 100

    def _ensure_direct_mesh(self, session: AuthSession) -> None:
        from app.services.direct_mesh import direct_mesh_service

        with session.mesh_lock:
            direct_mesh_service.ensure_session(session)

    def _require_direct_ready(
        self,
        session: AuthSession,
        source_id: str,
        target_id: str,
    ) -> None:
        readiness = self._direct_probe(session, source_id, target_id)
        if not (
            readiness.source_has_rsync
            and readiness.target_has_rsync
            and readiness.source_can_reach_target
            and readiness.credentials_ready
        ):
            # 固定服务器可能刚重连或远端 .ssh 被清理。任务真正需要
            # 直传时再幂等修复一次，随后仍必须通过严格探测。
            try:
                self._ensure_direct_mesh(session)
            except Exception:
                pass
            readiness = self._direct_probe(
                session,
                source_id,
                target_id,
            )
        if not (
            readiness.source_has_rsync
            and readiness.target_has_rsync
            and readiness.source_can_reach_target
            and readiness.credentials_ready
        ):
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "直传条件未准备好："
                + self._direct_unavailable_reason(readiness),
            )

    def _run_direct_copy(
        self,
        session: AuthSession,
        source_id: str,
        command: str,
        *,
        cancel_event: Event,
        on_progress: Callable[[int], None],
    ) -> RemoteCommandResult:
        """Retry transient rsync failures; staged files make every retry resumable."""

        max_attempts = 1 + len(self._direct_retry_delays)
        result = RemoteCommandResult(None, stderr="传输尚未开始")
        for attempt in range(max_attempts):
            self._check_transfer_cancel(cancel_event)
            result = self._direct_executor.run(
                session,
                source_id,
                command,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
            if cancel_event.is_set():
                raise _TransferCancelled
            if result.exit_code == 0:
                return result
            if (
                attempt + 1 >= max_attempts
                or not self._is_retryable_copy_result(result)
            ):
                return result
            delay = self._direct_retry_delays[attempt]
            if delay > 0 and cancel_event.wait(delay):
                raise _TransferCancelled
        return result

    @staticmethod
    def _is_retryable_copy_result(
        result: RemoteCommandResult,
    ) -> bool:
        detail = f"{result.stderr}\n{result.stdout}".casefold()
        if any(
            marker in detail
            for marker in _DIRECT_NON_RETRYABLE_DETAILS
        ):
            return False
        if result.exit_code in DIRECT_RETRYABLE_EXIT_CODES:
            if result.exit_code is not None:
                return True
            return any(
                marker in detail
                for marker in (
                    "timed out",
                    "timeout",
                    "connection reset",
                    "broken pipe",
                    "connection closed",
                    "remote end closed",
                    "connection refused",
                    "network is unreachable",
                    "未连接",
                    "通道已关闭",
                )
            )
        return False

    def _ensure_space(
        self,
        session: AuthSession,
        server_id: str,
        path: str,
        required_bytes: int,
    ) -> None:
        available = self._space_probe(session, server_id, path)
        if available is None:
            return
        safety_margin = max(
            64 * 1024 * 1024,
            int(required_bytes * 0.05),
        )
        required = required_bytes + safety_margin
        if available >= required:
            return

        def format_size(value: int) -> str:
            if value >= 1024 ** 3:
                return f"{value / (1024 ** 3):.2f} GiB"
            if value >= 1024 ** 2:
                return f"{value / (1024 ** 2):.2f} MiB"
            return f"{value} B"

        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            "目标磁盘空间不足："
            f"可用 {format_size(available)}，"
            f"本次至少需要 {format_size(required)}",
        )

    def _direct_cross_server_batch(
        self,
        session: AuthSession,
        job: TransferJob,
        target: _LocalBackend | _SFTPBackend,
        source_paths: list[str],
        source_items: dict[str, tuple[FileInfo, int]],
        task: TransferTask,
        cancel_event: Event,
    ) -> None:
        """Rsync into a hidden staging directory on the target filesystem."""

        source_id = job.req.from_info.source
        target_id = job.req.to_info.source
        self._require_direct_ready(session, source_id, target_id)
        target_server = session.get_record(target_id).server
        logical_bytes = sum(
            logical for _, logical in source_items.values()
        )
        staging = join_path(
            job.to_path,
            f".opsdeck-transfer-{job.task_id}",
        )
        backup = join_path(
            job.to_path,
            f".opsdeck-backup-{job.task_id}",
        )
        staging_created = False
        try:
            self._recover_interrupted_publish(
                target,
                job.to_path,
                job.names,
                staging,
                backup,
            )
            staged_bytes = (
                self._measure_tree(target, staging)
                if target.exists(staging)
                else 0
            )
            self._ensure_space(
                session,
                target_id,
                job.to_path,
                max(0, logical_bytes - min(logical_bytes, staged_bytes)),
            )
            staging_created = target.exists(staging)
            if not staging_created:
                target.mkdir(staging)
                staging_created = True
            task.total_bytes = logical_bytes
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "transferring"
            result = self._run_direct_copy(
                session,
                source_id,
                build_stage_copy_command(
                    source_paths,
                    staging,
                    target_host=target_server.host,
                    target_port=target_server.port,
                    target_user=target_server.user,
                ),
                cancel_event=cancel_event,
                on_progress=lambda copied: self._set_byte_progress(
                    task,
                    copied,
                ),
            )
            self._check_transfer_cancel(cancel_event)
            if result.exit_code is None or result.exit_code != 0:
                raise self._direct_command_error(
                    "跨服务器直接传输",
                    result,
                )
            self._verify_staged_items(
                target,
                staging,
                job.names,
                source_items,
            )
            self._publish_staged_items(
                target,
                job.to_path,
                job.names,
                staging,
                backup,
                overwrite=job.req.overwrite,
            )
            task.total_bytes = logical_bytes
            task.done_bytes = 0
            self._set_byte_progress(task, logical_bytes)
        finally:
            if staging_created:
                try:
                    if target.exists(staging):
                        self._remove_tree(target, staging)
                except Exception:
                    pass
            # 发布成功的备份已由 _publish_staged_items 删除；回滚失败时
            # 保留备份目录，绝不能将唯一的原始副本清掉。

    def _direct_same_server_batch(
        self,
        session: AuthSession,
        job: TransferJob,
        target: _LocalBackend | _SFTPBackend,
        source_paths: list[str],
        target_paths: list[str],
        source_items: dict[str, tuple[FileInfo, int]],
        task: TransferTask,
        cancel_event: Event,
    ) -> None:
        """同服务器复制直接在该服务器本地执行，不经过 OpsDeck 后端。"""

        del target_paths
        staging = join_path(
            job.to_path,
            f".opsdeck-transfer-{job.task_id}",
        )
        backup = join_path(
            job.to_path,
            f".opsdeck-backup-{job.task_id}",
        )
        staging_created = False
        try:
            self._recover_interrupted_publish(
                target,
                job.to_path,
                job.names,
                staging,
                backup,
            )
            logical_bytes = sum(
                logical for _, logical in source_items.values()
            )
            staged_bytes = (
                self._measure_tree(target, staging)
                if target.exists(staging)
                else 0
            )
            self._ensure_space(
                session,
                job.req.from_info.source,
                job.to_path,
                max(0, logical_bytes - min(logical_bytes, staged_bytes)),
            )
            staging_created = target.exists(staging)
            if not staging_created:
                target.mkdir(staging)
                staging_created = True
            task.stage = "transferring"
            result = self._run_direct_copy(
                session,
                job.req.from_info.source,
                build_local_stage_copy_command(
                    source_paths,
                    staging,
                ),
                cancel_event=cancel_event,
                on_progress=lambda copied: self._set_byte_progress(
                    task,
                    copied,
                ),
            )
            self._check_transfer_cancel(cancel_event)
            if result.exit_code is None or result.exit_code != 0:
                raise self._direct_command_error(
                    "同服务器直接复制",
                    result,
                )
            self._verify_staged_items(
                target,
                staging,
                job.names,
                source_items,
            )
            self._publish_staged_items(
                target,
                job.to_path,
                job.names,
                staging,
                backup,
                overwrite=job.req.overwrite,
            )
            self._set_byte_progress(task, logical_bytes)
        finally:
            if staging_created:
                try:
                    if target.exists(staging):
                        self._remove_tree(target, staging)
                except Exception:
                    pass

    def _recover_interrupted_publish(
        self,
        backend: _LocalBackend | _SFTPBackend,
        target_parent: str,
        names: list[str],
        staging: str,
        backup: str,
    ) -> None:
        """Roll an interrupted same-filesystem publish back to its staging state."""

        if not backend.exists(backup):
            return
        for name in names:
            destination = join_path(target_parent, name)
            staged = join_path(staging, name)
            saved = join_path(backup, name)
            if not backend.exists(saved):
                continue
            destination_exists = backend.exists(destination)
            staged_exists = backend.exists(staged)
            if destination_exists:
                if staged_exists:
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        f"发布恢复状态冲突：{name} 同时存在目标项和暂存项",
                    )
                backend.rename(destination, staged)
            backend.rename(saved, destination)
        remaining = backend.listdir(backup)
        if remaining:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "发布恢复后备份目录仍有未识别项目，请人工核对",
            )
        backend.rmdir(backup)

    def _verify_staged_items(
        self,
        backend: _LocalBackend | _SFTPBackend,
        staging: str,
        names: list[str],
        source_items: dict[str, tuple[FileInfo, int]],
    ) -> None:
        for name in names:
            staged = join_path(staging, name)
            if not backend.exists(staged):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"暂存目录缺少项目：{name}",
                )
            expected_info, expected_bytes = source_items[name]
            actual_is_dir = backend.is_directory(staged)
            if actual_is_dir != expected_info.is_dir:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"暂存项目类型检查失败：{name}",
                )
            actual_bytes = self._measure_tree(backend, staged)
            if actual_bytes != expected_bytes:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"暂存项目大小检查失败：{name}",
                )

    def _publish_staged_items(
        self,
        backend: _LocalBackend | _SFTPBackend,
        target_parent: str,
        names: list[str],
        staging: str,
        backup: str,
        *,
        overwrite: bool,
    ) -> None:
        destinations = [
            join_path(target_parent, name)
            for name in names
        ]
        existing = [
            destination
            for destination in destinations
            if backend.exists(destination)
        ]
        if existing and not overwrite:
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "目标已存在同名项目",
            )
        backup_created = bool(existing)
        if backup_created:
            backend.mkdir(backup)

        published: list[tuple[str, str, str, bool]] = []
        try:
            for name, destination in zip(
                names,
                destinations,
                strict=True,
            ):
                staged = join_path(staging, name)
                saved = join_path(backup, name)
                had_existing = backend.exists(destination)
                if had_existing:
                    backend.rename(destination, saved)
                try:
                    backend.rename(staged, destination)
                except Exception:
                    if had_existing and backend.exists(saved):
                        backend.rename(saved, destination)
                    raise
                published.append(
                    (staged, destination, saved, had_existing)
                )
        except Exception:
            rollback_errors: list[str] = []
            for staged, destination, saved, had_existing in reversed(
                published
            ):
                try:
                    if (
                        backend.exists(destination)
                        and not backend.exists(staged)
                    ):
                        backend.rename(destination, staged)
                    if had_existing and backend.exists(saved):
                        backend.rename(saved, destination)
                except Exception as exc:
                    rollback_errors.append(str(exc))
            if rollback_errors:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "发布目标文件失败，且原文件备份位于 "
                    f"{backup}，请人工核对",
                )
            if backup_created and backend.exists(backup):
                self._remove_tree(backend, backup)
            raise
        if backup_created and backend.exists(backup):
            self._remove_tree(backend, backup)

    def cancel_transfer(
        self,
        session_id: str,
        task_id: str,
    ) -> TransferTask:
        task = self._task_reference(session_id, task_id)
        if task.status in {"success", "failed", "cancelled"}:
            return task
        with self._lock:
            cancel_event = self._transfer_cancel_events.get(task_id)
        if cancel_event is None:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "传输任务不存在")
        cancel_event.set()
        return task

    def _finish_transfer_cancelled(self, task: TransferTask) -> None:
        task.status = "cancelled"
        task.finished_at = datetime.now(timezone.utc)
        for item in task.items:
            if item.status != "success":
                item.status = "cancelled"
                item.error = "传输已取消"

    @staticmethod
    def _check_transfer_cancel(cancel_event: Event) -> None:
        if cancel_event.is_set():
            raise _TransferCancelled

    @staticmethod
    def _path_is_within(path: str, parent: str) -> bool:
        if parent == "/":
            return path.startswith("/")
        return path == parent or path.startswith(f"{parent}/")

    @staticmethod
    def _direct_unavailable_reason(
        readiness: DirectTransferReadiness,
    ) -> str:
        if not readiness.source_has_rsync:
            return "源服务器未安装 rsync"
        if not readiness.target_has_rsync:
            return "目标服务器未安装 rsync"
        if (
            not readiness.source_can_reach_target
            or not readiness.credentials_ready
        ):
            return "源服务器无法免交互 SSH 连接目标服务器"
        return "直连条件未全部满足"

    @staticmethod
    def _direct_command_error(
        action: str,
        result: object,
    ) -> ApiError:
        exit_code = getattr(result, "exit_code", None)
        detail = (
            getattr(result, "stderr", "")
            or getattr(result, "stdout", "")
        ).strip()
        message = f"无法确认{action}结果"
        if exit_code is not None:
            message = f"{action}失败（退出码 {exit_code}）"
        if detail:
            message = f"{message}：{detail[:500]}"
        return ApiError(ErrorCode.INTERNAL_ERROR, message)

    @staticmethod
    def _remove_if_exists(
        backend: _LocalBackend | _SFTPBackend,
        path: str,
    ) -> None:
        try:
            if backend.exists(path):
                backend.remove(path)
        except Exception:
            pass

    def _measure_tree(
        self,
        backend: _LocalBackend | _SFTPBackend,
        path: str,
    ) -> int:
        info = backend.stat(path)
        if not info.is_dir:
            return info.size
        return sum(
            self._measure_tree(backend, join_path(path, name))
            for name in backend.listdir(path)
        )

    def _task_reference(self, session_id: str, task_id: str) -> TransferTask:
        with self._lock:
            stored = self._tasks.get(task_id)
        if stored is None or stored[0] != session_id:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "传输任务不存在")
        return stored[1]

    def _advance_byte_progress(
        self,
        task: TransferTask,
        written: int,
    ) -> None:
        self._set_byte_progress(task, task.done_bytes + written)

    def _set_byte_progress(
        self,
        task: TransferTask,
        copied: int,
    ) -> None:
        bounded = max(0, copied)
        if task.total_bytes > 0:
            bounded = min(bounded, task.total_bytes)
        task.done_bytes = max(task.done_bytes, bounded)
        if task.total_bytes > 0:
            task.progress = round(
                min(100.0, task.done_bytes / task.total_bytes * 100),
                2,
            )
        elapsed = max(
            (
                datetime.now(timezone.utc) - task.started_at
            ).total_seconds(),
            0.001,
        )
        task.speed = round(task.done_bytes / elapsed, 2)
        now = time.monotonic()
        with self._lock:
            last_saved = self._progress_saved_at.get(task.task_id, 0.0)
            should_save = now - last_saved >= 0.5
            if should_save:
                self._progress_saved_at[task.task_id] = now
        if should_save:
            self._persist_task(task, force=True)

    def _get_journal(self) -> TransferJournal | None:
        if self._journal is not None:
            return self._journal
        if self._journal_path is None:
            return None
        with self._lock:
            if self._journal is None:
                self._journal = TransferJournal(self._journal_path)
        return self._journal

    def _persist_task(
        self,
        task: TransferTask,
        *,
        force: bool = False,
    ) -> None:
        with self._lock:
            context = self._journal_context.get(task.task_id)
        if context is None:
            return
        owner, job = context
        if job.req.type != "server_copy":
            return
        journal = self._get_journal()
        if journal is None:
            return
        if not force:
            with self._lock:
                last_saved = self._progress_saved_at.get(
                    task.task_id,
                    0.0,
                )
                now = time.monotonic()
                if now - last_saved < 0.5:
                    return
                self._progress_saved_at[task.task_id] = now
        journal.save(
            JournaledTransfer(
                task_id=task.task_id,
                session_id=job.session_id,
                owner_key=owner,
                request_json=job.req.model_dump_json(by_alias=True),
                from_path=job.from_path,
                to_path=job.to_path,
                names_json=encode_transfer_names(job.names),
                task_json=task.model_dump_json(),
                status=task.status,
                updated_at=time.time(),
            )
        )

    def get_task(self, session_id: str, task_id: str) -> TransferTask:
        return self._task_reference(session_id, task_id)

    def _new_task(
        self,
        session_id: str,
        transfer_type: TransferType,
        operation: str,
        names: list[str],
        total_bytes: int = 0,
    ) -> TransferTask:
        task = TransferTask(
            task_id=f"task-{token_urlsafe(12)}",
            type=transfer_type,
            operation=operation,
            status="queued",
            progress=0,
            total_bytes=total_bytes,
            done_bytes=0,
            speed=0,
            items=[
                TransferItem(name=name, status="queued")
                for name in names
            ],
            started_at=datetime.now(timezone.utc),
        )
        with self._lock:
            self._tasks[task.task_id] = (session_id, task)
        return task

    def _open_backend(
        self,
        source: str,
        session: AuthSession,
    ) -> _LocalBackend | _SFTPBackend:
        if source == "local":
            return _LocalBackend(self.local_root)
        try:
            return _SFTPBackend(session.get_connection(source).open_sftp())
        except ApiError:
            raise
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise _file_error(exc) from None

    def _copy_item(
        self,
        source: _LocalBackend | _SFTPBackend,
        source_dir: str,
        target: _LocalBackend | _SFTPBackend,
        target_dir: str,
        name: str,
        overwrite: bool,
        on_chunk: Callable[[int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> int:
        source_path = join_path(source_dir, name)
        target_path = join_path(target_dir, name)
        if (
            source is target
            and (
                target_path == source_path
                or target_path.startswith(f"{source_path}/")
            )
        ):
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "不能复制或移动到自身或其子目录",
            )
        copied = self._copy_tree(
            source,
            source_path,
            target,
            target_path,
            overwrite,
            on_chunk=on_chunk,
            cancelled=cancelled,
        )
        return copied

    def _copy_tree(
        self,
        source: _LocalBackend | _SFTPBackend,
        source_path: str,
        target: _LocalBackend | _SFTPBackend,
        target_path: str,
        overwrite: bool,
        on_chunk: Callable[[int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> int:
        def check_cancelled() -> None:
            if cancelled is not None and cancelled():
                raise _TransferCancelled

        check_cancelled()
        info = source.stat(source_path)
        changed = False
        try:
            if target.exists(target_path):
                if not overwrite:
                    raise ApiError(ErrorCode.PATH_INVALID, "目标已存在")
                check_cancelled()
                self._remove_tree(target, target_path)
                changed = True

            check_cancelled()
            if info.is_dir:
                target.mkdir(target_path)
                changed = True
                copied = 0
                for name in source.listdir(source_path):
                    copied += self._copy_tree(
                        source,
                        join_path(source_path, name),
                        target,
                        join_path(target_path, name),
                        overwrite,
                        on_chunk=on_chunk,
                        cancelled=cancelled,
                    )
                check_cancelled()
                return copied

            copied = 0
            with source.open_read(source_path) as reader:
                with target.open_write(target_path) as writer:
                    changed = True
                    while True:
                        check_cancelled()
                        chunk = reader.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        check_cancelled()
                        writer.write(chunk)
                        copied += len(chunk)
                        if on_chunk is not None:
                            on_chunk(len(chunk))
            check_cancelled()
            return copied
        except _TransferCancelled:
            if changed:
                try:
                    if target.exists(target_path):
                        self._remove_tree(target, target_path)
                except Exception:
                    pass
            raise

    def _remove_tree(
        self,
        backend: _LocalBackend | _SFTPBackend,
        path: str,
    ) -> None:
        info = backend.stat(path)
        if info.is_dir:
            for name in backend.listdir(path):
                self._remove_tree(backend, join_path(path, name))
            backend.rmdir(path)
        else:
            backend.remove(path)


DEFAULT_TRANSFER_DATA_DIR = (
    Path(__file__).resolve().parents[2] / "data"
)
transfer_data_dir = Path(
    os.getenv("OPSDECK_DATA_DIR", str(DEFAULT_TRANSFER_DATA_DIR))
)
transfer_service = TransferService(
    journal_path=transfer_data_dir / "transfer_jobs.db",
    worker_count=2,
)
