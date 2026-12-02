"""API del agente de nodo. Solo debe ser accesible por el panel (firewall + TLS + token)."""
import asyncio
import hmac
import logging
import os
import re
import threading
import time
import uuid as uuidlib
from contextlib import contextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator

from . import chunkstore, config, livemig
from .drivers import get_driver
from . import remote
from .drivers.base import BusyError, DriverError, VMSpec, backup_path, migration_files, migration_path, vm_lock
from .remote import StorageSpec
from .traffic import TrafficCounter

app = FastAPI(title="VMPanel Agent", docs_url=None, redoc_url=None)
driver = get_driver()
traffic = TrafficCounter(driver)
log = logging.getLogger("vmagent")


@app.on_event("startup")
def _start_traffic():
    traffic.start(config.TRAFFIC_INTERVAL)
    if hasattr(driver, "start_routing"):
        driver.start_routing()

    def exports_loop():  # descargas de backups caducadas
        while True:
            try:
                cleanup_exports()
            except Exception:  # noqa: BLE001
                log.exception("limpieza de descargas")
            time.sleep(3600)
    threading.Thread(target=exports_loop, daemon=True, name="exports").start()


def flush_traffic(uuid):
    """Guarda el tráfico pendiente antes de apagar/destruir la VM (su tap desaparecerá)."""
    traffic.sample(uuid)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _check_token(token: Optional[str]) -> bool:
    return bool(config.AGENT_TOKEN) and token is not None and hmac.compare_digest(token, config.AGENT_TOKEN)


def auth(authorization: str = Header(default="")):
    token = authorization.removeprefix("Bearer ").strip()
    if not _check_token(token):
        raise HTTPException(401, "token inválido")


def valid_uuid(uuid: str) -> str:
    if not UUID_RE.match(uuid):
        raise HTTPException(400, "uuid inválido")
    return uuid


class CreateVM(BaseModel):
    uuid: str
    hostname: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
    vcpus: int = Field(ge=1, le=128)
    ram_mb: int = Field(ge=256)
    disk_gb: int = Field(ge=1)
    template: str
    mac: str = Field(pattern=r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
    ip: Optional[str] = None
    prefix: int = 24
    gateway: Optional[str] = None
    dns: list[str] = ["1.1.1.1", "8.8.8.8"]
    password: Optional[str] = None
    ssh_key: Optional[str] = None
    bridge: Optional[str] = None
    net_speed_mbps: int = 0
    cpu_percent: int = 0
    network_mode: str = Field(default="bridge", pattern=r"^(bridge|routed)$")
    ip6: Optional[str] = None
    prefix6: int = Field(default=64, ge=1, le=128)
    gateway6: Optional[str] = None
    extra_ips: list[str] = Field(default=[], max_length=256)  # «dirección/prefijo»
    virt: str = Field(default="kvm", pattern=r"^(kvm|lxc)$")

    @field_validator("extra_ips")
    @classmethod
    def _check_extra(cls, v):
        return _valid_extra(v)


def _valid_extra(v: list[str]) -> list[str]:
    import ipaddress
    out = []
    for e in v:
        i = ipaddress.ip_interface(e)  # ValueError -> 422
        out.append(f"{i.ip}/{i.network.prefixlen}")
    return out


def _run(fn, *a):
    try:
        return fn(*a)
    except BusyError as e:
        raise HTTPException(409, str(e))
    except DriverError as e:
        raise HTTPException(400, str(e))


def _locked(uuid, fn, *a):
    """Ejecuta fn con el lock de la VM (operaciones que tocan el disco)."""
    def inner():
        with vm_lock(uuid):
            return fn(*a)
    return _run(inner)


# ---- trabajos largos (backups/restauraciones): el panel los consulta con GET /jobs/{id} ----
JOBS: dict[str, dict] = {}


def start_job(uuid: str, fn, *args) -> str:
    lock_cm = vm_lock(uuid)
    try:
        lock_cm.__enter__()  # falla al instante si la VM está ocupada
    except BusyError as e:
        raise HTTPException(409, str(e))
    job_id = uuidlib.uuid4().hex
    JOBS[job_id] = {"status": "running", "started": time.time()}

    def worker():
        try:
            JOBS[job_id].update(status="done", result=fn(*args))
        except Exception as e:  # noqa: BLE001
            JOBS[job_id].update(status="failed", error=str(e))
        finally:
            lock_cm.__exit__(None, None, None)
            JOBS[job_id]["finished"] = time.time()
            # limpieza de trabajos antiguos
            for k in [k for k, v in JOBS.items() if v.get("finished", time.time()) < time.time() - 86400]:
                JOBS.pop(k, None)

    threading.Thread(target=worker, daemon=True).start()
    return job_id


@app.get("/health", dependencies=[Depends(auth)])
async def health():
    info = await run_in_threadpool(_run, driver.node_info)
    return {**info, "live_migration": livemig.configured(), "live_capable": hasattr(driver, "live_migrate")}


@app.get("/stats", dependencies=[Depends(auth)])
async def all_stats():
    """Contadores acumulados de todas las VMs encendidas (el panel calcula las tasas y guarda el histórico)."""
    return await run_in_threadpool(_run, driver.all_stats)


@app.get("/templates", dependencies=[Depends(auth)])
async def templates():
    return await run_in_threadpool(driver.list_templates)


@app.post("/vms", dependencies=[Depends(auth)])
async def create_vm(body: CreateVM):
    valid_uuid(body.uuid)
    await run_in_threadpool(_locked, body.uuid, driver.create, VMSpec(**body.model_dump()))
    return {"ok": True}


@app.post("/vms/{uuid}/reinstall", dependencies=[Depends(auth)])
async def reinstall_vm(uuid: str, body: CreateVM):
    valid_uuid(uuid)
    if body.uuid != uuid:
        raise HTTPException(400, "uuid no coincide")
    await run_in_threadpool(flush_traffic, uuid)
    await run_in_threadpool(_locked, uuid, driver.reinstall, VMSpec(**body.model_dump()))
    return {"ok": True}


# ---------------- migración entre nodos ----------------
# El origen emite un ticket temporal que solo da acceso a los archivos de esa VM; el destino los descarga
# con él. Así los nodos no necesitan conocer el token de control de los demás.
EXPORTS: dict[str, dict] = {}
EXPORT_TTL = 6 * 3600


@app.post("/vms/{uuid}/export", dependencies=[Depends(auth)])
async def export_vm(uuid: str):
    import secrets as _s
    info = await run_in_threadpool(_run, driver.export_prepare, valid_uuid(uuid))
    ticket = _s.token_urlsafe(32)
    now = time.time()
    for k in [k for k, v in EXPORTS.items() if v["expires"] < now]:
        EXPORTS.pop(k, None)
    EXPORTS[ticket] = {"uuid": uuid, "files": info["files"], "expires": now + EXPORT_TTL}
    return {"ticket": ticket, "snapshots": info["snapshots"],
            "snapshots_portable": info.get("snapshots_portable", True),
            "files": [{"name": n, "size": os.path.getsize(p)} for n, p in info["files"].items()]}


@app.get("/export/{ticket}/{name}")
async def export_file(ticket: str, name: str):
    """Sin token: el ticket es la credencial (largo, aleatorio, temporal y limitado a una VM)."""
    t = EXPORTS.get(ticket)
    if not t or t["expires"] < time.time() or name not in t["files"]:
        raise HTTPException(404, "no encontrado")
    return FileResponse(t["files"][name], media_type="application/octet-stream")


@app.delete("/export/{ticket}", dependencies=[Depends(auth)])
async def export_revoke(ticket: str):
    t = EXPORTS.pop(ticket, None)
    if t and hasattr(driver, "export_cleanup"):  # copia temporal del disco (LVM/ZFS)
        await run_in_threadpool(driver.export_cleanup, t["uuid"])
    return {"ok": True}


class ImportFile(BaseModel):
    name: str = Field(pattern=r"^(disk\.qcow2|seed\.iso|backup-[0-9]+\.(qcow2|manifest)|chunk-[0-9a-f]{64})$")
    size: int = Field(ge=0)


class ImportIn(BaseModel):
    source_url: str = Field(pattern=r"^https?://")
    source_cert: Optional[str] = None  # certificado del agente de origen (se fija, como hace el panel)
    ticket: str = Field(min_length=20, max_length=100)
    files: list[ImportFile]
    snapshots: list[str] = []
    spec: CreateVM
    start: bool = True


def _download(body: ImportIn):
    import ssl

    import httpx

    verify: object = True
    if body.source_url.startswith("https://"):
        verify = ssl.create_default_context(cadata=body.source_cert) if body.source_cert else True
    done = []
    try:
        with httpx.Client(verify=verify, timeout=httpx.Timeout(60, read=600)) as c:
            for f in body.files:
                dest = migration_path(body.spec.uuid, f.name)
                if os.path.exists(dest):
                    raise DriverError(f"{f.name} ya existe en este nodo (¿la VM ya está aquí?)")
                os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
                part = dest + ".part"
                url = f"{body.source_url.rstrip('/')}/export/{body.ticket}/{f.name}"
                with c.stream("GET", url) as r:
                    if r.status_code != 200:
                        raise DriverError(f"el nodo de origen respondió {r.status_code} al pedir {f.name}")
                    with open(part, "wb") as out:
                        for chunk in r.iter_bytes(1024 * 1024):
                            out.write(chunk)
                if os.path.getsize(part) != f.size:
                    raise DriverError(f"{f.name}: tamaño recibido {os.path.getsize(part)} != {f.size}")
                os.replace(part, dest)
                done.append(dest)
    except httpx.HTTPError as e:
        for p in done:
            os.remove(p)
        raise DriverError(f"no se pudo descargar del nodo de origen: {e}")
    except Exception:
        for p in done:
            if os.path.exists(p):
                os.remove(p)
        raise
    finally:
        for f in body.files:
            part = migration_path(body.spec.uuid, f.name) + ".part"
            if os.path.exists(part):
                os.remove(part)
    return done


@app.post("/vms/import", dependencies=[Depends(auth)])
async def import_vm(body: ImportIn):
    uuid = valid_uuid(body.spec.uuid)

    def job():
        files = _download(body)
        try:
            res = driver.define_imported(VMSpec(**body.spec.model_dump()), body.snapshots, body.start) or {}
        except Exception:
            for p in files:
                if os.path.exists(p):
                    os.remove(p)
            raise
        return {"ok": True, "files": len(files), **res}
    return {"job_id": start_job(uuid, job)}


# ---------------- migración en caliente ----------------
class CsrIn(BaseModel):
    cn: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")


class PkiIn(BaseModel):
    ca: str = Field(max_length=20000)
    cert: str = Field(max_length=20000)
    peers: list[str] = Field(default=[], max_length=500)


@app.get("/migration/status", dependencies=[Depends(auth)])
async def migration_status():
    return await run_in_threadpool(_run, livemig.status)


@app.post("/migration/csr", dependencies=[Depends(auth)])
async def migration_csr(body: CsrIn):
    return {"csr": await run_in_threadpool(_run, livemig.csr, body.cn)}


@app.post("/migration/install", dependencies=[Depends(auth)])
async def migration_install(body: PkiIn):
    import ipaddress
    for peer in body.peers:
        if not re.match(r"^[A-Za-z0-9.:-]{1,253}$", peer):
            raise HTTPException(400, f"dirección inválida: {peer}")
        try:
            ipaddress.ip_address(peer)
        except ValueError:
            pass  # nombre de host
    return await run_in_threadpool(_run, livemig.install, body.ca, body.cert, body.peers)


@app.post("/vms/{uuid}/live/files", dependencies=[Depends(auth)])
async def live_files(uuid: str):
    """Origen: comprueba que se puede migrar en caliente y da un ticket para los archivos que no son el disco
    (ISO de cloud-init y backups locales); el disco lo copia QEMU durante la migración."""
    import secrets as _s
    valid_uuid(uuid)
    await run_in_threadpool(_run, driver.live_check, uuid)
    files = {n: path for n, path in migration_files(uuid).items() if n != "disk.qcow2"}
    ticket = _s.token_urlsafe(32)
    EXPORTS[ticket] = {"uuid": uuid, "files": files, "expires": time.time() + EXPORT_TTL}
    return {"ticket": ticket, "files": [{"name": n, "size": os.path.getsize(path)} for n, path in files.items()],
            "disk_bytes": await run_in_threadpool(_run, driver.disk_size, uuid)}


class LivePrepareIn(BaseModel):
    source_url: str = Field(pattern=r"^https?://")
    source_cert: Optional[str] = None
    ticket: str = Field(min_length=20, max_length=100)
    files: list[ImportFile]
    spec: CreateVM
    disk_bytes: int = Field(ge=1)


@app.post("/vms/live/prepare", dependencies=[Depends(auth)])
async def live_prepare(body: LivePrepareIn):
    uuid = valid_uuid(body.spec.uuid)

    def job():
        files = _download(body)
        try:
            return driver.live_prepare(VMSpec(**body.spec.model_dump()), body.disk_bytes)
        except Exception:
            for path in files:
                if os.path.exists(path):
                    os.remove(path)
            raise
    return {"job_id": start_job(uuid, job)}


class LiveMigrateIn(BaseModel):
    dest_host: str = Field(pattern=r"^[A-Za-z0-9.:-]{1,253}$")
    disk_xml: str = Field(max_length=4000)
    bridge: str = Field(pattern=r"^[A-Za-z0-9._-]{1,15}$")
    bandwidth_mib: int = Field(default=0, ge=0, le=100000)


@app.post("/vms/{uuid}/live/migrate", dependencies=[Depends(auth)])
async def live_migrate(uuid: str, body: LiveMigrateIn):
    import xml.etree.ElementTree as ET
    valid_uuid(uuid)
    try:  # el <disk> lo generó el agente destino: comprobar que es lo esperado
        d = ET.fromstring(body.disk_xml)
        assert d.tag == "disk" and d.get("device") == "disk" and d.find("target").get("dev") == "vda"
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "disk_xml inválido")
    progress: dict = {}

    def job():
        flush_traffic(uuid)
        return driver.live_migrate(uuid, body.dest_host, body.disk_xml, body.bridge, body.bandwidth_mib, progress)
    jid = start_job(uuid, job)
    JOBS[jid]["progress"] = progress  # el panel lo lee con GET /jobs/{id}
    return {"job_id": jid}


@app.post("/vms/{uuid}/live/finish", dependencies=[Depends(auth)])
async def live_finish(uuid: str):
    return await run_in_threadpool(_locked, valid_uuid(uuid), driver.live_finish, uuid)


@app.post("/vms/{uuid}/live/abort", dependencies=[Depends(auth)])
async def live_abort(uuid: str):
    await run_in_threadpool(_locked, valid_uuid(uuid), driver.live_abort, uuid)
    return {"ok": True}


class ResizeIn(BaseModel):
    vcpus: int = Field(ge=1, le=128)
    ram_mb: int = Field(ge=256)
    disk_gb: int = Field(ge=1)
    cpu_percent: int = Field(default=0, ge=0)
    net_speed_mbps: int = Field(default=0, ge=0)


@app.post("/vms/{uuid}/resize", dependencies=[Depends(auth)])
async def resize_vm(uuid: str, body: ResizeIn):
    valid_uuid(uuid)

    def job():
        flush_traffic(uuid)
        return driver.resize(uuid, **body.model_dump())
    return {"job_id": start_job(uuid, job)}


class PasswordIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class NetworkIn(BaseModel):
    """Red completa de la VM (lo que tendría si se reinstalara)."""
    mac: str = Field(pattern=r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
    ip: Optional[str] = None
    prefix: int = 24
    gateway: Optional[str] = None
    ip6: Optional[str] = None
    prefix6: int = Field(default=64, ge=1, le=128)
    gateway6: Optional[str] = None
    dns: list[str] = ["1.1.1.1", "8.8.8.8"]
    network_mode: str = Field(default="bridge", pattern=r"^(bridge|routed)$")
    extra_ips: list[str] = Field(default=[], max_length=256)

    @field_validator("extra_ips")
    @classmethod
    def _check_extra(cls, v):
        return _valid_extra(v)


@app.get("/vms/{uuid}/guest", dependencies=[Depends(auth)])
async def guest_info(uuid: str):
    return await run_in_threadpool(_run, driver.guest_info, valid_uuid(uuid))


@app.post("/vms/{uuid}/password", dependencies=[Depends(auth)])
async def set_password(uuid: str, body: PasswordIn):
    await run_in_threadpool(_run, driver.set_password, valid_uuid(uuid), body.password)
    return {"ok": True}


@app.post("/vms/{uuid}/network", dependencies=[Depends(auth)])
async def apply_network(uuid: str, body: NetworkIn):
    valid_uuid(uuid)
    spec = VMSpec(uuid=uuid, hostname="-", vcpus=1, ram_mb=256, disk_gb=1, template="-", **body.model_dump())

    def job():
        flush_traffic(uuid)  # si cambia la MAC la VM se reinicia y su tap se recrea
        return driver.apply_network(uuid, spec)
    return {"job_id": start_job(uuid, job)}


class NetSpeedIn(BaseModel):
    mbps: int = Field(ge=0, le=100000)


@app.get("/traffic", dependencies=[Depends(auth)])
async def traffic_totals():
    """Totales acumulados (bytes) por VM desde que existe en este nodo."""
    return traffic.totals()


@app.post("/vms/{uuid}/netspeed", dependencies=[Depends(auth)])
async def net_speed(uuid: str, body: NetSpeedIn):
    await run_in_threadpool(_run, driver.set_net_speed, valid_uuid(uuid), body.mbps)
    return {"ok": True}


class SnapshotIn(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    description: str = Field(default="", max_length=200)


class RestoreIn(BaseModel):
    disk_gb: int = Field(ge=1)
    storage: Optional[StorageSpec] = None   # si el archivo no está en el nodo, se descarga de aquí
    remote_key: Optional[str] = None


class BackupIn(BaseModel):
    storage: Optional[StorageSpec] = None   # destino remoto (None = solo local)
    keep_local: bool = True
    mode: str = Field(default="full", pattern=r"^(full|incremental)$")


class BackupDeleteIn(BaseModel):
    storage: Optional[StorageSpec] = None
    remote_key: Optional[str] = None


@app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
async def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "trabajo desconocido (¿se reinició el agente?)")
    return job


@app.get("/vms/{uuid}/snapshots", dependencies=[Depends(auth)])
async def snapshot_list(uuid: str):
    return await run_in_threadpool(_run, driver.snapshot_list, valid_uuid(uuid))


@app.post("/vms/{uuid}/snapshots", dependencies=[Depends(auth)])
async def snapshot_create(uuid: str, body: SnapshotIn):
    await run_in_threadpool(_locked, valid_uuid(uuid), driver.snapshot_create, uuid, body.name, body.description)
    return {"ok": True}


@app.post("/vms/{uuid}/snapshots/{name}/revert", dependencies=[Depends(auth)])
async def snapshot_revert(uuid: str, name: str):
    await run_in_threadpool(flush_traffic, valid_uuid(uuid))
    removed = await run_in_threadpool(_locked, uuid, driver.snapshot_revert, uuid, name)
    return {"ok": True, "removed": removed or []}  # snapshots destruidos al volver (ZFS)


@app.delete("/vms/{uuid}/snapshots/{name}", dependencies=[Depends(auth)])
async def snapshot_delete(uuid: str, name: str):
    await run_in_threadpool(_locked, valid_uuid(uuid), driver.snapshot_delete, uuid, name)
    return {"ok": True}


def _incremental_backup(uuid: str, backup_id: int, body: BackupIn) -> dict:
    local = chunkstore.LocalStore(uuid)
    if body.storage and not body.keep_local:
        # directamente al remoto: solo se suben los bloques que no tiene
        with chunkstore.RemoteStore(body.storage, uuid) as rs, driver.backup_source(uuid) as (src, fmt):
            m = chunkstore.create(uuid, backup_id, src, fmt, rs)
            key = rs.manifest_key(backup_id)
        return {"format": "incremental", "size_bytes": m["stored_bytes"], "new_bytes": m["new_bytes"],
                "disk_bytes": m["size"], "local": False, "remote_key": key}
    try:
        with driver.backup_source(uuid) as (src, fmt):
            m = chunkstore.create(uuid, backup_id, src, fmt, local)
    except Exception:
        try:
            local.gc()  # bloques sueltos de un backup a medias
        except Exception:  # noqa: BLE001
            log.exception("limpieza de bloques tras un backup fallido")
        raise
    res = {"format": "incremental", "size_bytes": m["stored_bytes"], "new_bytes": m["new_bytes"],
           "disk_bytes": m["size"], "local": True, "remote_key": None}
    if body.storage:
        try:
            with chunkstore.RemoteStore(body.storage, uuid) as rs:
                res["uploaded_bytes"] = chunkstore.sync(local, rs, backup_id, m)
                res["remote_key"] = rs.manifest_key(backup_id)
        except Exception as e:  # noqa: BLE001 - el backup local sigue siendo válido
            res["upload_error"] = str(e)
    return res


@app.post("/vms/{uuid}/backups/{backup_id}", dependencies=[Depends(auth)])
async def backup_create(uuid: str, backup_id: int, body: Optional[BackupIn] = None):
    body = body or BackupIn()

    def create():
        # los contenedores no tienen un disco que trocear: exportación completa de Incus
        if body.mode == "incremental" and getattr(driver, "chunked_ok", lambda u: True)(uuid):
            return _incremental_backup(uuid, backup_id, body)
        res = driver.backup_create(uuid, backup_id)
        res.update(format="full", local=True, remote_key=None)
        if not getattr(driver, "chunked_ok", lambda u: True)(uuid):
            res["archive"] = "tar.gz"  # para el nombre del archivo que descarga el cliente
        if body.storage:
            key = remote.remote_key(body.storage, uuid, backup_id)
            try:
                remote.upload(body.storage, backup_path(uuid, backup_id), key)
            except Exception as e:  # noqa: BLE001 - el backup local sigue siendo válido
                res["upload_error"] = str(e)
                return res
            res["remote_key"] = key
            if not body.keep_local:
                driver.backup_delete(uuid, backup_id)
                res["local"] = False
        return res
    return {"job_id": start_job(valid_uuid(uuid), create)}


@contextmanager
def _chunked_source(uuid: str, backup_id: int, body: RestoreIn):
    """Manifiesto de un backup incremental y una función para leer sus bloques (del nodo o del remoto).
    Devuelve None si el backup no es incremental."""
    local = chunkstore.LocalStore(uuid)
    key = body.remote_key or ""
    if not local.has_manifest(backup_id) and not key.endswith(".manifest"):
        yield None
        return
    rs = chunkstore.RemoteStore(body.storage, uuid) if (body.storage and key.endswith(".manifest")) else None
    try:
        m = local.get_manifest(backup_id) if local.has_manifest(backup_id) else rs.get_manifest_key(key)
        if m.get("uuid") != uuid:
            raise DriverError("el backup no corresponde a esta VM")
        yield m, chunkstore.chunk_getter(local, rs)
    finally:
        if rs:
            rs.close()


def _tmp_raw(uuid: str, what: str) -> str:
    d = os.path.join(config.BACKUP_DIR, uuid)
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, f".{what}.raw")


@app.post("/vms/{uuid}/backups/{backup_id}/restore", dependencies=[Depends(auth)])
async def backup_restore(uuid: str, backup_id: int, body: RestoreIn):
    def restore():
        flush_traffic(uuid)
        with _chunked_source(uuid, backup_id, body) as chunked:
            if chunked:
                m, get = chunked
                tmp = _tmp_raw(uuid, f"restore-{int(backup_id)}")
                try:
                    chunkstore.rebuild(m, get, tmp)
                    return driver.restore_disk(uuid, tmp, "raw", body.disk_gb)
                finally:
                    for p in (tmp, tmp + ".part"):
                        if os.path.exists(p):
                            os.remove(p)
        local = backup_path(uuid, backup_id)
        if os.path.isfile(local) or not (body.storage and body.remote_key):
            return driver.backup_restore(uuid, backup_id, body.disk_gb)
        # solo existe en el destino remoto: descargar, restaurar y borrar la copia temporal
        tmp = local + ".remote"
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        try:
            remote.download(body.storage, body.remote_key, tmp)
            return driver.backup_restore(uuid, backup_id, body.disk_gb, tmp)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return {"job_id": start_job(valid_uuid(uuid), restore)}


def _delete_local(uuid: str, backup_id: int) -> int:
    driver.backup_delete(uuid, backup_id)
    for p in (export_path(uuid, backup_id), export_path(uuid, backup_id) + ".part"):
        if os.path.exists(p):
            os.remove(p)
    local = chunkstore.LocalStore(uuid)
    if local.has_manifest(backup_id):
        local.delete_manifest(backup_id)
        return local.gc()
    return 0


@app.delete("/vms/{uuid}/backups/{backup_id}", dependencies=[Depends(auth)])
async def backup_delete(uuid: str, backup_id: int):
    await run_in_threadpool(_locked, valid_uuid(uuid), _delete_local, uuid, backup_id)
    return {"ok": True}


@app.post("/vms/{uuid}/backups/{backup_id}/delete", dependencies=[Depends(auth)])
async def backup_delete_all(uuid: str, backup_id: int, body: BackupDeleteIn):
    """Borra la copia local y, si se indica, la remota (en los incrementales, también los bloques que
    ya no usa ningún otro backup)."""
    valid_uuid(uuid)

    def delete():
        freed = _delete_local(uuid, backup_id)
        if body.storage and body.remote_key:
            if body.remote_key.endswith(".manifest"):
                with chunkstore.RemoteStore(body.storage, uuid) as rs:
                    rs.delete_key(body.remote_key)
                    freed += rs.gc()
            else:
                remote.delete(body.storage, body.remote_key)
        return {"ok": True, "freed_bytes": freed}
    return await run_in_threadpool(_locked, uuid, delete)


# ---- descarga de backups por el cliente ----
# El nodo prepara un qcow2 comprimido (o usa el propio archivo si el backup ya es uno) y el panel lo
# sirve al cliente haciendo de proxy. Las copias preparadas se borran solas a las EXPORT_KEEP horas.
EXPORT_KEEP = float(os.environ.get("VMAGENT_EXPORT_KEEP_HOURS", "24")) * 3600


def export_path(uuid: str, backup_id: int) -> str:
    return os.path.join(config.BACKUP_DIR, uuid, f"export-{int(backup_id)}.qcow2")


def cleanup_exports():
    if not os.path.isdir(config.BACKUP_DIR):
        return
    limit = time.time() - EXPORT_KEEP
    for d in os.listdir(config.BACKUP_DIR):
        full = os.path.join(config.BACKUP_DIR, d)
        if not os.path.isdir(full):
            continue
        for f in os.listdir(full):
            if f.startswith("export-") and os.path.getmtime(os.path.join(full, f)) < limit:
                try:
                    os.remove(os.path.join(full, f))
                except OSError:
                    pass


def _download_file(uuid: str, backup_id: int) -> str | None:
    p = export_path(uuid, backup_id)
    if os.path.isfile(p) and os.path.getmtime(p) > time.time() - EXPORT_KEEP:
        return p
    p = backup_path(uuid, backup_id)
    return p if os.path.isfile(p) else None


@app.post("/vms/{uuid}/backups/{backup_id}/export", dependencies=[Depends(auth)])
async def backup_export(uuid: str, backup_id: int, body: RestoreIn):
    valid_uuid(uuid)

    def job():
        cleanup_exports()
        dest = export_path(uuid, backup_id)
        if os.path.isfile(dest):
            os.utime(dest)  # se vuelve a pedir: otro plazo completo
        else:
            with _chunked_source(uuid, backup_id, body) as chunked:
                if chunked:
                    m, get = chunked
                    tmp = _tmp_raw(uuid, f"export-{int(backup_id)}")
                    try:
                        chunkstore.rebuild(m, get, tmp)
                        driver.export_image(tmp, "raw", dest + ".part")
                        os.replace(dest + ".part", dest)
                    finally:
                        for p in (tmp, tmp + ".part", dest + ".part"):
                            if os.path.exists(p):
                                os.remove(p)
                elif not os.path.isfile(backup_path(uuid, backup_id)):
                    if not (body.storage and body.remote_key):
                        raise DriverError("el backup no está en el nodo")
                    remote.download(body.storage, body.remote_key, dest)  # solo en remoto: traerlo
        path = _download_file(uuid, backup_id)
        if not path:
            raise DriverError("no se pudo preparar la descarga")
        return {"size_bytes": os.path.getsize(path),
                "expires": int(os.path.getmtime(path) + EXPORT_KEEP) if path == dest else None}
    return {"job_id": start_job(uuid, job)}


@app.get("/vms/{uuid}/backups/{backup_id}/file", dependencies=[Depends(auth)])
async def backup_file(uuid: str, backup_id: int):
    path = _download_file(valid_uuid(uuid), backup_id)
    if not path:
        raise HTTPException(404, "la descarga no está preparada (o ha caducado)")
    return FileResponse(path, media_type="application/octet-stream", filename=f"backup-{int(backup_id)}.qcow2")


@app.post("/storage/test", dependencies=[Depends(auth)])
async def storage_test(body: StorageSpec):
    return await run_in_threadpool(_run, remote.test, body)


# ---------------- ISOs ----------------
class IsoDownloadIn(BaseModel):
    filename: str = Field(pattern=r"^[A-Za-z0-9._-]+\.(iso|ISO)$")
    url: str = Field(pattern=r"^https?://")
    sha256: Optional[str] = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


@app.get("/isos", dependencies=[Depends(auth)])
async def list_isos():
    return await run_in_threadpool(_run, driver.list_isos)


@app.post("/isos/download", dependencies=[Depends(auth)])
async def download_iso(body: IsoDownloadIn):
    """Descarga una ISO a ISO_DIR (con verificación SHA-256 opcional)."""
    def job():
        import hashlib

        import httpx

        os.makedirs(config.ISO_DIR, mode=0o755, exist_ok=True)
        dest = os.path.join(config.ISO_DIR, body.filename)
        part, h = dest + ".part", hashlib.sha256()
        try:
            with httpx.stream("GET", body.url, follow_redirects=True, timeout=httpx.Timeout(60, read=600)) as r:
                if r.status_code != 200:
                    raise DriverError(f"la descarga respondió {r.status_code}")
                with open(part, "wb") as f:
                    for chunk in r.iter_bytes(1024 * 1024):
                        f.write(chunk)
                        h.update(chunk)
            if body.sha256 and h.hexdigest() != body.sha256.lower():
                raise DriverError(f"SHA-256 no coincide: {h.hexdigest()}")
            os.replace(part, dest)
        except httpx.HTTPError as e:
            raise DriverError(f"no se pudo descargar la ISO: {e}")
        finally:
            if os.path.exists(part):
                os.remove(part)
        return {"size": os.path.getsize(dest), "sha256": h.hexdigest()}
    return {"job_id": start_job(f"iso:{body.filename}", job)}


@app.delete("/isos/{filename}", dependencies=[Depends(auth)])
async def delete_iso(filename: str):
    await run_in_threadpool(_run, driver.delete_iso, filename)
    return {"ok": True}


class MountIsoIn(BaseModel):
    filename: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9._-]+\.(iso|ISO)$")  # None = expulsar
    boot: bool = False      # arrancar desde la ISO
    restart: bool = False   # reiniciar ya si hace falta para arrancar desde ella


@app.post("/vms/{uuid}/iso", dependencies=[Depends(auth)])
async def mount_iso(uuid: str, body: MountIsoIn):
    return await run_in_threadpool(_locked, valid_uuid(uuid), driver.mount_iso, uuid, body.filename, body.boot,
                                   body.restart)


# ---------------- modo rescate ----------------
class RescueIn(BaseModel):
    template: str
    password: str = Field(min_length=8, max_length=128)
    ssh_key: Optional[str] = None
    network: NetworkIn


@app.post("/vms/{uuid}/rescue", dependencies=[Depends(auth)])
async def enter_rescue(uuid: str, body: RescueIn):
    valid_uuid(uuid)
    spec = VMSpec(uuid=uuid, hostname="rescue", vcpus=1, ram_mb=256, disk_gb=1, template=body.template,
                  password=body.password, ssh_key=body.ssh_key, **body.network.model_dump())
    return {"job_id": start_job(uuid, driver.enter_rescue, uuid, spec, body.template)}


@app.delete("/vms/{uuid}/rescue", dependencies=[Depends(auth)])
async def exit_rescue(uuid: str):
    return {"job_id": start_job(valid_uuid(uuid), driver.exit_rescue, uuid)}


@app.get("/vms/{uuid}/rescue", dependencies=[Depends(auth)])
async def rescue_status(uuid: str):
    return {"rescue": await run_in_threadpool(_run, driver.in_rescue, valid_uuid(uuid))}


@app.post("/vms/{uuid}/{action}", dependencies=[Depends(auth)])
async def vm_action(uuid: str, action: str):
    valid_uuid(uuid)
    if action not in ("start", "stop", "shutdown", "reboot"):
        raise HTTPException(400, "acción inválida")
    if action == "stop":
        await run_in_threadpool(flush_traffic, uuid)
    await run_in_threadpool(_run, driver.action, uuid, action)
    return {"ok": True}


@app.delete("/vms/{uuid}", dependencies=[Depends(auth)])
async def delete_vm(uuid: str):
    valid_uuid(uuid)
    await run_in_threadpool(_locked, uuid, driver.delete, uuid)
    traffic.forget(uuid)
    return {"ok": True}


@app.get("/vms/{uuid}", dependencies=[Depends(auth)])
async def vm_status(uuid: str):
    return await run_in_threadpool(_run, driver.status, valid_uuid(uuid))


@app.get("/vms/{uuid}/stats", dependencies=[Depends(auth)])
async def vm_stats(uuid: str):
    return await run_in_threadpool(_run, driver.stats, valid_uuid(uuid))


@app.websocket("/vms/{uuid}/vnc")
async def vnc_proxy(ws: WebSocket, uuid: str):
    """Websocket <-> TCP VNC local (127.0.0.1). El panel conecta aquí y reenvía al navegador."""
    token = ws.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not _check_token(token) or not UUID_RE.match(uuid):
        await ws.close(code=4401)
        return
    try:
        port = await run_in_threadpool(driver.vnc_port, uuid)
    except DriverError:
        port = None
    if not port:
        await ws.close(code=4404)
        return
    await ws.accept()
    reader, writer = await asyncio.open_connection(config.VNC_LISTEN, port)

    async def ws_to_tcp():
        try:
            while True:
                data = await ws.receive_bytes()
                writer.write(data)
                await writer.drain()
        except (WebSocketDisconnect, RuntimeError, KeyError):
            pass

    async def tcp_to_ws():
        while True:
            data = await reader.read(65536)
            if not data:
                break
            await ws.send_bytes(data)

    tasks = [asyncio.create_task(ws_to_tcp()), asyncio.create_task(tcp_to_ws())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        writer.close()
        try:
            await ws.close()
        except Exception:
            pass
