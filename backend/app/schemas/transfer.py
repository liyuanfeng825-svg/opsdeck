from datetime import datetime
from typing import Literal, Optional
from pydantic import Field
from .common import ApiModel

TransferType = Literal["upload", "download", "server_copy", "local_copy"]
TransferOperation = Literal["copy", "move"]
TransferStatus = Literal[
    "queued", "transferring", "paused", "success", "failed", "cancelled"
]
TransferRoute = Literal["direct", "relay"]
TransferStage = Literal["packing", "transferring", "unpacking"]


class TransferEndpoint(ApiModel):
    """传输端点。source 为 "local" 或 serverId"""
    source: str
    path: Optional[str] = None
    paths: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    dir: Optional[str] = None


class TransferReq(ApiModel):
    """
    POST /api/transfer
    type=upload        from_info.source="local"      to_info.source={serverId}
    type=download      from_info.source={serverId}   to_info.source="local"
    type=server_copy   from_info.source={serverId}   to_info.source={serverId}
    type=local_copy    from_info.source="local"      to_info.source="local"
    files 为 from_info.path 下的文件名或目录名列表
    """
    type: TransferType
    from_info: TransferEndpoint = Field(alias="from")
    to_info: TransferEndpoint = Field(alias="to")
    operation: TransferOperation = "copy"
    overwrite: bool = False


class TransferCreateResp(ApiModel):
    task_id: str


class UploadInitFile(ApiModel):
    relative_path: str
    size: int = Field(ge=0)


class UploadInitReq(ApiModel):
    to_source: str
    to_path: str
    files: list[UploadInitFile] = Field(min_length=1)
    overwrite: bool = False
    allow_direct: bool = True


class UploadInitResp(ApiModel):
    upload_id: str
    task_id: str
    total_bytes: int
    direct: Optional["DirectUploadGrant"] = None


class DirectUploadSegment(ApiModel):
    file_index: int
    offset: int = Field(ge=0)
    length: int = Field(gt=0)


class DirectUploadGrant(ApiModel):
    """短期信息，用于浏览器直接连接目标服务器上的上传端。"""

    agent_url: str
    ticket: str
    file_index: int
    offset: int
    length: int
    expires_at: float
    lease_seconds: int
    ticket_seconds: int
    part_bytes: int
    segments: list[DirectUploadSegment] = Field(default_factory=list)


class DirectUploadActionReq(ApiModel):
    source: str


class DirectUploadTicket(ApiModel):
    value: str
    file_index: int
    offset: int
    length: int
    expires_at: float
    segments: list[DirectUploadSegment] = Field(default_factory=list)


class TransferItem(ApiModel):
    name: str
    status: TransferStatus
    error: Optional[str] = None


class TransferTask(ApiModel):
    task_id: str
    type: TransferType
    operation: TransferOperation = "copy"
    status: TransferStatus
    route: Optional[TransferRoute] = None
    route_reason: Optional[str] = None
    stage: Optional[TransferStage] = None
    progress: float
    total_bytes: int
    done_bytes: int
    speed: float
    items: list[TransferItem]
    started_at: datetime
    finished_at: Optional[datetime] = None


class DirectUploadReceipt(ApiModel):
    file_index: int
    offset: int
    length: int
    sha256: str
    segments: list[DirectUploadSegment] = Field(default_factory=list)


class DirectUploadControlResp(ApiModel):
    task: TransferTask
    ticket: Optional[DirectUploadTicket] = None
    receipt: Optional[DirectUploadReceipt] = None


class DownloadReq(ApiModel):
    """POST /api/transfer/download"""
    source: str
    path: str
    names: list[str]


class DirectDownloadGrant(ApiModel):
    """浏览器直接从服务器读取文件或压缩包的一次性授权。"""

    agent_url: str
    ticket: str
    filename: str
    size: int
    expires_at: float
    download_id: str


DirectDownloadStateName = Literal[
    "ready", "transferring", "success", "cancelled", "expired"
]


class DirectDownloadActionReq(ApiModel):
    source: str


class DirectDownloadStatus(ApiModel):
    """目标端原生下载的发送进度与终态。"""

    download_id: str
    filename: str
    status: DirectDownloadStateName
    done_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    expires_at: float
