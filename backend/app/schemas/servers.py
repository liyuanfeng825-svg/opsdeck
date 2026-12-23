from typing import Literal, Optional

from pydantic import Field, field_validator

from .auth import ServerInfo
from .common import ApiModel


class AddServerReq(ApiModel):
    """POST /api/servers"""
    name: str = Field(min_length=1, max_length=255)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=128)
    auth_mode: Literal["reuse", "own"] = "reuse"
    password: Optional[str] = None
    private_key: Optional[str] = None
    note: Optional[str] = None
    save_as_fixed: bool = False

    @field_validator("name", "host", "user")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class TestServerReq(ApiModel):
    """POST /api/servers/test"""
    host: str
    port: int = 22
    user: str
    auth_mode: Literal["reuse", "own"] = "reuse"
    password: Optional[str] = None
    private_key: Optional[str] = None


class TestServerResp(ApiModel):
    ok: bool
    duration_ms: int
    message: str


class ServerItem(ApiModel):
    id: str
    name: str
    host: str
    port: int
    user: str
    status: Literal["connected", "connecting", "failed", "disconnected"]
    is_main: bool = False
    is_fixed: bool = False
    error: Optional[str] = None


class AddServerResp(ApiModel):
    server: ServerInfo


class ServerListResp(ApiModel):
    """GET /api/servers"""
    servers: list[ServerItem]
