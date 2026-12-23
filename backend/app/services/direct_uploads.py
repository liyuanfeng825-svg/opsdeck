from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.files import normalize_path, validate_name
from app.services.sessions import AuthSession


AGENT_COMMAND = (
    'python3 "$HOME/.local/bin/opsdeck-upload-agent" control'
)
CONTROL_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class DirectUploadGrant:
    agent_url: str
    ticket: str
    file_index: int
    offset: int
    length: int
    expires_at: float
    lease_seconds: int
    ticket_seconds: int
    part_bytes: int
    segments: tuple[dict[str, int], ...] = ()


class DirectUploadService:
    """通过已认证的 SSH 连接控制目标服务器上的上传端。

    控制消息很小，文件内容不经过这里。上传端只接受由本机控制命令
    创建的任务和一次性分片凭证。
    """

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
                "无法连接目标上传端控制通道",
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
            message = message or "目标上传端拒绝了控制请求"
            raise ApiError(ErrorCode.INTERNAL_ERROR, message[-500:])
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            if probe:
                return None
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标上传端返回了无效响应",
            ) from None
        if not isinstance(result, dict) or not result.get("ok"):
            if probe:
                return None
            message = (
                result.get("message")
                if isinstance(result, dict)
                else None
            )
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                message or "目标上传端操作失败",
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
        if result is None or result.get("protocol") != 1:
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
        target_path: str,
        files: list[tuple[str, int]],
        overwrite: bool,
    ) -> tuple[str, str, int, DirectUploadGrant] | None:
        status = self.status(session, source)
        if status is None:
            return None

        base = normalize_path(target_path)
        normalized: list[tuple[str, int]] = []
        seen: set[str] = set()
        for relative_path, size in files:
            parts = relative_path.replace("\\", "/").split("/")
            if (
                not parts
                or any(part in {"", ".", ".."} for part in parts)
            ):
                raise ApiError(ErrorCode.PATH_INVALID, "上传路径无效")
            for part in parts:
                validate_name(part)
            relative = "/".join(parts)
            if relative in seen:
                raise ApiError(ErrorCode.PATH_INVALID, "上传文件路径重复")
            seen.add(relative)
            if size < 0:
                raise ApiError(ErrorCode.PATH_INVALID, "上传文件大小无效")
            normalized.append((relative, size))

        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "create",
                "targetPath": base,
                "overwrite": overwrite,
                "batchUploads": True,
                "files": [
                    {"relativePath": relative, "size": size}
                    for relative, size in normalized
                ],
            },
        )
        assert result is not None
        try:
            ticket = result["ticket"]
            raw_segments = ticket.get("segments")
            if isinstance(raw_segments, list) and raw_segments:
                segments = tuple(
                    {
                        "file_index": int(segment["fileIndex"]),
                        "offset": int(segment["offset"]),
                        "length": int(segment["length"]),
                    }
                    for segment in raw_segments
                )
            else:
                # 兼容尚未支持合批的 agent：一个票据仍按一个文件区间处理。
                segments = (
                    {
                        "file_index": int(ticket["fileIndex"]),
                        "offset": int(ticket["offset"]),
                        "length": int(ticket["length"]),
                    },
                )
            grant = DirectUploadGrant(
                agent_url=status["publicUrl"].rstrip("/"),
                ticket=ticket["value"],
                file_index=int(ticket["fileIndex"]),
                offset=int(ticket["offset"]),
                length=int(ticket["length"]),
                expires_at=float(ticket["expiresAt"]),
                lease_seconds=int(status["leaseSeconds"]),
                ticket_seconds=int(status["ticketSeconds"]),
                part_bytes=int(status["partBytes"]),
                segments=segments,
            )
            return (
                str(result["uploadId"]),
                str(result["taskId"]),
                int(result["totalBytes"]),
                grant,
            )
        except (KeyError, TypeError, ValueError):
            if result.get("uploadId"):
                try:
                    self.cancel(
                        session,
                        source,
                        str(result["uploadId"]),
                    )
                except Exception:
                    pass
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "目标上传端返回了不完整的上传任务",
            ) from None

    def renew(
        self,
        session: AuthSession,
        source: str,
        upload_id: str,
    ) -> dict[str, Any]:
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "renew",
                "uploadId": upload_id,
            },
        )
        assert result is not None
        return result

    def recover(
        self,
        session: AuthSession,
        source: str,
        upload_id: str,
    ) -> dict[str, Any]:
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "recover",
                "uploadId": upload_id,
            },
        )
        assert result is not None
        return result

    def cancel(
        self,
        session: AuthSession,
        source: str,
        upload_id: str,
    ) -> dict[str, Any]:
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "cancel",
                "uploadId": upload_id,
            },
        )
        assert result is not None
        return result

    def complete(
        self,
        session: AuthSession,
        source: str,
        upload_id: str,
    ) -> dict[str, Any]:
        # 完成动作是幂等的。租约过期后先续租，但最终提交仍由
        # 上传端核对完整区间和当前权限。
        try:
            self.renew(session, source, upload_id)
        except ApiError:
            pass
        result = self._control(
            session,
            source,
            {
                "version": 1,
                "action": "finalize",
                "uploadId": upload_id,
            },
        )
        assert result is not None
        return result


def task_from_agent(state: dict[str, Any]) -> dict[str, Any]:
    """把上传端的公开进度转换成现有的 TransferTask 结构。"""

    status = state.get("status", "failed")
    allowed = {
        "queued",
        "transferring",
        "paused",
        "success",
        "failed",
        "cancelled",
    }
    if status not in allowed:
        status = "failed"
    items: list[dict[str, Any]] = []
    for item in state.get("files", []):
        done = int(item.get("offset", 0)) >= int(item.get("size", 0))
        if status == "success":
            item_status = "success"
        elif status == "cancelled":
            item_status = "cancelled"
        elif status == "failed":
            item_status = "failed"
        else:
            item_status = "success" if done else "transferring"
        entry: dict[str, Any] = {
            "name": str(item.get("relativePath", "upload.bin")),
            "status": item_status,
        }
        if item.get("error"):
            entry["error"] = str(item["error"])
        items.append(entry)
    def timestamp(value: Any) -> str:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        if isinstance(value, str) and value:
            return value
        return datetime.now(timezone.utc).isoformat()

    result = {
        "taskId": str(state.get("taskId", "")),
        "type": "upload",
        "operation": "copy",
        "status": status,
        "progress": float(state.get("progress", 0)),
        "totalBytes": int(state.get("totalBytes", 0)),
        "doneBytes": int(state.get("doneBytes", 0)),
        "speed": float(state.get("speed", 0)),
        "items": items,
        "startedAt": timestamp(state.get("startedAt")),
    }
    if state.get("finishedAt"):
        result["finishedAt"] = timestamp(state["finishedAt"])
    return result


direct_upload_service = DirectUploadService()
