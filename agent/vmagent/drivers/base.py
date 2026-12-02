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
    # IPs adicionales «dirección/prefijo» (IPv4 e IPv6), además de la principal de cada familia
    extra_ips: list[str] = field(default_factory=list)
    virt: str = "kvm"  # kvm | lxc (contenedor)

    def extras(self, family: int) -> list[tuple[str, int]]:
        import ipaddress
        out = []
        for e in self.extra_ips or []:
            i = ipaddress.ip_interface(e)
            if i.version == family:
                out.append((str(i.ip), i.network.prefixlen))
        return out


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


MIGRATION_NAME = re.compile(r"^(disk\.qcow2|seed\.iso|backup-[0-9]+\.(qcow2|manifest)|chunk-[0-9a-f]{64})$")


def migration_path(uuid: str, name: str) -> str:
    """Dónde va cada archivo de una VM al migrarla (mismas rutas en todos los nodos)."""
    if not MIGRATION_NAME.match(name):
        raise DriverError(f"archivo de migración inválido: {name}")
    if name == "disk.qcow2":
        return os.path.join(config.STORAGE_DIR, f"{uuid}.qcow2")
    if name == "seed.iso":
        return os.path.join(config.STORAGE_DIR, f"{uuid}-seed.iso")
    if name.startswith("chunk-"):  # bloque de los backups incrementales
        return os.path.join(config.BACKUP_DIR, uuid, "chunks", name[6:8], name[6:])
    if name.endswith(".manifest"):
        return os.path.join(config.BACKUP_DIR, uuid, f"{int(name[7:-9])}.manifest")
    return backup_path(uuid, int(name[7:-6]))


def migration_files(uuid: str) -> dict[str, str]:
    """Archivos existentes de una VM: disco, ISO de cloud-init y backups locales."""
    out = {}
    for name in ("disk.qcow2", "seed.iso"):
        p = migration_path(uuid, name)
        if os.path.isfile(p):
            out[name] = p
    bdir = os.path.join(config.BACKUP_DIR, uuid)
    if os.path.isdir(bdir):
        for f in sorted(os.listdir(bdir)):
            if re.match(r"^[0-9]+\.qcow2$", f):
                out[f"backup-{f[:-6]}.qcow2"] = os.path.join(bdir, f)
        from ..chunkstore import LocalStore  # backups incrementales: manifiestos y bloques
        out.update(LocalStore(uuid).files())
    return out


def backup_path(uuid: str, backup_id: int) -> str:
    return os.path.join(config.BACKUP_DIR, uuid, f"{int(backup_id)}.qcow2")


def qemu_img(*args):
    try:
        return subprocess.run(["qemu-img", *args], check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as e:
        raise DriverError(f"qemu-img {args[0]}: {e.stderr.strip()}") from e


def virtual_size(path: str) -> int:
    return json.loads(qemu_img("info", "--output=json", path))["virtual-size"]
