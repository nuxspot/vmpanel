from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(default=False)
    max_vms: Mapped[int] = mapped_column(default=5)
    notify_email: Mapped[bool] = mapped_column(default=True)  # recibir avisos por email
    # 2FA (TOTP): secreto activo, secreto pendiente de confirmar, último paso usado (anti-reutilización)
    totp_secret: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    totp_pending: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    totp_last_step: Mapped[int] = mapped_column(BigInteger, default=0)
    recovery_codes: Mapped[str] = mapped_column(Text, default="")  # hashes SHA-256 separados por comas
    created_at: Mapped[datetime] = mapped_column(default=now)
    vms: Mapped[list["VM"]] = relationship(back_populates="user")


class Node(Base):
    __tablename__ = "nodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    api_url: Mapped[str] = mapped_column(String(255))       # https://node1:8443
    api_token: Mapped[str] = mapped_column(String(255))
    bridge: Mapped[str] = mapped_column(String(50), default="br0")
    # dirección por la que los otros nodos llegan a este para migrar en caliente (red privada si la hay;
    # vacío = la de su URL de agente)
    migration_address: Mapped[str] = mapped_column(String(255), default="")
    tls_cert: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # cert autofirmado del agente (PEM)
    enabled: Mapped[bool] = mapped_column(default=True)
    # overcommit: recursos que el panel permite asignar en este nodo
    cpu_limit: Mapped[int] = mapped_column(default=0)        # vCPUs totales (0 = sin límite)
    ram_limit_mb: Mapped[int] = mapped_column(default=0)
    disk_limit_gb: Mapped[int] = mapped_column(default=0)
    fail_count: Mapped[int] = mapped_column(default=0)          # lecturas fallidas seguidas
    offline_notified: Mapped[bool] = mapped_column(default=False)
    vms: Mapped[list["VM"]] = relationship(back_populates="node")


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    vcpus: Mapped[int]
    ram_mb: Mapped[int]
    disk_gb: Mapped[int]
    net_speed_mbps: Mapped[int] = mapped_column(default=0)
    cpu_percent: Mapped[int] = mapped_column(default=0)
    bandwidth_gb: Mapped[int] = mapped_column(default=0)  # tráfico mensual en GB (0 = ilimitado)
    overage_action: Mapped[str] = mapped_column(String(10), default="throttle")  # none | throttle | suspend
    throttle_mbps: Mapped[int] = mapped_column(default=1)  # velocidad al superar el límite
    backup_storage_id: Mapped[Optional[int]] = mapped_column(ForeignKey("backup_storages.id"), nullable=True)
    backup_storage: Mapped[Optional["BackupStorage"]] = relationship()
    max_snapshots: Mapped[int] = mapped_column(default=2)
    max_backups: Mapped[int] = mapped_column(default=2)        # backups manuales
    auto_backups_keep: Mapped[int] = mapped_column(default=0)  # backups diarios a conservar (0 = desactivado)
    extra_ipv4: Mapped[int] = mapped_column(default=0)  # IPv4 adicionales al crear la VM


class OSTemplate(Base):
    __tablename__ = "os_templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))           # "Ubuntu 24.04"
    filename: Mapped[str] = mapped_column(String(255))       # noble-server-cloudimg-amd64.img | images:ubuntu/24.04/cloud
    enabled: Mapped[bool] = mapped_column(default=True)
    virt: Mapped[str] = mapped_column(String(10), default="kvm")  # kvm (imagen qcow2) | lxc (imagen de Incus)


class IPPool(Base):
    __tablename__ = "ip_pools"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    node_id: Mapped[Optional[int]] = mapped_column(ForeignKey("nodes.id"), nullable=True)
    gateway: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[int] = mapped_column(default=24)
    dns: Mapped[str] = mapped_column(String(255), default="1.1.1.1,8.8.8.8")
    # el proveedor exige MAC virtuales (Hetzner, OVH...): no asignar IPs que no tengan MAC
    require_mac: Mapped[bool] = mapped_column(default=False)
    # bridge: la VM sale directamente a la red por el bridge del nodo
    # routed: sin bridge; el nodo enruta cada IP /32 a su VM (gateway de las VMs = 169.254.0.1)
    mode: Mapped[str] = mapped_column(String(10), default="bridge")
    family: Mapped[int] = mapped_column(default=4)  # 4 | 6
    ips: Mapped[list["IPAddress"]] = relationship(back_populates="pool", cascade="all, delete-orphan")


class IPAddress(Base):
    __tablename__ = "ip_addresses"
    __table_args__ = (UniqueConstraint("address"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    pool_id: Mapped[int] = mapped_column(ForeignKey("ip_pools.id"))
    address: Mapped[str] = mapped_column(String(64))
    vm_id: Mapped[Optional[int]] = mapped_column(ForeignKey("vms.id"), nullable=True)
    mac: Mapped[Optional[str]] = mapped_column(String(17), nullable=True)  # MAC virtual del proveedor
    rdns: Mapped[str] = mapped_column(String(255), default="")          # PTR deseado ("" = ninguno)
    extra: Mapped[bool] = mapped_column(default=False)                  # IP adicional (no la principal) de su VM
    rdns_status: Mapped[str] = mapped_column(String(300), default="")   # "" | pending | ok | manual | error: ...
    pool: Mapped[IPPool] = relationship(back_populates="ips")


class VM(Base):
    __tablename__ = "vms"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    hostname: Mapped[str] = mapped_column(String(255))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id"))
    plan_id: Mapped[Optional[int]] = mapped_column(ForeignKey("plans.id"), nullable=True)
    template_id: Mapped[Optional[int]] = mapped_column(ForeignKey("os_templates.id"), nullable=True)
    mac: Mapped[str] = mapped_column(String(17))
    vcpus: Mapped[int]
    ram_mb: Mapped[int]
    disk_gb: Mapped[int]
    net_speed_mbps: Mapped[int] = mapped_column(default=0)
    cpu_percent: Mapped[int] = mapped_column(default=0)
    # creating | running | stopped | suspended | error | deleting | reinstalling
    status: Mapped[str] = mapped_column(String(20), default="creating")
    suspended: Mapped[bool] = mapped_column(default=False)
    suspend_reason: Mapped[str] = mapped_column(String(20), default="")  # admin | traffic
    throttled: Mapped[bool] = mapped_column(default=False)  # velocidad reducida por exceso de tráfico
    traffic_override_month: Mapped[str] = mapped_column(String(7), default="")  # antiguo: "2026-11" sin límite ese mes
    traffic_override_period: Mapped[str] = mapped_column(String(10), default="")  # ciclo sin límite (traffic.period_key)
    billing_day: Mapped[int] = mapped_column(default=1)
    virt: Mapped[str] = mapped_column(String(10), default="kvm")  # kvm | lxc (contenedor)  # día del mes en que empieza su ciclo (tráfico)
    # últimos totales vistos en el agente (bytes); el panel acumula la diferencia
    traffic_in_seen: Mapped[int] = mapped_column(BigInteger, default=0)
    traffic_out_seen: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(default=now)
    user: Mapped[User] = relationship(back_populates="vms")
    node: Mapped[Node] = relationship(back_populates="vms")
    plan: Mapped[Optional[Plan]] = relationship()
    template: Mapped[Optional[OSTemplate]] = relationship()
    # primero las principales (extra=False) y luego las adicionales, cada grupo en orden de asignación
    ips: Mapped[list[IPAddress]] = relationship(order_by=(IPAddress.extra, IPAddress.id))
    snapshots: Mapped[list["Snapshot"]] = relationship(back_populates="vm", cascade="all, delete-orphan",
                                                       order_by="Snapshot.id.desc()")
    backups: Mapped[list["Backup"]] = relationship(back_populates="vm", cascade="all, delete-orphan",
                                                   order_by="Backup.id.desc()")
    traffic: Mapped[list["TrafficDaily"]] = relationship(cascade="all, delete-orphan")
    # IPs con las que se creó/reinstaló por última vez (lo que tiene configurado dentro);
    # si difiere de las asignadas, el cambio se aplica al reinstalar. None = desconocido (VMs antiguas)
    net_applied: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    iso_id: Mapped[Optional[int]] = mapped_column(ForeignKey("isos.id"), nullable=True)  # ISO montada
    boot_iso: Mapped[bool] = mapped_column(default=False)  # arranca desde la ISO
    rescue: Mapped[bool] = mapped_column(default=False)    # en modo rescate
    # identificador en un sistema externo (p. ej. «whmcs-123»): evita VMs duplicadas si se reintenta la creación
    external_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    iso: Mapped[Optional["IsoImage"]] = relationship()

    @property
    def ipv4(self) -> Optional["IPAddress"]:
        return next((i for i in self.ips if i.pool.family == 4), None)

    @property
    def ipv6(self) -> Optional["IPAddress"]:
        return next((i for i in self.ips if i.pool.family == 6), None)

    @property
    def primary_ip(self) -> Optional["IPAddress"]:
        return self.ipv4 or self.ipv6

    @property
    def extra_ips(self) -> list["IPAddress"]:
        return [i for i in self.ips if i is not self.ipv4 and i is not self.ipv6]

    @property
    def net_signature(self) -> str:
        return ",".join(sorted(i.address for i in self.ips))


class TrafficDaily(Base):
    """Tráfico por VM y día (UTC), desde el punto de vista de la VM."""
    __tablename__ = "traffic_daily"
    __table_args__ = (UniqueConstraint("vm_id", "day"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    vm_id: Mapped[int] = mapped_column(ForeignKey("vms.id"), index=True)
    day: Mapped[date]
    in_bytes: Mapped[int] = mapped_column(BigInteger, default=0)   # recibido por la VM
    out_bytes: Mapped[int] = mapped_column(BigInteger, default=0)  # enviado por la VM


class VMStat(Base):
    """Un punto por VM y minuto (aprox.) para las gráficas. Tasas en bytes/s; CPU en % de sus vCPU.
    Sin clave foránea a propósito: es una serie temporal y se limpia aparte (al borrar la VM y por antigüedad)."""
    __tablename__ = "vm_stats"
    __table_args__ = (Index("ix_vm_stats_vm_ts", "vm_id", "ts"),)
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    vm_id: Mapped[int]
    ts: Mapped[datetime]
    cpu: Mapped[float]
    mem_mb: Mapped[int]
    mem_total_mb: Mapped[int] = mapped_column(default=0)
    disk_r: Mapped[int] = mapped_column(BigInteger, default=0)
    disk_w: Mapped[int] = mapped_column(BigInteger, default=0)
    net_rx: Mapped[int] = mapped_column(BigInteger, default=0)
    net_tx: Mapped[int] = mapped_column(BigInteger, default=0)


class VMStatHourly(Base):
    """Resumen por hora (media y máximo) de vm_stats: se conserva mucho más tiempo."""
    __tablename__ = "vm_stats_hourly"
    __table_args__ = (UniqueConstraint("vm_id", "hour"), Index("ix_vm_stats_hourly_vm_hour", "vm_id", "hour"))
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    vm_id: Mapped[int]
    hour: Mapped[datetime]
    samples: Mapped[int] = mapped_column(default=0)
    cpu: Mapped[float]
    cpu_max: Mapped[float]
    mem_mb: Mapped[int]
    mem_max_mb: Mapped[int]
    mem_total_mb: Mapped[int] = mapped_column(default=0)
    disk_r: Mapped[int] = mapped_column(BigInteger, default=0)
    disk_r_max: Mapped[int] = mapped_column(BigInteger, default=0)
    disk_w: Mapped[int] = mapped_column(BigInteger, default=0)
    disk_w_max: Mapped[int] = mapped_column(BigInteger, default=0)
    net_rx: Mapped[int] = mapped_column(BigInteger, default=0)
    net_rx_max: Mapped[int] = mapped_column(BigInteger, default=0)
    net_tx: Mapped[int] = mapped_column(BigInteger, default=0)
    net_tx_max: Mapped[int] = mapped_column(BigInteger, default=0)


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = {"sqlite_autoincrement": True}  # IDs nunca reutilizados (nombran archivos en el nodo)
    id: Mapped[int] = mapped_column(primary_key=True)
    vm_id: Mapped[int] = mapped_column(ForeignKey("vms.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))  # nombre en libvirt
    description: Mapped[str] = mapped_column(String(200), default="")
    with_memory: Mapped[bool] = mapped_column(default=False)
    # creating | ready | reverting | deleting | failed
    status: Mapped[str] = mapped_column(String(20), default="creating")
    created_at: Mapped[datetime] = mapped_column(default=now)
    vm: Mapped["VM"] = relationship(back_populates="snapshots")


class Backup(Base):
    __tablename__ = "backups"
    __table_args__ = {"sqlite_autoincrement": True}  # IDs nunca reutilizados (nombran archivos en el nodo)
    id: Mapped[int] = mapped_column(primary_key=True)
    vm_id: Mapped[int] = mapped_column(ForeignKey("vms.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10), default="manual")  # manual | auto
    # pending | running | ready | restoring | deleting | failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    os_name: Mapped[str] = mapped_column(String(100), default="")
    storage_id: Mapped[Optional[int]] = mapped_column(ForeignKey("backup_storages.id"), nullable=True)
    remote_key: Mapped[str] = mapped_column(String(500), default="")  # "" = no está en remoto
    local: Mapped[bool] = mapped_column(default=True)                 # hay copia en el nodo
    # full: un qcow2 comprimido | incremental: manifiesto + bloques compartidos con los demás backups de la VM
    format: Mapped[str] = mapped_column(String(12), default="full")
    new_bytes: Mapped[int] = mapped_column(BigInteger, default=0)     # lo que añadió este backup (incremental)
    disk_bytes: Mapped[int] = mapped_column(BigInteger, default=0)    # tamaño del disco copiado
    # descarga por el cliente: "" | preparing | ready | failed
    export_state: Mapped[str] = mapped_column(String(12), default="")
    export_size: Mapped[int] = mapped_column(BigInteger, default=0)
    export_until: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    vm: Mapped["VM"] = relationship(back_populates="backups")
    storage: Mapped[Optional["BackupStorage"]] = relationship()


class BackupStorage(Base):
    """Destino remoto de backups. config es JSON con los campos de S3 o SFTP (incluye secretos)."""
    __tablename__ = "backup_storages"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    kind: Mapped[str] = mapped_column(String(10))  # s3 | sftp
    config: Mapped[str] = mapped_column(Text, default="{}")
    keep_local: Mapped[bool] = mapped_column(default=True)  # conservar también la copia en el nodo
    created_at: Mapped[datetime] = mapped_column(default=now)


class IsoImage(Base):
    """ISO de la biblioteca: se descarga en cada nodo (ISO_DIR/filename)."""
    __tablename__ = "isos"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    filename: Mapped[str] = mapped_column(String(200), unique=True)
    url: Mapped[str] = mapped_column(String(1000), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    public: Mapped[bool] = mapped_column(default=True)  # visible para los clientes
    created_at: Mapped[datetime] = mapped_column(default=now)


class ApiKey(Base):
    """Clave de API: «vmp_<prefijo>_<secreto>». Solo se guarda el SHA-256; el prefijo sirve para buscarla."""
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    prefix: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    read_only: Mapped[bool] = mapped_column(default=False)
    allowed_ips: Mapped[str] = mapped_column(String(500), default="")  # IPs/redes separadas por comas; vacío = todas
    created_at: Mapped[datetime] = mapped_column(default=now)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    last_used_ip: Mapped[str] = mapped_column(String(64), default="")
    user: Mapped["User"] = relationship()


class AuditLog(Base):
    """Registro de auditoría. Cada fila guarda el hash de la anterior + su contenido (cadena): si alguien edita
    o borra filas directamente en la base de datos, la verificación lo detecta."""
    __tablename__ = "audit_log"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)  # sin FK: el registro sobrevive al usuario
    user_email: Mapped[str] = mapped_column(String(255), default="")
    via: Mapped[str] = mapped_column(String(120), default="")  # sesión | clave de API «x» | sistema | acceso directo
    ip: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(80), index=True)
    target: Mapped[str] = mapped_column(String(255), default="")  # p. ej. «VM web1.ejemplo.com (#12)»
    vm_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)
    success: Mapped[bool] = mapped_column(default=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64), default="")


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class EmailOutbox(Base):
    """Cola de emails. dedup_key evita enviar dos veces el mismo aviso (p. ej. tráfico 80% de un mes)."""
    __tablename__ = "email_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    to_addr: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text, default="")
    event: Mapped[str] = mapped_column(String(40), default="")
    dedup_key: Mapped[Optional[str]] = mapped_column(String(200), unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending | sent | failed
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=now)
    sent_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    vm_id: Mapped[Optional[int]] = mapped_column(ForeignKey("vms.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)
    # cola persistente: tipo de operación, parámetros, progreso guardado (para reanudar), secretos cifrados
    kind: Mapped[Optional[str]] = mapped_column(String(40), nullable=True, index=True)
    params: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(Text, default="")
    secrets: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(default=0)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
