from __future__ import annotations

import json
import stat as stat_module
from dataclasses import dataclass
from secrets import token_urlsafe
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.direct_rsync import DirectRsyncExecutor, build_pack_items_command
from app.services.files import join_path, normalize_path, validate_name
from app.services.sessions import AuthSession


AGENT_COMMAND = (
    'python3 "$HOME/.local/bin/opsdeck-upload-agent" control'
)
CONTROL_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class DirectDownloadGrant:
    agent_url: str
    ticket: str
    filename: str
    size: int
    expires_at: float
    download_id: str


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
    ) -> dict[str, Any] | None:
        try:
            connection = session.get_connection(source)
            stdin, stdout, stderr = connection.exec_command(
                AGENT_COMMAND,
                timeout=CONTROL_TIMEOUT_SECONDS,
            )
            stdin.write(json.dumps(payload, ensure_ascii=False))
            stdin.channel.shutdown_write()
            stdout.channel.settimeout(CONTROL_TIMEOUT_SECONDS)
            raw = stdout.read().decode("utf-8")
            error = stderr.read().decode("utf-8").strip()
            status = stdout.channel.recv_exit_status()
        except ApiError:
            if probe:
                return None
            raise
        except Exception:
            if probe:
                return None
            raise ApiError(
                ErrorCode.SERVER_NOT_CONNECTED,
                "无法连接目标服务器直传端",
            ) from None
        if status != 0:
            if probe:
                return None
            message = error
            try:
                failed = json.loads(raw)
                if isinstance(failed, dict) and failed.get("message"):
                    message = str(failed["message"])
            except (TypeError, ValueError):
                pass
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                (message or "目标服务器直传端拒绝了下载请求")[-500:],
            )
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            if probe:
                return None
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标服务器直传端返回了无效响应",
            ) from None
        if not isinstance(result, dict) or not result.get("ok"):
            if probe:
                return None
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                str(result.get("message", "下载准备失败"))
                if isinstance(result, dict)
                else "下载准备失败",
            )
        return result

    def status(
        self,
        session: AuthSession,
        source: str,
    ) -> dict[str, Any] | None:
        result = self._control(
            session,
            source,
            {"version": 1, "action": "status"},
            probe=True,
        )
        if (
            result is None
            or result.get("protocol") != 1
            or result.get("downloadsSupported") is not True
        ):
            return None
        public_url = result.get("publicUrl")
        secure_url = (
            isinstance(public_url, str)
            and public_url.startswith("https://")
        )
        explicit_insecure_url = (
            isinstance(public_url, str)
            and public_url.startswith("http://")
            and result.get("insecureHttp") is True
        )
        if not secure_url and not explicit_insecure_url:
            return None
        return result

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
                archive_path = f"/tmp/{archive_name}"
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

    @staticmethod
    def _cleanup_archive(sftp: Any, path: str | None) -> None:
        if path is None:
            return
        try:
            sftp.remove(path)
        except Exception:
            pass


direct_download_service = DirectDownloadService()
