from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.core.auth import require_session
from app.core.origins import request_origin
from app.schemas import (
    ApiResponse,
    LoginReq,
    LoginResp,
)
from app.services import (
    AuthSession,
    auto_connect_service,
    connect_ssh,
    session_store,
    transfer_service,
)

router = APIRouter(prefix="/api", tags=["认证"])


@router.post("/login", response_model=ApiResponse[LoginResp])
def login(req: LoginReq, request: Request) -> ApiResponse[LoginResp]:
    connection = connect_ssh(req)
    session = session_store.create(
        req,
        connection,
        page_origin=request_origin(request),
    )
    auto_connect_service.start(session)
    transfer_service.recover_for_session(session)
    data = LoginResp(session_id=session.session_id, server=session.server)
    return ApiResponse[LoginResp](data=data)


@router.post("/logout", response_model=ApiResponse[dict[str, str]])
def logout(
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[dict[str, str]]:
    session_store.remove(session.session_id)
    return ApiResponse[dict[str, str]](data={"status": "logged_out"})
