from typing import Optional

from pydantic import BaseModel, Field

HOSTNAME = r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$"


class Login(BaseModel):
    email: str
    password: str


class ChangePassword(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class NodeIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    api_url: str = Field(pattern=r"^https?://")
    api_token: str = Field(min_length=16)
    bridge: str = "br0"
    tls_cert: Optional[str] = None
    enabled: bool = True
    cpu_limit: int = 0
    ram_limit_mb: int = 0
    disk_limit_gb: int = 0


class PlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    vcpus: int = Field(ge=1, le=128)
    ram_mb: int = Field(ge=256)
    disk_gb: int = Field(ge=1)
    net_speed_mbps: int = Field(default=0, ge=0)
    cpu_percent: int = Field(default=0, ge=0)
    bandwidth_gb: int = Field(default=0, ge=0)
    max_snapshots: int = Field(default=2, ge=0, le=50)
    max_backups: int = Field(default=2, ge=0, le=100)
    auto_backups_keep: int = Field(default=0, ge=0, le=60)
    overage_action: str = Field(default="throttle", pattern=r"^(none|throttle|suspend)$")
    throttle_mbps: int = Field(default=1, ge=1, le=10000)


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    filename: str = Field(pattern=r"^[A-Za-z0-9._-]+$")
    enabled: bool = True


class IPPoolIn(BaseModel):
    name: str
    node_id: Optional[int] = None
    gateway: str
    prefix: int = Field(default=24, ge=8, le=32)
    dns: str = "1.1.1.1,8.8.8.8"
    first_ip: str
    last_ip: str


class UserIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")
    password: Optional[str] = Field(default=None, min_length=8)
    is_admin: bool = False
    max_vms: int = 5


class VMCreate(BaseModel):
    hostname: str = Field(pattern=HOSTNAME)
    user_id: int
    plan_id: int
    template_id: int
    node_id: Optional[int] = None   # None = elegir automáticamente
    assign_ip: bool = True
    password: Optional[str] = Field(default=None, min_length=8)
    ssh_key: Optional[str] = None


class VMAction(BaseModel):
    action: str = Field(pattern=r"^(start|stop|shutdown|reboot)$")


class VMReinstall(BaseModel):
    template_id: int
    password: Optional[str] = Field(default=None, min_length=8)
    ssh_key: Optional[str] = None


class SnapshotCreate(BaseModel):
    description: str = Field(default="", max_length=200)


class VMHostname(BaseModel):
    hostname: str = Field(pattern=HOSTNAME)
