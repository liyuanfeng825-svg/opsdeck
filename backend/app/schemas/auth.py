from typing import Literal, Optional

from pydantic import Field, field_validator, model_validator

from .common import ApiModel


class LoginReq(ApiModel):
    """POST /api/login"""
    name: str = Field(
        default="主服务器",
        min_length=1,
        max_length=255,
    )
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=128)
    auth_type: Literal["password", "key"] = "password"
    password: Optional[str] = None
    private_key: Optional[str] = None

    @field_validator("name", "host", "user")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value

    @model_validator(mode="after")
    def validate_credentials(self) -> "LoginReq":
        if self.auth_type == "password" and not self.password:
            raise ValueError("密码不能为空")
        if self.auth_type == "key" and not (self.private_key or "").strip():
            raise ValueError("私钥内容不能为空")
        return self


class ServerInfo(ApiModel):
    id: str
    name: str
    host: str
    port: int
    user: str
    status: Literal["connected", "connecting", "failed", "disconnected"]
    is_fixed: bool = False


class LoginResp(ApiModel):
    session_id: str
    server: ServerInfo
