"""Operaciones largas (crear/reinstalar/borrar) ejecutadas en hilos, con registro en la tabla tasks."""
import logging
import threading

from sqlalchemy import update

from . import agent_client
from .db import SessionLocal
from .models import VM, IPAddress, Task

log = logging.getLogger("vmpanel.tasks")


def build_spec(vm: VM, password: str | None, ssh_key: str | None) -> dict:
    spec = {"uuid": vm.uuid, "hostname": vm.hostname, "vcpus": vm.vcpus, "ram_mb": vm.ram_mb,
            "disk_gb": vm.disk_gb, "template": vm.template.filename, "mac": vm.mac,
            "bridge": vm.node.bridge, "net_speed_mbps": vm.net_speed_mbps,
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


def _run(task_id: int, vm_id: int, fn):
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
        if vm and vm.status in ("creating", "reinstalling", "deleting"):
            vm.status = "error"
        _set_task(db, task_id, "failed", str(e))
    finally:
        db.close()


def start(task_id: int, vm_id: int, fn):
    threading.Thread(target=_run, args=(task_id, vm_id, fn), daemon=True).start()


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
