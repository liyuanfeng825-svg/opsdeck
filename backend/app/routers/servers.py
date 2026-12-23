from secrets import token_hex
from time import perf_counter
from typing import Annotated

from fastapi import APIRouter, Depends

from app.core.auth import require_session
from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    AddServerReq,
    AddServerResp,
    ApiResponse,
    ServerInfo,
    ServerListResp,
    TestServerReq,
    TestServerResp,
)
from app.services import (
    AuthSession,
    SSHCredentials,
    connect_ssh_credentials,
    configured_server_store,
)
from app.services.direct_agent_config import direct_agent_provisioner
from app.services.direct_mesh import direct_mesh_service

router = APIRouter(prefix="/api/servers", tags=["服务器"])


def _ensure_direct_agent(
    session: AuthSession,
    server_id: str,
) -> str | None:
    try:
        direct_agent_provisioner.ensure_server(
            session,
            server_id,
            page_origin=session.page_origin,
        )
    except Exception as exc:
        message = str(exc) or "浏览器直传端配置失败"
        session.note_error(server_id, message)
        return message
    return None


def _repair_connected_servers(session: AuthSession) -> None:
    connected = [
        record.server.id
        for record in session.records_snapshot()
        if record.is_connected()
    ]
    if not connected:
        return
    mesh_error: str | None = None
    with session.mesh_lock:
        try:
            direct_mesh_service.ensure_session(session)
        except Exception as exc:
            mesh_error = str(exc) or "服务器互传关系仍未恢复"
        for server_id in connected:
            agent_error: str | None = None
            try:
                direct_agent_provisioner.ensure_server(
                    session,
                    server_id,
                    page_origin=session.page_origin,
                )
            except Exception as exc:
                agent_error = (
                    str(exc) or "浏览器直传端配置仍未恢复"
                )
            errors = [
                message
                for message in (mesh_error, agent_error)
                if message
            ]
            session.note_error(
                server_id,
                "；".join(errors) if errors else None,
            )


def _credentials_for(
    session: AuthSession,
    auth_mode: str,
    password: str | None,
    private_key: str | None,
) -> SSHCredentials:
    try:
        return session.credentials_for(auth_mode, password, private_key)
    except ValueError:
        raise ApiError(
            ErrorCode.AUTH_FAILED,
            "独立认证需要填写密码或私钥",
        ) from None


@router.get("", response_model=ApiResponse[ServerListResp])
def list_servers(
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ServerListResp]:
    data = ServerListResp(servers=session.list_servers())
    return ApiResponse[ServerListResp](data=data)


@router.post("", response_model=ApiResponse[AddServerResp])
def add_server(
    req: AddServerReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[AddServerResp]:
    if session.find_by_endpoint(req.host, req.port, req.user):
        raise ApiError(
            ErrorCode.SERVER_ALREADY_EXISTS,
            "服务器已存在",
        )
    if configured_server_store.find_by_endpoint(
        req.host,
        req.port,
        req.user,
    ):
        raise ApiError(
            ErrorCode.SERVER_ALREADY_EXISTS,
            "服务器已存在",
        )
    credentials = _credentials_for(
        session,
        req.auth_mode,
        req.password,
        req.private_key,
    )
    connection = connect_ssh_credentials(
        req.host,
        req.port,
        req.user,
        credentials,
    )
    config_id: str | None = None
    if req.save_as_fixed:
        try:
            configured = configured_server_store.create(
                name=req.name,
                host=req.host,
                port=req.port,
                user=req.user,
                auth_mode=req.auth_mode,
                credentials=credentials,
                note=req.note,
            )
        except Exception:
            connection.close()
            raise
        config_id = configured.id
    server = ServerInfo(
        id=config_id or f"srv-{token_hex(5)}",
        name=req.name,
        host=req.host,
        port=req.port,
        user=req.user,
        status="connected",
        is_fixed=req.save_as_fixed,
    )
    try:
        record = session.add_server(
            server,
            connection,
            credentials,
            is_fixed=req.save_as_fixed,
        )
    except Exception:
        if config_id is not None:
            configured_server_store.delete(config_id)
        connection.close()
        raise
    try:
        with session.mesh_lock:
            direct_mesh_service.ensure_session(session)
            _ensure_direct_agent(session, server.id)
    except Exception:
        try:
            session.remove_server(server.id)
        except Exception:
            connection.close()
        if config_id is not None:
            configured_server_store.delete(config_id)
        raise
    return ApiResponse[AddServerResp](
        data=AddServerResp(server=record.server)
    )


@router.post("/test", response_model=ApiResponse[TestServerResp])
def test_server(
    req: TestServerReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TestServerResp]:
    credentials = _credentials_for(
        session,
        req.auth_mode,
        req.password,
        req.private_key,
    )
    started = perf_counter()
    connection = connect_ssh_credentials(
        req.host,
        req.port,
        req.user,
        credentials,
    )
    try:
        duration_ms = round((perf_counter() - started) * 1000)
    finally:
        connection.close()
    return ApiResponse[TestServerResp](
        data=TestServerResp(
            ok=True,
            duration_ms=duration_ms,
            message="连接成功",
        )
    )


@router.post("/refresh", response_model=ApiResponse[ServerListResp])
def refresh_servers(
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ServerListResp]:
    _repair_connected_servers(session)
    data = ServerListResp(servers=session.list_servers())
    return ApiResponse[ServerListResp](data=data)


@router.post(
    "/{server_id}/reconnect",
    response_model=ApiResponse[AddServerResp],
)
def reconnect_server(
    server_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[AddServerResp]:
    record = session.get_record(server_id)
    try:
        connection = connect_ssh_credentials(
            record.server.host,
            record.server.port,
            record.server.user,
            record.credentials,
        )
    except Exception:
        session.mark_failed(server_id)
        raise
    record = session.replace_connection(server_id, connection)
    mesh_error: str | None = None
    with session.mesh_lock:
        try:
            direct_mesh_service.ensure_session(session)
        except Exception as exc:
            mesh_error = str(exc) or "服务器互传关系仍未恢复"
        agent_error = _ensure_direct_agent(session, server_id)
        errors = [
            message
            for message in (mesh_error, agent_error)
            if message
        ]
        session.note_error(
            server_id,
            "；".join(errors) if errors else None,
        )
    return ApiResponse[AddServerResp](
        data=AddServerResp(server=record.server)
    )


@router.delete(
    "/{server_id}",
    response_model=ApiResponse[dict[str, str]],
)
def delete_server(
    server_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[dict[str, str]]:
    record = session.get_record(server_id)
    session.remove_server(server_id)
    if record.is_fixed:
        configured_server_store.delete(server_id)
    return ApiResponse[dict[str, str]](
        data={"id": server_id, "status": "deleted"}
    )
