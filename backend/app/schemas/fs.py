from typing import Literal, Optional
from .common import ApiModel, FailedItem


class Entry(ApiModel):
    name: str
    type: Literal["file", "dir"]
    size: Optional[int] = None
    mtime: Optional[float] = None
    mode: Optional[str] = None


class ListResp(ApiModel):
    """GET /api/fs/list?source=local|{serverId}&path=/abs"""
    path: str
    entries: list[Entry]


class MkdirReq(ApiModel):
    """POST /api/fs/mkdir"""
    source: str
    path: str
    name: str


class MkdirResp(ApiModel):
    path: str


class DeleteReq(ApiModel):
    """POST /api/fs/delete"""
    source: str
    path: str
    names: list[str]
    recursive: bool = False


class DeleteResp(ApiModel):
    deleted: list[str]
    failed: list[FailedItem]


class CopyReq(ApiModel):
    """POST /api/fs/copy —— 同一服务器内复制"""
    source: str
    from_path: str
    to_path: str
    names: list[str]
    overwrite: bool = False


class CopyResp(ApiModel):
    copied: list[str]
    failed: list[FailedItem]


class RenameReq(ApiModel):
    source: str
    path: str
    name: str
    new_name: str


class RenameResp(ApiModel):
    path: str


class CompressReq(ApiModel):
    source: str
    path: str
    names: list[str]
    archive_name: str


class CompressResp(ApiModel):
    path: str


class ExtractReq(ApiModel):
    source: str
    path: str
    name: str
    destination: str
    output_name: Optional[str] = None


class ExtractResp(ApiModel):
    destination: str


ArchiveTaskKind = Literal["compress", "extract"]
ArchiveTaskStatus = Literal[
    "queued", "running", "cancelling", "success", "failed", "cancelled"
]
ArchiveTaskStage = Literal[
    "queued", "scanning", "compressing", "extracting", "finalizing", "finished"
]


class ArchiveTask(ApiModel):
    task_id: str
    kind: ArchiveTaskKind
    status: ArchiveTaskStatus
    stage: ArchiveTaskStage
    progress: float
    done_bytes: int
    total_bytes: int
    output_path: Optional[str] = None
    message: str
    started_at: float
    finished_at: Optional[float] = None


class TrashReq(ApiModel):
    source: str
    path: str
    names: list[str]


class TrashResp(ApiModel):
    trashed: list[str]
    failed: list[FailedItem]


class TrashEntry(ApiModel):
    id: str
    name: str
    original_path: str
    deleted_at: float
    type: Literal["file", "dir"]


class TrashListResp(ApiModel):
    entries: list[TrashEntry]


class TrashItemReq(ApiModel):
    source: str
    id: str


class RestoreResp(ApiModel):
    path: str


class TrashClearResp(ApiModel):
    deleted: int


class TrashClearReq(ApiModel):
    source: str
