"""Cola de tareas persistente (en la base de datos) con reanudación.

Cada operación larga es una fila de `tasks` con su tipo (kind), parámetros, progreso guardado (state) y,
si hace falta, secretos cifrados. Varios trabajadores del panel la recorren:
  - nunca ejecutan dos tareas a la vez sobre la misma VM (se respetan en orden);
  - si el panel se reinicia a mitad, la tarea vuelve a la cola y se REANUDA: los trabajos del nodo guardan
    su job_id en cuanto se lanzan (se sigue esperando ese mismo trabajo) y las operaciones directas
    comprueban primero si ya se hicieron;
  - si un nodo no responde o está ocupado, se reintenta más tarde (30 s, 1, 2 y 5 min).
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update

from . import agent_client, config, notify
from .db import SessionLocal
from .models import VM, Backup, IPAddress, Snapshot, Task

log = logging.getLogger("vmpanel.tasks")
BUSY_VM = ("creating", "reinstalling", "deleting", "restoring", "resizing", "migrating", "rescuing")
WORKERS = 4
LIMITS = {"backup_auto": 1, "rdns": 1}  # rdns: de una en una y en orden         # como mucho N tareas de ese tipo a la vez (no saturar los discos)
RETRY_DELAYS = [int(x) for x in os.environ.get("VMPANEL_TASK_RETRY_DELAYS", "30,60,120,300").split(",")]  # reintentos ante errores transitorios del nodo
MAX_RESUMES = 3
RESUME_MSG = "reanudando tras reiniciar el panel"
TRANSIENT_MSGS = ("reintento en ", RESUME_MSG)                     # reanudaciones tras reinicios del panel antes de darla por fallida
ALLOCATE = None                     # main.allocate_ip(db, node, family, mode): lo inyecta el panel al arrancar


class TaskError(Exception):
    pass


def utcnow():
    return datetime.now(timezone.utc)


# ---------------- secretos cifrados (contraseñas root mientras la tarea los necesita) ----------------
def _key() -> bytes:
    return hashlib.sha256(("vmpanel-task-secrets|" + config.SECRET_KEY).encode()).digest()


def seal(data: dict) -> str:
    nonce, pt = os.urandom(16), json.dumps(data).encode()
    stream = hashlib.shake_256(_key() + nonce).digest(len(pt))
    ct = bytes(a ^ b for a, b in zip(pt, stream))
    tag = hmac.new(_key(), nonce + ct, hashlib.sha256).digest()[:16]
    return base64.b64encode(nonce + tag + ct).decode()


def unseal(blob: str) -> dict:
    if not blob:
        return {}
    raw = base64.b64decode(blob)
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    if not hmac.compare_digest(tag, hmac.new(_key(), nonce + ct, hashlib.sha256).digest()[:16]):
        raise TaskError("no se pueden leer los datos protegidos de la tarea (¿cambió VMPANEL_SECRET_KEY?)")
    stream = hashlib.shake_256(_key() + nonce).digest(len(ct))
    return json.loads(bytes(a ^ b for a, b in zip(ct, stream)))


# ---------------- contexto de ejecución ----------------
class Ctx:
    def __init__(self, db, task: Task):
        self.db, self.task = db, task
        self.params = json.loads(task.params or "{}")
        self.state = json.loads(task.state or "{}")
        self.retrying = task.attempts > 1  # ya se intentó antes (reinicio del panel o reintento)

    @property
    def vm(self) -> VM | None:
        return self.db.get(VM, self.task.vm_id) if self.task.vm_id else None

    def save(self, **kv):
        self.state.update(kv)
        self.task.state = json.dumps(self.state)
        self.db.commit()

    def secret(self, name: str):
        return unseal(self.task.secrets).get(name)

    def drop_secrets(self):
        if self.task.secrets:
            self.task.secrets = ""
            self.db.commit()

    def note(self, message: str):
        self.task.message = message
        self.db.commit()

    def job(self, key: str, node, method: str, path: str, body=None, timeout: float = 12 * 3600):
        """Lanza un trabajo en el nodo y espera. Si la tarea se reanuda, sigue esperando el MISMO trabajo."""
        jid = self.state.get(f"job:{key}")
        if not jid:
            jid = agent_client.call(node, method, path, body, timeout=60)["job_id"]
            self.save(**{f"job:{key}": jid})
        return agent_client.wait_job(node, jid, timeout=timeout)


HANDLERS: dict[str, tuple] = {}


def handler(*kinds, on_fail=None):
    def deco(fn):
        for k in kinds:
            HANDLERS[k] = (fn, on_fail)
        return fn
    return deco


# ---------------- cola ----------------
_wake = threading.Event()
_claim_lock = threading.Lock()


def enqueue(db, kind: str, *, vm: VM | None = None, user=None, action: str | None = None, params: dict | None = None,
            secrets: dict | None = None, message: str = "") -> Task:
    if kind not in HANDLERS:
        raise ValueError(f"tipo de tarea desconocido: {kind}")
    t = Task(vm_id=vm.id if vm else None, user_id=getattr(user, "id", None), action=action or kind, kind=kind,
             status="pending", params=json.dumps(params or {}), secrets=seal(secrets) if secrets else "",
             message=message)
    db.add(t)
    db.commit()
    _wake.set()
    return t


def _claim() -> int | None:
    """Toma la siguiente tarea ejecutable (en orden, sin dos a la vez para la misma VM)."""
    with _claim_lock:
        db = SessionLocal()
        try:
            now = utcnow().replace(tzinfo=None)
            running = list(db.execute(select(Task.vm_id, Task.kind).where(Task.status == "running",
                                                                          Task.kind.is_not(None))))
            busy_vms = {v for v, _ in running if v}
            per_kind = {}
            for _, k in running:
                per_kind[k] = per_kind.get(k, 0) + 1
            pending = db.scalars(select(Task).where(Task.status == "pending", Task.kind.is_not(None))
                                 .order_by(Task.id).limit(200))
            blocked_vms = set()
            for t in pending:
                if t.vm_id and (t.vm_id in busy_vms or t.vm_id in blocked_vms):
                    continue
                if t.next_run_at and t.next_run_at.replace(tzinfo=None) > now:
                    if t.vm_id:
                        blocked_vms.add(t.vm_id)  # las siguientes de esa VM esperan a esta (orden)
                    continue
                if t.kind in LIMITS and per_kind.get(t.kind, 0) >= LIMITS[t.kind]:
                    continue
                r = db.execute(update(Task).where(Task.id == t.id, Task.status == "pending")
                               .values(status="running", attempts=Task.attempts + 1, next_run_at=None))
                db.commit()
                if r.rowcount:
                    return t.id
            return None
        finally:
            db.close()


def _execute(task_id: int):
    db = SessionLocal()
    try:
        task = db.get(Task, task_id)
        fn, on_fail = HANDLERS.get(task.kind, (None, None))
        ctx = Ctx(db, task)
        try:
            if fn is None:
                raise TaskError(f"tipo de tarea desconocido: {task.kind}")
            fn(ctx)
            task.status = "done"
            task.secrets = ""
            if task.message.startswith(TRANSIENT_MSGS):  # el aviso de reintento ya no aplica
                task.message = ""
            db.commit()
        except Exception as e:  # noqa: BLE001 - cualquier fallo queda registrado en la tarea
            db.rollback()
            task = db.get(Task, task_id)
            transient = bool(getattr(e, "transient", False))  # nodo o servidor DNS que no responde
            n = task.attempts - 1
            if transient and n < len(RETRY_DELAYS):
                delay = RETRY_DELAYS[n]
                task.status, task.next_run_at = "pending", utcnow() + timedelta(seconds=delay)
                task.message = f"reintento en {delay} s: {e}"[:1000]
                db.commit()
                log.warning("tarea %s (%s): error transitorio, reintento en %s s: %s", task.id, task.kind, delay, e)
                return
            log.exception("tarea %s (%s) falló", task.id, task.kind)
            vm = db.get(VM, task.vm_id) if task.vm_id else None
            if vm and vm.status in BUSY_VM:
                vm.status = "error"
            if on_fail:
                try:
                    on_fail(Ctx(db, task), e)
                except Exception:  # noqa: BLE001
                    log.exception("on_fail de la tarea %s", task.id)
            task = db.get(Task, task_id)
            task.status, task.message, task.secrets = "failed", str(e)[:2000], ""
            db.commit()
    finally:
        db.close()


def _worker():
    while True:
        try:
            tid = _claim()
        except Exception:  # noqa: BLE001
            log.exception("error tomando tareas")
            tid = None
        if tid:
            _execute(tid)
            continue
        _wake.wait(2)
        _wake.clear()


def recover():
    """Al arrancar: las tareas que estaban en marcha vuelven a la cola para reanudarse."""
    db = SessionLocal()
    try:
        for t in db.scalars(select(Task).where(Task.status == "running")):
            if t.kind and t.attempts <= MAX_RESUMES:
                t.status, t.next_run_at = "pending", None
                t.message = RESUME_MSG
            else:
                t.status = "failed"
                t.message = "interrumpida por reinicio del panel" if not t.kind else \
                    "interrumpida demasiadas veces por reinicios del panel"
                vm = db.get(VM, t.vm_id) if t.vm_id else None
                if vm and vm.status in BUSY_VM:
                    vm.status = "error"
        for t in db.scalars(select(Task).where(Task.status == "pending", Task.kind.is_(None))):
            t.status = "done"  # filas de solo registro que quedaron a medio escribir
        db.commit()
    finally:
        db.close()


_started = False


def start_workers(n: int = WORKERS):
    global _started
    if _started:
        return
    _started = True
    for i in range(n):
        threading.Thread(target=_worker, daemon=True, name=f"tareas-{i}").start()


# ---------------- auxiliares ----------------
def effective_speed(vm: VM) -> int:
    """Velocidad de red a aplicar: la del plan, o la reducida si superó el tráfico del mes."""
    if vm.throttled and vm.plan:
        return vm.plan.throttle_mbps
    return vm.net_speed_mbps


def build_spec(vm: VM, password: str | None, ssh_key: str | None) -> dict:
    spec = {"uuid": vm.uuid, "hostname": vm.hostname, "vcpus": vm.vcpus, "ram_mb": vm.ram_mb, "virt": vm.virt,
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
    # adicionales: en modo enrutado cada una es /32 o /128; en bridge, con el prefijo de su red
    spec["extra_ips"] = [f"{i.address}/{(32 if i.pool.family == 4 else 128) if i.pool.mode == 'routed' else i.pool.prefix}"
                         for i in vm.extra_ips]
    if vm.primary_ip:
        spec.update(dns=dns, network_mode=vm.primary_ip.pool.mode)
    return spec




NET_KEYS = ("mac", "ip", "prefix", "gateway", "ip6", "prefix6", "gateway6", "dns", "network_mode", "extra_ips")


def target_mac(vm: VM) -> str:
    """MAC que debe tener la VM: la virtual de su IPv4 si la hay; si no, la actual."""
    return vm.ipv4.mac if vm.ipv4 and vm.ipv4.mac else vm.mac




def _vm_state(node, uuid) -> str:
    try:
        return agent_client.call(node, "GET", f"/vms/{uuid}", timeout=15)["state"]
    except agent_client.AgentError:
        return "unknown"




def ips_to_replace(vm: VM, target_id: int):
    """IPs que no sirven en el nodo destino (pertenecen a un pool de otro nodo)."""
    return [ip for ip in vm.ips if ip.pool.node_id not in (None, target_id)]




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


def _mark_failed(model, field_values: dict):
    def on_fail(ctx, err):
        obj = ctx.db.get(model, ctx.params.get("id"))
        if obj:
            for k, v in field_values.items():
                setattr(obj, k, str(err)[:1000] if v is ERROR else v)
            ctx.db.commit()
    return on_fail


ERROR = object()  # marcador: guardar el mensaje de error en ese campo


def _vm_exists(vm: VM) -> bool:
    try:
        agent_client.call(vm.node, "GET", f"/vms/{vm.uuid}", timeout=15)
        return True
    except agent_client.AgentNotFound:
        return False
    except agent_client.AgentError as e:
        if e.status == 400:  # el agente responde 400 «VM no encontrada en el nodo»
            return False
        raise


# ---------------- manejadores ----------------
@handler("create")
def h_create(ctx: Ctx):
    vm = ctx.vm
    sig = vm.net_signature
    if not (ctx.retrying and _vm_exists(vm)):  # al reanudar: si el nodo ya la creó, no repetir
        agent_client.call(vm.node, "POST", "/vms", build_spec(vm, ctx.secret("password"), ctx.params.get("ssh_key")),
                          timeout=900)
    ctx.drop_secrets()
    vm.status, vm.net_applied = "running", sig
    ctx.db.commit()


@handler("reinstall")
def h_reinstall(ctx: Ctx):
    vm = ctx.vm
    sig = vm.net_signature
    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/reinstall",
                      build_spec(vm, ctx.secret("password"), ctx.params.get("ssh_key")), timeout=900)
    ctx.drop_secrets()
    vm.status, vm.net_applied = "running", sig
    vm.snapshots.clear()  # el disco nuevo no tiene los snapshots anteriores
    ctx.db.commit()


def apply_network(ctx: Ctx, vm: VM, key: str = "network"):
    sig, mac = vm.net_signature, target_mac(vm)
    spec = build_spec(vm, None, None)
    spec["mac"] = mac
    body = {k: spec[k] for k in NET_KEYS if spec.get(k) is not None}
    ctx.job(key, vm.node, "POST", f"/vms/{vm.uuid}/network", body, timeout=600)
    vm.net_applied, vm.mac = sig, mac


def _restore_vm_status(ctx: Ctx, err):
    vm = ctx.vm
    if vm and vm.status == "error":
        st = _vm_state(vm.node, vm.uuid)
        was = ctx.params.get("was_running", True)
        vm.status = st if st in ("running", "stopped") else ("running" if was else "stopped")
        ctx.db.commit()


@handler("apply_network", on_fail=_restore_vm_status)
def h_apply_network(ctx: Ctx):
    vm = ctx.vm
    apply_network(ctx, vm)
    vm.status = "running"
    ctx.db.commit()


@handler("resize", on_fail=_restore_vm_status)
def h_resize(ctx: Ctx):
    from .models import Plan
    vm, plan = ctx.vm, ctx.db.get(Plan, ctx.params["plan_id"])
    was_running = ctx.params["was_running"]
    net = plan.throttle_mbps if vm.throttled else plan.net_speed_mbps
    body = {"vcpus": plan.vcpus, "ram_mb": plan.ram_mb, "disk_gb": max(plan.disk_gb, vm.disk_gb),
            "cpu_percent": plan.cpu_percent, "net_speed_mbps": net}
    res = ctx.job("resize", vm.node, "POST", f"/vms/{vm.uuid}/resize", body, timeout=900)
    vm.plan_id, vm.vcpus, vm.ram_mb, vm.disk_gb = plan.id, plan.vcpus, plan.ram_mb, body["disk_gb"]
    vm.net_speed_mbps, vm.cpu_percent = plan.net_speed_mbps, plan.cpu_percent
    vm.status = "running" if was_running else "stopped"
    notes = [f"{plan.name}: {plan.vcpus} vCPU, {plan.ram_mb} MB, {body['disk_gb']} GB"]
    if res.get("rebooted"):
        notes.append("reiniciada para aplicar vCPU/RAM")
    if res.get("disk_grown"):
        notes.append("disco ampliado" + ("" if res.get("fs_grown") or res.get("rebooted") or not was_running
                                         else "; el sistema de archivos crecerá en el próximo arranque"))
    ctx.task.message = " · ".join(notes)
    ctx.db.commit()
    from . import traffic
    traffic.enforce(ctx.db, vm)  # el nuevo plan puede cambiar el límite de tráfico


@handler("delete")
def h_delete(ctx: Ctx):
    vm = ctx.vm
    if vm is None:
        return  # ya borrada (reanudación)
    for b in vm.backups:  # las copias remotas no viven en el nodo: borrarlas antes
        if b.remote_key and b.storage:
            try:
                agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/delete", delete_payload(b), timeout=600)
            except agent_client.AgentError:
                log.exception("no se pudo borrar la copia remota del backup %s", b.id)
    agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}", timeout=300)
    db = ctx.db
    from . import rdns
    for ip in list(vm.ips):
        rdns.on_release(db, ip)
    db.execute(update(IPAddress).where(IPAddress.vm_id == vm.id).values(vm_id=None, extra=False))
    db.execute(update(Task).where(Task.vm_id == vm.id, Task.id != ctx.task.id).values(vm_id=None))
    from . import stats
    stats.forget(db, vm.id)
    ctx.task.vm_id = None
    db.delete(vm)
    db.commit()


# ---- snapshots ----
@handler("snapshot_create", on_fail=_mark_failed(Snapshot, {"status": "failed"}))
def h_snapshot_create(ctx: Ctx):
    vm, snap = ctx.vm, ctx.db.get(Snapshot, ctx.params["id"])
    if ctx.retrying:
        names = {s["name"] for s in agent_client.call(vm.node, "GET", f"/vms/{vm.uuid}/snapshots", timeout=30)}
        if snap.name in names:
            snap.status = "ready"
            ctx.db.commit()
            return
    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/snapshots",
                      {"name": snap.name, "description": snap.description}, timeout=600)
    snap.status = "ready"
    ctx.db.commit()


@handler("snapshot_revert", on_fail=_mark_failed(Snapshot, {"status": "ready"}))
def h_snapshot_revert(ctx: Ctx):
    vm, snap = ctx.vm, ctx.db.get(Snapshot, ctx.params["id"])
    res = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/snapshots/{snap.name}/revert", timeout=600)
    snap.status, vm.status = "ready", "running"
    removed = set(res.get("removed") or [])  # ZFS: volver a uno destruye los posteriores
    for s in list(vm.snapshots):
        if s.name in removed:
            ctx.db.delete(s)
    if removed:
        ctx.note(f"ZFS solo vuelve al último snapshot: se han eliminado los {len(removed)} posteriores")
    ctx.db.commit()


@handler("snapshot_delete", on_fail=_mark_failed(Snapshot, {"status": "ready"}))
def h_snapshot_delete(ctx: Ctx):
    vm, snap = ctx.vm, ctx.db.get(Snapshot, ctx.params["id"])
    if snap is None:
        return
    agent_client.call(vm.node, "DELETE", f"/vms/{vm.uuid}/snapshots/{snap.name}", timeout=600)
    ctx.db.delete(snap)
    ctx.db.commit()


# ---- backups ----
def _backup_failed(ctx: Ctx, err):
    _mark_failed(Backup, {"status": "failed", "message": ERROR})(ctx, err)
    b = ctx.db.get(Backup, ctx.params.get("id"))
    if b:
        _notify_backup_problem(ctx.db, b.vm, b, str(err))


@handler("backup_create", "backup_auto", on_fail=_backup_failed)
def h_backup_create(ctx: Ctx):
    vm, b = ctx.vm, ctx.db.get(Backup, ctx.params["id"])
    b.status = "running"
    ctx.db.commit()
    if "mode" not in ctx.state:  # se decide una vez: si se reanuda, el mismo formato
        ctx.save(mode=notify.get_settings(ctx.db)["backup_format"])
    body = {"mode": ctx.state["mode"]}
    if b.storage:
        body.update(storage=storage_spec(b.storage), keep_local=b.storage.keep_local)
    res = ctx.job("backup", vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}", body)
    b.status, b.size_bytes, b.finished_at = "ready", res.get("size_bytes", 0), utcnow()
    b.format, b.new_bytes = res.get("format", "full"), res.get("new_bytes", b.size_bytes)
    b.disk_bytes = res.get("disk_bytes", 0)
    b.remote_key, b.local = res.get("remote_key") or "", res.get("local", True)
    if res.get("upload_error"):
        b.message = f"guardado solo en el nodo: la subida a «{b.storage.name}» falló ({res['upload_error']})"
        _notify_backup_problem(ctx.db, vm, b, b.message, client=False)  # el cliente sí tiene su backup
    ctx.db.commit()
    if b.kind == "auto":
        rotate_auto_backups(ctx.db, vm)


@handler("backup_restore", on_fail=_mark_failed(Backup, {"status": "ready"}))
def h_backup_restore(ctx: Ctx):
    vm, b = ctx.vm, ctx.db.get(Backup, ctx.params["id"])
    body = {"disk_gb": vm.disk_gb, **delete_payload(b)}
    ctx.job("restore", vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/restore", body)
    b.status, vm.status = "ready", "running"
    vm.snapshots.clear()  # los snapshots internos se pierden al sustituir el disco
    ctx.db.commit()


@handler("backup_export", on_fail=_mark_failed(Backup, {"export_state": "failed"}))
def h_backup_export(ctx: Ctx):
    """Prepara en el nodo el archivo que el cliente descargará (qcow2 comprimido)."""
    vm, b = ctx.vm, ctx.db.get(Backup, ctx.params["id"])
    if b is None:
        return
    res = ctx.job("export", vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/export",
                  {"disk_gb": vm.disk_gb, **delete_payload(b)})
    b.export_state, b.export_size = "ready", res.get("size_bytes", 0)
    b.export_until = datetime.fromtimestamp(res["expires"], timezone.utc) if res.get("expires") else None
    ctx.db.commit()


def _rdns_failed(ctx: Ctx, err):
    ip = ctx.db.scalar(select(IPAddress).where(IPAddress.address == ctx.params.get("address")))
    if ip:
        ip.rdns_status = f"error: {err}"[:300]
        ctx.db.commit()


@handler("rdns", on_fail=_rdns_failed)
def h_rdns(ctx: Ctx):
    """Publica en PowerDNS el PTR ACTUAL de la IP (idempotente: no importa si es una tarea antigua)."""
    from . import rdns
    ip = ctx.db.scalar(select(IPAddress).where(IPAddress.address == ctx.params["address"]))
    if ip is None:
        return
    s = notify.get_settings(ctx.db)
    if not rdns.configured(s):
        ip.rdns_status = "manual" if ip.rdns else ""
        ctx.db.commit()
        return
    rdns.publish(ip.address, ip.rdns, s)
    ip.rdns_status = "ok" if ip.rdns else ""
    ctx.db.commit()


def _backup_delete_failed(ctx: Ctx, err):
    _mark_failed(Backup, {"status": ctx.params.get("prev_status", "ready")})(ctx, err)


@handler("backup_delete", on_fail=_backup_delete_failed)
def h_backup_delete(ctx: Ctx):
    vm, b = ctx.vm, ctx.db.get(Backup, ctx.params["id"])
    if b is None:
        return
    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/backups/{b.id}/delete", delete_payload(b), timeout=600)
    ctx.db.delete(b)
    ctx.db.commit()


# ---- modo rescate ----
@handler("rescue_enter", on_fail=_restore_vm_status)
def h_rescue_enter(ctx: Ctx):
    vm = ctx.vm
    body = {"template": ctx.params["template"], "password": ctx.secret("password"),
            "ssh_key": ctx.params.get("ssh_key"), "network": ctx.params["network"]}
    ctx.job("rescue", vm.node, "POST", f"/vms/{vm.uuid}/rescue", body, timeout=600)
    ctx.drop_secrets()
    vm.rescue, vm.status = True, "running"
    ctx.db.commit()


@handler("rescue_exit", on_fail=_restore_vm_status)
def h_rescue_exit(ctx: Ctx):
    vm = ctx.vm
    ctx.job("rescue_exit", vm.node, "DELETE", f"/vms/{vm.uuid}/rescue", timeout=600)
    vm.rescue, vm.status = False, "running"
    ctx.db.commit()


# ---- ISOs ----
@handler("iso_download")
def h_iso_download(ctx: Ctx):
    from .models import IsoImage, Node
    iso, node = ctx.db.get(IsoImage, ctx.params["iso_id"]), ctx.db.get(Node, ctx.params["node_id"])
    if iso is None or node is None:
        return
    body = {"filename": iso.filename, "url": iso.url}
    if iso.sha256:
        body["sha256"] = iso.sha256
    res = ctx.job("iso", node, "POST", "/isos/download", body, timeout=6 * 3600)
    ctx.task.message = f"{iso.filename} → {node.name} ({res.get('size', 0) // 1024**2} MB)"
    ctx.db.commit()


# ---- migración en caliente ----
def _live_where(node, uuid) -> str:
    """Estado de la VM en un nodo: running/stopped/... · absent (no está) · unknown (el nodo no responde)."""
    try:
        return agent_client.call(node, "GET", f"/vms/{uuid}", timeout=15)["state"]
    except agent_client.AgentNotFound:
        return "absent"
    except agent_client.AgentError:
        return "unknown"


def _live_complete(ctx: Ctx, src, tgt):
    db, vm = ctx.db, ctx.vm
    vm.node_id, vm.traffic_in_seen, vm.traffic_out_seen = tgt.id, 0, 0
    vm.status = "running"
    db.commit()
    try:
        if ctx.state.get("ticket"):
            agent_client.call(src, "DELETE", f"/export/{ctx.state['ticket']}")
        agent_client.call(src, "DELETE", f"/vms/{vm.uuid}", timeout=300)  # restos y backups locales (ya copiados)
    except agent_client.AgentError:
        log.exception("no se pudo limpiar el origen tras migrar en caliente %s", vm.hostname)


def _live_rollback(ctx: Ctx, err):
    """Antes de deshacer nada: ¿dónde está la VM de verdad? (el panel o un agente pudo reiniciarse a mitad)."""
    from .models import Node
    db, st, vm = ctx.db, ctx.state, ctx.vm
    if vm is None:
        return
    src, tgt = db.get(Node, st.get("src", vm.node_id)), db.get(Node, ctx.params["node_id"])
    on_tgt, on_src = _live_where(tgt, vm.uuid), _live_where(src, vm.uuid)
    if on_tgt == "running" and on_src == "absent":  # la migración sí terminó
        try:
            agent_client.call(tgt, "POST", f"/vms/{vm.uuid}/live/finish", timeout=60)
        except agent_client.AgentError:
            log.exception("live/finish tras reanudar")
        _live_complete(ctx, src, tgt)
        ctx.note(f"migrada en caliente de {src.name} a {tgt.name} (confirmado tras un corte)")
        return
    if "job:live_prepare" in st and on_tgt != "running":
        try:
            agent_client.call(tgt, "POST", f"/vms/{vm.uuid}/live/abort", timeout=120)
        except agent_client.AgentError:
            log.exception("no se pudo deshacer la preparación en %s", tgt.name)
    if st.get("ticket"):
        try:
            agent_client.call(src, "DELETE", f"/export/{st['ticket']}")
        except agent_client.AgentError:
            pass
    vm.status = on_src if on_src in ("running", "stopped") else "error"
    db.commit()


@handler("live_migrate", on_fail=_live_rollback)
def h_live_migrate(ctx: Ctx):
    from . import livemig
    from .models import Node
    db, vm = ctx.db, ctx.vm
    tgt = db.get(Node, ctx.params["node_id"])
    if "src" not in ctx.state:
        ctx.save(src=vm.node_id)
    src = db.get(Node, ctx.state["src"])
    # 1. certificados de la CA del panel en los dos nodos (solo la primera vez o si cambió la CA)
    if not ctx.state.get("pki"):
        ctx.note("preparando los certificados de migración")
        for n in (src, tgt):
            if not livemig.ready(db, n):
                livemig.provision(db, n)
        ctx.save(pki=True)
    # 2. el destino copia la ISO de cloud-init y los backups locales y crea un disco vacío
    if "ticket" not in ctx.state:
        f = agent_client.call(src, "POST", f"/vms/{vm.uuid}/live/files", timeout=60)
        ctx.save(ticket=f["ticket"], files=f["files"], disk_bytes=f["disk_bytes"])
    ctx.note("preparando el nodo destino")
    spec = build_spec(vm, None, None)
    spec.update(bridge=tgt.bridge, password=None, ssh_key=None)
    prep = ctx.job("live_prepare", tgt, "POST", "/vms/live/prepare",
                   {"source_url": src.api_url, "source_cert": src.tls_cert or None, "ticket": ctx.state["ticket"],
                    "files": ctx.state["files"], "spec": spec, "disk_bytes": ctx.state["disk_bytes"]}, timeout=24 * 3600)
    # 3. migración: disco y memoria se copian con la VM funcionando; al final, una pausa de milisegundos
    jid = ctx.state.get("job:live")
    if not jid:
        jid = agent_client.call(src, "POST", f"/vms/{vm.uuid}/live/migrate",
                                {"dest_host": livemig.node_address(tgt), "disk_xml": prep["disk_xml"],
                                 "bridge": prep["bridge"], "bandwidth_mib": ctx.params.get("bandwidth_mib", 0)},
                                timeout=60)["job_id"]
        ctx.save(**{"job:live": jid})
    while True:
        time.sleep(3)
        job = agent_client.call(src, "GET", f"/jobs/{jid}", timeout=15)
        pr = job.get("progress") or {}
        pct = lambda d, t: f"{d * 100 // t} %" if t else "—"  # noqa: E731
        ctx.note(f"copiando: disco {pct(pr.get('disk_done', 0), pr.get('disk_total', 0))} · memoria "
                 f"{pct(pr.get('memory_done', 0), pr.get('memory_total', 0))}"
                 + (f" (pasada {pr['iteration']})" if pr.get("iteration", 0) > 1 else ""))
        if job["status"] == "done":
            break
        if job["status"] == "failed":
            raise agent_client.AgentError(f"nodo {src.name}: {job.get('error')}")
    # 4. la VM ya funciona en el destino
    agent_client.call(tgt, "POST", f"/vms/{vm.uuid}/live/finish", timeout=60)
    _live_complete(ctx, src, tgt)
    secs = (job.get("result") or {}).get("seconds")
    ctx.note(f"migrada en caliente de {src.name} a {tgt.name}" + (f" en {secs} s" if secs else "")
             + (f" · disco en {prep.get('storage')}" if prep.get("storage") else ""))


# ---- migración entre nodos (máquina de estados reanudable) ----
def _migrate_rollback(ctx: Ctx, err):
    from .models import Node
    db, st, vm = ctx.db, ctx.state, ctx.vm
    if vm is None:
        return
    src, tgt = db.get(Node, st.get("src", vm.node_id)), db.get(Node, ctx.params["node_id"])
    for old_id, new_id in st.get("new_ips", []):  # IPs como estaban
        new, old = db.get(IPAddress, new_id), db.get(IPAddress, old_id)
        old.vm_id, old.extra = vm.id, new.extra
        new.vm_id, new.extra = None, False
    vm.node_id = src.id
    db.commit()
    if "job:import" in st:
        try:
            agent_client.call(tgt, "DELETE", f"/vms/{vm.uuid}", timeout=300)
        except agent_client.AgentError:
            log.exception("no se pudo limpiar el destino de la migración")
    if st.get("ticket"):
        try:
            agent_client.call(src, "DELETE", f"/export/{st['ticket']}")
        except agent_client.AgentError:
            pass
    if st.get("was_running"):
        try:
            agent_client.call(src, "POST", f"/vms/{vm.uuid}/start")
        except agent_client.AgentError:
            log.exception("no se pudo volver a arrancar la VM en el origen")
    state = _vm_state(src, vm.uuid)
    vm.status = state if state in ("running", "stopped") else "error"
    db.commit()


@handler("migrate", on_fail=_migrate_rollback)
def h_migrate(ctx: Ctx):
    """Migración en frío. Cada paso queda guardado: al reanudar se continúa por donde iba."""
    from . import traffic
    from .models import Node
    db, vm = ctx.db, ctx.vm
    tgt = db.get(Node, ctx.params["node_id"])
    if "src" not in ctx.state:
        ctx.save(src=vm.node_id, was_running=_vm_state(vm.node, vm.uuid) == "running")
    src = db.get(Node, ctx.state["src"])
    was_running = ctx.state["was_running"]
    # 1. IPs nuevas si las actuales no sirven en el destino (mismo modo para v4 y v6)
    if "new_ips" not in ctx.state:
        pairs, mode = [], None
        extras = {i.id for i in vm.extra_ips}
        for ip in sorted(ips_to_replace(vm, tgt.id), key=lambda i: i.pool.family):
            n = ALLOCATE(db, tgt, ip.pool.family, mode, extra=ip.id in extras)
            mode = mode or n.pool.mode
            n.vm_id, n.extra = vm.id, ip.extra  # reservada para esta VM (convive con la antigua hasta el cambio)
            db.flush()
            pairs.append([ip.id, n.id])
        ctx.save(new_ips=pairs)  # misma transacción que la reserva: o se guardan ambas o ninguna
    # 2. apagar en el origen
    if was_running and not ctx.state.get("stopped"):
        ctx.note("apagando en el origen")
        if _vm_state(src, vm.uuid) == "running":
            agent_client.call(src, "POST", f"/vms/{vm.uuid}/shutdown")
            for _ in range(60):
                if _vm_state(src, vm.uuid) != "running":
                    break
                time.sleep(2)
            else:
                agent_client.call(src, "POST", f"/vms/{vm.uuid}/stop")
        traffic.collect(db)  # últimos bytes contados en el origen
        ctx.save(stopped=True)
    # 3. exportar (ticket temporal) e importar en el destino
    if "ticket" not in ctx.state:
        exp = agent_client.call(src, "POST", f"/vms/{vm.uuid}/export", timeout=60)
        ctx.save(ticket=exp["ticket"], files=exp["files"], snapshots=exp["snapshots"],
                 snapshots_portable=exp.get("snapshots_portable", True))
    if not ctx.state.get("ips_switched"):
        for old_id, new_id in ctx.state["new_ips"]:
            old = db.get(IPAddress, old_id)
            old.vm_id, old.extra = None, False
        ctx.save(ips_switched=True)
    db.refresh(vm)
    ctx.note("copiando al nodo destino")
    spec = build_spec(vm, None, None)
    spec.update(bridge=tgt.bridge, password=None, ssh_key=None)
    body = {"source_url": src.api_url, "source_cert": src.tls_cert or None, "ticket": ctx.state["ticket"],
            "files": ctx.state["files"], "snapshots": ctx.state["snapshots"], "spec": spec, "start": was_running}
    imp = ctx.job("import", tgt, "POST", "/vms/import", body, timeout=24 * 3600)
    # 4. éxito: la VM vive en el destino
    vm.node_id, vm.traffic_in_seen, vm.traffic_out_seen = tgt.id, 0, 0
    if not ctx.state.get("rdns_moved"):  # el PTR de cada IP vieja pasa a la nueva que la sustituye
        from . import rdns
        for old_id, new_id in ctx.state["new_ips"]:
            old, new = db.get(IPAddress, old_id), db.get(IPAddress, new_id)
            if old.rdns:
                rdns.on_assign(db, new, vm, old.rdns)
                rdns.on_release(db, old)
        ctx.save(rdns_moved=True)
    lost_snaps = not (ctx.state.get("snapshots_portable", True) and imp.get("snapshots_kept", True))
    lost_note = ""
    if lost_snaps and vm.snapshots:  # snapshots de LVM/ZFS (o hacia LVM/ZFS): no se pueden trasladar
        lost_note = f" · {len(vm.snapshots)} snapshot(s) no se pueden migrar entre estos almacenamientos y se han eliminado"
        vm.snapshots.clear()
    db.commit()
    try:
        agent_client.call(src, "DELETE", f"/export/{ctx.state['ticket']}")
        agent_client.call(src, "DELETE", f"/vms/{vm.uuid}", timeout=300)  # disco y backups locales (ya copiados)
    except agent_client.AgentError:
        log.exception("no se pudo limpiar el origen tras migrar %s", vm.hostname)
    new = [db.get(IPAddress, n).address for _, n in ctx.state["new_ips"]]
    note = f"migrada de {src.name} a {tgt.name}"
    if new:
        note += " con IPs nuevas: " + ", ".join(new)
        if was_running:
            try:  # configurar las IPs nuevas dentro de la VM (agente de QEMU)
                db.refresh(vm)
                apply_network(ctx, vm, key="migrate_network")
                note += " (aplicadas)"
            except Exception as e:  # noqa: BLE001
                note += f" (pendientes de aplicar: {str(e)[-120:]})"
        else:
            note += " (pendientes de aplicar al encenderla)"
    vm.status = "running" if was_running else "stopped"
    ctx.note(note + lost_note)
