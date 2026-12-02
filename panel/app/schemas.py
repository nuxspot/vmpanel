from typing import Optional

from pydantic import BaseModel, Field, model_validator

HOSTNAME = r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$"


class Login(BaseModel):
    email: str
    password: str
    code: Optional[str] = Field(default=None, max_length=32)  # 2FA: código TOTP o de recuperación


class PasswordConfirm(BaseModel):
    password: str


class TwoFactorEnable(BaseModel):
    code: str = Field(max_length=16)


class TwoFactorDisable(BaseModel):
    password: str
    code: str = Field(max_length=32)


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    read_only: bool = False
    allowed_ips: str = Field(default="", max_length=500)


class ChangePassword(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class NodeIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    api_url: str = Field(pattern=r"^https?://")
    api_token: str = Field(min_length=16)
    bridge: str = "br0"
    migration_address: str = Field(default="", pattern=r"^[A-Za-z0-9.:-]{0,253}$")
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
    extra_ipv4: int = Field(default=0, ge=0, le=64)
    overage_action: str = Field(default="throttle", pattern=r"^(none|throttle|suspend)$")
    throttle_mbps: int = Field(default=1, ge=1, le=10000)
    backup_storage_id: Optional[int] = None


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9:/._-]{0,200}$")
    enabled: bool = True
    virt: str = Field(default="kvm", pattern=r"^(kvm|lxc)$")

    @model_validator(mode="after")
    def _check_file(self):
        if self.virt == "kvm" and ("/" in self.filename or ":" in self.filename):
            raise ValueError("en una plantilla KVM el archivo es un nombre (p. ej. noble-server-cloudimg-amd64.img)")
        return self


class IPPoolIn(BaseModel):
    name: str
    node_id: Optional[int] = None
    mode: str = Field(default="bridge", pattern=r"^(bridge|routed)$")
    gateway: Optional[str] = None  # en modo enrutado no hace falta (169.254.0.1)
    prefix: Optional[int] = Field(default=None, ge=8, le=128)  # por defecto 24 (IPv4) o 64 (IPv6)
    dns: str = "1.1.1.1,8.8.8.8"
    first_ip: str
    last_ip: str
    require_mac: bool = False


class IPPoolUpdate(BaseModel):
    name: str
    node_id: Optional[int] = None
    mode: str = Field(default="bridge", pattern=r"^(bridge|routed)$")
    gateway: Optional[str] = None
    prefix: Optional[int] = Field(default=None, ge=8, le=128)
    dns: str = "1.1.1.1,8.8.8.8"
    require_mac: bool = False


class IPMacIn(BaseModel):
    mac: Optional[str] = None  # None o "" = quitar


class MacImport(BaseModel):
    text: str = Field(max_length=500_000)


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
    assign_ipv6: bool = True  # si hay un pool IPv6 compatible con IPs libres
    password: Optional[str] = Field(default=None, min_length=8)
    ssh_key: Optional[str] = None
    external_id: Optional[str] = Field(default=None, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    billing_day: Optional[int] = Field(default=None, ge=1, le=31)  # None = según Ajustes (día 1 o el de alta)
    extra_ipv4: Optional[int] = Field(default=None, ge=0, le=64)   # None = las del plan


class IpAdd(BaseModel):
    family: int = Field(default=4, ge=4, le=6)
    count: int = Field(default=1, ge=1, le=64)


class RdnsIn(BaseModel):
    rdns: str = Field(default="", max_length=253)


class BillingDay(BaseModel):
    billing_day: int = Field(ge=1, le=31)


class VMAction(BaseModel):
    action: str = Field(pattern=r"^(start|stop|shutdown|reboot)$")


class VMReinstall(BaseModel):
    template_id: int
    password: Optional[str] = Field(default=None, min_length=8)
    ssh_key: Optional[str] = None


class StorageIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: str = Field(pattern=r"^(s3|sftp)$")
    keep_local: bool = True
    prefix: str = Field(default="", max_length=200, pattern=r"^[A-Za-z0-9._/-]*$")
    # S3
    endpoint: Optional[str] = Field(default=None, pattern=r"^(https?://.+)?$")
    region: Optional[str] = None
    bucket: Optional[str] = None
    access_key: Optional[str] = None
    secret_key: Optional[str] = None
    path_style: bool = False
    # SFTP
    host: Optional[str] = None
    port: int = Field(default=22, ge=1, le=65535)
    username: Optional[str] = None
    password: Optional[str] = None
    private_key: Optional[str] = None
    host_fingerprint: Optional[str] = None


class SettingsIn(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _empty_as_default(cls, v):
        """El formulario envía los campos vacíos como null: equivalen a vacío (o al valor por defecto)."""
        return {k: x for k, x in v.items() if x is not None} if isinstance(v, dict) else v

    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: str = Field(default="starttls", pattern=r"^(starttls|ssl|none)$")
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""
    mail_from_name: str = "VMPanel"
    panel_url: str = Field(default="", pattern=r"^(https?://\S+)?$")
    admin_emails: str = ""
    notify_traffic_80: bool = True
    notify_traffic_100: bool = True
    notify_backup_failed: bool = True
    notify_node_offline: bool = True
    rescue_template: str = Field(default="", pattern=r"^[0-9]*$")
    rescue_template_alt: str = Field(default="", pattern=r"^[0-9]*$")
    audit_days: str = Field(default="365", pattern=r"^[0-9]{1,5}$")
    backup_format: str = Field(default="incremental", pattern=r"^(incremental|full)$")
    backup_download: bool = True
    billing_cycle: str = Field(default="calendar", pattern=r"^(calendar|creation)$")
    rdns_provider: str = Field(default="", pattern=r"^(|powerdns)$")
    pdns_url: str = Field(default="", pattern=r"^(https?://\S+)?$")
    pdns_api_key: str = ""
    pdns_server: str = Field(default="localhost", pattern=r"^[A-Za-z0-9._-]*$")
    rdns_default: str = Field(default="hostname", pattern=r"^(|hostname)$")
    rdns_client_edit: bool = True
    rdns_require_forward: bool = False


class TestEmail(BaseModel):
    to: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")


class NotifyPrefs(BaseModel):
    notify_email: bool


class IsoIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(pattern=r"^https?://\S+$")
    sha256: str = Field(default="", pattern=r"^([0-9a-fA-F]{64})?$")
    public: bool = True


class MountIso(BaseModel):
    iso_id: Optional[int] = None  # None = expulsar
    boot: bool = False
    restart: bool = True


class RescueIn(BaseModel):
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)
    ssh_key: Optional[str] = None


class VMResize(BaseModel):
    plan_id: int


class VMMigrate(BaseModel):
    node_id: int
    live: bool = False                                  # en caliente (sin apagar la VM)
    bandwidth_mib: int = Field(default=0, ge=0, le=100000)  # límite de la copia en MiB/s (0 = sin límite)


class RootPassword(BaseModel):
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)  # None = generar


class SnapshotCreate(BaseModel):
    description: str = Field(default="", max_length=200)


class VMHostname(BaseModel):
    hostname: str = Field(pattern=HOSTNAME)
