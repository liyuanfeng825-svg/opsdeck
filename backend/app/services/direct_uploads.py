from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.direct_agent_client import (
    call_agent_control,
    probe_agent_status,
)
from app.services.files import normalize_path, validate_name
from app.services.sessions import AuthSession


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
        return call_agent_control(
            session,
            source,
            payload,
            probe=probe,
            connect_error="无法连接目标上传端控制通道",
            rejected_error="目标上传端拒绝了控制请求",
            invalid_response_error="目标上传端返回了无效响应",
            failed_error="目标上传端操作失败",
        )

    def status(
        self,
        session: AuthSession,
        source: str,
    ) -> dict[str, Any] | None:
        return probe_agent_status(self._control, session, source)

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
