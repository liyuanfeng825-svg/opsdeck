from __future__ import annotations

import stat as stat_module
from dataclasses import dataclass
from secrets import token_urlsafe
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.direct_agent_client import (
    call_agent_control,
    probe_agent_status,
)
from app.services.direct_rsync import DirectRsyncExecutor, build_pack_items_command
from app.services.files import join_path, normalize_path, validate_name
from app.services.sessions import AuthSession


@dataclass(frozen=True)
class DirectDownloadGrant:
    agent_url: str
    ticket: str
    filename: str
    size: int
    expires_at: float
    download_id: str


@dataclass(frozen=True)
class DirectDownloadProgress:
    download_id: str
    filename: str
    status: str
    done_bytes: int
    total_bytes: int
    expires_at: float


class DirectDownloadService:
    """准备服务器上的单文件或打包文件，让浏览器直接从目标端读取。"""

    def __init__(
        self,
        executor: DirectRsyncExecutor | None = None,
    ) -> None:
        self._executor = executor or DirectRsyncExecutor()

    def _control(
        self,
        session: AuthSession,
        source: str,
        payload: dict[str, Any],
        *,
        probe: bool = False,
        failed_error: str = "下载操作失败",
    ) -> dict[str, Any] | None:
        return call_agent_control(
            session,
            source,
            payload,
            probe=probe,
            connect_error="无法连接目标服务器直传端",
            rejected_error="目标服务器直传端拒绝了下载请求",
            invalid_response_error="目标服务器直传端返回了无效响应",
            failed_error=failed_error,
        )

    def status(
        self,
        session: AuthSession,
        source: str,
    ) -> dict[str, Any] | None:
        return probe_agent_status(
            self._control,
            session,
            source,
            require_downloads=True,
        )

    def create(
        self,
        session: AuthSession,
        source: str,
        path: str,
        names: list[str],
    ) -> DirectDownloadGrant:
        base = normalize_path(path)
        unique_names = list(dict.fromkeys(names))
        if not unique_names:
            raise ApiError(ErrorCode.PATH_INVALID, "未选择下载文件")
        for name in unique_names:
            validate_name(name)
        status = self.status(session, source)
        if status is None:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端未就绪或版本过旧，"
                "请升级并确认 HTTPS 配置",
            )

        connection = session.get_connection(source)
        try:
            sftp = connection.open_sftp()
        except Exception as exc:
            raise ApiError(
                ErrorCode.SERVER_NOT_CONNECTED,
                f"无法检查下载源：{exc}",
            ) from None
        archive_path: str | None = None
        try:
            source_paths = [
                join_path(base, name)
                for name in unique_names
            ]
            infos = [sftp.stat(item) for item in source_paths]
            for name, info in zip(unique_names, infos, strict=True):
                mode = info.st_mode
                if not (
                    stat_module.S_ISREG(mode)
                    or stat_module.S_ISDIR(mode)
                ):
                    raise ApiError(
                        ErrorCode.PATH_INVALID,
                        f"{name} 不是普通文件或文件夹",
                    )
            if (
                len(unique_names) == 1
                and stat_module.S_ISREG(infos[0].st_mode)
            ):
                download_path = source_paths[0]
                filename = unique_names[0]
                delete_after = False
                size = int(infos[0].st_size)
            else:
                archive_name = f"opsdeck-download-{token_urlsafe(14)}.tar.gz"
                staging_directory = str(
                    status.get("downloadStagingDirectory") or ""
                ).rstrip("/")
                if (
                    not staging_directory
                    or not staging_directory.startswith("/")
                ):
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        "直传端未提供有效的下载暂存目录",
                    )
                archive_path = join_path(
                    staging_directory,
                    archive_name,
                )
                result = self._executor.run(
                    session,
                    source,
                    build_pack_items_command(
                        base,
                        unique_names,
                        archive_path,
                    ),
                )
                if result.exit_code is None or result.exit_code != 0:
                    detail = (result.stderr or result.stdout).strip()
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        "服务器打包下载内容失败"
                        + (f"：{detail[:400]}" if detail else ""),
                    )
                archive_info = sftp.stat(archive_path)
                if not stat_module.S_ISREG(archive_info.st_mode):
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        "服务器打包完成，但压缩包检查失败",
                    )
                download_path = archive_path
                filename = (
                    f"{unique_names[0]}.tar.gz"
                    if len(unique_names) == 1
                    else "opsdeck-files.tar.gz"
                )
                delete_after = True
                size = int(archive_info.st_size)
        except ApiError:
            self._cleanup_archive(sftp, archive_path)
            raise
        except Exception as exc:
            self._cleanup_archive(sftp, archive_path)
            raise ApiError(
                ErrorCode.PATH_NOT_FOUND,
                f"无法准备下载源：{exc}",
            ) from None
        finally:
            try:
                sftp.close()
            except Exception:
                pass

        try:
            result = self._control(
                session,
                source,
                {
                    "version": 1,
                    "action": "create_download",
                    "sourcePath": download_path,
                    "filename": filename,
                    "deleteAfter": delete_after,
                },
                failed_error="下载准备失败",
            )
            assert result is not None
            return DirectDownloadGrant(
                agent_url=str(status["publicUrl"]).rstrip("/"),
                ticket=str(result["ticket"]),
                filename=str(result["filename"]),
                size=int(result["size"]),
                expires_at=float(result["expiresAt"]),
                download_id=str(result["downloadId"]),
            )
        except Exception as exc:
            if archive_path is not None:
                try:
                    sftp = connection.open_sftp()
                    try:
                        self._cleanup_archive(sftp, archive_path)
                    finally:
                        sftp.close()
                except Exception:
                    pass
            if isinstance(exc, ApiError):
                raise
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端没有返回有效的下载授权",
            ) from None

    def get_status(
        self,
        session: AuthSession,
        source: str,
        download_id: str,
    ) -> DirectDownloadProgress:
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "get_download",
                "downloadId": download_id,
            },
            failed_error="读取下载状态失败",
        )
        assert result is not None
        return self._progress_from(result, download_id)

    def cancel(
        self,
        session: AuthSession,
        source: str,
        download_id: str,
    ) -> DirectDownloadProgress:
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "cancel_download",
                "downloadId": download_id,
            },
            failed_error="停止下载失败",
        )
        assert result is not None
        return self._progress_from(result, download_id)

    @staticmethod
    def _progress_from(
        result: dict[str, Any],
        expected_id: str,
    ) -> DirectDownloadProgress:
        status = str(result.get("status", ""))
        if status not in {
            "ready",
            "transferring",
            "success",
            "cancelled",
            "expired",
        }:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端返回了无效的下载状态",
            )
        download_id = str(result.get("downloadId", ""))
        if not download_id or download_id != expected_id:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端返回了不匹配的下载任务",
            )
        try:
            done_bytes = max(0, int(result["doneBytes"]))
            total_bytes = max(0, int(result["totalBytes"]))
            expires_at = float(result["expiresAt"])
            filename = str(result["filename"])
        except (KeyError, TypeError, ValueError):
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端返回了无效的下载状态",
            ) from None
        return DirectDownloadProgress(
            download_id=download_id,
            filename=filename,
            status=status,
            done_bytes=min(done_bytes, total_bytes),
            total_bytes=total_bytes,
            expires_at=expires_at,
        )

    @staticmethod
    def _cleanup_archive(sftp: Any, path: str | None) -> None:
        if path is None:
            return
        try:
            sftp.remove(path)
        except Exception:
            pass


direct_download_service = DirectDownloadService()
