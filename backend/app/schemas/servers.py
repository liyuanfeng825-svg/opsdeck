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


class HardwareCpuInfo(ApiModel):
    model: Optional[str] = None
    architecture: Optional[str] = None
    physical_cores: Optional[int] = Field(default=None, ge=1)
    logical_cores: Optional[int] = Field(default=None, ge=1)
    usage_percent: Optional[float] = Field(default=None, ge=0, le=100)


class HardwareMemoryInfo(ApiModel):
    total_bytes: int = Field(default=0, ge=0)
    used_bytes: int = Field(default=0, ge=0)
    available_bytes: int = Field(default=0, ge=0)


class HardwareDiskSummary(ApiModel):
    total_bytes: int = Field(default=0, ge=0)
    used_bytes: int = Field(default=0, ge=0)
    available_bytes: int = Field(default=0, ge=0)
    usage_percent: Optional[float] = Field(default=None, ge=0, le=100)


class HardwareGpuInfo(ApiModel):
    index: int = Field(default=0, ge=0)
    name: Optional[str] = None
    kind: Optional[Literal["integrated", "discrete", "unknown"]] = None
    pci_address: Optional[str] = None
    vendor_id: Optional[str] = None
    device_id: Optional[str] = None
    driver: Optional[str] = None
    metrics_status: Optional[
        Literal["live", "needs_driver", "unsupported", "error"]
    ] = None
    metrics_source: Optional[str] = None
    metrics_reason: Optional[str] = None
    usage_percent: Optional[float] = Field(default=None, ge=0, le=100)
    memory_used_bytes: Optional[int] = Field(default=None, ge=0)
    memory_total_bytes: Optional[int] = Field(default=None, ge=0)


class HardwareDriverProvisioning(ApiModel):
    state: Literal[
        "checking",
        "installing",
        "installed",
        "restart_required",
        "unsupported",
        "error",
    ]
    message: str
    packages: list[str] = Field(default_factory=list)
    updated_at: int


HardwareSnapshotStatus = Literal[
    "ok",
    "partial",
    "unsupported",
    "error",
    "disconnected",
]


class ServerHardwareSnapshot(ApiModel):
    server_id: str
    server_name: str
    host: str
    status: HardwareSnapshotStatus
    collected_at: Optional[int] = None
    latency_ms: int = Field(default=0, ge=0)
    stale: bool = False
    cpu: HardwareCpuInfo = Field(default_factory=HardwareCpuInfo)
    memory: HardwareMemoryInfo = Field(default_factory=HardwareMemoryInfo)
    disk_summary: HardwareDiskSummary = Field(
        default_factory=HardwareDiskSummary
    )
    gpus: list[HardwareGpuInfo] = Field(default_factory=list)
    driver_provisioning: Optional[HardwareDriverProvisioning] = None
    warnings: list[str] = Field(default_factory=list)
    error: Optional[str] = None
