import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.errors import ApiError, ErrorCode
from app.services import (
    execution_service,
    open_terminal_session,
    session_store,
    terminal_session_store,
)


router = APIRouter(tags=["终端"])
TERMINAL_AUTH_TIMEOUT_SECONDS = 5


@router.websocket("/ws/terminal")
async def terminal_websocket(
    websocket: WebSocket,
    server_id: Annotated[str, Query(alias="serverId")],
    terminal_id: Annotated[str, Query(alias="sessionId")],
    cwd: Annotated[str, Query()] = "/",
    cols: Annotated[int, Query(ge=20, le=500)] = 100,
    rows: Annotated[int, Query(ge=5, le=300)] = 24,
) -> None:
    await websocket.accept()
    try:
        authentication = await asyncio.wait_for(
            websocket.receive_json(),
            timeout=TERMINAL_AUTH_TIMEOUT_SECONDS,
        )
        token = authentication.get("token")
        if (
            authentication.get("type") != "auth"
            or not isinstance(token, str)
            or not token
        ):
            raise ApiError(
                ErrorCode.AUTH_FAILED,
                "终端连接缺少认证消息",
            )
        auth_session = session_store.get(token)
        terminal = open_terminal_session(
            auth_session,
            terminal_id,
            server_id,
            cwd,
            cols,
            rows,
        )
    except WebSocketDisconnect:
        return
    except asyncio.TimeoutError:
        await websocket.send_json(
            {
                "type": "error",
                "code": int(ErrorCode.AUTH_FAILED),
                "message": "终端连接认证超时",
            }
        )
        await websocket.close(code=1008)
        return
    except ApiError as exc:
        await websocket.send_json(
            {"type": "error", "code": int(exc.code), "message": exc.message}
        )
        await websocket.close(code=1008)
        return

    await websocket.send_json({"type": "ready"})

    async def forward_input() -> None:
        while True:
            event = await websocket.receive()
            if event["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            raw_input = event.get("bytes")
            if raw_input is not None:
                terminal.send(raw_input)
                continue
            text = event.get("text")
            if text is None:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                continue
            message_type = message.get("type")
            # Keep the previous JSON input form as a compatibility path for
            # clients opened before an in-place frontend upgrade.
            if message_type == "input":
                terminal.send(str(message.get("data", "")).encode("utf-8"))
            elif message_type == "resize":
                terminal.resize(
                    max(20, min(500, int(message.get("cols", 100)))),
                    max(5, min(300, int(message.get("rows", 24)))),
                )

    async def forward_output() -> None:
        while True:
            chunk = await asyncio.to_thread(terminal.recv)
            if not chunk:
                return
            visible, markers = terminal.filter_output(chunk)
            for marker in markers:
                execution_service.handle_marker(
                    terminal.terminal_id,
                    marker,
                )
            if visible:
                await websocket.send_bytes(visible)

    tasks = [
        asyncio.create_task(forward_input()),
        asyncio.create_task(forward_output()),
    ]
    try:
        _, pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        terminal_session_store.remove(terminal.terminal_id)
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
