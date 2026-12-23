from __future__ import annotations

import errno
import mimetypes
import os
import posixpath
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from secrets import token_urlsafe
from threading import Event, RLock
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
    build_direct_copy_command,
    build_extract_directory_command,
    build_local_stage_copy_command,
    build_pack_directory_command,
    build_pack_items_command,
)
from app.services.files import join_path, normalize_path, validate_name
from app.services.sessions import AuthSession
from app.services.transfer_capabilities import (
    probe_direct_transfer_readiness,
)
from app.services.transfer_routes import (
    DirectTransferReadiness,
    choose_transfer_mode,
)


CHUNK_SIZE = 256 * 1024
MAX_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024


class _TransferCancelled(Exception):
    pass


@dataclass(frozen=True)
class FileInfo:
    is_dir: bool
    size: int = 0


@dataclass(frozen=True)
class DownloadArtifact:
    path: Path
    filename: str
    media_type: str
    remove_after: bool = True


@dataclass(frozen=True)
class UploadJob:
    session_id: str
    task_id: str
    source: str
    target_path: str
    uploads: list[tuple[str, BinaryIO]]
    upload_paths: list[str]
    overwrite: bool


@dataclass(frozen=True)
class TransferJob:
    session_id: str
    task_id: str
    req: TransferReq
    from_path: str
    to_path: str
    names: list[str]


@dataclass
class ChunkUploadSession:
    upload_id: str
    session_id: str
    task_id: str
    source: str
    target_path: str
    relative_paths: list[str]
    sizes: list[int]
    overwrite: bool
    backend: "_LocalBackend | _SFTPBackend | None" = None
    offsets: list[int] = field(default_factory=list)
    created_files: list[bool] = field(default_factory=list)
    writers: list[BinaryIO | None] = field(default_factory=list)
    known_directories: set[str] = field(default_factory=set)
    completed: bool = False
    cancelled: bool = False
    lock: RLock = field(default_factory=RLock)


def normalize_upload_path(raw: str, fallback: str) -> str:
    """Validate a browser-supplied relative path without allowing traversal."""
    candidate = raw if raw else fallback
    if not candidate or "\x00" in candidate:
        raise ApiError(ErrorCode.PATH_INVALID, "上传路径无效")
    candidate = candidate.replace("\\", "/")
    if candidate.startswith("/"):
        raise ApiError(ErrorCode.PATH_INVALID, "上传路径必须是相对路径")
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ApiError(ErrorCode.PATH_INVALID, "上传路径无效")
    if (
        len(parts[0]) == 2
        and parts[0][0].isalpha()
        and parts[0][1] == ":"
    ):
        raise ApiError(ErrorCode.PATH_INVALID, "上传路径必须是相对路径")
    for part in parts:
        validate_name(part)
    return "/".join(parts)


def join_relative(base: str, relative_path: str) -> str:
    if base == "/":
        return f"/{relative_path}"
    return f"{base.rstrip('/')}/{relative_path}"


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
    ) -> None:
        self.local_root = local_root
        self._tasks: dict[str, tuple[str, TransferTask]] = {}
        self._uploads: dict[str, ChunkUploadSession] = {}
        self._transfer_cancel_events: dict[str, Event] = {}
        self._lock = RLock()
        self._direct_probe = (
            direct_probe or probe_direct_transfer_readiness
        )
        self._direct_executor = (
            direct_executor or DirectRsyncExecutor()
        )

    def create(
        self,
        session_id: str,
        session: AuthSession,
        req: TransferReq,
    ) -> str:
        job = self.prepare_transfer(session_id, session, req)
        self.run_transfer(session, job)
        return job.task_id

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
            return TransferJob(
                session_id=session_id,
                task_id=task.task_id,
                req=req,
                from_path=from_path,
                to_path=to_path,
                names=names,
            )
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

        if (
            not same_server
            and len(job.names) == 1
            and not source_items[job.names[0]][0].is_dir
        ):
            copied = self._direct_single_file(
                session,
                job,
                source,
                target,
                source_paths[0],
                target_paths[0],
                task,
                cancel_event,
            )
            self._set_byte_progress(task, copied)
        elif not same_server:
            self._direct_archive_batch(
                session,
                job,
                source,
                target,
                source_paths,
                target_paths,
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

    def _direct_single_file(
        self,
        session: AuthSession,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        source_path: str,
        target_path: str,
        task: TransferTask,
        cancel_event: Event,
    ) -> int:
        source_id = job.req.from_info.source
        target_id = job.req.to_info.source
        self._require_direct_ready(session, source_id, target_id)
        target_server = session.get_record(target_id).server
        source_info = source.stat(source_path)
        command = build_direct_copy_command(
            source_path,
            target_path,
            target_server.host,
            target_server.port,
            target_server.user,
            overwrite=job.req.overwrite,
        )
        task.stage = "transferring"
        result = self._direct_executor.run(
            session,
            source_id,
            command,
            cancel_event=cancel_event,
            on_progress=lambda copied: self._set_byte_progress(
                task,
                copied,
            ),
        )
        self._check_transfer_cancel(cancel_event)
        if result.exit_code is None or result.exit_code != 0:
            raise self._direct_command_error("直接传输", result)
        copied = target.stat(target_path)
        if (
            not target.is_regular_file(target_path)
            or copied.size != source_info.size
        ):
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "直接传输完成，但目标文件检查失败",
            )
        return copied.size

    def _direct_archive_batch(
        self,
        session: AuthSession,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        source_paths: list[str],
        target_paths: list[str],
        source_items: dict[str, tuple[FileInfo, int]],
        task: TransferTask,
        cancel_event: Event,
    ) -> None:
        """跨服务器时把整批项目打成一个包，只进行一次 source→target 传输。"""

        source_id = job.req.from_info.source
        target_id = job.req.to_info.source
        self._require_direct_ready(session, source_id, target_id)
        target_server = session.get_record(target_id).server
        logical_bytes = sum(
            logical for _, logical in source_items.values()
        )
        archive_name = f"opsdeck-transfer-{job.task_id}.tar.gz"
        source_archive = f"/tmp/{archive_name}"
        target_archive = f"/tmp/{archive_name}"
        staging = join_path(
            job.to_path,
            f".opsdeck-transfer-{job.task_id}",
        )
        backup = join_path(
            job.to_path,
            f".opsdeck-backup-{job.task_id}",
        )
        source_archive_created = False
        target_archive_created = False
        staging_created = False
        try:
            if (
                source.exists(source_archive)
                or target.exists(target_archive)
                or target.exists(staging)
                or target.exists(backup)
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "批量传输的临时路径已存在",
                )
            source_archive_created = True
            target_archive_created = True
            task.total_bytes = logical_bytes
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "packing"
            packed = self._direct_executor.run(
                session,
                source_id,
                build_pack_items_command(
                    job.from_path,
                    job.names,
                    source_archive,
                    progress=True,
                ),
                cancel_event=cancel_event,
                on_progress=lambda processed: self._set_byte_progress(
                    task,
                    processed,
                ),
                progress_kind="pack",
            )
            self._check_transfer_cancel(cancel_event)
            if packed.exit_code is None or packed.exit_code != 0:
                raise self._direct_command_error(
                    "源服务器打包",
                    packed,
                )
            self._set_byte_progress(task, logical_bytes)
            archive_info = source.stat(source_archive)
            if (
                not source.is_regular_file(source_archive)
                or archive_info.size <= 0
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "源服务器打包完成，但压缩包检查失败",
                )

            task.total_bytes = archive_info.size
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "transferring"
            transferred = self._direct_executor.run(
                session,
                source_id,
                build_direct_copy_command(
                    source_archive,
                    target_archive,
                    target_server.host,
                    target_server.port,
                    target_server.user,
                ),
                cancel_event=cancel_event,
                on_progress=lambda copied: self._set_byte_progress(
                    task,
                    copied,
                ),
            )
            self._check_transfer_cancel(cancel_event)
            if (
                transferred.exit_code is None
                or transferred.exit_code != 0
            ):
                raise self._direct_command_error(
                    "批量直接传输",
                    transferred,
                )
            copied_archive = target.stat(target_archive)
            if (
                not target.is_regular_file(target_archive)
                or copied_archive.size != archive_info.size
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "直接传输完成，但目标压缩包检查失败",
                )

            task.total_bytes = logical_bytes
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "unpacking"
            target.mkdir(staging)
            staging_created = True
            extracted = self._direct_executor.run(
                session,
                target_id,
                build_extract_directory_command(
                    target_archive,
                    staging,
                    progress=True,
                ),
                cancel_event=cancel_event,
                on_progress=lambda processed: self._set_byte_progress(
                    task,
                    processed,
                ),
                progress_kind="unpack",
            )
            self._check_transfer_cancel(cancel_event)
            if extracted.exit_code is None or extracted.exit_code != 0:
                raise self._direct_command_error(
                    "目标服务器解压",
                    extracted,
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
            if source_archive_created:
                self._remove_if_exists(source, source_archive)
            if target_archive_created:
                self._remove_if_exists(target, target_archive)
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
            if target.exists(staging) or target.exists(backup):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "同服务器传输的临时路径已存在",
                )
            target.mkdir(staging)
            staging_created = True
            task.stage = "transferring"
            result = self._direct_executor.run(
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
        finally:
            if staging_created:
                try:
                    if target.exists(staging):
                        self._remove_tree(target, staging)
                except Exception:
                    pass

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
    def _use_relay(task: TransferTask, reason: str) -> None:
        task.route = "relay"
        task.route_reason = reason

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

    def _try_direct_copy(
        self,
        session: AuthSession,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        name: str,
        task: TransferTask,
        cancel_event: Event,
    ) -> int | None:
        req = job.req
        if req.type != "server_copy":
            self._use_relay(task, "此传输类型暂不使用直连")
            return None
        if req.operation != "copy":
            self._use_relay(task, "移动操作仍使用中转")
            return None
        if len(job.names) != 1:
            self._use_relay(task, "一次选择多个文件时仍使用中转")
            return None
        if req.from_info.source == req.to_info.source:
            self._use_relay(task, "同一台服务器内的复制使用中转")
            return None

        source_path = join_path(job.from_path, name)
        source_info = source.stat(source_path)
        target_path = join_path(job.to_path, name)
        source_is_file = source.is_regular_file(source_path)
        source_is_directory = (
            False if source_is_file else source.is_directory(source_path)
        )
        if not source_is_file and not source_is_directory:
            self._use_relay(task, "源项目不是普通文件或文件夹")
            return None
        if target.exists(target_path):
            self._use_relay(task, "目标已存在同名文件")
            return None

        self._check_transfer_cancel(cancel_event)
        readiness = self._direct_probe(
            session,
            req.from_info.source,
            req.to_info.source,
        )
        self._check_transfer_cancel(cancel_event)
        if (
            choose_transfer_mode(req.type, req.operation, readiness)
            != "direct"
        ):
            self._use_relay(
                task,
                self._direct_unavailable_reason(readiness),
            )
            return None

        target_server = session.get_record(req.to_info.source).server
        if source_is_directory:
            return self._try_direct_archive_directory(
                session,
                job,
                source,
                target,
                source_path,
                target_path,
                target_server.host,
                target_server.port,
                target_server.user,
                task,
                cancel_event,
            )

        try:
            command = build_direct_copy_command(
                source_path,
                target_path,
                target_server.host,
                target_server.port,
                target_server.user,
            )
        except ValueError:
            self._use_relay(task, "路径或连接参数无法用于直连")
            return None

        task.route = "direct"
        task.route_reason = None
        task.stage = "transferring"
        result = self._direct_executor.run(
            session,
            req.from_info.source,
            command,
            cancel_event=cancel_event,
            on_progress=lambda copied: self._set_byte_progress(
                task,
                copied,
            ),
        )
        self._check_transfer_cancel(cancel_event)
        if result.exit_code is None or result.exit_code != 0:
            raise self._direct_command_error("直接传输", result)

        copied = target.stat(target_path)
        if (
            not target.is_regular_file(target_path)
            or copied.size != source_info.size
        ):
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "直接传输完成，但目标文件检查失败",
            )
        task.stage = None
        return copied.size

    def _try_direct_archive_directory(
        self,
        session: AuthSession,
        job: TransferJob,
        source: _LocalBackend | _SFTPBackend,
        target: _LocalBackend | _SFTPBackend,
        source_path: str,
        target_path: str,
        target_host: str,
        target_port: int,
        target_user: str,
        task: TransferTask,
        cancel_event: Event,
    ) -> int:
        logical_bytes = task.total_bytes
        source_parent = posixpath.dirname(source_path)
        source_name = posixpath.basename(source_path)
        target_parent = posixpath.dirname(target_path)
        target_name = posixpath.basename(target_path)
        archive_name = f"opsdeck-transfer-{job.task_id}.tar.gz"
        source_archive = f"/tmp/{archive_name}"
        target_archive = f"/tmp/{archive_name}"
        staging_directory = join_path(
            target_parent,
            f".opsdeck-transfer-{job.task_id}",
        )
        staged_path = join_path(staging_directory, target_name)
        source_archive_created = False
        target_archive_created = False
        staging_created = False

        try:
            if (
                source.exists(source_archive)
                or target.exists(target_archive)
                or target.exists(staging_directory)
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "目录传输的临时路径已存在",
                )

            source_archive_created = True
            target_archive_created = True
            task.route = "direct"
            task.route_reason = None
            task.stage = "packing"
            task.total_bytes = logical_bytes
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            packed = self._direct_executor.run(
                session,
                job.req.from_info.source,
                build_pack_directory_command(
                    source_parent,
                    source_name,
                    source_archive,
                    progress=True,
                ),
                cancel_event=cancel_event,
                on_progress=lambda processed: self._set_byte_progress(
                    task,
                    processed,
                ),
                progress_kind="pack",
            )
            self._check_transfer_cancel(cancel_event)
            if packed.exit_code is None or packed.exit_code != 0:
                raise self._direct_command_error(
                    "源服务器打包",
                    packed,
                )
            self._set_byte_progress(task, logical_bytes)

            archive_info = source.stat(source_archive)
            if (
                not source.is_regular_file(source_archive)
                or archive_info.size <= 0
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "源服务器打包完成，但压缩包检查失败",
                )

            task.total_bytes = archive_info.size
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "transferring"
            transferred = self._direct_executor.run(
                session,
                job.req.from_info.source,
                build_direct_copy_command(
                    source_archive,
                    target_archive,
                    target_host,
                    target_port,
                    target_user,
                ),
                cancel_event=cancel_event,
                on_progress=lambda copied: self._set_byte_progress(
                    task,
                    copied,
                ),
            )
            self._check_transfer_cancel(cancel_event)
            if (
                transferred.exit_code is None
                or transferred.exit_code != 0
            ):
                raise self._direct_command_error(
                    "直接传输",
                    transferred,
                )

            copied_archive = target.stat(target_archive)
            if (
                not target.is_regular_file(target_archive)
                or copied_archive.size != archive_info.size
            ):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "直接传输完成，但目标压缩包检查失败",
                )

            task.total_bytes = logical_bytes
            task.done_bytes = 0
            task.progress = 0
            task.speed = 0
            task.stage = "unpacking"
            target.mkdir(staging_directory)
            staging_created = True
            extracted = self._direct_executor.run(
                session,
                job.req.to_info.source,
                build_extract_directory_command(
                    target_archive,
                    staging_directory,
                    progress=True,
                ),
                cancel_event=cancel_event,
                on_progress=lambda processed: self._set_byte_progress(
                    task,
                    processed,
                ),
                progress_kind="unpack",
            )
            self._check_transfer_cancel(cancel_event)
            if extracted.exit_code is None or extracted.exit_code != 0:
                raise self._direct_command_error(
                    "目标服务器解压",
                    extracted,
                )

            if not target.is_directory(staged_path):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "目标服务器解压完成，但目标文件夹检查失败",
                )
            extracted_bytes = self._measure_tree(target, staged_path)
            if extracted_bytes != logical_bytes:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "目标服务器解压完成，但目标文件夹大小检查失败",
                )
            if target.exists(target_path):
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    "目标已存在同名项目，无法完成目录替换",
                )
            target.rename(staged_path, target_path)

            task.done_bytes = 0
            task.total_bytes = logical_bytes
            self._set_byte_progress(task, logical_bytes)
            task.stage = None
            return logical_bytes
        finally:
            if source_archive_created:
                self._remove_if_exists(source, source_archive)
            if target_archive_created:
                self._remove_if_exists(target, target_archive)
            if staging_created:
                try:
                    if target.exists(staging_directory):
                        self._remove_tree(target, staging_directory)
                except Exception:
                    pass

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

    def prepare_upload(
        self,
        session_id: str,
        source: str,
        path: str,
        uploads: list[tuple[str, BinaryIO]],
        overwrite: bool = False,
        relative_paths: list[str] | None = None,
        sizes: list[int | None] | None = None,
    ) -> UploadJob:
        target_path = normalize_path(path)
        if not uploads:
            raise ApiError(ErrorCode.PATH_INVALID, "未选择上传文件")
        raw_paths = (
            relative_paths
            if relative_paths is not None
            else [Path(filename).name for filename, _ in uploads]
        )
        if len(raw_paths) != len(uploads):
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "上传路径数量与文件数量不一致",
            )
        upload_paths = [
            normalize_upload_path(
                raw_path,
                Path(filename).name,
            )
            for raw_path, (filename, _) in zip(
                raw_paths,
                uploads,
                strict=True,
            )
        ]
        if sizes is not None and len(sizes) != len(uploads):
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "上传大小数量与文件数量不一致",
            )
        upload_sizes = []
        for index, (_, stream) in enumerate(uploads):
            size = sizes[index] if sizes is not None else None
            upload_sizes.append(
                size
                if size is not None and size >= 0
                else self._stream_size(stream)
            )

        task = self._new_task(
            session_id,
            "upload",
            "copy",
            upload_paths,
            total_bytes=sum(upload_sizes),
        )
        return UploadJob(
            session_id=session_id,
            task_id=task.task_id,
            source=source,
            target_path=target_path,
            uploads=uploads,
            upload_paths=upload_paths,
            overwrite=overwrite,
        )

    def upload(
        self,
        session_id: str,
        session: AuthSession,
        source: str,
        path: str,
        uploads: list[tuple[str, BinaryIO]],
        overwrite: bool = False,
        relative_paths: list[str] | None = None,
        sizes: list[int | None] | None = None,
    ) -> str:
        job = self.prepare_upload(
            session_id,
            source,
            path,
            uploads,
            overwrite,
            relative_paths=relative_paths,
            sizes=sizes,
        )
        self.run_upload(session, job)
        return job.task_id

    def run_upload(self, session: AuthSession, job: UploadJob) -> None:
        task = self._task_reference(job.session_id, job.task_id)
        backend: _LocalBackend | _SFTPBackend | None = None
        try:
            backend = self._open_backend(job.source, session)
            if not backend.stat(job.target_path).is_dir:
                raise ApiError(ErrorCode.PATH_INVALID, "目标路径不是目录")

            task.status = "transferring"
            failed = 0
            known_directories = {"/", job.target_path}
            for index, ((_, stream), relative_path) in enumerate(
                zip(job.uploads, job.upload_paths, strict=True)
            ):
                item = task.items[index]
                item.status = "transferring"
                target = join_relative(job.target_path, relative_path)
                try:
                    self._ensure_directory(
                        backend,
                        posixpath.dirname(target) or "/",
                        known_directories,
                    )
                    if backend.exists(target):
                        if not job.overwrite:
                            raise ApiError(
                                ErrorCode.PATH_INVALID,
                                "目标文件已存在",
                            )
                        self._remove_tree(backend, target)
                    self._write_stream(
                        stream,
                        backend,
                        target,
                        on_chunk=lambda written: self._advance_byte_progress(
                            task,
                            written,
                        ),
                    )
                    item.status = "success"
                except Exception as exc:
                    error = _file_error(exc)
                    item.status = "failed"
                    item.error = error.message
                    failed += 1

            task.status = "failed" if failed else "success"
            task.finished_at = datetime.now(timezone.utc)
            if task.total_bytes > 0:
                task.progress = round(
                    min(100.0, task.done_bytes / task.total_bytes * 100),
                    2,
                )
            elif task.status == "success":
                task.progress = 100
            elapsed = max(
                (task.finished_at - task.started_at).total_seconds(),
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
            if backend is not None:
                backend.close()

    def prepare_chunked_upload(
        self,
        session_id: str,
        session: AuthSession,
        source: str,
        path: str,
        files: list[tuple[str, int]],
        overwrite: bool = False,
    ) -> tuple[str, str, int]:
        target_path = normalize_path(path)
        if not files:
            raise ApiError(ErrorCode.PATH_INVALID, "未选择上传文件")

        relative_paths: list[str] = []
        sizes: list[int] = []
        seen: set[str] = set()
        for relative_path, size in files:
            if size < 0:
                raise ApiError(ErrorCode.PATH_INVALID, "上传文件大小无效")
            normalized = normalize_upload_path(
                relative_path,
                Path(relative_path).name,
            )
            if normalized in seen:
                raise ApiError(ErrorCode.PATH_INVALID, "上传文件路径重复")
            seen.add(normalized)
            relative_paths.append(normalized)
            sizes.append(size)

        backend = self._open_backend(source, session)
        try:
            if not backend.stat(target_path).is_dir:
                raise ApiError(ErrorCode.PATH_INVALID, "目标路径不是目录")
        except Exception:
            backend.close()
            raise

        total_bytes = sum(sizes)
        task = self._new_task(
            session_id,
            "upload",
            "copy",
            relative_paths,
            total_bytes=total_bytes,
        )
        task.status = "transferring"
        upload_id = f"upload-{token_urlsafe(18)}"
        upload = ChunkUploadSession(
            upload_id=upload_id,
            session_id=session_id,
            task_id=task.task_id,
            source=source,
            target_path=target_path,
            relative_paths=relative_paths,
            sizes=sizes,
            overwrite=overwrite,
            backend=backend,
            offsets=[0 for _ in sizes],
            created_files=[False for _ in sizes],
            writers=[None for _ in sizes],
            known_directories={"/", target_path},
        )
        with self._lock:
            self._uploads[upload_id] = upload
            self._trim_completed_uploads()
        return upload_id, task.task_id, total_bytes

    def write_upload_chunk(
        self,
        upload_id: str,
        session_id: str,
        file_index: int,
        offset: int,
        data: bytes,
        session: AuthSession,
    ) -> TransferTask:
        with self._lock:
            upload = self._uploads.get(upload_id)
        if upload is None or upload.session_id != session_id:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "上传任务不存在")

        with upload.lock:
            task = self._task_reference(session_id, upload.task_id)
            if upload.completed:
                return task
            if upload.cancelled:
                raise ApiError(ErrorCode.TASK_CANCELLED, "上传已取消")
            if file_index < 0 or file_index >= len(upload.sizes):
                raise ApiError(ErrorCode.PATH_INVALID, "上传文件索引无效")
            if len(data) > MAX_UPLOAD_CHUNK_BYTES:
                raise ApiError(ErrorCode.PATH_INVALID, "上传分块过大")

            file_size = upload.sizes[file_index]
            next_offset = upload.offsets[file_index]
            end_offset = offset + len(data)
            if offset < 0 or end_offset > file_size:
                raise ApiError(ErrorCode.PATH_INVALID, "上传分块范围无效")
            if offset < next_offset:
                if end_offset <= next_offset:
                    return task
                raise ApiError(ErrorCode.PATH_INVALID, "上传分块范围重叠")
            if offset != next_offset:
                raise ApiError(ErrorCode.PATH_INVALID, "上传分块不连续")
            if file_size > 0 and not data:
                raise ApiError(ErrorCode.PATH_INVALID, "上传分块不能为空")

            backend = upload.backend or self._open_backend(
                upload.source,
                session,
            )
            upload.backend = backend
            target = join_relative(
                upload.target_path,
                upload.relative_paths[file_index],
            )
            writer = upload.writers[file_index]
            try:
                if writer is None:
                    if not upload.created_files[file_index]:
                        self._ensure_directory(
                            backend,
                            posixpath.dirname(target) or "/",
                            upload.known_directories,
                        )
                        if backend.exists(target):
                            if not upload.overwrite:
                                raise ApiError(
                                    ErrorCode.PATH_INVALID,
                                    "目标文件已存在",
                                )
                            self._remove_tree(backend, target)
                    writer = backend.open_write_at(target, offset)
                    upload.writers[file_index] = writer
                    upload.created_files[file_index] = True
                else:
                    writer.seek(offset)
                self._write_bytes(writer, data)
                self._flush_writer(writer)
            except Exception as exc:
                error = _file_error(exc)
                self._reset_upload_backend(upload, session)
                raise error from None

            upload.offsets[file_index] = end_offset
            task.items[file_index].status = "transferring"
            self._advance_byte_progress(task, len(data))

            if end_offset == file_size:
                task.items[file_index].status = "success"
                self._close_upload_writer(upload, file_index)
            if all(upload.created_files) and all(
                current == expected
                for current, expected in zip(
                    upload.offsets,
                    upload.sizes,
                    strict=True,
                )
            ):
                task.status = "success"
                task.finished_at = datetime.now(timezone.utc)
                if task.total_bytes == 0:
                    task.progress = 100
                upload.completed = True
                self._close_upload_writers(upload)
                if upload.backend is not None:
                    upload.backend.close()
                    upload.backend = None
            return task

    def cancel_upload(
        self,
        upload_id: str,
        session_id: str,
        session: AuthSession,
    ) -> TransferTask:
        with self._lock:
            upload = self._uploads.get(upload_id)
        if upload is None or upload.session_id != session_id:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "上传任务不存在")

        with upload.lock:
            task = self._task_reference(session_id, upload.task_id)
            if upload.completed or upload.cancelled:
                return task

            self._close_upload_writers(upload)
            backend = upload.backend
            if backend is None:
                try:
                    backend = self._open_backend(upload.source, session)
                except Exception:
                    backend = None
            if backend is not None:
                for file_index, created in enumerate(
                    upload.created_files
                ):
                    if not created:
                        continue
                    target = join_relative(
                        upload.target_path,
                        upload.relative_paths[file_index],
                    )
                    try:
                        if backend.exists(target):
                            self._remove_tree(backend, target)
                    except Exception:
                        pass
                try:
                    backend.close()
                except Exception:
                    pass
            upload.backend = None
            upload.cancelled = True
            task.status = "cancelled"
            task.finished_at = datetime.now(timezone.utc)
            for item in task.items:
                item.status = "cancelled"
                item.error = "上传已取消"
            return task

    def _close_upload_writer(
        self,
        upload: ChunkUploadSession,
        file_index: int,
    ) -> None:
        writer = upload.writers[file_index]
        upload.writers[file_index] = None
        if writer is None:
            return
        try:
            writer.close()
        except Exception:
            pass

    def _close_upload_writers(self, upload: ChunkUploadSession) -> None:
        for index in range(len(upload.writers)):
            self._close_upload_writer(upload, index)

    def _reset_upload_backend(
        self,
        upload: ChunkUploadSession,
        session: AuthSession,
    ) -> None:
        self._close_upload_writers(upload)
        if upload.backend is not None:
            try:
                upload.backend.close()
            except Exception:
                pass
            upload.backend = None
        try:
            upload.backend = self._open_backend(upload.source, session)
        except Exception:
            upload.backend = None

    def _write_bytes(self, writer: BinaryIO, data: bytes) -> None:
        if not data:
            return
        written = writer.write(data)
        if written is None or written == len(data):
            return
        position = written
        while position < len(data):
            count = writer.write(data[position:])
            if count is None or count <= 0:
                raise OSError("failed to write upload chunk")
            position += count

    def _flush_writer(self, writer: BinaryIO) -> None:
        writer.flush()
        sftp = getattr(writer, "sftp", None)
        if (
            not getattr(writer, "pipelined", False)
            or sftp is None
            or not hasattr(sftp, "_finish_responses")
        ):
            return
        sftp._finish_responses(writer)
        check_exception = getattr(writer, "_check_exception", None)
        if check_exception is not None:
            check_exception()

    def _trim_completed_uploads(self) -> None:
        if len(self._uploads) <= 100:
            return
        for upload_id, upload in list(self._uploads.items()):
            if len(self._uploads) <= 100:
                break
            if not upload.completed and not upload.cancelled:
                continue
            self._uploads.pop(upload_id, None)
            if upload.backend is not None:
                upload.backend.close()

    def _task_reference(self, session_id: str, task_id: str) -> TransferTask:
        with self._lock:
            stored = self._tasks.get(task_id)
        if stored is None or stored[0] != session_id:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "传输任务不存在")
        return stored[1]

    def _stream_size(self, stream: BinaryIO) -> int:
        position = stream.tell()
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(position)
        return max(0, size)

    def _advance_byte_progress(
        self,
        task: TransferTask,
        written: int,
    ) -> None:
        self._set_byte_progress(task, task.done_bytes + written)

    @staticmethod
    def _set_byte_progress(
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

    def _ensure_directory(
        self,
        backend: _LocalBackend | _SFTPBackend,
        path: str,
        known: set[str],
    ) -> None:
        if path in known:
            return
        parent = posixpath.dirname(path) or "/"
        self._ensure_directory(backend, parent, known)
        if backend.exists(path):
            if not backend.stat(path).is_dir:
                raise ApiError(ErrorCode.PATH_INVALID, "目标路径不是目录")
        else:
            backend.mkdir(path)
        known.add(path)

    def get_task(self, session_id: str, task_id: str) -> TransferTask:
        with self._lock:
            stored = self._tasks.get(task_id)
        if stored is None or stored[0] != session_id:
            raise ApiError(ErrorCode.PATH_NOT_FOUND, "传输任务不存在")
        return stored[1]

    def prepare_download(
        self,
        session: AuthSession,
        source: str,
        path: str,
        names: list[str],
    ) -> DownloadArtifact:
        base = normalize_path(path)
        names = list(dict.fromkeys(names))
        if not names:
            raise ApiError(ErrorCode.PATH_INVALID, "未选择下载文件")
        for name in names:
            validate_name(name)

        backend = self._open_backend(source, session)
        try:
            source_paths = [join_path(base, name) for name in names]
            infos = [backend.stat(item) for item in source_paths]
            if len(names) == 1 and not infos[0].is_dir:
                suffix = Path(names[0]).suffix
                handle = tempfile.NamedTemporaryFile(
                    prefix="opsdeck-download-",
                    suffix=suffix,
                    delete=False,
                )
                with handle:
                    with backend.open_read(source_paths[0]) as stream:
                        shutil.copyfileobj(stream, handle, CHUNK_SIZE)
                media_type = (
                    mimetypes.guess_type(names[0])[0]
                    or "application/octet-stream"
                )
                return DownloadArtifact(
                    Path(handle.name),
                    names[0],
                    media_type,
                )

            archive_name = (
                f"{names[0]}.zip"
                if len(names) == 1
                else "opsdeck-files.zip"
            )
            handle = tempfile.NamedTemporaryFile(
                prefix="opsdeck-download-",
                suffix=".zip",
                delete=False,
            )
            handle.close()
            with zipfile.ZipFile(handle.name, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, source_path, info in zip(
                    names,
                    source_paths,
                    infos,
                    strict=True,
                ):
                    self._write_to_archive(
                        backend,
                        source_path,
                        name,
                        info,
                        archive,
                    )
            return DownloadArtifact(
                Path(handle.name),
                archive_name,
                "application/zip",
            )
        finally:
            backend.close()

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

    def _write_stream(
        self,
        source: BinaryIO,
        target_backend: _LocalBackend | _SFTPBackend,
        target_path: str,
        on_chunk: Callable[[int], None] | None = None,
    ) -> int:
        written = 0
        with target_backend.open_write(target_path) as writer:
            while chunk := source.read(CHUNK_SIZE):
                writer.write(chunk)
                written += len(chunk)
                if on_chunk is not None:
                    on_chunk(len(chunk))
        return written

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

    def _write_to_archive(
        self,
        backend: _LocalBackend | _SFTPBackend,
        source_path: str,
        archive_path: str,
        info: FileInfo,
        archive: zipfile.ZipFile,
    ) -> None:
        if info.is_dir:
            archive.writestr(f"{archive_path.rstrip('/')}/", b"")
            for name in backend.listdir(source_path):
                child_path = join_path(source_path, name)
                self._write_to_archive(
                    backend,
                    child_path,
                    f"{archive_path.rstrip('/')}/{name}",
                    backend.stat(child_path),
                    archive,
                )
            return

        with backend.open_read(source_path) as reader:
            with archive.open(archive_path, "w") as writer:
                shutil.copyfileobj(reader, writer, CHUNK_SIZE)


transfer_service = TransferService()
