import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.core.auth import require_session
from app.schemas import (
    ApiResponse,
    ExecBatchReq,
    ExecBatchTask,
    ExecCreateResp,
)
from app.services import AuthSession, execution_service


router = APIRouter(prefix="/api/exec", tags=["批量执行"])


@router.post("/batch", response_model=ApiResponse[ExecCreateResp])
def create_batch(
    req: ExecBatchReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ExecCreateResp]:
    batch_id = execution_service.create(session, req)
    return ApiResponse[ExecCreateResp](
        data=ExecCreateResp(batch_id=batch_id)
    )


@router.get("/batch/{batch_id}", response_model=ApiResponse[ExecBatchTask])
def get_batch(
    batch_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ExecBatchTask]:
    task = execution_service.get(session.session_id, batch_id)
    return ApiResponse[ExecBatchTask](data=task)


@router.post(
    "/batch/{batch_id}/cancel",
    response_model=ApiResponse[ExecBatchTask],
)
def cancel_batch(
    batch_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ExecBatchTask]:
    task = execution_service.cancel(session.session_id, batch_id)
    return ApiResponse[ExecBatchTask](data=task)


@router.get("/batch/{batch_id}/stream")
async def stream_batch(
    batch_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> StreamingResponse:
    async def events():
        while True:
            task = execution_service.get(session.session_id, batch_id)
            payload = json.dumps(
                task.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
            )
            yield f"data: {payload}\n\n"
            if task.status in ("finished", "cancelled"):
                break
            await asyncio.sleep(0.35)

    return StreamingResponse(events(), media_type="text/event-stream")
