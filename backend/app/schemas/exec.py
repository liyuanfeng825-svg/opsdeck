from datetime import datetime
from typing import Literal, Optional

from pydantic import Field

from .common import ApiModel


ExecMode = Literal["cmd", "script"]
ExecBatchStatus = Literal["pending", "running", "finished", "cancelled"]
ExecServerStatus = Literal[
    "pending", "running", "success", "failed", "timeout", "cancelled"
]
ExecScriptStatus = Literal[
    "pending", "running", "success", "failed", "timeout", "cancelled"
]


class ExecTarget(ApiModel):
    server_id: str
    terminal_id: str


class ExecScript(ApiModel):
    name: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=512_000)


class ExecBatchReq(ApiModel):
    targets: list[ExecTarget] = Field(min_length=1, max_length=32)
    mode: ExecMode
    cmd: Optional[str] = Field(default=None, max_length=64_000)
    scripts: list[ExecScript] = Field(default_factory=list, max_length=20)
    timeout_sec: int = Field(default=30, ge=1, le=3600)


class ExecCreateResp(ApiModel):
    batch_id: str


class ExecScriptResult(ApiModel):
    index: int
    name: str
    status: ExecScriptStatus
    exit_code: Optional[int] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class ExecServerResult(ApiModel):
    server_id: str
    terminal_id: str
    status: ExecServerStatus
    exit_code: Optional[int] = None
    scripts: list[ExecScriptResult]
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class ExecBatchTask(ApiModel):
    batch_id: str
    status: ExecBatchStatus
    results: list[ExecServerResult]
    started_at: datetime
    finished_at: Optional[datetime] = None
