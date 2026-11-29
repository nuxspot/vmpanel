"""Operaciones largas (crear/reinstalar/borrar) ejecutadas en hilos, con registro en la tabla tasks."""
import logging
import threading

from sqlalchemy import update

from . import agent_client
from .db import SessionLocal
from datetime import datetime, timezone

from .models import VM, Backup, IPAddress, Snapshot, Task

log = logging.getLogger("vmpanel.tasks")


def effective_speed(vm: VM) -> int:
    """Velocidad de red a aplicar: la del plan, o la reducida si superó el tráfico del mes."""
    if vm.throttled and vm.plan:
        return vm.plan.throttle_mbps
    return vm.net_speed_mbps


def build_spec(vm: VM, password: str | None, ssh_key: str | None) -> dict:
    spec = {"uuid": vm.uuid, "hostname": vm.hostname, "vcpus": vm.vcpus, "ram_mb": vm.ram_mb,
            "disk_gb": vm.disk_gb, "template": vm.template.filename, "mac": vm.mac,
            "bridge": vm.node.bridge, "net_speed_mbps": effective_speed(vm),
            "cpu_percent": vm.cpu_percent, "password": password, "ssh_key": ssh_key or None}
    if vm.ips:
        ip = vm.ips[0]
        spec.update(ip=ip.address, prefix=ip.pool.prefix, gateway=ip.pool.gateway,
                    dns=[d.strip() for d in ip.pool.dns.split(",") if d.strip()])
    return spec


def _set_task(db, task_id, status, message=""):
    t = db.get(Task, task_id)
    t.status, t.message = status, message
    db.commit()


def utcnow():
    return datetime.now(timezone.utc)


def run(task_id: int, vm_id: int, fn, on_fail=None):
    """Ejecuta fn(db, vm) registrando el resultado en la tarea. on_fail(db, error) limpia estados."""
    db = SessionLocal()
    try:
        _set_task(db, task_id, "running")
        vm = db.get(VM, vm_id)
        fn(db, vm)
        _set_task(db, task_id, "done")
    except Exception as e:  # noqa: BLE001 - se registra cualquier fallo del nodo
        log.exception("tarea %s falló", task_id)
        db.rollback()
        vm = db.get(VM, vm_id)
        if vm and vm.status in ("creating", "reinstalling", "deleting", "restoring"):
            vm.status = "error"
        if on_fail:
            on_fail(db, e)
        _set_task(db, task_id, "failed", str(e))
    finally:
        db.close()


def start(task_id: int, vm_id: int, fn, on_fail=None):
    threading.Thread(target=run, args=(task_id, vm_id, fn, on_fail), daemon=True).start()


# ---- operaciones ----
def do_create(password, ssh_key):
    def fn(db, vm: VM):
        agent_client.call(vm.node, "POST", "/vms", build_spec(vm, password, ssh_key), timeout=900)
        vm.status = "running"
        db.commit()
    return fn


def do_reinstall(password, ssh_key):
    def fn(db, vm: VM):
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/reinstall",
                          build_spec(vm, password, ssh_key), timeout=900)
        vm.status = "running"
        vm.snapshots.clear()  # el disco nuevo no tiene los snapshots anteriores
        db.commit()
    return fn


def do_delete():
    def fn(db, vm: VM):
        agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}", timeout=300)
        db.execute(update(IPAddress).where(IPAddress.vm_id == vm.id).values(vm_id=None))
        db.execute(update(Task).where(Task.vm_id == vm.id).values(vm_id=None))
        db.delete(vm)
        db.commit()
    return fn


# ---- snapshots ----
def _set(model, obj_id, **values):
    def on_fail(db, err):
        obj = db.get(model, obj_id)
        if obj:
            for k, v in values.items():
                setattr(obj, k, str(err) if v is ERROR else v)
            db.commit()
    return on_fail


ERROR = object()  # marcador: guardar el mensaje de error en ese campo


def do_snapshot_create(snap_id):
    def fn(db, vm: VM):
        snap = db.get(Snapshot, snap_id)
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/snapshots",
                          {"name": snap.name, "description": snap.description}, timeout=600)
        snap.status = "ready"
        db.commit()
    return fn, _set(Snapshot, snap_id, status="failed")


def do_snapshot_revert(snap_id):
    def fn(db, vm: VM):
        snap = db.get(Snapshot, snap_id)
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/snapshots/{snap.name}/revert", timeout=600)
        snap.status, vm.status = "ready", "running"
        db.commit()
    return fn, _set(Snapshot, snap_id, status="ready")


def do_snapshot_delete(snap_id):
    def fn(db, vm: VM):
        snap = db.get(Snapshot, snap_id)
        agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}/snapshots/{snap.name}", timeout=600)
        db.delete(snap)
        db.commit()
    return fn, _set(Snapshot, snap_id, status="ready")


# ---- backups ----
def do_backup_create(backup_id):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        b.status = "running"
        db.commit()
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}")["job_id"]
        res = agent_client.wait_job(vm.node, job)
        b.status, b.size_bytes, b.finished_at = "ready", res.get("size_bytes", 0), utcnow()
        db.commit()
        if b.kind == "auto":
            rotate_auto_backups(db, vm)
    return fn, _set(Backup, backup_id, status="failed", message=ERROR)


def do_backup_restore(backup_id):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/restore",
                                {"disk_gb": vm.disk_gb})["job_id"]
        agent_client.wait_job(vm.node, job)
        b.status, vm.status = "ready", "running"
        vm.snapshots.clear()  # los snapshots internos se pierden al sustituir el disco
        db.commit()
    return fn, _set(Backup, backup_id, status="ready")


def do_backup_delete(backup_id, prev_status="ready"):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}/backups/{b.id}", timeout=300)
        db.delete(b)
        db.commit()
    return fn, _set(Backup, backup_id, status=prev_status)


def rotate_auto_backups(db, vm: VM):
    keep = vm.plan.auto_backups_keep if vm.plan else 0
    autos = [b for b in vm.backups if b.kind == "auto" and b.status == "ready"]
    for old in sorted(autos, key=lambda b: b.id, reverse=True)[keep:]:
        try:
            agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}/backups/{old.id}", timeout=300)
            db.delete(old)
            db.commit()
        except agent_client.AgentError:
            log.exception("no se pudo rotar el backup %s", old.id)
