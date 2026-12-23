from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.auth import require_session
from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    ApiResponse,
    ArchiveTask,
    CompressReq,
    CompressResp,
    CopyReq,
    CopyResp,
    DeleteReq,
    DeleteResp,
    ExtractReq,
    ExtractResp,
    FailedItem,
    ListResp,
    MkdirReq,
    MkdirResp,
    RenameReq,
    RenameResp,
    RestoreResp,
    TrashItemReq,
    TrashClearResp,
    TrashClearReq,
    TrashListResp,
    TrashReq,
    TrashResp,
    TransferEndpoint,
    TransferReq,
)
from app.services import (
    AuthSession,
    archive_task_service,
    file_service,
    transfer_service,
)

router = APIRouter(prefix="/api/fs", tags=["文件"])


def _validate_path(path: str) -> None:
    if not path.startswith("/") or ".." in PurePosixPath(path).parts:
        raise ApiError(ErrorCode.PATH_INVALID)


@router.get("/list", response_model=ApiResponse[ListResp])
def list_files(
    session: Annotated[AuthSession, Depends(require_session)],
    source: str = Query(default="local"),
    path: str = Query(default="/"),
) -> ApiResponse[ListResp]:
    data = file_service.list(source, path, session)
    return ApiResponse[ListResp](data=data)


@router.post("/mkdir", response_model=ApiResponse[MkdirResp])
def make_directory(
    req: MkdirReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[MkdirResp]:
    data = file_service.mkdir(req.source, req.path, req.name, session)
    return ApiResponse[MkdirResp](data=data)


@router.post("/delete", response_model=ApiResponse[DeleteResp])
def delete_files(
    req: DeleteReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[DeleteResp]:
    data = file_service.delete(
        req.source,
        req.path,
        req.names,
        session,
        recursive=req.recursive,
    )
    return ApiResponse[DeleteResp](data=data)


@router.post("/copy", response_model=ApiResponse[CopyResp])
def copy_files(
    req: CopyReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[CopyResp]:
    _validate_path(req.from_path)
    _validate_path(req.to_path)

    transfer_type = "local_copy" if req.source == "local" else "server_copy"
    task_id = transfer_service.create(
        session.session_id,
        session,
        TransferReq(
            type=transfer_type,
            from_info=TransferEndpoint(
                source=req.source,
                path=req.from_path,
                paths=req.names,
            ),
            to_info=TransferEndpoint(
                source=req.source,
                path=req.to_path,
            ),
            operation="copy",
            overwrite=req.overwrite,
        ),
    )
    task = transfer_service.get_task(session.session_id, task_id)
    copied = [
        item.name for item in task.items if item.status == "success"
    ]
    failed = [
        FailedItem(name=item.name, error=item.error or "复制失败")
        for item in task.items
        if item.status != "success"
    ]
    return ApiResponse[CopyResp](
        data=CopyResp(copied=copied, failed=failed)
    )


@router.post("/rename", response_model=ApiResponse[RenameResp])
def rename_file(
    req: RenameReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[RenameResp]:
    data = file_service.rename(
        req.source,
        req.path,
        req.name,
        req.new_name,
        session,
    )
    return ApiResponse[RenameResp](data=data)


@router.post("/compress", response_model=ApiResponse[CompressResp])
def compress_files(
    req: CompressReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[CompressResp]:
    data = file_service.compress(
        req.source,
        req.path,
        req.names,
        req.archive_name,
        session,
    )
    return ApiResponse[CompressResp](data=data)


@router.post("/extract", response_model=ApiResponse[ExtractResp])
def extract_file(
    req: ExtractReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ExtractResp]:
    _validate_path(req.destination)
    data = file_service.extract(
        req.source,
        req.path,
        req.name,
        req.destination,
        session,
        output_name=req.output_name,
    )
    return ApiResponse[ExtractResp](data=data)


@router.post("/compress/tasks", response_model=ApiResponse[ArchiveTask])
def start_compress_task(
    req: CompressReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ArchiveTask]:
    data = archive_task_service.start_compress(session, req)
    return ApiResponse[ArchiveTask](data=data)


@router.post("/extract/tasks", response_model=ApiResponse[ArchiveTask])
def start_extract_task(
    req: ExtractReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ArchiveTask]:
    _validate_path(req.destination)
    data = archive_task_service.start_extract(session, req)
    return ApiResponse[ArchiveTask](data=data)


@router.get("/archive-tasks/{task_id}", response_model=ApiResponse[ArchiveTask])
def get_archive_task(
    task_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ArchiveTask]:
    data = archive_task_service.get(session.session_id, task_id)
    return ApiResponse[ArchiveTask](data=data)


@router.post(
    "/archive-tasks/{task_id}/cancel",
    response_model=ApiResponse[ArchiveTask],
)
def cancel_archive_task(
    task_id: str,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[ArchiveTask]:
    data = archive_task_service.cancel(session.session_id, task_id)
    return ApiResponse[ArchiveTask](data=data)


@router.post("/trash", response_model=ApiResponse[TrashResp])
def move_to_trash(
    req: TrashReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TrashResp]:
    data = file_service.trash(
        req.source,
        req.path,
        req.names,
        session,
    )
    return ApiResponse[TrashResp](data=data)


@router.get("/trash", response_model=ApiResponse[TrashListResp])
def list_trash(
    session: Annotated[AuthSession, Depends(require_session)],
    source: str = Query(default="local"),
) -> ApiResponse[TrashListResp]:
    data = file_service.list_trash(source, session)
    return ApiResponse[TrashListResp](data=data)


@router.post("/trash/restore", response_model=ApiResponse[RestoreResp])
def restore_trash(
    req: TrashItemReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[RestoreResp]:
    data = file_service.restore_trash(req.source, req.id, session)
    return ApiResponse[RestoreResp](data=data)


@router.post("/trash/delete", response_model=ApiResponse[None])
def delete_trash(
    req: TrashItemReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[None]:
    file_service.delete_trash_item(req.source, req.id, session)
    return ApiResponse[None](data=None)


@router.post("/trash/clear", response_model=ApiResponse[TrashClearResp])
def clear_trash(
    req: TrashClearReq,
    session: Annotated[AuthSession, Depends(require_session)],
) -> ApiResponse[TrashClearResp]:
    data = file_service.clear_trash(req.source, session)
    return ApiResponse[TrashClearResp](data=data)
