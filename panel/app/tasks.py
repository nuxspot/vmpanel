"""Operaciones largas (crear/reinstalar/borrar) ejecutadas en hilos, con registro en la tabla tasks."""
import json
import logging
import threading
import time

from sqlalchemy import select, update

from . import agent_client, notify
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
    dns = []
    for ip in (vm.ipv4, vm.ipv6):
        if ip:
            dns += [d.strip() for d in ip.pool.dns.split(",") if d.strip() and d.strip() not in dns]
    if vm.ipv4:
        p = vm.ipv4.pool
        spec.update(ip=vm.ipv4.address, prefix=p.prefix, gateway=p.gateway)
    if vm.ipv6:
        p = vm.ipv6.pool
        spec.update(ip6=vm.ipv6.address, prefix6=p.prefix, gateway6=p.gateway)
    if vm.primary_ip:
        spec.update(dns=dns, network_mode=vm.primary_ip.pool.mode)
    return spec


def _set_task(db, task_id, status, message=None):
    t = db.get(Task, task_id)
    t.status = status
    if message is not None:  # sin mensaje: conservar el que haya dejado la propia tarea
        t.message = message
    db.commit()


def utcnow():
    return datetime.now(timezone.utc)


def run(task_id: int, vm_id: int, fn, on_fail=None):
    """Ejecuta fn(db, vm) registrando el resultado en la tarea. on_fail(db, error) limpia estados."""
    db = SessionLocal()
    try:
        _set_task(db, task_id, "running")
        vm = db.get(VM, vm_id) if vm_id else None
        fn(db, vm)
        _set_task(db, task_id, "done")
    except Exception as e:  # noqa: BLE001 - se registra cualquier fallo del nodo
        log.exception("tarea %s falló", task_id)
        db.rollback()
        vm = db.get(VM, vm_id) if vm_id else None
        if vm and vm.status in ("creating", "reinstalling", "deleting", "restoring", "resizing", "migrating", "rescuing"):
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
        sig = vm.net_signature
        agent_client.call(vm.node, "POST", "/vms", build_spec(vm, password, ssh_key), timeout=900)
        vm.status, vm.net_applied = "running", sig
        db.commit()
    return fn


def do_reinstall(password, ssh_key):
    def fn(db, vm: VM):
        sig = vm.net_signature
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/reinstall",
                          build_spec(vm, password, ssh_key), timeout=900)
        vm.status, vm.net_applied = "running", sig
        vm.snapshots.clear()  # el disco nuevo no tiene los snapshots anteriores
        db.commit()
    return fn


NET_KEYS = ("mac", "ip", "prefix", "gateway", "ip6", "prefix6", "gateway6", "dns", "network_mode")


def target_mac(vm: VM) -> str:
    """MAC que debe tener la VM: la virtual de su IPv4 si la hay; si no, la actual."""
    return vm.ipv4.mac if vm.ipv4 and vm.ipv4.mac else vm.mac


def do_apply_network():
    """Aplica IPs/MAC pendientes sin reinstalar (agente de QEMU dentro de la VM)."""
    def fn(db, vm: VM):
        sig, mac = vm.net_signature, target_mac(vm)
        spec = build_spec(vm, None, None)
        spec["mac"] = mac
        body = {k: spec[k] for k in NET_KEYS if spec.get(k) is not None}
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/network", body)["job_id"]
        agent_client.wait_job(vm.node, job, timeout=600)
        vm.net_applied, vm.mac, vm.status = sig, mac, "running"
        db.commit()
    return fn


def _vm_state(node, uuid) -> str:
    try:
        return agent_client.call(node, "GET", f"/vms/{uuid}", timeout=15)["state"]
    except agent_client.AgentError:
        return "unknown"


# ---- cambio de plan ----
def do_resize(plan_id: int, was_running: bool):
    def fn(db, vm: VM):
        from .models import Plan
        plan = db.get(Plan, plan_id)
        net = plan.throttle_mbps if vm.throttled else plan.net_speed_mbps
        body = {"vcpus": plan.vcpus, "ram_mb": plan.ram_mb, "disk_gb": max(plan.disk_gb, vm.disk_gb),
                "cpu_percent": plan.cpu_percent, "net_speed_mbps": net}
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/resize", body)["job_id"]
        res = agent_client.wait_job(vm.node, job, timeout=900)
        vm.plan_id, vm.vcpus, vm.ram_mb, vm.disk_gb = plan.id, plan.vcpus, plan.ram_mb, body["disk_gb"]
        vm.net_speed_mbps, vm.cpu_percent = plan.net_speed_mbps, plan.cpu_percent
        vm.status = "running" if was_running else "stopped"
        t = db.scalar(select(Task).where(Task.vm_id == vm.id, Task.action == "resize").order_by(Task.id.desc()))
        notes = [f"{plan.name}: {plan.vcpus} vCPU, {plan.ram_mb} MB, {body['disk_gb']} GB"]
        if res.get("rebooted"):
            notes.append("reiniciada para aplicar vCPU/RAM")
        if res.get("disk_grown"):
            notes.append("disco ampliado" + ("" if res.get("fs_grown") or res.get("rebooted") or not was_running
                                             else "; el sistema de archivos crecerá en el próximo arranque"))
        if t:
            t.message = " · ".join(notes)
        db.commit()
        from . import traffic
        traffic.enforce(db, vm)  # el nuevo plan puede cambiar el límite de tráfico (subir de plan lo levanta)
    return fn


# ---- migración entre nodos ----
def ips_to_replace(vm: VM, target_id: int):
    """IPs que no sirven en el nodo destino (pertenecen a un pool de otro nodo)."""
    return [ip for ip in vm.ips if ip.pool.node_id not in (None, target_id)]


def do_migrate(target_id: int, allocate):
    """Migración en frío: apagar en origen, el destino descarga los archivos con un ticket, arrancar en destino.
    allocate(db, node, family, mode) es la función del panel que reserva IPs libres."""
    def fn(db, vm: VM):
        from .models import Node
        from . import traffic
        src, tgt = vm.node, db.get(Node, target_id)
        log_task = db.scalar(select(Task).where(Task.vm_id == vm.id, Task.action == "migrate").order_by(Task.id.desc()))
        step = lambda m: (setattr(log_task, "message", m), db.commit()) if log_task else None  # noqa: E731
        was_running = _vm_state(src, vm.uuid) == "running"
        old_ips, new_ips, ticket, imported = list(vm.ips), [], None, False
        try:
            # 1. IPs nuevas si las actuales no sirven en el destino (mismo modo para v4 y v6)
            replace = ips_to_replace(vm, tgt.id)
            mode = None
            for ip in sorted(replace, key=lambda i: i.pool.family):
                n = allocate(db, tgt, ip.pool.family, mode)
                mode = mode or n.pool.mode
                new_ips.append((ip, n))
            # 2. apagar en el origen
            if was_running:
                step("apagando en el origen")
                agent_client.call(src, "POST", f"/vms/{vm.uuid}/shutdown")
                for _ in range(60):
                    if _vm_state(src, vm.uuid) != "running":
                        break
                    time.sleep(2)
                else:
                    agent_client.call(src, "POST", f"/vms/{vm.uuid}/stop")
            traffic.collect(db)  # últimos bytes contados en el origen
            # 3. exportar (ticket temporal) e importar en el destino
            step("copiando al nodo destino")
            exp = agent_client.call(src, "POST", f"/vms/{vm.uuid}/export", timeout=60)
            ticket = exp["ticket"]
            for old, new in new_ips:
                old.vm_id, new.vm_id = None, vm.id
            db.flush()
            db.refresh(vm)
            spec = build_spec(vm, None, None)
            spec.update(bridge=tgt.bridge, password=None, ssh_key=None)
            body = {"source_url": src.api_url, "source_cert": src.tls_cert or None, "ticket": ticket,
                    "files": exp["files"], "snapshots": exp["snapshots"], "spec": spec, "start": was_running}
            job = agent_client.call(tgt, "POST", "/vms/import", body, timeout=60)["job_id"]
            imported = True
            agent_client.wait_job(tgt, job, timeout=24 * 3600)
        except Exception:
            # vuelta atrás: IPs como estaban, limpiar el destino y arrancar en el origen
            for old, new in new_ips:
                new.vm_id, old.vm_id = None, vm.id
            db.commit()
            if imported:
                try:
                    agent_client.call(tgt, "DELETE", f"/vms/{vm.uuid}", timeout=300)
                except agent_client.AgentError:
                    log.exception("no se pudo limpiar el destino de la migración")
            if ticket:
                agent_client.call(src, "DELETE", f"/export/{ticket}")
            if was_running:
                try:
                    agent_client.call(src, "POST", f"/vms/{vm.uuid}/start")
                except agent_client.AgentError:
                    log.exception("no se pudo volver a arrancar la VM en el origen")
            vm.status = _vm_state(src, vm.uuid) if _vm_state(src, vm.uuid) in ("running", "stopped") else "error"
            db.commit()
            raise

        # 4. éxito: la VM vive en el destino
        vm.node_id, vm.traffic_in_seen, vm.traffic_out_seen = tgt.id, 0, 0
        db.commit()  # sigue en "migrating" hasta terminar (no admitir otras acciones a medias)
        try:
            agent_client.call(src, "DELETE", f"/export/{ticket}")
            agent_client.call(src, "DELETE", f"/vms/{vm.uuid}", timeout=300)  # disco y backups locales (ya copiados)
        except agent_client.AgentError:
            log.exception("no se pudo limpiar el origen tras migrar %s", vm.hostname)
        note = f"migrada de {src.name} a {tgt.name}"
        if new_ips:
            note += " con IPs nuevas: " + ", ".join(n.address for _, n in new_ips)
            if was_running:
                try:  # configurar las IPs nuevas dentro de la VM (agente de QEMU)
                    db.refresh(vm)
                    do_apply_network()(db, vm)
                    note += " (aplicadas)"
                except Exception as e:  # noqa: BLE001
                    note += f" (pendientes de aplicar: {str(e)[-120:]})"
            else:
                note += " (pendientes de aplicar al encenderla)"
        vm.status = "running" if was_running else "stopped"
        step(note)
    return fn


def do_delete():
    def fn(db, vm: VM):
        for b in vm.backups:  # las copias remotas no viven en el nodo: borrarlas antes
            if b.remote_key and b.storage:
                try:
                    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/delete",
                                      delete_payload(b), timeout=600)
                except agent_client.AgentError:
                    log.exception("no se pudo borrar la copia remota del backup %s", b.id)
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
def storage_spec(storage) -> dict:
    return {"kind": storage.kind, **json.loads(storage.config or "{}")}


def delete_payload(b: Backup) -> dict:
    if b.remote_key and b.storage:
        return {"storage": storage_spec(b.storage), "remote_key": b.remote_key}
    return {}


def _notify_backup_problem(db, vm: VM, b: Backup, problem: str, client: bool = True):
    when = "automático" if b.kind == "auto" else "manual"
    text = f"Problema con el backup {when} de {vm.hostname} (nodo {vm.node.name}).\n\nDetalle: {problem}"
    subject = f"Backup fallido: {vm.hostname}" if client else f"Backup sin copia remota: {vm.hostname}"
    notify.notify_admins(db, "backup_failed", subject, text,
                         dedup=f"b{b.id}", path=f"/#/vm/{vm.id}")
    if client and b.kind == "manual":  # el cliente lo pidió y no tiene su backup: también se le avisa
        notify.notify_user(db, vm.user, "backup_failed", f"No se pudo completar el backup de {vm.hostname}",
                           f"El backup que solicitaste de {vm.hostname} no se ha podido completar. "
                           "Puedes intentarlo de nuevo; si vuelve a fallar, contacta con soporte.",
                           dedup=f"b{b.id}", path=f"/#/vm/{vm.id}")


def do_backup_create(backup_id):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        b.status = "running"
        db.commit()
        body = {}
        if b.storage:
            body = {"storage": storage_spec(b.storage), "keep_local": b.storage.keep_local}
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}", body)["job_id"]
        res = agent_client.wait_job(vm.node, job)
        b.status, b.size_bytes, b.finished_at = "ready", res.get("size_bytes", 0), utcnow()
        b.remote_key, b.local = res.get("remote_key") or "", res.get("local", True)
        if res.get("upload_error"):
            b.message = f"guardado solo en el nodo: la subida a «{b.storage.name}» falló ({res['upload_error']})"
            _notify_backup_problem(db, vm, b, b.message, client=False)  # el cliente sí tiene su backup
        db.commit()
        if b.kind == "auto":
            rotate_auto_backups(db, vm)

    def on_fail(db, err):
        _set(Backup, backup_id, status="failed", message=ERROR)(db, err)
        b = db.get(Backup, backup_id)
        if b:
            _notify_backup_problem(db, b.vm, b, str(err))
    return fn, on_fail


def do_backup_restore(backup_id):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        body = {"disk_gb": vm.disk_gb, **delete_payload(b)}
        job = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/restore", body)["job_id"]
        agent_client.wait_job(vm.node, job)
        b.status, vm.status = "ready", "running"
        vm.snapshots.clear()  # los snapshots internos se pierden al sustituir el disco
        db.commit()
    return fn, _set(Backup, backup_id, status="ready")


def do_backup_delete(backup_id, prev_status="ready"):
    def fn(db, vm: VM):
        b = db.get(Backup, backup_id)
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/delete", delete_payload(b), timeout=600)
        db.delete(b)
        db.commit()
    return fn, _set(Backup, backup_id, status=prev_status)


def rotate_auto_backups(db, vm: VM):
    keep = vm.plan.auto_backups_keep if vm.plan else 0
    autos = [b for b in vm.backups if b.kind == "auto" and b.status == "ready"]
    for old in sorted(autos, key=lambda b: b.id, reverse=True)[keep:]:
        try:
            agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{old.id}/delete",
                              delete_payload(old), timeout=600)
            db.delete(old)
            db.commit()
        except agent_client.AgentError:
            log.exception("no se pudo rotar el backup %s", old.id)
