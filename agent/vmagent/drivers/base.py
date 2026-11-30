import json
import os
import re
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional

from .. import config

SNAP_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
    network_mode: str = "bridge"  # bridge | routed (sin bridge: ver routing.py)
    ip6: Optional[str] = None
    prefix6: int = 64
    gateway6: Optional[str] = None


class DriverError(Exception):
    pass


class BusyError(DriverError):
    pass


# Un solo proceso del agente: un lock por VM evita operaciones de disco simultáneas
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


@contextmanager
def vm_lock(uuid: str):
    with _locks_guard:
        lock = _locks.setdefault(uuid, threading.Lock())
    if not lock.acquire(blocking=False):
        raise BusyError("hay otra operación en curso para esta VM en el nodo")
    try:
        yield
    finally:
        lock.release()


def check_snap_name(name: str) -> str:
    if not SNAP_NAME.match(name):
        raise DriverError("nombre de snapshot inválido")
    return name


def backup_path(uuid: str, backup_id: int) -> str:
    return os.path.join(config.BACKUP_DIR, uuid, f"{int(backup_id)}.qcow2")


def qemu_img(*args):
    try:
        return subprocess.run(["qemu-img", *args], check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as e:
        raise DriverError(f"qemu-img {args[0]}: {e.stderr.strip()}") from e


def virtual_size(path: str) -> int:
    return json.loads(qemu_img("info", "--output=json", path))["virtual-size"]
