from __future__ import annotations

import json
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.sessions import AuthSession


AGENT_COMMAND = 'python3 "$HOME/.local/bin/opsdeck-upload-agent" control'
CONTROL_TIMEOUT_SECONDS = 20


def is_supported_agent_url(status: dict[str, Any]) -> bool:
    public_url = status.get("publicUrl")
    secure_url = (
        isinstance(public_url, str) and public_url.startswith("https://")
    )
    explicit_insecure_url = (
        isinstance(public_url, str)
        and public_url.startswith("http://")
        and status.get("insecureHttp") is True
    )
    return secure_url or explicit_insecure_url


def call_agent_control(
    session: AuthSession,
    source: str,
    payload: dict[str, Any],
    *,
    probe: bool = False,
    connect_error: str = "无法连接目标服务器直传端",
    rejected_error: str = "目标服务器直传端拒绝了请求",
    invalid_response_error: str = "目标服务器直传端返回了无效响应",
    failed_error: str = "目标服务器直传端操作失败",
) -> dict[str, Any] | None:
    """Execute one JSON control request against the remote upload agent."""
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
        raise ApiError(ErrorCode.SERVER_NOT_CONNECTED, connect_error) from None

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
            (message or rejected_error)[-500:],
        )

    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        if probe:
            return None
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            invalid_response_error,
        ) from None

    if not isinstance(result, dict) or not result.get("ok"):
        if probe:
            return None
        message = (
            result.get("message") if isinstance(result, dict) else None
        )
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            str(message or failed_error),
        )
    return result


def probe_agent_status(
    control_fn: Any,
    session: AuthSession,
    source: str,
    *,
    require_downloads: bool = False,
) -> dict[str, Any] | None:
    """Query agent status and validate protocol, capabilities, and publicUrl."""
    result = control_fn(
        session,
        source,
        {"version": 1, "action": "status"},
        probe=True,
    )
    if result is None or result.get("protocol") != 1:
        return None
    if require_downloads:
        if result.get("downloadsSupported") is not True:
            return None
        if result.get("resumableDownloadsSupported") is not True:
            return None
        if result.get("downloadProgressSupported") is not True:
            return None
        if result.get("downloadCancellationSupported") is not True:
            return None
    if not is_supported_agent_url(result):
        return None
    return result
