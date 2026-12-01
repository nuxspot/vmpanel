"""Backups incrementales con deduplicación por bloques.

El disco se lee como imagen «raw» y se trocea en bloques de tamaño fijo (4 MiB). Cada bloque se guarda
comprimido una sola vez, con su SHA-256 como nombre; un backup es solo un «manifiesto» con la lista de
bloques. Así:
  - el primer backup copia todo el disco (comprimido, sin los huecos ni los bloques a cero);
  - los siguientes solo guardan (y suben al almacenamiento remoto) los bloques que han cambiado;
  - cada backup se restaura por sí solo y se puede borrar cualquiera, en cualquier orden: al borrar,
    se eliminan los bloques que ya no usa ningún otro backup de esa VM.

Disposición (igual en el nodo que en S3/SFTP):
    <uuid>/<id>.manifest          JSON con la lista de bloques
    <uuid>/chunks/<hh>/<sha256>   bloque: b"Z" + zlib  o  b"R" + datos sin comprimir
"""
import concurrent.futures as cf
import hashlib
import json
import os
import posixpath
import re
import subprocess
import threading
import time
import zlib

from . import config
from .drivers.base import DriverError

CHUNK_SIZE = int(os.environ.get("VMAGENT_CHUNK_KB", "4096")) * 1024
WORKERS = max(2, min(8, os.cpu_count() or 2))
HASH = re.compile(r"^[0-9a-f]{64}$")
MANIFEST = re.compile(r"^([0-9]+)\.manifest$")


# ---------------- formato de los bloques ----------------
def pack(data: bytes) -> bytes:
    z = zlib.compress(data, 1)
    return b"Z" + z if len(z) < len(data) * 0.95 else b"R" + data


def unpack(blob: bytes, digest: str) -> bytes:
    if blob[:1] == b"Z":
        try:
            data = zlib.decompress(blob[1:])
        except zlib.error:
            raise DriverError(f"bloque {digest[:12]} dañado (no se puede descomprimir)") from None
    elif blob[:1] == b"R":
        data = blob[1:]
    else:
        raise DriverError(f"bloque {digest[:12]} con formato desconocido")
    if hashlib.sha256(data).hexdigest() != digest:
        raise DriverError(f"bloque {digest[:12]} dañado (la suma SHA-256 no coincide)")
    return data


def chunk_rel(digest: str) -> str:
    return f"chunks/{digest[:2]}/{digest}"


# ---------------- almacenes ----------------
class LocalStore:
    """Almacén de una VM en el nodo: BACKUP_DIR/<uuid>/."""

    def __init__(self, uuid: str):
        self.root = os.path.join(config.BACKUP_DIR, uuid)

    def path(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/"))

    def chunk_size(self, digest: str) -> int | None:
        try:
            return os.path.getsize(self.path(chunk_rel(digest)))
        except OSError:
            return None

    def put_chunk(self, digest: str, blob: bytes):
        p = self.path(chunk_rel(digest))
        if os.path.exists(p):
            return
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        tmp = f"{p}.{threading.get_ident()}.part"
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    def get_chunk(self, digest: str) -> bytes:
        with open(self.path(chunk_rel(digest)), "rb") as f:
            return f.read()

    def has_manifest(self, backup_id: int) -> bool:
        return os.path.isfile(self.path(f"{int(backup_id)}.manifest"))

    def put_manifest(self, backup_id: int, m: dict):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        p = self.path(f"{int(backup_id)}.manifest")
        with open(p + ".part", "w") as f:
            json.dump(m, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(p + ".part", p)

    def get_manifest(self, backup_id: int) -> dict:
        return load_manifest(open(self.path(f"{int(backup_id)}.manifest"), "rb").read())

    def delete_manifest(self, backup_id: int):
        p = self.path(f"{int(backup_id)}.manifest")
        if os.path.exists(p):
            os.remove(p)

    def gc(self) -> int:
        """Borra los bloques que no usa ningún manifiesto. Devuelve los bytes liberados."""
        if not os.path.isdir(self.root):
            return 0
        used = set()
        for f in os.listdir(self.root):
            if MANIFEST.match(f):
                used.update(load_manifest(open(os.path.join(self.root, f), "rb").read())["chunks"])  # si falla, no se borra nada
        freed = 0
        cdir = os.path.join(self.root, "chunks")
        if os.path.isdir(cdir):
            for sub in os.listdir(cdir):
                d = os.path.join(cdir, sub)
                for f in os.listdir(d):
                    if f.endswith(".part") or (HASH.match(f) and f not in used):
                        freed += os.path.getsize(os.path.join(d, f))
                        os.remove(os.path.join(d, f))
                if not os.listdir(d):
                    os.rmdir(d)
        return freed

    def files(self) -> dict[str, str]:
        """Manifiestos y bloques (nombre de migración -> ruta) para copiarlos a otro nodo."""
        out = {}
        if not os.path.isdir(self.root):
            return out
        for f in sorted(os.listdir(self.root)):
            m = MANIFEST.match(f)
            if m:
                out[f"backup-{m.group(1)}.manifest"] = os.path.join(self.root, f)
        cdir = os.path.join(self.root, "chunks")
        if os.path.isdir(cdir):
            for sub in sorted(os.listdir(cdir)):
                for f in sorted(os.listdir(os.path.join(cdir, sub))):
                    if HASH.match(f):
                        out[f"chunk-{f}"] = os.path.join(cdir, sub, f)
        return out


class RemoteStore:
    """El mismo almacén en S3 o SFTP (una conexión para todo el backup)."""

    def __init__(self, spec, uuid: str):
        from . import remote
        self.remote, self.spec = remote, spec
        self.base = posixpath.join(remote.base_prefix(spec), uuid)
        self.conn = remote.Session(spec)
        self._lock = threading.Lock()
        self._list_lock = threading.Lock()
        self._sizes: dict[str, int] | None = None

    def key(self, rel: str) -> str:
        return posixpath.join(self.base, rel)

    def manifest_key(self, backup_id: int) -> str:
        return self.key(f"{int(backup_id)}.manifest")

    def sizes(self) -> dict[str, int]:
        """Bloques que ya hay en el remoto (se listan una vez; los hilos esperan a que termine el listado)."""
        with self._list_lock:
            if self._sizes is None:
                found = {}
                for name, size in self.conn.list_keys(self.key("chunks")):
                    h = posixpath.basename(name)
                    if HASH.match(h):
                        found[h] = size
                self._sizes = found
        return self._sizes

    def chunk_size(self, digest: str) -> int | None:
        return self.sizes().get(digest)

    def put_chunk(self, digest: str, blob: bytes):
        self.conn.put_bytes(self.key(chunk_rel(digest)), blob)
        with self._lock:
            self.sizes()[digest] = len(blob)

    def get_chunk(self, digest: str) -> bytes:
        return self.conn.get_bytes(self.key(chunk_rel(digest)))

    def put_manifest(self, backup_id: int, m: dict):
        self.conn.put_bytes(self.manifest_key(backup_id), json.dumps(m).encode())

    def get_manifest_key(self, key: str) -> dict:
        return load_manifest(self.conn.get_bytes(key))

    def delete_key(self, key: str):
        self.conn.delete(key)

    def gc(self) -> int:
        used = set()
        for name, _ in self.conn.list_keys(self.base, recursive=False):
            if MANIFEST.match(posixpath.basename(name)):
                used.update(load_manifest(self.conn.get_bytes(name))["chunks"])
        stale = [h for h in self.sizes() if h not in used]
        self.conn.delete_many([self.key(chunk_rel(h)) for h in stale])
        freed = sum(self.sizes().pop(h) for h in stale)
        return freed

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def load_manifest(raw: bytes) -> dict:
    try:
        m = json.loads(raw)
        assert m.get("format") == "vmpanel-chunks" and m.get("version") == 1
        assert all(c is None or HASH.match(c) for c in m["chunks"])
        int(m["size"]), int(m["chunk_size"])
        return m
    except Exception as e:  # noqa: BLE001
        raise DriverError(f"manifiesto de backup no válido: {e}") from e


# ---------------- lectura del disco ----------------
def _raw_size(path: str) -> int:
    """Tamaño de un archivo o de un dispositivo de bloque (LVM, zvol: getsize daría 0)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


def _raw_extents(path: str) -> list[tuple[int, int, int]]:
    """Zonas con datos de un archivo raw (salta los huecos): [(inicio, longitud, offset_en_archivo)].
    En un dispositivo de bloque no hay huecos que saltar: se lee entero (los bloques a cero no se guardan)."""
    size, out = _raw_size(path), []
    fd = os.open(path, os.O_RDONLY)
    try:
        pos = 0
        while pos < size:
            try:
                start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError:  # ENXIO: no hay más datos
                break
            end = os.lseek(fd, start, os.SEEK_HOLE)
            out.append((start, end - start, start))
            pos = end
    except (AttributeError, OSError):
        out = [(0, size, 0)]  # sistema de archivos sin SEEK_DATA: leerlo todo
    finally:
        os.close(fd)
    return out


def _qcow2_extents(path: str) -> tuple[int, list[tuple[int, int, int]]] | None:
    """Con «qemu-img map»: dónde están los datos de un qcow2 dentro del archivo, para leerlos directamente.
    None si hay bloques comprimidos o en otra capa (entonces se convierte a raw primero)."""
    try:
        info = json.loads(subprocess.run(["qemu-img", "info", "-f", "qcow2", "--output=json", path],
                                         check=True, capture_output=True, text=True).stdout)
        mapping = json.loads(subprocess.run(["qemu-img", "map", "-f", "qcow2", "--output=json", path],
                                            check=True, capture_output=True, text=True).stdout)
    except subprocess.CalledProcessError as e:
        raise DriverError(f"qemu-img: {e.stderr.strip()}") from e
    if info.get("encrypted") or info.get("backing-filename"):
        return None
    out = []
    for e in mapping:
        if not e.get("data"):
            continue  # hueco o ceros
        if e.get("depth", 0) != 0 or "offset" not in e or e.get("compressed"):
            return None
        out.append((e["start"], e["length"], e["offset"]))
    return info["virtual-size"], out


class DiskReader:
    """Lee una imagen (raw o qcow2) bloque a bloque, sabiendo qué bloques son huecos."""

    def __init__(self, path: str, fmt: str, tmpdir: str):
        self.tmp = None
        if fmt == "qcow2":
            r = _qcow2_extents(path)
            if r is None:  # caso raro: convertir a raw (disperso) y leer ese
                self.tmp = os.path.join(tmpdir, f".read-{os.getpid()}-{threading.get_ident()}.raw")
                subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", path, self.tmp],
                               check=True, capture_output=True)
                path, fmt = self.tmp, "raw"
            else:
                self.size, self.extents = r
        if fmt == "raw":
            self.size, self.extents = _raw_size(path), _raw_extents(path)
        self.f = open(path, "rb")

    def chunks(self, chunk_size: int):
        """Genera (índice, datos | None) — None = bloque sin datos (todo ceros)."""
        n = (self.size + chunk_size - 1) // chunk_size
        ext, j = self.extents, 0
        for i in range(n):
            lo, hi = i * chunk_size, min((i + 1) * chunk_size, self.size)
            while j < len(ext) and ext[j][0] + ext[j][1] <= lo:
                j += 1
            k, parts = j, []
            while k < len(ext) and ext[k][0] < hi:
                s, length, off = ext[k]
                a, b = max(s, lo), min(s + length, hi)
                parts.append((a - lo, off + (a - s), b - a))
                k += 1
            if not parts:
                yield i, None
                continue
            buf = bytearray(hi - lo)
            for dst, src, length in parts:
                self.f.seek(src)
                buf[dst:dst + length] = self.f.read(length)
            yield i, bytes(buf)

    def close(self):
        self.f.close()
        if self.tmp and os.path.exists(self.tmp):
            os.remove(self.tmp)


# ---------------- backup ----------------
def create(uuid: str, backup_id: int, source: str, fmt: str, store, progress=None) -> dict:
    """Trocea la imagen y guarda en `store` los bloques nuevos. Devuelve el manifiesto."""
    os.makedirs(os.path.join(config.BACKUP_DIR, uuid), mode=0o700, exist_ok=True)
    reader = DiskReader(source, fmt, os.path.join(config.BACKUP_DIR, uuid))
    zero = bytes(CHUNK_SIZE)
    stats = {"new_bytes": 0, "new_chunks": 0, "reused": 0}
    stats_lock = threading.Lock()
    seen: dict[str, int] = {}

    def work(item):
        i, data = item
        if data is None or (data == zero if len(data) == CHUNK_SIZE else data.count(0) == len(data)):
            return i, None, 0
        digest = hashlib.sha256(data).hexdigest()
        size = store.chunk_size(digest)
        if size is None:
            with stats_lock:
                if digest in seen:  # el mismo bloque aparece dos veces en este disco
                    return i, digest, seen[digest]
                seen[digest] = 0
            blob = pack(data)
            store.put_chunk(digest, blob)
            with stats_lock:
                seen[digest] = len(blob)
                stats["new_bytes"] += len(blob)
                stats["new_chunks"] += 1
            return i, digest, len(blob)
        with stats_lock:
            stats["reused"] += 1
        return i, digest, size

    t0 = time.time()
    try:
        chunks: list[str | None] = [None] * ((reader.size + CHUNK_SIZE - 1) // CHUNK_SIZE)
        sizes: dict[str, int] = {}
        with cf.ThreadPoolExecutor(WORKERS) as pool:
            pending = set()
            for item in reader.chunks(CHUNK_SIZE):
                pending.add(pool.submit(work, item))
                if len(pending) >= WORKERS * 3:  # memoria acotada: unos pocos bloques en vuelo
                    done, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
                    for fut in done:
                        i, digest, size = fut.result()
                        chunks[i] = digest
                        if digest:
                            sizes[digest] = max(sizes.get(digest, 0), size)
            for fut in cf.as_completed(pending):
                i, digest, size = fut.result()
                chunks[i] = digest
                if digest:
                    sizes[digest] = max(sizes.get(digest, 0), size)
    finally:
        reader.close()
    m = {"format": "vmpanel-chunks", "version": 1, "uuid": uuid, "backup_id": int(backup_id),
         "size": reader.size, "chunk_size": CHUNK_SIZE, "chunks": chunks, "created": int(time.time()),
         "stored_bytes": sum(sizes.values()), "new_bytes": stats["new_bytes"],
         "new_chunks": stats["new_chunks"], "seconds": round(time.time() - t0, 1)}
    store.put_manifest(backup_id, m)
    return m


def sync(local: LocalStore, remote_store: RemoteStore, backup_id: int, m: dict) -> int:
    """Sube al remoto los bloques del manifiesto que aún no tiene, y luego el manifiesto."""
    missing = sorted({c for c in m["chunks"] if c and remote_store.chunk_size(c) is None})
    sent = 0

    def up(h):
        blob = local.get_chunk(h)
        remote_store.put_chunk(h, blob)
        return len(blob)
    with cf.ThreadPoolExecutor(remote_store.conn.parallel) as pool:
        for n in pool.map(up, missing):
            sent += n
    remote_store.put_manifest(backup_id, m)
    return sent


# ---------------- restauración ----------------
def rebuild(m: dict, get_chunk, dest: str):
    """Reconstruye el disco en `dest` como archivo raw disperso (los bloques a cero no ocupan)."""
    cs = int(m["chunk_size"])
    with open(dest + ".part", "wb") as f:
        f.truncate(int(m["size"]))

        def fetch(item):
            i, h = item
            return i, unpack(get_chunk(h), h)
        todo = [(i, h) for i, h in enumerate(m["chunks"]) if h]
        with cf.ThreadPoolExecutor(WORKERS) as pool:
            for start in range(0, len(todo), WORKERS * 4):  # por tandas: memoria acotada
                for i, data in pool.map(fetch, todo[start:start + WORKERS * 4]):
                    f.seek(i * cs)
                    f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(dest + ".part", dest)


def chunk_getter(local: LocalStore | None, remote_store: RemoteStore | None):
    """Lee cada bloque del nodo si lo tiene; si no, del almacenamiento remoto."""
    def get(h):
        if local is not None:
            try:
                return local.get_chunk(h)
            except FileNotFoundError:
                if remote_store is None:
                    raise DriverError(f"falta el bloque {h[:12]} en el nodo")
        return remote_store.get_chunk(h)
    return get
