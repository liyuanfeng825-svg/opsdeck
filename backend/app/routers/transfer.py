from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    Form,
    Query,
    UploadFile,
)
from fastapi.responses import FileResponse

from app.core.auth import require_session
from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    ApiResponse,
    DirectDownloadActionReq,
    DirectDownloadGrant,
    DirectDownloadStatus,
    DirectUploadActionReq,
    DirectUploadControlResp,
    DirectUploadGrant as DirectUploadGrantSchema,
    DirectUploadTicket,
    DirectUploadReceipt,
    DirectUploadSegment,
    DownloadReq,
    TransferCreateResp,
    TransferReq,
    TransferTask,
    UploadInitReq,
    UploadInitResp,
)
from app.services import (
    AuthSession,
    direct_download_service,
    direct_upload_service,
    task_from_agent,
    transfer_service,
)

router = APIRouter(prefix="/api/transfer", tags=["传输"])


@router.post("", response_model=ApiResponse[TransferCreateResp])
def create_transfer(
    req: TransferReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TransferCreateResp]:
    job = transfer_service.prepare_transfer(
        session.session_id,
        session,
        req,
    )
    transfer_service.submit_transfer(session, job)
    return ApiResponse[TransferCreateResp](
        data=TransferCreateResp(task_id=job.task_id)
    )


@router.post("/upload", response_model=ApiResponse[TransferCreateResp])
def upload_files(
    background_tasks: BackgroundTasks,
    session: Annotated[AuthSession, Depends(require_session)],
    files: Annotated[list[UploadFile], File()],
    to_source: Annotated[str, Form()],
    to_path: Annotated[str, Form()],
    overwrite: Annotated[bool, Form()] = False,
    relative_paths: Annotated[list[str] | None, Form()] = None,
) -> ApiResponse[TransferCreateResp]:
    raise ApiError(
        ErrorCode.INTERNAL_ERROR,
        "后端中转上传接口已停用，请使用浏览器直传上传接口",
    )


@router.post("/upload/init", response_model=ApiResponse[UploadInitResp])
def init_upload(
    req: UploadInitReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[UploadInitResp]:
    files = [
        (item.relative_path, item.size)
        for item in req.files
    ]
    direct = (
        direct_upload_service.create(
            session,
            req.to_source,
            req.to_path,
            files,
            req.overwrite,
        )
        if req.allow_direct
        else None
    )
    if direct is None:
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            "目标服务器直传端未就绪；"
            "上传不会回退到旧 SFTP 中转。"
            "请检查上传端、HTTPS 证书和允许来源",
        )
    upload_id, task_id, total_bytes, grant = direct
    return ApiResponse[UploadInitResp](
        data=UploadInitResp(
            upload_id=upload_id,
            task_id=task_id,
            total_bytes=total_bytes,
            direct=DirectUploadGrantSchema(
                agent_url=grant.agent_url,
                ticket=grant.ticket,
                file_index=grant.file_index,
                offset=grant.offset,
                length=grant.length,
                expires_at=grant.expires_at,
                lease_seconds=grant.lease_seconds,
                ticket_seconds=grant.ticket_seconds,
                part_bytes=grant.part_bytes,
                segments=[
                    DirectUploadSegment(
                        file_index=segment["file_index"],
                        offset=segment["offset"],
                        length=segment["length"],
                    )
                    for segment in (
                        grant.segments
                        or (
                            {
                                "file_index": grant.file_index,
                                "offset": grant.offset,
                                "length": grant.length,
                            },
                        )
                    )
                ],
            ),
        )
    )


def _direct_control_response(
    state: dict,
) -> DirectUploadControlResp:
    def segments_from(
        item: dict,
        *,
        fallback: bool,
    ) -> list[DirectUploadSegment]:
        raw = item.get("segments")
        if isinstance(raw, list) and raw:
            return [
                DirectUploadSegment(
                    file_index=int(segment["fileIndex"]),
                    offset=int(segment["offset"]),
                    length=int(segment["length"]),
                )
                for segment in raw
            ]
        if fallback:
            return [
                DirectUploadSegment(
                    file_index=int(item["fileIndex"]),
                    offset=int(item["offset"]),
                    length=int(item["length"]),
                )
            ]
        return []

    raw_ticket = state.get("ticket")
    ticket = None
    if isinstance(raw_ticket, dict) and raw_ticket.get("value"):
        ticket = DirectUploadTicket(
            value=str(raw_ticket["value"]),
            file_index=int(raw_ticket["fileIndex"]),
            offset=int(raw_ticket["offset"]),
            length=int(raw_ticket["length"]),
            expires_at=float(raw_ticket["expiresAt"]),
            segments=segments_from(raw_ticket, fallback=True),
        )
    raw_receipt = state.get("receipt")
    receipt = None
    if isinstance(raw_receipt, dict):
        receipt = DirectUploadReceipt(
            file_index=int(raw_receipt["fileIndex"]),
            offset=int(raw_receipt["offset"]),
            length=int(raw_receipt["length"]),
            sha256=str(raw_receipt["sha256"]),
            segments=segments_from(raw_receipt, fallback=True),
        )
    return DirectUploadControlResp(
        task=task_from_agent(state),
        ticket=ticket,
        receipt=receipt,
    )


@router.post(
    "/direct/{upload_id}/renew",
    response_model=ApiResponse[DirectUploadControlResp],
)
def renew_direct_upload(
    upload_id: str,
    req: DirectUploadActionReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectUploadControlResp]:
    state = direct_upload_service.renew(session, req.source, upload_id)
    return ApiResponse[DirectUploadControlResp](
        data=_direct_control_response(state)
    )


@router.post(
    "/direct/{upload_id}/recover",
    response_model=ApiResponse[DirectUploadControlResp],
)
def recover_direct_upload(
    upload_id: str,
    req: DirectUploadActionReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectUploadControlResp]:
    state = direct_upload_service.recover(session, req.source, upload_id)
    return ApiResponse[DirectUploadControlResp](
        data=_direct_control_response(state)
    )


@router.post(
    "/direct/{upload_id}/cancel",
    response_model=ApiResponse[DirectUploadControlResp],
)
def cancel_direct_upload(
    upload_id: str,
    req: DirectUploadActionReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectUploadControlResp]:
    state = direct_upload_service.cancel(session, req.source, upload_id)
    return ApiResponse[DirectUploadControlResp](
        data=_direct_control_response(state)
    )


@router.post(
    "/direct/{upload_id}/complete",
    response_model=ApiResponse[DirectUploadControlResp],
)
def complete_direct_upload(
    upload_id: str,
    req: DirectUploadActionReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectUploadControlResp]:
    state = direct_upload_service.complete(session, req.source, upload_id)
    return ApiResponse[DirectUploadControlResp](
        data=_direct_control_response(state)
    )


@router.post(
    "/upload/{upload_id}/chunk",
    response_model=ApiResponse[TransferTask],
)
def upload_chunk(
    upload_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
    file_index: Annotated[int, Query(ge=0)],
    offset: Annotated[int, Query(ge=0)],
    data: Annotated[bytes, Body()] = b"",
) -> ApiResponse[TransferTask]:
    raise ApiError(
        ErrorCode.INTERNAL_ERROR,
        "后端 SFTP 分片上传入口已停用，不会使用旧中转上传",
    )


@router.post(
    "/upload/{upload_id}/cancel",
    response_model=ApiResponse[TransferTask],
)
def cancel_upload(
    upload_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TransferTask]:
    raise ApiError(
        ErrorCode.INTERNAL_ERROR,
        "后端 SFTP 分片上传入口已停用",
    )


@router.post("/download")
def download_files(
    req: DownloadReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> FileResponse:
    raise ApiError(
        ErrorCode.INTERNAL_ERROR,
        "后端中转下载接口已停用，请使用浏览器直传下载接口",
    )


@router.post(
    "/download/init",
    response_model=ApiResponse[DirectDownloadGrant],
)
def init_download(
    req: DownloadReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectDownloadGrant]:
    grant = direct_download_service.create(
        session,
        req.source,
        req.path,
        req.names,
    )
    return ApiResponse[DirectDownloadGrant](
        data=DirectDownloadGrant(
            agent_url=grant.agent_url,
            ticket=grant.ticket,
            filename=grant.filename,
            size=grant.size,
            expires_at=grant.expires_at,
            download_id=grant.download_id,
        )
    )


def _download_status_response(progress: Any) -> DirectDownloadStatus:
    return DirectDownloadStatus(
        download_id=progress.download_id,
        filename=progress.filename,
        status=progress.status,
        done_bytes=progress.done_bytes,
        total_bytes=progress.total_bytes,
        expires_at=progress.expires_at,
    )


@router.get(
    "/download/{download_id}",
    response_model=ApiResponse[DirectDownloadStatus],
)
def get_download_status(
    download_id: str,
    source: Annotated[str, Query(min_length=1)],
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectDownloadStatus]:
    progress = direct_download_service.get_status(
        session,
        source,
        download_id,
    )
    return ApiResponse[DirectDownloadStatus](
        data=_download_status_response(progress)
    )


@router.post(
    "/download/{download_id}/cancel",
    response_model=ApiResponse[DirectDownloadStatus],
)
def cancel_download(
    download_id: str,
    req: DirectDownloadActionReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DirectDownloadStatus]:
    progress = direct_download_service.cancel(
        session,
        req.source,
        download_id,
    )
    return ApiResponse[DirectDownloadStatus](
        data=_download_status_response(progress)
    )


@router.post(
    "/{task_id}/cancel",
    response_model=ApiResponse[TransferTask],
)
def cancel_transfer(
    task_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TransferTask]:
    task = transfer_service.cancel_transfer(
        session.session_id,
        task_id,
    )
    return ApiResponse[TransferTask](data=task)


@router.get("/{task_id}", response_model=ApiResponse[TransferTask])
def get_transfer(
    task_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TransferTask]:
    data = transfer_service.get_task(session.session_id, task_id)
    return ApiResponse[TransferTask](data=data)
