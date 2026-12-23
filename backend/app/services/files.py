from __future__ import annotations

import errno
import json
import os
import posixpath
import shutil
import stat
import tempfile
import time
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator

import paramiko

from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    CompressResp,
    DeleteResp,
    Entry,
    ExtractResp,
    FailedItem,
    ListResp,
    MkdirResp,
    RenameResp,
    RestoreResp,
    TrashEntry,
    TrashClearResp,
    TrashListResp,
    TrashResp,
)
from app.services.sessions import AuthSession
from app.services.remote_archives import run_remote_archive


ARCHIVE_CHUNK_SIZE = 256 * 1024
ArchiveProgressCallback = Callable[[str, int, int], None]
ArchiveCancelCheck = Callable[[], bool]


class ArchiveOperationCancelled(Exception):
    def __init__(self, output_path: str) -> None:
        self.output_path = output_path
        super().__init__("归档任务已停止")


@dataclass(frozen=True)
class _LocalZipEntry:
    path: Path
    archive_name: str
    is_dir: bool
    size: int


@dataclass(frozen=True)
class _RemoteZipEntry:
    path: str
    archive_name: str
    is_dir: bool
    size: int
    mode: int
    mtime: float | None


class _RemoteZipReader:
    """Give ZipFile reliable absolute seeks over an SFTP file handle."""

    def __init__(self, handle: paramiko.SFTPFile, size: int) -> None:
        self._handle = handle
        self._size = max(0, int(size))
        self._position = 0

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        self._position += len(data)
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 2:
            target = self._size + offset
        elif whence == 1:
            target = self._position + offset
        else:
            target = offset
        target = max(0, min(self._size, target))
        self._handle.seek(target, 0)
        self._position = target
        return target

    def tell(self) -> int:
        return self._position

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True


def normalize_path(path: str) -> str:
    if not path or not path.startswith("/") or "\x00" in path:
        raise ApiError(ErrorCode.PATH_INVALID)
    if ".." in PurePosixPath(path).parts:
        raise ApiError(ErrorCode.PATH_INVALID)
    normalized = posixpath.normpath("/" + path.lstrip("/"))
    return "/" if normalized == "." else normalized.rstrip("/") or "/"


def validate_name(name: str) -> None:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ApiError(ErrorCode.PATH_INVALID)


def join_path(base: str, name: str) -> str:
    validate_name(name)
    return f"/{name}" if base == "/" else f"{base}/{name}"


class FileService:
    def __init__(self, local_root: Path | None = None) -> None:
        self.local_root = local_root

    def list(
        self,
        source: str,
        path: str,
        session: AuthSession | None,
    ) -> ListResp:
        normalized = normalize_path(path)
        if source == "local":
            entries = self._list_local(normalized)
            hidden = self._local_trash_exposed_path()
            if hidden:
                entries = [
                    entry
                    for entry in entries
                    if join_path(normalized, entry.name) != hidden
                ]
        else:
            with self._remote(source, session) as sftp:
                try:
                    attributes = sftp.listdir_attr(normalized)
                    trash_parent = posixpath.dirname(
                        self._remote_trash_root(sftp),
                    )
                    if normalize_path(trash_parent) == normalized:
                        attributes = [
                            attribute
                            for attribute in attributes
                            if attribute.filename != ".opsdeck-trash"
                        ]
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None
            entries = [
                self._entry_from_attributes(attribute.filename, attribute)
                for attribute in attributes
            ]

        entries.sort(key=lambda entry: (entry.type != "dir", entry.name.casefold()))
        return ListResp(path=normalized, entries=entries)

    def mkdir(
        self,
        source: str,
        path: str,
        name: str,
        session: AuthSession | None,
    ) -> MkdirResp:
        base = normalize_path(path)
        target = join_path(base, name)
        if source == "local":
            try:
                self._local_path(target).mkdir()
            except FileExistsError:
                raise ApiError(ErrorCode.PATH_INVALID, "目录已存在") from None
            except OSError as exc:
                raise self._operation_error(exc) from None
        else:
            with self._remote(source, session) as sftp:
                try:
                    sftp.mkdir(target)
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None
        return MkdirResp(path=target)

    def delete(
        self,
        source: str,
        path: str,
        names: list[str],
        session: AuthSession | None,
        recursive: bool = False,
    ) -> DeleteResp:
        base = normalize_path(path)
        deleted: list[str] = []
        failed: list[FailedItem] = []

        remote = None if source == "local" else self._remote_client(source, session)
        try:
            for name in dict.fromkeys(names):
                try:
                    target = join_path(base, name)
                    if remote is None:
                        self._delete_local(target, recursive)
                    else:
                        self._delete_remote(remote, target, recursive)
                    deleted.append(name)
                except ApiError as exc:
                    failed.append(FailedItem(name=name, error=exc.message))
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    error = self._remote_operation_error(exc)
                    failed.append(FailedItem(name=name, error=error.message))
        finally:
            if remote is not None:
                remote.close()

        return DeleteResp(deleted=deleted, failed=failed)

    def rename(
        self,
        source: str,
        path: str,
        name: str,
        new_name: str,
        session: AuthSession | None,
    ) -> RenameResp:
        old_path = join_path(normalize_path(path), name)
        new_path = join_path(normalize_path(path), new_name)
        if old_path == new_path:
            raise ApiError(ErrorCode.PATH_INVALID, "新名称不能与原名称相同")
        if source == "local":
            old_target = self._local_path(old_path)
            new_target = self._local_path(new_path)
            if new_target.exists() or new_target.is_symlink():
                raise ApiError(ErrorCode.PATH_INVALID, "同名文件或目录已存在")
            try:
                os.rename(old_target, new_target)
            except OSError as exc:
                raise self._operation_error(exc) from None
        else:
            with self._remote(source, session) as sftp:
                try:
                    sftp.lstat(old_path)
                    try:
                        sftp.lstat(new_path)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ApiError(
                            ErrorCode.PATH_INVALID,
                            "同名文件或目录已存在",
                        )
                    self._move_remote(sftp, old_path, new_path)
                except ApiError:
                    raise
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None
        return RenameResp(path=new_path)

    def compress(
        self,
        source: str,
        path: str,
        names: list[str],
        archive_name: str,
        session: AuthSession | None,
    ) -> CompressResp:
        base = normalize_path(path)
        target = join_path(base, archive_name)
        unique_names = list(dict.fromkeys(names))
        if not unique_names:
            raise ApiError(ErrorCode.PATH_INVALID, "请选择要压缩的项目")

        if source == "local":
            for name in unique_names:
                self._validate_zip_source_local(join_path(base, name))
            target_path = self._local_path(target)
            if target_path.exists():
                raise ApiError(ErrorCode.PATH_INVALID, "压缩包名称已存在")
            try:
                with zipfile.ZipFile(
                    target_path,
                    "x",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                ) as archive:
                    for name in unique_names:
                        self._write_local_to_zip(
                            join_path(base, name),
                            name,
                            archive,
                        )
            except ApiError:
                target_path.unlink(missing_ok=True)
                raise
            except OSError as exc:
                target_path.unlink(missing_ok=True)
                raise self._operation_error(exc) from None
        else:
            with tempfile.TemporaryDirectory(prefix="opsdeck-zip-") as temp:
                local_zip = Path(temp) / "archive.zip"
                with self._remote(source, session) as sftp:
                    try:
                        for name in unique_names:
                            self._validate_zip_source_remote(
                                sftp,
                                join_path(base, name),
                            )
                        with zipfile.ZipFile(
                            local_zip,
                            "x",
                            compression=zipfile.ZIP_DEFLATED,
                            allowZip64=True,
                        ) as archive:
                            for name in unique_names:
                                self._write_remote_to_zip(
                                    sftp,
                                    join_path(base, name),
                                    name,
                                    archive,
                                )
                        try:
                            sftp.lstat(target)
                        except FileNotFoundError:
                            pass
                        else:
                            raise ApiError(
                                ErrorCode.PATH_INVALID,
                                "压缩包名称已存在",
                            )
                        sftp.put(str(local_zip), target)
                    except ApiError:
                        raise
                    except (
                        OSError,
                        EOFError,
                        paramiko.SSHException,
                        zipfile.BadZipFile,
                    ) as exc:
                        try:
                            sftp.remove(target)
                        except Exception:
                            pass
                        if isinstance(exc, (OSError, EOFError, paramiko.SSHException)):
                            raise self._remote_operation_error(exc) from None
                        raise ApiError(
                            ErrorCode.INTERNAL_ERROR,
                            "压缩失败",
                        ) from None
        return CompressResp(path=target)

    def extract(
        self,
        source: str,
        path: str,
        name: str,
        destination: str,
        session: AuthSession | None,
        output_name: str | None = None,
    ) -> ExtractResp:
        archive_path = join_path(normalize_path(path), name)
        destination = normalize_path(destination)
        if not name.casefold().endswith(".zip"):
            raise ApiError(ErrorCode.PATH_INVALID, "目前仅支持解压 ZIP 压缩包")
        output_name = (output_name or name[:-4]).strip()
        validate_name(output_name)
        output_path = join_path(destination, output_name)

        if source == "local":
            try:
                with zipfile.ZipFile(
                    self._local_path(archive_path),
                ) as archive:
                    self._validate_zip_members(archive)
                    self._extract_zip_local(
                        archive,
                        self._local_path(destination),
                        output_name,
                    )
            except ApiError:
                raise
            except (OSError, zipfile.BadZipFile) as exc:
                if isinstance(exc, zipfile.BadZipFile):
                    raise ApiError(
                        ErrorCode.PATH_INVALID,
                        "压缩包损坏或不是有效的 ZIP 文件",
                    ) from None
                raise self._operation_error(exc) from None
        else:
            with tempfile.TemporaryDirectory(prefix="opsdeck-unzip-") as temp:
                downloaded = Path(temp) / "archive.zip"
                extracted = Path(temp) / "content"
                with self._remote(source, session) as sftp:
                    try:
                        with sftp.open(archive_path, "rb") as remote_file:
                            with downloaded.open("wb") as local_file:
                                shutil.copyfileobj(remote_file, local_file)
                        with zipfile.ZipFile(downloaded) as archive:
                            self._validate_zip_members(archive)
                            self._extract_zip_local(
                                archive,
                                extracted,
                                output_name,
                            )
                        self._ensure_remote_directory(sftp, destination)
                        self._check_remote_conflicts(
                            sftp,
                            extracted,
                            destination,
                        )
                        self._upload_remote_tree(sftp, extracted, destination)
                    except ApiError:
                        raise
                    except zipfile.BadZipFile:
                        raise ApiError(
                            ErrorCode.PATH_INVALID,
                            "压缩包损坏或不是有效的 ZIP 文件",
                        ) from None
                    except (OSError, EOFError, paramiko.SSHException) as exc:
                        raise self._remote_operation_error(exc) from None
        return ExtractResp(destination=output_path)

    def compress_with_progress(
        self,
        source: str,
        path: str,
        names: list[str],
        archive_name: str,
        session: AuthSession | None,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> CompressResp:
        """Create a ZIP while reporting source bytes and preserving a partial ZIP."""

        base = normalize_path(path)
        target = join_path(base, archive_name)
        unique_names = list(dict.fromkeys(names))
        if not unique_names:
            raise ApiError(ErrorCode.PATH_INVALID, "请选择要压缩的项目")

        on_progress("scanning", 0, 0)
        if source == "local":
            entries: list[_LocalZipEntry] = []
            for name in unique_names:
                self._scan_local_zip_entries(
                    join_path(base, name),
                    name,
                    entries,
                    is_cancelled,
                )
            total_bytes = sum(entry.size for entry in entries if not entry.is_dir)
            target_path = self._local_path(target)
            if target_path.exists():
                raise ApiError(ErrorCode.PATH_INVALID, "压缩包名称已存在")
            if is_cancelled():
                raise ArchiveOperationCancelled(target)
            self._write_local_zip_with_progress(
                target_path,
                target,
                entries,
                total_bytes,
                on_progress,
                is_cancelled,
            )
            return CompressResp(path=target)

        if session is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        outcome = run_remote_archive(
            session,
            source,
            {
                "operation": "compress",
                "path": base,
                "names": unique_names,
                "archiveName": archive_name,
            },
            on_progress,
            is_cancelled,
        )
        if outcome.status == "success":
            return CompressResp(path=outcome.output_path or target)
        if outcome.status == "cancelled":
            raise ArchiveOperationCancelled(outcome.output_path or target)
        if not outcome.runner_unavailable:
            raise ApiError(
                (
                    ErrorCode.PATH_INVALID
                    if outcome.error_code == "PATH_INVALID"
                    else ErrorCode.INTERNAL_ERROR
                ),
                outcome.message or "压缩失败",
            )

        # Servers without python3 fall back to the SFTP relay implementation.
        with self._remote(source, session) as sftp:
            try:
                remote_entries: list[_RemoteZipEntry] = []
                for name in unique_names:
                    self._scan_remote_zip_entries(
                        sftp,
                        join_path(base, name),
                        name,
                        remote_entries,
                        is_cancelled,
                    )
                total_bytes = sum(
                    entry.size for entry in remote_entries if not entry.is_dir
                )
                try:
                    sftp.lstat(target)
                except FileNotFoundError:
                    pass
                else:
                    raise ApiError(
                        ErrorCode.PATH_INVALID,
                        "压缩包名称已存在",
                    )
                if is_cancelled():
                    raise ArchiveOperationCancelled(target)
                self._write_remote_zip_with_progress(
                    sftp,
                    target,
                    remote_entries,
                    total_bytes,
                    on_progress,
                    is_cancelled,
                )
            except (ApiError, ArchiveOperationCancelled):
                raise
            except (
                OSError,
                EOFError,
                paramiko.SSHException,
                zipfile.BadZipFile,
            ) as exc:
                if isinstance(exc, (OSError, EOFError, paramiko.SSHException)):
                    raise self._remote_operation_error(exc) from None
                raise ApiError(ErrorCode.INTERNAL_ERROR, "压缩失败") from None
        return CompressResp(path=target)

    def extract_with_progress(
        self,
        source: str,
        path: str,
        name: str,
        destination: str,
        session: AuthSession | None,
        output_name: str | None,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> ExtractResp:
        """Extract a ZIP while reporting bytes and preserving partial output files."""

        archive_path = join_path(normalize_path(path), name)
        destination = normalize_path(destination)
        if not name.casefold().endswith(".zip"):
            raise ApiError(ErrorCode.PATH_INVALID, "目前仅支持解压 ZIP 压缩包")
        output_name = (output_name or name[:-4]).strip()
        validate_name(output_name)
        output_path = join_path(destination, output_name)
        on_progress("scanning", 0, 0)

        if source == "local":
            try:
                with zipfile.ZipFile(
                    self._local_path(archive_path),
                ) as archive:
                    self._validate_zip_members(archive)
                    targets = self._zip_extract_targets(archive, output_name)
                    total_bytes = sum(
                        member.file_size
                        for member, _ in targets
                        if not member.is_dir()
                    )
                    if is_cancelled():
                        raise ArchiveOperationCancelled(output_path)
                    self._extract_zip_local_with_progress(
                        archive,
                        self._local_path(destination),
                        targets,
                        total_bytes,
                        output_path,
                        on_progress,
                        is_cancelled,
                    )
            except ArchiveOperationCancelled:
                raise
            except ApiError:
                raise
            except zipfile.BadZipFile:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "压缩包损坏或不是有效的 ZIP 文件",
                ) from None
            except OSError as exc:
                raise self._operation_error(exc) from None
            return ExtractResp(destination=output_path)

        if session is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        outcome = run_remote_archive(
            session,
            source,
            {
                "operation": "extract",
                "path": normalize_path(path),
                "name": name,
                "destination": destination,
                "outputName": output_name,
            },
            on_progress,
            is_cancelled,
        )
        if outcome.status == "success":
            return ExtractResp(
                destination=outcome.output_path or output_path,
            )
        if outcome.status == "cancelled":
            raise ArchiveOperationCancelled(
                outcome.output_path or output_path,
            )
        if not outcome.runner_unavailable:
            raise ApiError(
                (
                    ErrorCode.PATH_INVALID
                    if outcome.error_code == "PATH_INVALID"
                    else ErrorCode.INTERNAL_ERROR
                ),
                outcome.message or "解压失败",
            )

        # Servers without python3 fall back to the SFTP relay implementation.
        with self._remote(source, session) as sftp:
            try:
                archive_size = sftp.stat(archive_path).st_size
                with sftp.open(archive_path, "rb") as archive_file:
                    with zipfile.ZipFile(
                        _RemoteZipReader(archive_file, archive_size),
                    ) as archive:
                        self._validate_zip_members(archive)
                        targets = self._zip_extract_targets(
                            archive,
                            output_name,
                        )
                        total_bytes = sum(
                            member.file_size
                            for member, _ in targets
                            if not member.is_dir()
                        )
                        if is_cancelled():
                            raise ArchiveOperationCancelled(output_path)
                        self._extract_remote_zip_with_progress(
                            sftp,
                            archive,
                            destination,
                            output_path,
                            targets,
                            total_bytes,
                            on_progress,
                            is_cancelled,
                        )
            except (ApiError, ArchiveOperationCancelled):
                raise
            except zipfile.BadZipFile:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "压缩包损坏或不是有效的 ZIP 文件",
                ) from None
            except (OSError, EOFError, paramiko.SSHException) as exc:
                raise self._remote_operation_error(exc) from None
        return ExtractResp(destination=output_path)

    def trash(
        self,
        source: str,
        path: str,
        names: list[str],
        session: AuthSession | None,
    ) -> TrashResp:
        base = normalize_path(path)
        trashed: list[str] = []
        failed: list[FailedItem] = []
        for name in dict.fromkeys(names):
            try:
                original = join_path(base, name)
                if source == "local":
                    target = self._local_path(original)
                    info = os.lstat(target)
                    self._move_local_to_trash(original, target, info.st_mode)
                else:
                    self._move_remote_to_trash(source, session, original)
                trashed.append(name)
            except ApiError as exc:
                failed.append(FailedItem(name=name, error=exc.message))
            except (OSError, EOFError, paramiko.SSHException) as exc:
                error = self._remote_operation_error(exc)
                failed.append(FailedItem(name=name, error=error.message))
        return TrashResp(trashed=trashed, failed=failed)

    def list_trash(
        self,
        source: str,
        session: AuthSession | None,
    ) -> TrashListResp:
        entries: list[TrashEntry] = []
        if source == "local":
            root = self._local_trash_root()
            if not root.exists():
                return TrashListResp(entries=entries)
            for item_dir in root.iterdir():
                metadata = self._read_local_metadata(item_dir)
                if metadata and (item_dir / "item").exists():
                    entries.append(self._trash_entry(item_dir.name, metadata))
        else:
            with self._remote(source, session) as sftp:
                root = self._remote_trash_root(sftp)
                try:
                    children = sftp.listdir_attr(root)
                except FileNotFoundError:
                    children = []
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None
                for child in children:
                    item_dir = join_path(root, child.filename)
                    try:
                        metadata = self._read_remote_metadata(sftp, item_dir)
                        sftp.lstat(join_path(item_dir, "item"))
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        continue
                    entries.append(self._trash_entry(child.filename, metadata))
        entries.sort(key=lambda item: item.deleted_at, reverse=True)
        return TrashListResp(entries=entries)

    def restore_trash(
        self,
        source: str,
        item_id: str,
        session: AuthSession | None,
    ) -> RestoreResp:
        self._validate_trash_id(item_id)
        if source == "local":
            item_dir = self._local_trash_root() / item_id
            metadata = self._read_local_metadata(item_dir)
            if not metadata:
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "回收站项目不存在")
            original = join_path(
                normalize_path(metadata["original_path"]),
                metadata["name"],
            )
            item = item_dir / "item"
            target = self._local_path(original)
            if target.exists() or target.is_symlink():
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "原位置已有同名文件或目录，请先处理冲突",
                )
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(item), str(target))
                shutil.rmtree(item_dir)
            except OSError as exc:
                raise self._operation_error(exc) from None
        else:
            with self._remote(source, session) as sftp:
                item_dir = join_path(self._remote_trash_root(sftp), item_id)
                metadata = self._read_remote_metadata(sftp, item_dir)
                if not metadata:
                    raise ApiError(ErrorCode.PATH_NOT_FOUND, "回收站项目不存在")
                original = join_path(
                    normalize_path(metadata["original_path"]),
                    metadata["name"],
                )
                item = join_path(item_dir, "item")
                try:
                    try:
                        sftp.lstat(original)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ApiError(
                            ErrorCode.PATH_INVALID,
                            "原位置已有同名文件或目录，请先处理冲突",
                        )
                    self._move_remote(sftp, item, original)
                    self._delete_remote(sftp, item_dir, recursive=True)
                except ApiError:
                    raise
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None
        return RestoreResp(path=original)

    def delete_trash_item(
        self,
        source: str,
        item_id: str,
        session: AuthSession | None,
    ) -> None:
        self._validate_trash_id(item_id)
        if source == "local":
            item_dir = self._local_trash_root() / item_id
            if not self._read_local_metadata(item_dir):
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "回收站项目不存在")
            try:
                shutil.rmtree(item_dir)
            except OSError as exc:
                raise self._operation_error(exc) from None
        else:
            with self._remote(source, session) as sftp:
                item_dir = join_path(self._remote_trash_root(sftp), item_id)
                try:
                    self._delete_remote(sftp, item_dir, recursive=True)
                except ApiError:
                    raise
                except (OSError, EOFError, paramiko.SSHException) as exc:
                    raise self._remote_operation_error(exc) from None

    def clear_trash(
        self,
        source: str,
        session: AuthSession | None,
    ) -> TrashClearResp:
        if source == "local":
            root = self._local_trash_root()
            if not root.exists():
                return TrashClearResp(deleted=0)
            deleted = sum(
                1
                for item_dir in root.iterdir()
                if item_dir.is_dir()
                and self._read_local_metadata(item_dir)
                and (item_dir / "item").exists()
            )
            try:
                shutil.rmtree(root)
            except OSError as exc:
                raise self._operation_error(exc) from None
            return TrashClearResp(deleted=deleted)

        with self._remote(source, session) as sftp:
            root = self._remote_trash_root(sftp)
            try:
                children = sftp.listdir_attr(root)
            except FileNotFoundError:
                return TrashClearResp(deleted=0)
            except (OSError, EOFError, paramiko.SSHException) as exc:
                raise self._remote_operation_error(exc) from None
            deleted = 0
            for child in children:
                item_dir = join_path(root, child.filename)
                try:
                    metadata = self._read_remote_metadata(sftp, item_dir)
                    sftp.lstat(join_path(item_dir, "item"))
                except (OSError, EOFError, paramiko.SSHException):
                    continue
                if metadata:
                    deleted += 1
            try:
                self._delete_remote(sftp, root, recursive=True)
            except ApiError:
                raise
            except (OSError, EOFError, paramiko.SSHException) as exc:
                raise self._remote_operation_error(exc) from None
            return TrashClearResp(deleted=deleted)

    def _local_path(self, path: str) -> Path:
        if self.local_root is None:
            return Path(path)
        relative_parts = PurePosixPath(path).parts[1:]
        return self.local_root.joinpath(*relative_parts)

    def _validate_zip_source_local(self, path: str) -> None:
        target = self._local_path(path)
        try:
            info = os.lstat(target)
        except OSError as exc:
            raise self._operation_error(exc) from None
        if stat.S_ISLNK(info.st_mode):
            raise ApiError(ErrorCode.PATH_INVALID, "暂不支持压缩符号链接")

    def _write_local_to_zip(
        self,
        path: str,
        archive_name: str,
        archive: zipfile.ZipFile,
    ) -> None:
        target = self._local_path(path)
        info = os.lstat(target)
        if stat.S_ISLNK(info.st_mode):
            raise ApiError(ErrorCode.PATH_INVALID, "暂不支持压缩符号链接")
        if stat.S_ISDIR(info.st_mode):
            archive.writestr(archive_name.rstrip("/") + "/", "")
            for child in sorted(target.iterdir(), key=lambda item: item.name):
                self._write_local_to_zip(
                    str(PurePosixPath(path) / child.name),
                    f"{archive_name.rstrip('/')}/{child.name}",
                    archive,
                )
            return
        if not stat.S_ISREG(info.st_mode):
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "只能压缩普通文件或目录",
            )
        archive.write(target, archive_name)

    def _validate_zip_source_remote(
        self,
        sftp: paramiko.SFTPClient,
        path: str,
    ) -> None:
        try:
            info = sftp.lstat(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise self._remote_operation_error(exc) from None
        mode = info.st_mode or stat.S_IFREG
        if stat.S_ISLNK(mode):
            raise ApiError(ErrorCode.PATH_INVALID, "暂不支持压缩符号链接")
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ApiError(
                ErrorCode.PATH_INVALID,
                "只能压缩普通文件或目录",
            )

    def _scan_local_zip_entries(
        self,
        path: str,
        archive_name: str,
        entries: list[_LocalZipEntry],
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        if is_cancelled():
            raise ArchiveOperationCancelled("")
        target = self._local_path(path)
        try:
            info = os.lstat(target)
        except OSError as exc:
            raise self._operation_error(exc) from None
        if stat.S_ISLNK(info.st_mode):
            raise ApiError(ErrorCode.PATH_INVALID, "暂不支持压缩符号链接")
        if stat.S_ISDIR(info.st_mode):
            entries.append(
                _LocalZipEntry(
                    path=target,
                    archive_name=archive_name.rstrip("/") + "/",
                    is_dir=True,
                    size=0,
                )
            )
            try:
                children = sorted(
                    target.iterdir(),
                    key=lambda item: item.name,
                )
            except OSError as exc:
                raise self._operation_error(exc) from None
            for child in children:
                self._scan_local_zip_entries(
                    str(PurePosixPath(path) / child.name),
                    f"{archive_name.rstrip('/')}/{child.name}",
                    entries,
                    is_cancelled,
                )
            return
        if not stat.S_ISREG(info.st_mode):
            raise ApiError(ErrorCode.PATH_INVALID, "只能压缩普通文件或目录")
        entries.append(
            _LocalZipEntry(
                path=target,
                archive_name=archive_name,
                is_dir=False,
                size=info.st_size,
            )
        )

    def _scan_remote_zip_entries(
        self,
        sftp: paramiko.SFTPClient,
        path: str,
        archive_name: str,
        entries: list[_RemoteZipEntry],
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        if is_cancelled():
            raise ArchiveOperationCancelled("")
        try:
            info = sftp.lstat(path)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            raise self._remote_operation_error(exc) from None
        mode = info.st_mode or stat.S_IFREG
        if stat.S_ISLNK(mode):
            raise ApiError(ErrorCode.PATH_INVALID, "暂不支持压缩符号链接")
        if stat.S_ISDIR(mode):
            entries.append(
                _RemoteZipEntry(
                    path=path,
                    archive_name=archive_name.rstrip("/") + "/",
                    is_dir=True,
                    size=0,
                    mode=mode,
                    mtime=getattr(info, "st_mtime", None),
                )
            )
            try:
                names = sorted(sftp.listdir(path))
            except (OSError, EOFError, paramiko.SSHException) as exc:
                raise self._remote_operation_error(exc) from None
            for name in names:
                self._scan_remote_zip_entries(
                    sftp,
                    join_path(path, name),
                    f"{archive_name.rstrip('/')}/{name}",
                    entries,
                    is_cancelled,
                )
            return
        if not stat.S_ISREG(mode):
            raise ApiError(ErrorCode.PATH_INVALID, "只能压缩普通文件或目录")
        entries.append(
            _RemoteZipEntry(
                path=path,
                archive_name=archive_name,
                is_dir=False,
                size=int(getattr(info, "st_size", 0) or 0),
                mode=mode,
                mtime=getattr(info, "st_mtime", None),
            )
        )

    def _write_local_zip_with_progress(
        self,
        target_path: Path,
        target: str,
        entries: list[_LocalZipEntry],
        total_bytes: int,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        done_bytes = 0
        cancelled = False
        on_progress("compressing", done_bytes, total_bytes)
        try:
            with target_path.open("xb") as raw_target:
                with zipfile.ZipFile(
                    raw_target,
                    "w",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                ) as archive:
                    for entry in entries:
                        if is_cancelled():
                            cancelled = True
                            break
                        if entry.is_dir:
                            info = zipfile.ZipInfo.from_file(
                                entry.path,
                                entry.archive_name,
                            )
                            info.compress_type = zipfile.ZIP_STORED
                            archive.writestr(info, b"")
                            continue
                        info = zipfile.ZipInfo.from_file(
                            entry.path,
                            entry.archive_name,
                        )
                        info.compress_type = zipfile.ZIP_DEFLATED
                        with entry.path.open("rb") as source_file:
                            with archive.open(info, "w") as archive_file:
                                while True:
                                    if is_cancelled():
                                        cancelled = True
                                        break
                                    chunk = source_file.read(ARCHIVE_CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    archive_file.write(chunk)
                                    done_bytes += len(chunk)
                                    on_progress(
                                        "compressing",
                                        done_bytes,
                                        total_bytes,
                                    )
                                if cancelled:
                                    break
                        if cancelled:
                            break
        except ArchiveOperationCancelled:
            raise
        except OSError as exc:
            target_path.unlink(missing_ok=True)
            raise self._operation_error(exc) from None
        if cancelled:
            raise ArchiveOperationCancelled(target)

    def _write_remote_zip_with_progress(
        self,
        sftp: paramiko.SFTPClient,
        target: str,
        entries: list[_RemoteZipEntry],
        total_bytes: int,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        done_bytes = 0
        cancelled = False
        on_progress("compressing", done_bytes, total_bytes)
        try:
            with sftp.open(target, "wb") as target_file:
                with zipfile.ZipFile(
                    target_file,
                    "w",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                ) as archive:
                    for entry in entries:
                        if is_cancelled():
                            cancelled = True
                            break
                        timestamp = (
                            time.localtime(entry.mtime)
                            if entry.mtime
                            else time.localtime()
                        )
                        date_time = timestamp[:6]
                        if date_time[0] < 1980:
                            date_time = (1980, 1, 1, 0, 0, 0)
                        info = zipfile.ZipInfo(
                            entry.archive_name,
                            date_time=date_time,
                        )
                        info.external_attr = (entry.mode & 0xFFFF) << 16
                        if entry.is_dir:
                            info.external_attr |= 0x10
                            info.compress_type = zipfile.ZIP_STORED
                            archive.writestr(info, b"")
                            continue
                        info.file_size = entry.size
                        info.compress_type = zipfile.ZIP_DEFLATED
                        with sftp.open(entry.path, "rb") as source_file:
                            with archive.open(info, "w") as archive_file:
                                while True:
                                    if is_cancelled():
                                        cancelled = True
                                        break
                                    chunk = source_file.read(ARCHIVE_CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    archive_file.write(chunk)
                                    done_bytes += len(chunk)
                                    on_progress(
                                        "compressing",
                                        done_bytes,
                                        total_bytes,
                                    )
                                if cancelled:
                                    break
                        if cancelled:
                            break
        except ArchiveOperationCancelled:
            raise
        except (OSError, EOFError, paramiko.SSHException) as exc:
            try:
                sftp.remove(target)
            except Exception:
                pass
            raise self._remote_operation_error(exc) from None
        if cancelled:
            raise ArchiveOperationCancelled(target)

    def _write_remote_to_zip(
        self,
        sftp: paramiko.SFTPClient,
        path: str,
        archive_name: str,
        archive: zipfile.ZipFile,
    ) -> None:
        self._validate_zip_source_remote(sftp, path)
        info = sftp.lstat(path)
        mode = info.st_mode or stat.S_IFREG
        if stat.S_ISDIR(mode):
            archive.writestr(archive_name.rstrip("/") + "/", "")
            for name in sorted(sftp.listdir(path)):
                self._write_remote_to_zip(
                    sftp,
                    join_path(path, name),
                    f"{archive_name.rstrip('/')}/{name}",
                    archive,
                )
            return
        with sftp.open(path, "rb") as source:
            with archive.open(archive_name, "w") as target:
                shutil.copyfileobj(source, target)

    def _validate_zip_members(self, archive: zipfile.ZipFile) -> None:
        for member in archive.infolist():
            name = member.filename
            if (
                not name
                or "\x00" in name
                or "\\" in name
                or name.startswith("/")
                or ".." in PurePosixPath(name).parts
            ):
                raise ApiError(ErrorCode.PATH_INVALID, "压缩包包含不安全的路径")
            file_type = stat.S_IFMT(member.external_attr >> 16)
            if file_type and file_type not in {stat.S_IFREG, stat.S_IFDIR}:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "压缩包包含不支持的符号链接或特殊文件",
                )

    def _extract_zip_local(
        self,
        archive: zipfile.ZipFile,
        destination: Path,
        archive_stem: str,
    ) -> None:
        targets = self._zip_extract_targets(archive, archive_stem)
        if destination.exists() and not destination.is_dir():
            raise ApiError(ErrorCode.PATH_INVALID, "解压目标不是目录")
        for member, relative_path in targets:
            target = destination.joinpath(*relative_path.parts)
            if member.is_dir():
                if target.exists() and not target.is_dir():
                    raise ApiError(
                        ErrorCode.PATH_INVALID,
                        f"解压目标已存在同名文件：{member.filename}",
                    )
            elif target.exists():
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"解压目标已存在同名文件：{member.filename}",
                )
        destination.mkdir(parents=True, exist_ok=True)
        destination.joinpath(archive_stem).mkdir(exist_ok=True)
        for member, relative_path in targets:
            target = destination.joinpath(*relative_path.parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)

    def _extract_zip_local_with_progress(
        self,
        archive: zipfile.ZipFile,
        destination: Path,
        targets: list[tuple[zipfile.ZipInfo, PurePosixPath]],
        total_bytes: int,
        output_path: str,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        if destination.exists() and not destination.is_dir():
            raise ApiError(ErrorCode.PATH_INVALID, "解压目标不是目录")
        for member, relative_path in targets:
            target = destination.joinpath(*relative_path.parts)
            if member.is_dir():
                if target.exists() and not target.is_dir():
                    raise ApiError(
                        ErrorCode.PATH_INVALID,
                        f"解压目标已存在同名文件：{member.filename}",
                    )
            elif target.exists():
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"解压目标已存在同名文件：{member.filename}",
                )

        destination.mkdir(parents=True, exist_ok=True)
        destination.joinpath(*PurePosixPath(output_path).parts[-1:]).mkdir(
            exist_ok=True,
        )
        done_bytes = 0
        cancelled = False
        on_progress("extracting", done_bytes, total_bytes)
        for member, relative_path in targets:
            if is_cancelled():
                cancelled = True
                break
            target = destination.joinpath(*relative_path.parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source_file:
                with target.open("xb") as output_file:
                    while True:
                        if is_cancelled():
                            cancelled = True
                            break
                        chunk = source_file.read(ARCHIVE_CHUNK_SIZE)
                        if not chunk:
                            break
                        output_file.write(chunk)
                        done_bytes += len(chunk)
                        on_progress(
                            "extracting",
                            done_bytes,
                            total_bytes,
                        )
                    if cancelled:
                        break
            if cancelled:
                break
        if cancelled:
            raise ArchiveOperationCancelled(output_path)

    def _extract_remote_zip_with_progress(
        self,
        sftp: paramiko.SFTPClient,
        archive: zipfile.ZipFile,
        destination: str,
        output_path: str,
        targets: list[tuple[zipfile.ZipInfo, PurePosixPath]],
        total_bytes: int,
        on_progress: ArchiveProgressCallback,
        is_cancelled: ArchiveCancelCheck,
    ) -> None:
        for member, relative_path in targets:
            remote_target = (
                f"/{relative_path.as_posix()}"
                if destination == "/"
                else f"{destination.rstrip('/')}/{relative_path.as_posix()}"
            )
            try:
                existing = sftp.lstat(remote_target)
            except FileNotFoundError:
                continue
            if member.is_dir() and stat.S_ISDIR(existing.st_mode or 0):
                continue
            raise ApiError(
                ErrorCode.PATH_INVALID,
                f"解压目标已存在同名文件：{member.filename}",
            )

        self._ensure_remote_directory(sftp, destination)
        self._ensure_remote_directory(sftp, output_path)
        done_bytes = 0
        cancelled = False
        on_progress("extracting", done_bytes, total_bytes)
        for member, relative_path in targets:
            if is_cancelled():
                cancelled = True
                break
            remote_target = (
                f"/{relative_path.as_posix()}"
                if destination == "/"
                else f"{destination.rstrip('/')}/{relative_path.as_posix()}"
            )
            if member.is_dir():
                self._ensure_remote_directory(sftp, remote_target)
                continue
            self._ensure_remote_directory(
                sftp,
                posixpath.dirname(remote_target),
            )
            with archive.open(member) as source_file:
                with sftp.open(remote_target, "wb") as output_file:
                    while True:
                        if is_cancelled():
                            cancelled = True
                            break
                        chunk = source_file.read(ARCHIVE_CHUNK_SIZE)
                        if not chunk:
                            break
                        output_file.write(chunk)
                        done_bytes += len(chunk)
                        on_progress(
                            "extracting",
                            done_bytes,
                            total_bytes,
                        )
                    if cancelled:
                        break
            if cancelled:
                break
        if cancelled:
            raise ArchiveOperationCancelled(output_path)

    def _zip_extract_targets(
        self,
        archive: zipfile.ZipFile,
        archive_stem: str,
    ) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
        members = archive.infolist()
        normalized: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for member in members:
            path = PurePosixPath(member.filename.rstrip("/"))
            if not path.parts:
                raise ApiError(ErrorCode.PATH_INVALID, "压缩包包含不安全的路径")
            normalized.append((member, path))
        if not normalized:
            return []

        roots = {path.parts[0] for _, path in normalized}
        single_root_is_directory = len(roots) == 1 and all(
            len(path.parts) > 1 or member.is_dir()
            for member, path in normalized
        )
        targets: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for member, path in normalized:
            parts = path.parts[1:] if single_root_is_directory else path.parts
            targets.append((member, PurePosixPath(archive_stem, *parts)))
        return targets

    def _ensure_remote_directory(
        self,
        sftp: paramiko.SFTPClient,
        path: str,
    ) -> None:
        current = "/"
        for part in PurePosixPath(path).parts[1:]:
            current = join_path(current, part)
            try:
                info = sftp.lstat(current)
            except FileNotFoundError:
                sftp.mkdir(current)
                continue
            if not stat.S_ISDIR(info.st_mode or 0):
                raise ApiError(ErrorCode.PATH_INVALID, "解压目标不是目录")

    def _check_remote_conflicts(
        self,
        sftp: paramiko.SFTPClient,
        source: Path,
        destination: str,
    ) -> None:
        for child in source.iterdir():
            remote = join_path(destination, child.name)
            try:
                info = sftp.lstat(remote)
            except FileNotFoundError:
                continue
            if child.is_dir() and stat.S_ISDIR(info.st_mode or 0):
                self._check_remote_conflicts(sftp, child, remote)
                continue
            raise ApiError(
                ErrorCode.PATH_INVALID,
                f"解压目标已存在同名文件：{child.name}",
            )

    def _upload_remote_tree(
        self,
        sftp: paramiko.SFTPClient,
        source: Path,
        destination: str,
    ) -> None:
        for child in sorted(source.iterdir(), key=lambda item: item.name):
            remote = join_path(destination, child.name)
            if child.is_dir():
                try:
                    info = sftp.lstat(remote)
                except FileNotFoundError:
                    sftp.mkdir(remote)
                else:
                    if not stat.S_ISDIR(info.st_mode or 0):
                        raise ApiError(
                            ErrorCode.PATH_INVALID,
                            f"解压目标已存在同名文件：{child.name}",
                        )
                self._upload_remote_tree(sftp, child, remote)
            else:
                sftp.put(str(child), remote)

    def _validate_trash_id(self, item_id: str) -> None:
        if (
            not item_id
            or item_id in {".", ".."}
            or "/" in item_id
            or "\\" in item_id
            or "\x00" in item_id
        ):
            raise ApiError(ErrorCode.PATH_INVALID)

    def _local_trash_root(self) -> Path:
        if self.local_root is not None:
            return self.local_root / ".opsdeck-trash"
        return Path.home() / ".opsdeck-trash"

    def _remote_trash_root(self, sftp: paramiko.SFTPClient) -> str:
        try:
            home = normalize_path(sftp.normalize("."))
        except (AttributeError, OSError, EOFError, paramiko.SSHException):
            home = "/"
        return join_path(home, ".opsdeck-trash")

    def _local_trash_exposed_path(self) -> str | None:
        if self.local_root is not None:
            return "/.opsdeck-trash"
        root = self._local_trash_root().resolve()
        try:
            return "/" + root.relative_to(Path("/")).as_posix()
        except ValueError:
            return None

    def _move_local_to_trash(
        self,
        original: str,
        target: Path,
        mode: int,
    ) -> None:
        root = self._local_trash_root()
        item_dir = root / uuid.uuid4().hex
        item = item_dir / "item"
        metadata = {
            "original_path": posixpath.dirname(original) or "/",
            "name": posixpath.basename(original),
            "deleted_at": time.time(),
            "type": "dir" if stat.S_ISDIR(mode) else "file",
        }
        try:
            item_dir.mkdir(parents=True)
            (item_dir / "metadata.json").write_text(
                json.dumps(metadata, ensure_ascii=False),
                encoding="utf-8",
            )
            shutil.move(str(target), str(item))
        except OSError as exc:
            shutil.rmtree(item_dir, ignore_errors=True)
            raise self._operation_error(exc) from None

    def _read_local_metadata(self, item_dir: Path) -> dict | None:
        try:
            value = json.loads(
                (item_dir / "metadata.json").read_text(encoding="utf-8"),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("original_path"), str)
            or not isinstance(value.get("name"), str)
            or not isinstance(value.get("deleted_at"), (int, float))
        ):
            return None
        return value

    def _trash_entry(self, item_id: str, metadata: dict) -> TrashEntry:
        return TrashEntry(
            id=item_id,
            name=metadata["name"],
            original_path=join_path(
                normalize_path(metadata["original_path"]),
                metadata["name"],
            ),
            deleted_at=float(metadata["deleted_at"]),
            type="dir" if metadata.get("type") == "dir" else "file",
        )

    def _move_remote_to_trash(
        self,
        source: str,
        session: AuthSession | None,
        original: str,
    ) -> None:
        with self._remote(source, session) as sftp:
            info = sftp.lstat(original)
            root = self._remote_trash_root(sftp)
            self._ensure_remote_directory(sftp, root)
            item_dir = join_path(root, uuid.uuid4().hex)
            item = join_path(item_dir, "item")
            metadata = {
                "original_path": posixpath.dirname(original) or "/",
                "name": posixpath.basename(original),
                "deleted_at": time.time(),
                "type": "dir" if stat.S_ISDIR(info.st_mode or 0) else "file",
            }
            try:
                sftp.mkdir(item_dir)
                with sftp.open(
                    join_path(item_dir, "metadata.json"),
                    "wb",
                ) as metadata_file:
                    metadata_file.write(
                        json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
                    )
                self._move_remote(sftp, original, item)
            except Exception:
                try:
                    self._delete_remote(sftp, item_dir, recursive=True)
                except Exception:
                    pass
                raise

    def _read_remote_metadata(
        self,
        sftp: paramiko.SFTPClient,
        item_dir: str,
    ) -> dict | None:
        try:
            with sftp.open(
                join_path(item_dir, "metadata.json"),
                "rb",
            ) as metadata_file:
                value = json.loads(metadata_file.read().decode("utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("original_path"), str)
            or not isinstance(value.get("name"), str)
            or not isinstance(value.get("deleted_at"), (int, float))
        ):
            return None
        return value

    def _move_remote(
        self,
        sftp: paramiko.SFTPClient,
        source: str,
        destination: str,
    ) -> None:
        try:
            sftp.rename(source, destination)
            return
        except OSError:
            pass
        info = sftp.lstat(source)
        if stat.S_ISDIR(info.st_mode or 0):
            sftp.mkdir(destination)
            for name in sftp.listdir(source):
                self._move_remote(
                    sftp,
                    join_path(source, name),
                    join_path(destination, name),
                )
            sftp.rmdir(source)
            return
        with sftp.open(source, "rb") as source_file:
            with sftp.open(destination, "wb") as target_file:
                shutil.copyfileobj(source_file, target_file)
        sftp.remove(source)

    def _list_local(self, path: str) -> list[Entry]:
        try:
            with os.scandir(self._local_path(path)) as iterator:
                entries: list[Entry] = []
                for item in iterator:
                    try:
                        info = item.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    entries.append(
                        Entry(
                            name=item.name,
                            type="dir" if stat.S_ISDIR(info.st_mode) else "file",
                            size=None if stat.S_ISDIR(info.st_mode) else info.st_size,
                            mtime=info.st_mtime,
                            mode=stat.filemode(info.st_mode),
                        )
                    )
                return entries
        except OSError as exc:
            raise self._operation_error(exc) from None

    def _delete_local(self, path: str, recursive: bool) -> None:
        target = self._local_path(path)
        info = os.lstat(target)
        if stat.S_ISDIR(info.st_mode):
            if not recursive:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "删除目录需要启用递归删除",
                )
            self._remove_local_tree(target)
            return
        os.unlink(target)

    def _remove_local_tree(self, target: Path) -> None:
        with os.scandir(target) as iterator:
            for item in iterator:
                child = Path(item.path)
                if item.is_dir(follow_symlinks=False):
                    self._remove_local_tree(child)
                else:
                    child.unlink()
        target.rmdir()

    @contextmanager
    def _remote(
        self,
        source: str,
        session: AuthSession | None,
    ) -> Iterator[paramiko.SFTPClient]:
        client = self._remote_client(source, session)
        try:
            yield client
        finally:
            client.close()

    def _remote_client(
        self,
        source: str,
        session: AuthSession | None,
    ) -> paramiko.SFTPClient:
        if session is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        try:
            return session.get_connection(source).open_sftp()
        except ApiError:
            raise
        except (OSError, EOFError, paramiko.SSHException):
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED) from None

    def _delete_remote(
        self,
        sftp: paramiko.SFTPClient,
        path: str,
        recursive: bool,
    ) -> None:
        info = sftp.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            if not recursive:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    "删除目录需要启用递归删除",
                )
            for name in sftp.listdir(path):
                self._delete_remote(sftp, join_path(path, name), recursive)
            sftp.rmdir(path)
            return
        sftp.remove(path)

    def _entry_from_attributes(
        self,
        name: str,
        attributes: paramiko.SFTPAttributes,
    ) -> Entry:
        mode = attributes.st_mode or stat.S_IFREG
        is_dir = stat.S_ISDIR(mode)
        return Entry(
            name=name,
            type="dir" if is_dir else "file",
            size=None if is_dir else attributes.st_size,
            mtime=attributes.st_mtime,
            mode=stat.filemode(mode),
        )

    def _operation_error(self, exc: OSError) -> ApiError:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            return ApiError(ErrorCode.PATH_NOT_FOUND)
        if isinstance(exc, PermissionError) or exc.errno in {
            errno.EACCES,
            errno.EPERM,
        }:
            return ApiError(ErrorCode.PERMISSION_DENIED)
        if isinstance(exc, IsADirectoryError):
            return ApiError(ErrorCode.PATH_INVALID, "删除目录需要启用递归删除")
        return ApiError(ErrorCode.INTERNAL_ERROR)

    def _remote_operation_error(
        self,
        exc: OSError | EOFError | paramiko.SSHException,
    ) -> ApiError:
        if isinstance(exc, OSError):
            return self._operation_error(exc)
        return ApiError(ErrorCode.SERVER_NOT_CONNECTED)


file_service = FileService()
