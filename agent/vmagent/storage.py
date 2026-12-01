"""Dónde viven los discos de las VMs: archivo qcow2, volumen LVM (thin o normal) o zvol de ZFS.

Cada nodo elige el tipo para las VMs NUEVAS (VMAGENT_STORAGE). El de una VM existente se deduce de su
definición en libvirt, así que cambiar el ajuste no rompe las VMs que ya hay (al reinstalarlas pasan al nuevo).

                 qcow2 (file)                 LVM thin / ZFS                    LVM normal
  disco          archivo en STORAGE_DIR       volumen raw (bloque)              volumen raw (bloque)
  snapshots      internos de qcow2 (con RAM)  del volumen (solo disco, al       no disponibles
                                              instante y sin coste)
  rendimiento    bueno                        mejor (sin capa qcow2)            mejor
"""
import json
import math
import os
import re
import subprocess
import time
from xml.sax.saxutils import quoteattr

from . import config
from .drivers.base import DriverError, check_snap_name, qemu_img, virtual_size

MiB = 1024 * 1024
NAME_OK = re.compile(r"^[A-Za-z0-9+_.-]+$")


def run(*cmd, check=True) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600,
                           env={**os.environ, "LC_ALL": "C"})  # números con punto decimal
    except FileNotFoundError:
        raise DriverError(f"falta el comando {cmd[0]} en el nodo")
    if check and r.returncode != 0:
        raise DriverError(f"{' '.join(cmd[:2])}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def _mib(size_bytes: int) -> int:
    return max(1, math.ceil(size_bytes / MiB))


def image_format(path: str) -> str:
    return json.loads(qemu_img("info", "--output=json", path))["format"]


def block_size(path: str) -> int:
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


def _wait_path(path: str, timeout: float = 30):
    run("udevadm", "settle", "-t", "10", check=False)
    deadline = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            raise DriverError(f"el dispositivo {path} no aparece")
        time.sleep(0.2)


class Disk:
    kind = ""
    fmt = "raw"
    snapshots = "volume"     # internal (qcow2, los gestiona libvirt) | volume | none
    live_grow_device = True  # en caliente: hay que agrandar el volumen antes de avisar a QEMU

    def __init__(self, uuid: str):
        self.uuid = uuid

    # --- a implementar ---
    path: str

    def exists(self) -> bool: ...
    def size(self) -> int: ...
    def _create(self, size_bytes: int): ...
    def grow(self, size_bytes: int): ...
    def delete(self): ...

    # --- común a los volúmenes de bloque ---
    zero_on_create = True  # un volumen recién creado se lee a ceros (thin, zvol): no hace falta escribirlos

    def disk_xml(self) -> str:
        return (f"<disk type='block' device='disk'>"
                f"<driver name='qemu' type='raw' cache='none' io='native' discard='unmap'/>"
                f"<source dev={quoteattr(self.path)}/><target dev='vda' bus='virtio'/></disk>")

    def _write(self, src: str, src_fmt: str, target: str, fresh: bool):
        args = ["convert", "-n", "-f", src_fmt, "-O", "raw"]
        if fresh and self.zero_on_create:
            args.append("--target-is-zero")  # no escribir los ceros (no ocupan en thin/zvol)
        qemu_img(*args, src, target)

    def create_from(self, src: str, src_fmt: str, size_bytes: int):
        size_bytes = max(size_bytes, virtual_size(src))
        self._create(size_bytes)
        try:
            self._write(src, src_fmt, self.path, fresh=True)
        except Exception:
            self.delete()
            raise

    def create_empty(self, size_bytes: int):
        """Disco vacío de ese tamaño (destino de una migración en caliente: QEMU copia el contenido)."""
        self._create(size_bytes)

    def replace_from(self, src: str, src_fmt: str, size_bytes: int):
        """Restaurar: el contenido de src sustituye al disco (sus snapshots se pierden)."""
        size_bytes = max(size_bytes, virtual_size(src), self.size())
        self.delete_snapshots()
        tmp = self.sibling("restore")
        if tmp.exists():
            tmp.delete()
        tmp._create(size_bytes)
        try:
            tmp._write(src, src_fmt, tmp.path, fresh=True)
        except Exception:
            tmp.delete()
            raise
        self.delete()
        tmp.rename_to(self)

    def sibling(self, suffix: str) -> "Disk": ...
    def rename_to(self, other: "Disk"): ...

    # --- snapshots de volumen (solo disco) ---
    def snap_create(self, name: str): ...
    def snap_revert(self, name: str) -> list[str]: ...
    def snap_delete(self, name: str): ...
    def snap_names(self) -> list[str]: ...

    def delete_all(self):
        """El disco y todos sus snapshots."""
        self.delete_snapshots()
        self.delete()

    def delete_snapshots(self):
        if self.snapshots == "volume":
            for n in self.snap_names():
                self.snap_delete(n)
        if os.path.exists(meta_path(self.uuid)):
            os.remove(meta_path(self.uuid))

    def info(self) -> dict:
        return {"kind": self.kind, "path": self.path, "snapshots": self.snapshots}


# ---------------- qcow2 ----------------
class FileDisk(Disk):
    kind, fmt, snapshots, live_grow_device = "file", "qcow2", "internal", False

    def __init__(self, uuid: str, path: str | None = None):
        super().__init__(uuid)
        self.path = path or os.path.join(config.STORAGE_DIR, f"{uuid}.qcow2")

    def disk_xml(self) -> str:
        return (f"<disk type='file' device='disk'><driver name='qemu' type='qcow2' cache='none' discard='unmap'/>"
                f"<source file={quoteattr(self.path)}/><target dev='vda' bus='virtio'/></disk>")

    def exists(self):
        return os.path.isfile(self.path)

    def size(self):
        return virtual_size(self.path)

    def create_from(self, src, src_fmt, size_bytes):
        # copia completa (sin backing file) para que la VM no dependa de la plantilla
        qemu_img("convert", "-f", src_fmt, "-O", "qcow2", src, self.path)
        if virtual_size(self.path) < size_bytes:
            qemu_img("resize", self.path, str(size_bytes))

    def create_empty(self, size_bytes):
        qemu_img("create", "-f", "qcow2", self.path, str(size_bytes))

    def replace_from(self, src, src_fmt, size_bytes):
        part = self.path + ".restore"
        try:
            qemu_img("convert", "-f", src_fmt, "-O", "qcow2", src, part)
            if virtual_size(part) < size_bytes:
                qemu_img("resize", part, str(size_bytes))
            os.replace(part, self.path)
        finally:
            if os.path.exists(part):
                os.remove(part)

    def grow(self, size_bytes):
        qemu_img("resize", self.path, str(size_bytes))

    def delete(self):
        if os.path.exists(self.path):
            os.remove(self.path)


# ---------------- LVM ----------------
class LvmDisk(Disk):
    kind = "lvm"

    def __init__(self, uuid: str, vg: str, thinpool: str | None, lv: str | None = None):
        super().__init__(uuid)
        if not NAME_OK.match(vg) or (thinpool and not NAME_OK.match(thinpool)):
            raise DriverError("nombre de grupo de volúmenes o thin pool inválido")
        self.vg, self.pool = vg, thinpool or None
        self.lv = lv or f"vm-{uuid}"
        self.path = f"/dev/{vg}/{self.lv}"
        self.snapshots = "volume" if self.pool else "none"
        self.zero_on_create = bool(self.pool)  # un LV normal puede tener datos viejos: se escriben los ceros

    @property
    def kind_label(self):
        return "lvm-thin" if self.pool else "lvm"

    def info(self):
        return {**super().info(), "kind": self.kind_label, "vg": self.vg, "thinpool": self.pool}

    def exists(self):
        return subprocess.run(["lvs", f"{self.vg}/{self.lv}"], capture_output=True).returncode == 0

    def size(self):
        return int(run("lvs", "--noheadings", "--nosuffix", "--units", "b", "-o", "lv_size",
                       f"{self.vg}/{self.lv}").strip())

    def _create(self, size_bytes):
        if self.pool:
            run("lvcreate", "-y", "-n", self.lv, "-V", f"{_mib(size_bytes)}m", "--thinpool", self.pool, self.vg)
        else:
            run("lvcreate", "-y", "-W", "y", "-n", self.lv, "-L", f"{_mib(size_bytes)}m", self.vg)
        _wait_path(self.path)

    def grow(self, size_bytes):
        if size_bytes > self.size():
            run("lvextend", "-L", f"{_mib(size_bytes)}m", f"{self.vg}/{self.lv}")

    def delete(self):
        if self.exists():
            run("lvremove", "-y", f"{self.vg}/{self.lv}")

    def delete_all(self):
        for n in self.snap_names() if self.pool else []:
            self.snap_delete(n)
        self.delete()

    def sibling(self, suffix):
        return LvmDisk(self.uuid, self.vg, self.pool, f"{self.lv}-{suffix}")

    def rename_to(self, other):
        run("lvrename", self.vg, self.lv, other.lv)
        _wait_path(other.path)

    # snapshots thin: volúmenes independientes (borrar uno no afecta a los demás ni al disco)
    def _snap_lv(self, name):
        return f"{self.lv}-s-{check_snap_name(name)}"

    def _need_thin(self):
        if not self.pool:
            raise DriverError("los snapshots necesitan LVM thin (este disco es un LVM normal)")

    def snap_create(self, name):
        self._need_thin()
        run("lvcreate", "-y", "-s", "-n", self._snap_lv(name), f"{self.vg}/{self.lv}")

    def snap_revert(self, name):
        """El disco pasa a ser una copia (thin, instantánea) del snapshot; el snapshot se conserva."""
        self._need_thin()
        snap = self._snap_lv(name)
        if subprocess.run(["lvs", f"{self.vg}/{snap}"], capture_output=True).returncode != 0:
            raise DriverError("snapshot no encontrado")
        run("lvremove", "-y", f"{self.vg}/{self.lv}")
        run("lvcreate", "-y", "-s", "-k", "n", "-n", self.lv, f"{self.vg}/{snap}")
        run("lvchange", "-a", "y", f"{self.vg}/{self.lv}")
        _wait_path(self.path)
        return []

    def snap_delete(self, name):
        snap = self._snap_lv(name)
        if subprocess.run(["lvs", f"{self.vg}/{snap}"], capture_output=True).returncode == 0:
            run("lvremove", "-y", f"{self.vg}/{snap}")

    def snap_names(self):
        prefix = f"{self.lv}-s-"
        out = run("lvs", "--noheadings", "-o", "lv_name", self.vg)
        return [n.strip()[len(prefix):] for n in out.splitlines() if n.strip().startswith(prefix)]


# ---------------- ZFS ----------------
class ZfsDisk(Disk):
    kind = "zfs"

    def __init__(self, uuid: str, dataset: str, name: str | None = None):
        super().__init__(uuid)
        if not all(NAME_OK.match(p) for p in dataset.split("/")):
            raise DriverError("nombre de dataset ZFS inválido")
        self.dataset = dataset
        self.name = name or f"{dataset}/vm-{uuid}"
        self.path = f"/dev/zvol/{self.name}"

    def info(self):
        return {**super().info(), "dataset": self.dataset}

    def exists(self):
        return subprocess.run(["zfs", "list", "-H", "-o", "name", self.name], capture_output=True).returncode == 0

    def size(self):
        return int(run("zfs", "get", "-Hp", "-o", "value", "volsize", self.name).strip())

    def _create(self, size_bytes):
        # sparse (-s): solo ocupa lo escrito. volmode=dev: el nodo no lee las particiones de la VM
        run("zfs", "create", "-s", "-V", str(_mib(size_bytes) * MiB), "-o", "volmode=dev", self.name)
        _wait_path(self.path)

    def grow(self, size_bytes):
        if size_bytes > self.size():
            run("zfs", "set", f"volsize={_mib(size_bytes) * MiB}", self.name)

    def delete(self):
        if self.exists():
            run("zfs", "destroy", "-r", self.name)  # -r: también sus snapshots

    def delete_all(self):
        self.delete()

    def sibling(self, suffix):
        return ZfsDisk(self.uuid, self.dataset, f"{self.name}-{suffix}")

    def rename_to(self, other):
        run("zfs", "rename", self.name, other.name)
        _wait_path(other.path)

    def snap_create(self, name):
        run("zfs", "snapshot", f"{self.name}@{check_snap_name(name)}")

    def snap_revert(self, name):
        """zfs rollback solo vuelve al último snapshot: los posteriores se destruyen (y se devuelven)."""
        names = self.snap_names()
        if check_snap_name(name) not in names:
            raise DriverError("snapshot no encontrado")
        later = names[names.index(name) + 1:]
        run("zfs", "rollback", "-r", f"{self.name}@{name}")
        return later

    def snap_delete(self, name):
        if check_snap_name(name) in self.snap_names():
            run("zfs", "destroy", f"{self.name}@{name}")

    def snap_names(self):
        out = run("zfs", "list", "-H", "-t", "snapshot", "-d", "1", "-s", "createtxg", "-o", "name", self.name)
        return [line.split("@", 1)[1] for line in out.splitlines() if "@" in line]


# ---------------- elegir ----------------
def default_disk(uuid: str) -> Disk:
    """Disco para una VM nueva según VMAGENT_STORAGE."""
    kind = config.STORAGE
    if kind == "lvm":
        if not config.LVM_VG:
            raise DriverError("VMAGENT_STORAGE=lvm necesita VMAGENT_LVM_VG")
        return LvmDisk(uuid, config.LVM_VG, config.LVM_THINPOOL)
    if kind == "zfs":
        if not config.ZFS_DATASET:
            raise DriverError("VMAGENT_STORAGE=zfs necesita VMAGENT_ZFS_DATASET")
        return ZfsDisk(uuid, config.ZFS_DATASET)
    return FileDisk(uuid)


def from_source(uuid: str, source: str, is_block: bool) -> Disk:
    """El disco de una VM existente, a partir del <source> de su vda."""
    if not is_block:
        return FileDisk(uuid, source)
    if source.startswith("/dev/zvol/"):
        name = source[len("/dev/zvol/"):]
        return ZfsDisk(uuid, name.rsplit("/", 1)[0], name)
    m = re.match(r"^/dev/([^/]+)/([^/]+)$", source)
    if not m:
        raise DriverError(f"disco de bloque no reconocido: {source}")
    vg, lv = m.groups()
    pool = run("lvs", "--noheadings", "-o", "pool_lv", f"{vg}/{lv}").strip() or None
    return LvmDisk(uuid, vg, pool, lv)


def probe(uuid: str) -> list[Disk]:
    """Discos que existen para esa VM (cuando ya no hay definición en libvirt: limpieza)."""
    found = []
    f = FileDisk(uuid)
    if f.exists():
        found.append(f)
    try:
        d = default_disk(uuid)
        if d.kind != "file" and d.exists():
            found.append(d)
    except DriverError:
        pass
    return found


def node_space() -> dict:
    """Espacio total y libre (GB) donde se crean los discos nuevos."""
    G = 1024**3
    try:
        if config.STORAGE == "lvm" and config.LVM_THINPOOL:
            size, pct = run("lvs", "--noheadings", "--nosuffix", "--units", "b", "-o", "lv_size,data_percent",
                            f"{config.LVM_VG}/{config.LVM_THINPOOL}").split()
            total = int(size)
            return {"total_gb": total // G, "free_gb": int(total * (1 - float(pct) / 100)) // G}
        if config.STORAGE == "lvm":
            size, free = run("vgs", "--noheadings", "--nosuffix", "--units", "b", "-o", "vg_size,vg_free",
                             config.LVM_VG).split()
            return {"total_gb": int(size) // G, "free_gb": int(free) // G}
        if config.STORAGE == "zfs":
            used, avail = run("zfs", "get", "-Hp", "-o", "value", "used,available", config.ZFS_DATASET).split()
            return {"total_gb": (int(used) + int(avail)) // G, "free_gb": int(avail) // G}
    except (DriverError, ValueError):
        return {"total_gb": 0, "free_gb": 0}
    st = os.statvfs(config.STORAGE_DIR)
    return {"total_gb": st.f_blocks * st.f_frsize // G, "free_gb": st.f_bavail * st.f_frsize // G}


def storage_label() -> str:
    if config.STORAGE == "lvm":
        return f"LVM thin {config.LVM_VG}/{config.LVM_THINPOOL}" if config.LVM_THINPOOL else f"LVM {config.LVM_VG}"
    if config.STORAGE == "zfs":
        return f"ZFS {config.ZFS_DATASET}"
    return "qcow2"


# ---------------- metadatos de los snapshots de volumen ----------------
def meta_path(uuid: str) -> str:
    return os.path.join(config.STORAGE_DIR, f"{uuid}-snapshots.json")


def meta_load(uuid: str) -> dict:
    try:
        with open(meta_path(uuid)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def meta_save(uuid: str, data: dict):
    p = meta_path(uuid)
    with open(p + ".part", "w") as f:
        json.dump(data, f)
    os.replace(p + ".part", p)
