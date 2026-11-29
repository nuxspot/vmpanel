from dataclasses import dataclass, field
from typing import Optional


@dataclass
class VMSpec:
    uuid: str
    hostname: str
    vcpus: int
    ram_mb: int
    disk_gb: int
    template: str
    mac: str
    ip: Optional[str] = None
    prefix: int = 24
    gateway: Optional[str] = None
    dns: list[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    password: Optional[str] = None
    ssh_key: Optional[str] = None
    bridge: Optional[str] = None
    net_speed_mbps: int = 0  # 0 = sin límite
    cpu_percent: int = 0     # 0 = sin límite (100 = 1 núcleo completo por vCPU)


class DriverError(Exception):
    pass
