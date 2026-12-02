import asyncio
import ipaddress
import json
import logging
import re
import os
import secrets
import threading
import time
import uuid as uuidlib
from datetime import date, datetime, timedelta, timezone

import websockets
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import agent_client, audit, config, livemig, notify, rdns, stats, tasks, traffic
from .db import SessionLocal, engine, get_db, migrate
from .models import (VM, Backup, BackupStorage, EmailOutbox, IPAddress, IPPool, IsoImage, Node, OSTemplate, Plan,
                     Snapshot, Task, TrafficDaily, User)
from .schemas import (ChangePassword, IPMacIn, IsoIn, MountIso, RescueIn, RootPassword, VMMigrate, VMResize, IPPoolIn, IPPoolUpdate, Login, MacImport, NodeIn, NotifyPrefs, PlanIn, SettingsIn, SnapshotCreate,
                      StorageIn, TemplateIn, TestEmail, UserIn, VMAction, VMCreate, VMHostname, VMReinstall)
from . import totp
from .models import ApiKey, AuditLog
from .schemas import ApiKeyIn, BillingDay, IpAdd, PasswordConfirm, RdnsIn, TwoFactorDisable, TwoFactorEnable
from .security import (COOKIE, admin_user, current_user, hash_password, login_limiter, make_session,
                       new_api_key, user_from_token, verify_password)

logging.basicConfig(level=logging.INFO)
migrate()
app = FastAPI(title="VMPanel", docs_url="/api/docs", redoc_url=None)
app.middleware("http")(audit.middleware)


def fix_pool_families():
    """Pools IPv6 creados antes de existir la columna family (se migró con 4 por defecto)."""
    db = SessionLocal()
    try:
        for p in db.scalars(select(IPPool).where(IPPool.family == 4)):
            if p.ips and ":" in p.ips[0].address:
                p.family = 6
        db.commit()
    finally:
        db.close()


def recover_interrupted():
    """Al arrancar: las tareas a medias vuelven a la cola y se reanudan. Solo lo que quedó ocupado SIN
    ninguna tarea pendiente que lo vaya a terminar se da por fallido."""
    tasks.recover()
    db = SessionLocal()
    try:
        queued = {v for (v,) in db.execute(select(Task.vm_id).where(Task.status.in_(("pending", "running")),
                                                                     Task.kind.is_not(None)))}
        for vm in db.scalars(select(VM).where(VM.status.in_(BUSY))):
            if vm.id not in queued:
                vm.status = "error"
        for s in db.scalars(select(Snapshot).where(Snapshot.status.in_(SNAP_BUSY))):
            if s.vm_id not in queued:
                s.status = "failed" if s.status == "creating" else "ready"
        for b in db.scalars(select(Backup).where(Backup.status.in_(BACKUP_BUSY))):
            if b.vm_id not in queued:
                if b.status in ("pending", "running"):
                    b.status, b.message = "failed", "interrumpido por reinicio del panel"
                else:
                    b.status = "ready"
        db.commit()
    finally:
        db.close()


STATIC = os.path.join(os.path.dirname(__file__), "static")
BUSY = ("creating", "reinstalling", "deleting", "restoring", "resizing", "migrating", "rescuing")
SNAP_BUSY = ("creating", "reverting", "deleting")
BACKUP_BUSY = ("pending", "running", "restoring", "deleting")
fix_pool_families()
recover_interrupted()


# ================= serialización =================
def iso(dt):
    """Las fechas se guardan en UTC; SQLite las devuelve sin zona: se marca explícitamente."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def ip_out(ip: IPAddress, vm: VM) -> dict:
    return {"id": ip.id, "address": ip.address, "family": ip.pool.family, "primary": not ip.extra,
            "mode": ip.pool.mode, "rdns": ip.rdns, "rdns_status": ip.rdns_status}


def vm_out(vm: VM, admin=False):
    d = {"id": vm.id, "uuid": vm.uuid, "hostname": vm.hostname, "status": vm.status,
         "suspended": vm.suspended, "suspend_reason": vm.suspend_reason, "throttled": vm.throttled,
         "billing_day": vm.billing_day, "virt": vm.virt,
         "vcpus": vm.vcpus, "ram_mb": vm.ram_mb, "disk_gb": vm.disk_gb,
         "net_speed_mbps": vm.net_speed_mbps, "ips": [i.address for i in vm.ips],
         "ip_list": [ip_out(i, vm) for i in vm.ips],
         "plan": vm.plan.name if vm.plan else None, "os": vm.template.name if vm.template else None,
         "template_id": vm.template_id, "created_at": iso(vm.created_at),
         "ipv4": vm.ipv4.address if vm.ipv4 else None, "ipv6": vm.ipv6.address if vm.ipv6 else None,
         "gateway": vm.ipv4.pool.gateway if vm.ipv4 else None,
         "gateway6": vm.ipv6.pool.gateway if vm.ipv6 else None,
         "iso": {"id": vm.iso.id, "name": vm.iso.name} if vm.iso else None, "boot_iso": vm.boot_iso,
         "rescue": vm.rescue}
    if admin:
        p4 = vm.ipv4
        d.update(node=vm.node.name, node_id=vm.node_id, user=vm.user.email, user_id=vm.user_id, mac=vm.mac,
                 mac_pending=bool(p4 and p4.mac and p4.mac != vm.mac),
                 network_mode=vm.primary_ip.pool.mode if vm.primary_ip else "bridge", external_id=vm.external_id,
                 ips_pending=vm.net_applied is not None and vm.net_applied != vm.net_signature)
    return d


def task_out(t: Task):
    return {"id": t.id, "vm_id": t.vm_id, "action": t.action, "status": t.status, "message": t.message,
            "created_at": iso(t.created_at), "updated_at": iso(t.updated_at)}


def snap_out(s: Snapshot):
    return {"id": s.id, "description": s.description, "status": s.status,
            "with_memory": s.with_memory, "created_at": iso(s.created_at)}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def backup_out(b: Backup, admin=False, internal=None):
    """admin: añade datos de la VM. internal: muestra nombres de destinos y errores técnicos (solo admins)."""
    internal = admin if internal is None else internal
    where = []
    if b.local and b.status != "failed":
        where.append("nodo")
    if b.remote_key:
        where.append((b.storage.name if b.storage else "remoto") if internal else "copia externa")
    exp = b.export_state
    if exp == "ready" and b.export_until and _aware(b.export_until) < datetime.now(timezone.utc):
        exp = ""  # caducada: hay que volver a prepararla
    d = {"id": b.id, "kind": b.kind, "status": b.status, "size_bytes": b.size_bytes, "os": b.os_name,
         "format": b.format, "new_bytes": b.new_bytes, "disk_bytes": b.disk_bytes,
         "download": {"state": exp, "size_bytes": b.export_size if exp == "ready" else 0,
                      "until": iso(b.export_until) if exp == "ready" else None},
         "location": " + ".join(where),
         "message": b.message if internal else
         ("No se pudo completar. Inténtalo de nuevo o contacta con soporte." if b.status == "failed" else ""),
         "created_at": iso(b.created_at), "finished_at": iso(b.finished_at)}
    if admin:
        d.update(vm_id=b.vm_id, hostname=b.vm.hostname, node=b.vm.node.name)
    return d


def row(obj, *fields):
    return {f: getattr(obj, f) for f in fields}


NODE_F = ("id", "name", "api_url", "bridge", "migration_address", "tls_cert", "enabled", "cpu_limit", "ram_limit_mb",
          "disk_limit_gb")
PLAN_F = ("id", "name", "vcpus", "ram_mb", "disk_gb", "net_speed_mbps", "cpu_percent", "bandwidth_gb",
          "max_snapshots", "max_backups", "auto_backups_keep", "overage_action", "throttle_mbps", "backup_storage_id",
          "extra_ipv4")
TPL_F = ("id", "name", "filename", "enabled", "virt")


def get_or_404(db, model, id_):
    obj = db.get(model, id_)
    if not obj:
        raise HTTPException(404, "no encontrado")
    return obj


def new_task(db, vm: VM | None, user: User, action: str) -> Task:
    t = Task(vm_id=vm.id if vm else None, user_id=user.id, action=action)
    db.add(t)
    db.commit()
    return t


# ================= autenticación =================
def check_second_factor(db, user: User, code: str) -> bool:
    """Código TOTP (no reutilizable) o código de recuperación (de un solo uso)."""
    step = totp.verify(user.totp_secret, code, user.totp_last_step)
    if step is not None:
        user.totp_last_step = step
        db.commit()
        return True
    hashes = [h for h in (user.recovery_codes or "").split(",") if h]
    h = totp.hash_code(code)
    if h in hashes:
        hashes.remove(h)
        user.recovery_codes = ",".join(hashes)
        db.commit()
        return True
    return False


@app.post("/api/auth/login")
def login(body: Login, request: Request, response: Response, db: Session = Depends(get_db)):
    email = body.email.lower().strip()
    keys = (f"ip:{request.client.host if request.client else '-'}", f"user:{email}")
    ip = request.client.host if request.client else ""
    try:
        login_limiter.check(*keys)
    except HTTPException:
        audit.record("auth.login", user_email=email, ip=ip, success=False, detail="bloqueado por demasiados intentos")
        raise
    user = db.scalar(select(User).where(User.email == email))
    if not user or not verify_password(body.password, user.password_hash):
        login_limiter.fail(*keys)
        audit.record("auth.login", user=user, user_email=email, ip=ip, success=False,
                     detail="contraseña incorrecta" if user else "usuario inexistente")
        raise HTTPException(401, "credenciales incorrectas")
    if user.totp_secret:
        if not body.code:
            raise HTTPException(401, "2fa_required")  # la contraseña es correcta: falta el segundo paso
        if not check_second_factor(db, user, body.code):
            login_limiter.fail(*keys)
            audit.record("auth.login", user=user, ip=ip, success=False, detail="código 2FA incorrecto")
            if totp.verify(user.totp_secret, body.code, 0) is not None:  # válido, pero de un intervalo ya usado
                raise HTTPException(401, "ese código ya se ha usado: espera a que la app muestre el siguiente")
            raise HTTPException(401, "código de verificación incorrecto")
    login_limiter.reset(*keys)
    audit.record("auth.login", user=user, via="sesión", ip=ip,
                 detail=("con 2FA" if user.totp_secret else "sin 2FA") + " · " + request.headers.get("user-agent", "")[:120])
    response.set_cookie(COOKIE, make_session(user), httponly=True, samesite="strict",
                        secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    return {"ok": True}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    u = user_from_token(request.cookies.get(COOKIE), db)
    if u:
        audit.record("auth.logout", user=u, via="sesión", ip=request.client.host if request.client else "")
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "is_admin": user.is_admin, "notify_email": user.notify_email,
            "has_2fa": bool(user.totp_secret),
            "recovery_left": len([h for h in (user.recovery_codes or "").split(",") if h])}


def session_only(request: Request):
    """Gestionar 2FA y claves solo desde una sesión del navegador: una clave filtrada no puede crear otras."""
    if getattr(request.state, "api_key_id", None):
        raise HTTPException(403, "esta operación no se puede hacer con una clave de API")


# ---- 2FA ----
@app.post("/api/me/2fa/setup")
def twofa_setup(body: PasswordConfirm, request: Request, user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    session_only(request)
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(400, "contraseña incorrecta")
    if user.totp_secret:
        raise HTTPException(409, "el 2FA ya está activado")
    user.totp_pending = totp.new_secret()
    db.commit()
    uri = totp.uri(user.totp_pending, user.email, notify.get_settings(db).get("mail_from_name") or "VMPanel")
    return {"secret": user.totp_pending, "uri": uri, "qr_svg": totp.qr_svg(uri)}


@app.post("/api/me/2fa/enable")
def twofa_enable(body: TwoFactorEnable, request: Request, user: User = Depends(current_user),
                 db: Session = Depends(get_db)):
    session_only(request)
    if not user.totp_pending:
        raise HTTPException(409, "primero inicia la configuración")
    step = totp.verify(user.totp_pending, body.code)
    if step is None:
        raise HTTPException(400, "código incorrecto: revisa que la hora del móvil sea correcta")
    codes = totp.new_recovery_codes()
    user.totp_secret, user.totp_pending, user.totp_last_step = user.totp_pending, None, step
    user.recovery_codes = ",".join(totp.hash_code(c) for c in codes)
    db.add(Task(user_id=user.id, action="2fa-enable", status="done", message=user.email))
    db.commit()
    return {"recovery_codes": codes}


@app.post("/api/me/2fa/disable")
def twofa_disable(body: TwoFactorDisable, request: Request, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    session_only(request)
    if not user.totp_secret:
        raise HTTPException(409, "el 2FA no está activado")
    if not verify_password(body.password, user.password_hash) or not check_second_factor(db, user, body.code):
        raise HTTPException(400, "contraseña o código incorrectos")
    user.totp_secret, user.totp_pending, user.recovery_codes, user.totp_last_step = None, None, "", 0
    db.add(Task(user_id=user.id, action="2fa-disable", status="done", message=user.email))
    db.commit()
    return {"ok": True}


@app.post("/api/me/2fa/recovery")
def twofa_new_recovery(body: TwoFactorDisable, request: Request, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    session_only(request)
    if not user.totp_secret:
        raise HTTPException(409, "el 2FA no está activado")
    if not verify_password(body.password, user.password_hash) or not check_second_factor(db, user, body.code):
        raise HTTPException(400, "contraseña o código incorrectos")
    codes = totp.new_recovery_codes()
    user.recovery_codes = ",".join(totp.hash_code(c) for c in codes)
    db.commit()
    return {"recovery_codes": codes}


# ---- claves de API ----
def apikey_out(k: ApiKey, with_user=False) -> dict:
    d = {"id": k.id, "name": k.name, "prefix": f"vmp_{k.prefix}_…", "read_only": k.read_only,
         "allowed_ips": k.allowed_ips, "created_at": iso(k.created_at), "last_used_at": iso(k.last_used_at),
         "last_used_ip": k.last_used_ip}
    if with_user:
        d.update(user=k.user.email, is_admin=k.user.is_admin)
    return d


def check_allowed_ips(text: str) -> str:
    items = [x.strip() for x in text.split(",") if x.strip()]
    for x in items:
        try:
            ipaddress.ip_network(x, strict=False)
        except ValueError:
            raise HTTPException(400, f"IP o red inválida: {x}")
    return ", ".join(items)


@app.get("/api/me/apikeys")
def my_apikeys(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    session_only(request)
    return [apikey_out(k) for k in db.scalars(select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.id))]


@app.post("/api/me/apikeys")
def create_apikey(body: ApiKeyIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    session_only(request)
    key, prefix, key_hash = new_api_key()
    k = ApiKey(user_id=user.id, name=body.name.strip(), prefix=prefix, key_hash=key_hash, read_only=body.read_only,
               allowed_ips=check_allowed_ips(body.allowed_ips))
    db.add(k)
    db.add(Task(user_id=user.id, action="apikey-create", status="done", message=k.name))
    db.commit()
    return {"key": key, **apikey_out(k)}


@app.delete("/api/me/apikeys/{key_id}")
def delete_apikey(key_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    session_only(request)
    k = db.get(ApiKey, key_id)
    if not k or (k.user_id != user.id and not user.is_admin):
        raise HTTPException(404, "clave no encontrada")
    db.delete(k)
    db.add(Task(user_id=user.id, action="apikey-revoke", status="done", message=k.name))
    db.commit()
    return {"ok": True}


@app.post("/api/me/notifications")
def my_notifications(body: NotifyPrefs, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.notify_email = body.notify_email
    db.commit()
    return {"notify_email": user.notify_email}


@app.post("/api/me/password")
def change_password(body: ChangePassword, response: Response, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(400, "contraseña actual incorrecta")
    user = db.merge(user)
    user.password_hash = hash_password(body.new_password)
    db.commit()
    response.set_cookie(COOKIE, make_session(user), httponly=True, samesite="strict",
                        secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    return {"ok": True}


# ================= área de cliente =================
def own_vm(db: Session, vm_id: int, user: User) -> VM:
    vm = db.get(VM, vm_id)
    if not vm or (vm.user_id != user.id and not user.is_admin):
        raise HTTPException(404, "VM no encontrada")
    return vm


def lock_reason(vm: VM) -> str | None:
    if vm.status in BUSY:
        return f"la VM está ocupada ({vm.status})"
    if any(b.status in BACKUP_BUSY for b in vm.backups):
        return "hay un backup o restauración en curso"
    if any(s.status in SNAP_BUSY for s in vm.snapshots):
        return "hay una operación de snapshot en curso"
    return None


def ensure_kvm(vm: VM, what: str):
    if vm.virt == "lxc":
        raise HTTPException(409, f"{what} no está disponible en contenedores")


def ensure_not_rescue(vm: VM):
    if vm.rescue:
        raise HTTPException(409, "la VM está en modo rescate: sal del modo rescate primero")


def ensure_operable(vm: VM, user: User):
    reason = lock_reason(vm)
    if reason:
        raise HTTPException(409, reason)
    if vm.suspended and not user.is_admin:
        raise HTTPException(403, "VM suspendida, contacta con soporte")


@app.get("/api/vms")
def list_vms(all: bool = False, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(VM).order_by(VM.id.desc())
    if not (all and user.is_admin):
        q = q.where(VM.user_id == user.id)
    return [vm_out(v, user.is_admin) for v in db.scalars(q)]


@app.get("/api/vms/{vm_id}")
def get_vm(vm_id: int, sync: bool = False, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    if sync and vm.status not in BUSY:
        try:
            st = agent_client.call(vm.node, "GET", f"/vms/{vm.uuid}", timeout=10)
            if st["state"] in ("running", "stopped", "paused", "crashed") and st["state"] != vm.status:
                vm.status = st["state"]
                db.commit()
        except agent_client.AgentError:
            pass
    return vm_out(vm, user.is_admin)


@app.post("/api/vms/{vm_id}/action")
def vm_action(vm_id: int, body: VMAction, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_operable(vm, user)
    t = new_task(db, vm, user, body.action)
    try:
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/{body.action}")
    except agent_client.AgentError as e:
        t.status, t.message = "failed", str(e)
        db.commit()
        raise HTTPException(502, str(e))
    vm.status = "running" if body.action in ("start", "reboot") else "stopped"
    t.status = "done"
    db.commit()
    return vm_out(vm, user.is_admin)


@app.post("/api/vms/{vm_id}/reinstall")
def vm_reinstall(vm_id: int, body: VMReinstall, user: User = Depends(current_user),
                 db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    tpl = db.get(OSTemplate, body.template_id)
    if not tpl or not tpl.enabled:
        raise HTTPException(400, "plantilla no disponible")
    if tpl.virt != vm.virt:
        raise HTTPException(400, "esa plantilla es de " + ("contenedores" if tpl.virt == "lxc" else "VMs KVM")
                            + ": un servidor no cambia de tipo al reinstalarlo")
    password = body.password or secrets.token_urlsafe(12)
    if vm.ipv4 and vm.ipv4.mac and vm.ipv4.mac != vm.mac:
        ensure_mac_not_live(db, vm.ipv4.mac, vm.id)
        vm.mac = vm.ipv4.mac  # se aplica la MAC virtual asignada a su IP después de crearla
    vm.template_id, vm.status = tpl.id, "reinstalling"
    db.commit()
    t = tasks.enqueue(db, "reinstall", vm=vm, user=user, params={"ssh_key": body.ssh_key},
                      secrets={"password": password})
    return {"task_id": t.id, "password": password}


@app.post("/api/vms/{vm_id}/hostname")
def vm_hostname(vm_id: int, body: VMHostname, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    vm.hostname = body.hostname  # se aplica en la siguiente reinstalación (cloud-init)
    db.commit()
    return vm_out(vm, user.is_admin)


@app.get("/api/vms/{vm_id}/stats")
def vm_stats(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    if vm.status in BUSY:
        return {"state": vm.status}
    try:
        return agent_client.call(vm.node, "GET", f"/vms/{vm.uuid}/stats", timeout=10)
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))


@app.get("/api/vms/{vm_id}/tasks")
def vm_tasks(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    return [task_out(t) for t in db.scalars(select(Task).where(Task.vm_id == vm.id)
                                            .order_by(Task.id.desc()).limit(20))]


# ---- snapshots ----
def plan_limit(vm: VM, attr: str) -> int:
    return getattr(vm.plan, attr) if vm.plan else 0


@app.get("/api/vms/{vm_id}/snapshots")
def list_snapshots(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    return {"items": [snap_out(s) for s in vm.snapshots], "max": plan_limit(vm, "max_snapshots")}


@app.post("/api/vms/{vm_id}/snapshots")
def create_snapshot(vm_id: int, body: SnapshotCreate, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    used = sum(1 for s in vm.snapshots if s.status != "failed")
    if not user.is_admin and used >= plan_limit(vm, "max_snapshots"):
        raise HTTPException(409, f"límite de snapshots alcanzado ({plan_limit(vm, 'max_snapshots')}); borra uno antes")
    snap = Snapshot(vm_id=vm.id, name="pending", description=body.description.strip(),
                    with_memory=vm.status == "running")
    db.add(snap)
    db.flush()
    snap.name = f"snap-{snap.id}"
    db.commit()
    tasks.enqueue(db, "snapshot_create", vm=vm, user=user, action="snapshot", params={"id": snap.id})
    return snap_out(snap)


def own_snapshot(db, vm_id, snap_id, user):
    vm = own_vm(db, vm_id, user)
    snap = db.get(Snapshot, snap_id)
    if not snap or snap.vm_id != vm.id:
        raise HTTPException(404, "snapshot no encontrado")
    return vm, snap


@app.post("/api/vms/{vm_id}/snapshots/{snap_id}/revert")
def revert_snapshot(vm_id: int, snap_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm, snap = own_snapshot(db, vm_id, snap_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    if snap.status != "ready":
        raise HTTPException(409, "el snapshot no está listo")
    snap.status, vm.status = "reverting", "restoring"
    db.commit()
    t = tasks.enqueue(db, "snapshot_revert", vm=vm, user=user, action="snapshot-revert", params={"id": snap.id})
    return {"task_id": t.id}


@app.delete("/api/vms/{vm_id}/snapshots/{snap_id}")
def delete_snapshot(vm_id: int, snap_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm, snap = own_snapshot(db, vm_id, snap_id, user)
    if snap.status == "failed":  # nunca llegó a existir en el nodo
        db.delete(snap)
        db.commit()
        return {"ok": True}
    ensure_operable(vm, user)
    snap.status = "deleting"
    db.commit()
    t = tasks.enqueue(db, "snapshot_delete", vm=vm, user=user, action="snapshot-delete", params={"id": snap.id})
    return {"task_id": t.id}


# ---- backups ----
@app.get("/api/vms/{vm_id}/backups")
def list_backups(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    s = notify.get_settings(db)
    return {"items": [backup_out(b, internal=user.is_admin) for b in vm.backups], "max": plan_limit(vm, "max_backups"),
            "auto_keep": plan_limit(vm, "auto_backups_keep"), "auto_hour": config.BACKUP_HOUR,
            "incremental": s["backup_format"] == "incremental",
            "can_download": user.is_admin or s["backup_download"] == "true"}


def queue_backup(db, vm: VM, user: User | None, kind: str) -> tuple[Backup, Task]:
    b = Backup(vm_id=vm.id, kind=kind, status="pending", os_name=vm.template.name if vm.template else "",
               storage_id=vm.plan.backup_storage_id if vm.plan else None)
    db.add(b)
    db.commit()
    t = tasks.enqueue(db, "backup_create" if kind == "manual" else "backup_auto", vm=vm, user=user,
                      action="backup" if kind == "manual" else "auto-backup", params={"id": b.id})
    return b, t


@app.post("/api/vms/{vm_id}/backups")
def create_backup(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    used = sum(1 for b in vm.backups if b.kind == "manual" and b.status != "failed")
    if not user.is_admin and used >= plan_limit(vm, "max_backups"):
        raise HTTPException(409, f"límite de backups manuales alcanzado ({plan_limit(vm, 'max_backups')}); borra uno antes")
    b, t = queue_backup(db, vm, user, "manual")
    return backup_out(b)


def own_backup(db, vm_id, backup_id, user):
    vm = own_vm(db, vm_id, user)
    b = db.get(Backup, backup_id)
    if not b or b.vm_id != vm.id:
        raise HTTPException(404, "backup no encontrado")
    return vm, b


@app.post("/api/vms/{vm_id}/backups/{backup_id}/restore")
def restore_backup(vm_id: int, backup_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm, b = own_backup(db, vm_id, backup_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    if b.status != "ready":
        raise HTTPException(409, "el backup no está listo")
    b.status, vm.status = "restoring", "restoring"
    db.commit()
    t = tasks.enqueue(db, "backup_restore", vm=vm, user=user, action="backup-restore", params={"id": b.id})
    return {"task_id": t.id}


@app.delete("/api/vms/{vm_id}/backups/{backup_id}")
def delete_backup(vm_id: int, backup_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm, b = own_backup(db, vm_id, backup_id, user)
    ensure_operable(vm, user)
    prev = b.status
    b.status = "deleting"
    db.commit()
    t = tasks.enqueue(db, "backup_delete", vm=vm, user=user, action="backup-delete",
                      params={"id": b.id, "prev_status": prev})
    return {"task_id": t.id}


# ---- descarga de backups ----
def ensure_can_download(db, user: User):
    if not user.is_admin and notify.get_settings(db)["backup_download"] != "true":
        raise HTTPException(403, "la descarga de backups no está disponible")


@app.post("/api/vms/{vm_id}/backups/{backup_id}/download")
def prepare_download(vm_id: int, backup_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Prepara en el nodo el archivo descargable (en los incrementales hay que reconstruir el disco)."""
    vm, b = own_backup(db, vm_id, backup_id, user)
    ensure_can_download(db, user)
    if vm.suspended and not user.is_admin:
        raise HTTPException(403, "VM suspendida, contacta con soporte")
    if b.status != "ready":
        raise HTTPException(409, "el backup no está listo")
    out = backup_out(b)
    if out["download"]["state"] in ("ready", "preparing"):
        return out
    b.export_state = "preparing"
    db.commit()
    tasks.enqueue(db, "backup_export", vm=vm, user=user, action="backup-download", params={"id": b.id})
    return backup_out(b)


@app.get("/api/vms/{vm_id}/backups/{backup_id}/download")
def download_backup(vm_id: int, backup_id: int, request: Request, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    """Sirve el archivo haciendo de proxy con el nodo (admite reanudar descargas con Range)."""
    vm, b = own_backup(db, vm_id, backup_id, user)
    ensure_can_download(db, user)
    if vm.suspended and not user.is_admin:
        raise HTTPException(403, "VM suspendida, contacta con soporte")
    if b.status != "ready" or backup_out(b)["download"]["state"] != "ready":
        raise HTTPException(409, "prepara primero la descarga")
    headers = {k: request.headers[k] for k in ("range", "if-range") if k in request.headers}
    try:
        r, close = agent_client.open_stream(vm.node, f"/vms/{vm.uuid}/backups/{b.id}/file", headers)
    except agent_client.AgentNotFound:
        b.export_state = ""
        db.commit()
        raise HTTPException(410, "la descarga ha caducado: prepárala de nuevo")
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))
    if "range" not in headers or headers["range"].startswith("bytes=0-"):  # una vez por descarga, no por trozo
        who, via = audit.actor(request)
        audit.record("vm.backup_descargar", user=who, via=via, ip=audit.client_ip(request),
                     target=f"{vm.hostname} · backup #{b.id}", vm_id=vm.id, success=True)
    ext = ".tar.gz" if vm.virt == "lxc" else ".qcow2"  # (comillas distintas: f-strings de Python 3.10)
    name = f"{vm.hostname}-backup-{b.id}-{(b.created_at or datetime.now()).strftime('%Y%m%d')}{ext}"
    out = {"Content-Disposition": f'attachment; filename="{re.sub(r"[^A-Za-z0-9._-]", "_", name)}"',
           "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    for k in ("content-length", "content-range", "accept-ranges", "last-modified", "etag"):
        if k in r.headers:
            out[k] = r.headers[k]

    def body():
        try:
            yield from r.iter_raw(1024 * 1024)
        finally:
            close()
    return StreamingResponse(body(), status_code=r.status_code, media_type="application/octet-stream", headers=out)


# ---- agente de QEMU ----
@app.get("/api/vms/{vm_id}/guest")
def vm_guest(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    if vm.status != "running":
        return {"available": False}
    try:
        return agent_client.call(vm.node, "GET", f"/vms/{vm.uuid}/guest", timeout=15)
    except agent_client.AgentError:
        return {"available": False}


@app.post("/api/vms/{vm_id}/password")
def vm_root_password(vm_id: int, body: RootPassword, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    """Cambia la contraseña de root sin reinstalar (agente de QEMU)."""
    vm = own_vm(db, vm_id, user)
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    if vm.status != "running":
        raise HTTPException(409, "la VM tiene que estar encendida")
    password = body.password or secrets.token_urlsafe(12)
    try:
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/password", {"password": password}, timeout=30)
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e).split(": ", 1)[-1])
    new_task(db, vm, user, "root-password").status = "done"
    db.commit()
    return {"password": password}


# ---- ISOs ----
def iso_filename(db, name: str, url: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]).strip("-.") or "imagen"
    if not base.lower().endswith(".iso"):
        base += ".iso"
    fn, n = base, 2
    while db.scalar(select(IsoImage).where(IsoImage.filename == fn)):
        fn, n = f"{base[:-4]}-{n}.iso", n + 1
    return fn


def iso_out(i: IsoImage, nodes: dict | None = None) -> dict:
    d = {"id": i.id, "name": i.name, "filename": i.filename, "public": i.public, "url": i.url, "sha256": i.sha256}
    if nodes is not None:
        d["nodes"] = nodes
    return d


def _download_iso_on(db, iso: IsoImage, node: Node, user: User | None):
    tasks.enqueue(db, "iso_download", user=user, action="iso-download", message=f"{iso.filename} → {node.name}",
                  params={"iso_id": iso.id, "node_id": node.id})


@app.get("/api/admin/isos", dependencies=[Depends(admin_user)])
def admin_isos(db: Session = Depends(get_db)):
    present = {}
    for n in db.scalars(select(Node).where(Node.enabled)):
        try:
            present[n.name] = {f["filename"]: f["size"] for f in agent_client.call(n, "GET", "/isos", timeout=10)}
        except agent_client.AgentError:
            present[n.name] = None  # nodo sin respuesta
    out = []
    for i in db.scalars(select(IsoImage).order_by(IsoImage.name)):
        out.append(iso_out(i, {node: (None if files is None else files.get(i.filename)) for node, files in present.items()}))
    return out


@app.post("/api/admin/isos")
def admin_add_iso(body: IsoIn, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    iso = IsoImage(name=body.name, url=body.url, sha256=body.sha256.lower(), public=body.public,
                   filename=iso_filename(db, body.name, body.url))
    db.add(iso)
    db.commit()
    for n in db.scalars(select(Node).where(Node.enabled)):
        _download_iso_on(db, iso, n, me)
    return iso_out(iso)


@app.post("/api/admin/isos/{iso_id}/sync")
def admin_sync_iso(iso_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Descarga la ISO en los nodos que no la tienen."""
    iso = get_or_404(db, IsoImage, iso_id)
    started = []
    for n in db.scalars(select(Node).where(Node.enabled)):
        try:
            have = {f["filename"] for f in agent_client.call(n, "GET", "/isos", timeout=10)}
        except agent_client.AgentError:
            continue
        if iso.filename not in have:
            _download_iso_on(db, iso, n, me)
            started.append(n.name)
    return {"started": started}


@app.put("/api/admin/isos/{iso_id}")
def admin_update_iso(iso_id: int, body: IsoIn, db: Session = Depends(get_db), me: User = Depends(admin_user)):
    iso = get_or_404(db, IsoImage, iso_id)
    iso.name, iso.public = body.name, body.public  # la URL/archivo no cambian: para eso, otra ISO
    db.commit()
    return iso_out(iso)


@app.delete("/api/admin/isos/{iso_id}", dependencies=[Depends(admin_user)])
def admin_delete_iso(iso_id: int, db: Session = Depends(get_db)):
    iso = get_or_404(db, IsoImage, iso_id)
    users = [v.hostname for v in db.scalars(select(VM).where(VM.iso_id == iso.id))]
    if users:
        raise HTTPException(409, f"la ISO está montada en: {', '.join(users)}")
    for n in db.scalars(select(Node).where(Node.enabled)):
        try:
            agent_client.call(n, "DELETE", f"/isos/{iso.filename}", timeout=30)
        except agent_client.AgentError:
            pass
    db.delete(iso)
    db.commit()
    return {"ok": True}


@app.get("/api/isos")
def list_isos(vm_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """ISOs visibles; con vm_id, solo las que están ya descargadas en el nodo de esa VM."""
    q = select(IsoImage).order_by(IsoImage.name)
    if not user.is_admin:
        q = q.where(IsoImage.public)
    isos = list(db.scalars(q))
    if vm_id is not None:
        vm = own_vm(db, vm_id, user)
        try:
            present = {f["filename"] for f in agent_client.call(vm.node, "GET", "/isos", timeout=10)}
        except agent_client.AgentError:
            present = set()
        isos = [i for i in isos if i.filename in present]
    return [{"id": i.id, "name": i.name} for i in isos]


@app.post("/api/vms/{vm_id}/iso")
def vm_mount_iso(vm_id: int, body: MountIso, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_kvm(vm, "montar ISOs")
    ensure_operable(vm, user)
    ensure_not_rescue(vm)  # al salir del rescate se restaura la definición original de la VM
    iso = None
    if body.iso_id is not None:
        iso = db.get(IsoImage, body.iso_id)
        if not iso or (not iso.public and not user.is_admin):
            raise HTTPException(404, "ISO no encontrada")
    payload = {"filename": iso.filename if iso else None, "boot": bool(iso and body.boot), "restart": body.restart}
    try:
        res = agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/iso", payload, timeout=180)
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e).split(": ", 1)[-1])
    vm.iso_id, vm.boot_iso = (iso.id if iso else None), payload["boot"]
    if res.get("restarted"):
        vm.status = "running"
    t = new_task(db, vm, user, "iso-mount" if iso else "iso-eject")
    t.status, t.message = "done", (iso.name if iso else "")
    db.commit()
    return {**res, "vm": vm_out(vm, user.is_admin)}


# ---- modo rescate ----
def rescue_template(db, vm: VM) -> OSTemplate:
    """Plantilla de rescate distinta de la de la VM: si fuera la misma, los dos discos tendrían el mismo UUID
    de sistema de archivos y el rescate podría arrancar (o montar como raíz) el disco del cliente."""
    s = notify.get_settings(db)
    main_t = db.get(OSTemplate, int(s["rescue_template"])) if s["rescue_template"] else None
    alt_t = db.get(OSTemplate, int(s["rescue_template_alt"])) if s["rescue_template_alt"] else None
    for t in (main_t, alt_t):
        if t and t.id != vm.template_id:
            return t
    if not main_t:
        raise HTTPException(409, "el modo rescate no está configurado (Ajustes → plantilla de rescate)")
    raise HTTPException(409, "la VM usa la misma plantilla que el rescate: configura una plantilla de rescate alternativa")


@app.post("/api/vms/{vm_id}/rescue")
def vm_enter_rescue(vm_id: int, body: RescueIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ensure_kvm(vm, "el modo rescate")
    ensure_operable(vm, user)
    ensure_not_rescue(vm)
    tpl = rescue_template(db, vm)
    password = body.password or secrets.token_urlsafe(12)
    spec = tasks.build_spec(vm, None, None)
    network = {k: spec[k] for k in tasks.NET_KEYS if spec.get(k) is not None}
    was_running = vm.status == "running"
    vm.status = "rescuing"
    db.commit()
    t = tasks.enqueue(db, "rescue_enter", vm=vm, user=user, action="rescue-enter",
                      message=f"sistema de rescate: {tpl.name}", secrets={"password": password},
                      params={"template": tpl.filename, "ssh_key": body.ssh_key, "network": network,
                              "was_running": was_running})
    return {"task_id": t.id, "password": password, "template": tpl.name, "ip": vm.ipv4.address if vm.ipv4 else None}


@app.delete("/api/vms/{vm_id}/rescue")
def vm_exit_rescue(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    if not vm.rescue:
        raise HTTPException(409, "la VM no está en modo rescate")
    if vm.status in BUSY:
        raise HTTPException(409, f"la VM está ocupada ({vm.status})")
    vm.status = "rescuing"
    db.commit()
    t = tasks.enqueue(db, "rescue_exit", vm=vm, user=user, action="rescue-exit", params={"was_running": True})
    return {"task_id": t.id}


@app.get("/api/templates")
def public_templates(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [row(t, "id", "name", "virt") for t in db.scalars(select(OSTemplate).where(OSTemplate.enabled))]


@app.websocket("/api/vms/{vm_id}/console")
async def console(ws: WebSocket, vm_id: int):
    """Navegador (noVNC) <-> panel <-> agente <-> VNC local de la VM."""
    origin = ws.headers.get("origin")
    host = ws.headers.get("host")
    if origin and host and origin.split("://", 1)[-1] != host:
        await ws.close(code=4403)  # evita cross-site websocket hijacking
        return

    def lookup():
        db = SessionLocal()
        try:
            user = user_from_token(ws.cookies.get(COOKIE), db)
            if not user:
                return None
            vm = db.get(VM, vm_id)
            if not vm or (vm.user_id != user.id and not user.is_admin):
                return None
            if vm.suspended and not user.is_admin:
                return None
            try:
                ctx = agent_client.ssl_context(vm.node) if vm.node.api_url.startswith("https://") else None
            except Exception:
                return None
            audit_info = (user, f"VM {vm.hostname} (#{vm.id})", vm.id)
            return agent_client.ws_url(vm.node, f"/vms/{vm.uuid}/vnc"), vm.node.api_token, ctx, audit_info
        finally:
            db.close()

    info = await run_in_threadpool(lookup)
    if not info:
        await ws.close(code=4401)
        return
    url, token, ssl_ctx, (a_user, a_target, a_vm) = info
    await run_in_threadpool(audit.record, "vm.consola", user=a_user, via="sesión",
                            ip=ws.client.host if ws.client else "", target=a_target, vm_id=a_vm)
    try:
        upstream = await websockets.connect(url, additional_headers={"Authorization": f"Bearer {token}"},
                                            ssl=ssl_ctx, max_size=None, open_timeout=10)
    except Exception:
        await ws.close(code=4502)
        return
    subprotocols = ws.headers.get("sec-websocket-protocol", "")
    await ws.accept(subprotocol="binary" if "binary" in subprotocols else None)

    async def client_to_agent():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            data = msg.get("bytes") or (msg.get("text") or "").encode()
            await upstream.send(data)

    async def agent_to_client():
        async for data in upstream:
            await ws.send_bytes(data if isinstance(data, bytes) else data.encode())

    pending = [asyncio.create_task(client_to_agent()), asyncio.create_task(agent_to_client())]
    try:
        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for p in pending:
            p.cancel()
        await upstream.close()
        try:
            await ws.close()
        except Exception:
            pass


# ================= administración =================
admin = [Depends(admin_user)]


@app.get("/api/admin/overview", dependencies=admin)
def overview(db: Session = Depends(get_db)):
    count = lambda m, *w: db.scalar(select(func.count()).select_from(m).where(*w))  # noqa: E731
    return {"nodes": count(Node), "users": count(User), "vms": count(VM),
            "vms_running": count(VM, VM.status == "running"),
            "ips_total": count(IPAddress), "ips_free": count(IPAddress, IPAddress.vm_id.is_(None)),
            "tasks_failed": count(Task, Task.status == "failed"),
            "tasks_queued": count(Task, Task.status.in_(("pending", "running")))}


# ---- nodos ----
def node_usage(db, node_id):
    r = db.execute(select(func.coalesce(func.sum(VM.vcpus), 0), func.coalesce(func.sum(VM.ram_mb), 0),
                          func.coalesce(func.sum(VM.disk_gb), 0), func.count(VM.id))
                   .where(VM.node_id == node_id)).one()
    return {"vcpus": r[0], "ram_mb": r[1], "disk_gb": r[2], "vms": r[3]}


@app.get("/api/admin/nodes", dependencies=admin)
def list_nodes(db: Session = Depends(get_db)):
    return [row(n, *NODE_F) | {"usage": node_usage(db, n.id)} for n in db.scalars(select(Node))]


def check_cert(body: NodeIn):
    if body.tls_cert and body.tls_cert.strip():
        try:
            import ssl
            ssl.create_default_context(cadata=body.tls_cert.strip())
        except (ssl.SSLError, ValueError):
            raise HTTPException(400, "certificado TLS inválido (debe ser PEM)")


@app.post("/api/admin/nodes", dependencies=admin)
def create_node(body: NodeIn, db: Session = Depends(get_db)):
    check_cert(body)
    n = Node(**body.model_dump())
    db.add(n)
    db.commit()
    return row(n, *NODE_F)


@app.put("/api/admin/nodes/{node_id}", dependencies=admin)
def update_node(node_id: int, body: NodeIn, db: Session = Depends(get_db)):
    n = get_or_404(db, Node, node_id)
    check_cert(body)
    for k, v in body.model_dump().items():
        setattr(n, k, v)
    db.commit()
    return row(n, *NODE_F)


@app.delete("/api/admin/nodes/{node_id}", dependencies=admin)
def delete_node(node_id: int, db: Session = Depends(get_db)):
    n = get_or_404(db, Node, node_id)
    if n.vms:
        raise HTTPException(409, "el nodo tiene VMs")
    db.delete(n)
    db.commit()
    return {"ok": True}


@app.get("/api/admin/nodes/{node_id}/health", dependencies=admin)
def node_health(node_id: int, db: Session = Depends(get_db)):
    n = get_or_404(db, Node, node_id)
    try:
        return {"online": True, **agent_client.call(n, "GET", "/health", timeout=10)}
    except agent_client.AgentError as e:
        return {"online": False, "error": str(e)}


@app.get("/api/admin/nodes/{node_id}/templates", dependencies=admin)
def node_templates(node_id: int, db: Session = Depends(get_db)):
    n = get_or_404(db, Node, node_id)
    try:
        return agent_client.call(n, "GET", "/templates", timeout=10)
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))


# ---- CRUD genérico para planes y plantillas ----
def crud(path, model, schema, fields):
    @app.get(f"/api/admin/{path}", dependencies=admin, name=f"list_{path}")
    def _list(db: Session = Depends(get_db)):
        return [row(o, *fields) for o in db.scalars(select(model).order_by(model.id))]

    @app.post(f"/api/admin/{path}", dependencies=admin, name=f"create_{path}")
    def _create(body: schema, db: Session = Depends(get_db)):
        o = model(**body.model_dump())
        db.add(o)
        db.commit()
        return row(o, *fields)

    @app.put(f"/api/admin/{path}/{{obj_id}}", dependencies=admin, name=f"update_{path}")
    def _update(obj_id: int, body: schema, db: Session = Depends(get_db)):
        o = get_or_404(db, model, obj_id)
        for k, v in body.model_dump().items():
            setattr(o, k, v)
        db.commit()
        return row(o, *fields)

    @app.delete(f"/api/admin/{path}/{{obj_id}}", dependencies=admin, name=f"delete_{path}")
    def _delete(obj_id: int, db: Session = Depends(get_db)):
        o = get_or_404(db, model, obj_id)
        fk = VM.plan_id if model is Plan else VM.template_id
        if db.scalar(select(func.count()).select_from(VM).where(fk == obj_id)):
            raise HTTPException(409, "está en uso por alguna VM")
        db.delete(o)
        db.commit()
        return {"ok": True}


crud("plans", Plan, PlanIn, PLAN_F)
crud("templates", OSTemplate, TemplateIn, TPL_F)


# ---- pools de IP ----
def normalize_mac(value: str | None) -> str | None:
    """Acepta 00:50:56:00:AB:CD, 00-50-56-00-ab-cd o 005056 00abcd. Devuelve minúsculas con ':'."""
    if value is None or not value.strip():
        return None
    hexs = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(hexs) != 12 or re.search(r"[^0-9a-fA-F:\-.\s]", value.strip()):
        raise ValueError(f"MAC inválida: {value.strip()}")
    mac = ":".join(hexs[i:i + 2] for i in range(0, 12, 2)).lower()
    if int(hexs[:2], 16) & 1:
        raise ValueError(f"MAC inválida (multicast): {mac}")
    if mac == "00:00:00:00:00:00":
        raise ValueError("MAC inválida: 00:00:00:00:00:00")
    return mac


def ensure_mac_not_live(db, mac: str, vm_id: int | None = None):
    """Dos VMs encendidas con la misma MAC rompen la red: tras intercambiar MACs hay que hacerlo por orden."""
    other = db.scalar(select(VM).where(VM.mac == mac, VM.id != (vm_id or 0), VM.status != "stopped"))
    if other:
        raise HTTPException(409, f"la MAC {mac} la está usando {other.hostname} (encendida). "
                                 f"Aplica primero su red (o apágala) para que tome su nueva MAC.")


def ensure_mac_free(db, mac: str, ip_id: int | None = None):
    other = db.scalar(select(IPAddress).where(IPAddress.mac == mac, IPAddress.id != (ip_id or 0)))
    if other:
        raise HTTPException(409, f"la MAC {mac} ya está asignada a {other.address}")


def ip_row(i: IPAddress, vms: dict) -> dict:
    vm = vms.get(i.vm_id)
    return {"id": i.id, "address": i.address, "mac": i.mac, "vm_id": i.vm_id, "vm": vm.hostname if vm else None,
            # la VM sigue con otra MAC hasta que se reinstale
            "mac_pending": bool(vm and i.mac and vm.mac != i.mac)}


@app.get("/api/admin/ippools", dependencies=admin)
def list_pools(db: Session = Depends(get_db)):
    out = []
    for p in db.scalars(select(IPPool)):
        used = sum(1 for i in p.ips if i.vm_id)
        out.append(row(p, "id", "name", "node_id", "gateway", "prefix", "dns", "require_mac", "mode", "family")
                   | {"total": len(p.ips), "used": used, "with_mac": sum(1 for i in p.ips if i.mac),
                      "free_usable": sum(1 for i in p.ips if not i.vm_id and (i.mac or not p.require_mac))})
    return out


@app.put("/api/admin/ippools/{pool_id}", dependencies=admin)
def update_pool(pool_id: int, body: IPPoolUpdate, db: Session = Depends(get_db)):
    p = get_or_404(db, IPPool, pool_id)
    normalize_pool(body, p.family)
    if body.mode != p.mode and any(i.vm_id for i in p.ips):
        raise HTTPException(409, "no se puede cambiar el modo de red de un pool con IPs asignadas; "
                                 "crea otro pool y reinstala las VMs en él")
    if body.node_id and not db.get(Node, body.node_id):
        raise HTTPException(400, "nodo inexistente")
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    db.commit()
    return {"ok": True}


@app.put("/api/admin/ips/{ip_id}", dependencies=admin)
def set_ip_mac(ip_id: int, body: IPMacIn, db: Session = Depends(get_db)):
    ip = get_or_404(db, IPAddress, ip_id)
    try:
        mac = normalize_mac(body.mac)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if mac:
        ensure_mac_free(db, mac, ip.id)
    ip.mac = mac
    db.commit()
    vm = db.get(VM, ip.vm_id) if ip.vm_id else None
    return ip_row(ip, {vm.id: vm} if vm else {})


@app.post("/api/admin/ippools/{pool_id}/macs", dependencies=admin)
def import_macs(pool_id: int, body: MacImport, db: Session = Depends(get_db)):
    """Asigna MACs en bloque. Una línea por IP: «IP MAC» (separados por espacio, tabulador, coma o ;)."""
    p = get_or_404(db, IPPool, pool_id)
    by_addr = {i.address: i for i in p.ips}
    pairs, errors, seen = [], [], {}
    for n, line in enumerate(body.text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [x for x in re.split(r"[\s,;]+", line) if x]
        if len(parts) != 2:
            errors.append(f"línea {n}: se esperaba «IP MAC»")
            continue
        addr, raw = parts
        if not _valid_ip(addr) and _valid_ip(raw):
            addr, raw = raw, addr  # admite también «MAC IP»
        try:
            addr = str(ipaddress.ip_address(addr))
        except ValueError:
            errors.append(f"línea {n}: IP inválida ({addr})")
            continue
        if addr not in by_addr:
            errors.append(f"línea {n}: {addr} no pertenece a este pool")
            continue
        try:
            mac = normalize_mac(raw)
        except ValueError as e:
            errors.append(f"línea {n}: {e}")
            continue
        if mac in seen and seen[mac] != addr:
            errors.append(f"línea {n}: la MAC {mac} se repite ({seen[mac]})")
            continue
        seen[mac] = addr
        pairs.append((by_addr[addr], mac))
    if errors:
        raise HTTPException(400, {"errors": errors[:50]})  # todo o nada
    for ip, mac in pairs:
        other = db.scalar(select(IPAddress).where(IPAddress.mac == mac, IPAddress.id != ip.id))
        if other and other.address not in {a.address for a, _ in pairs}:
            raise HTTPException(409, {"errors": [f"la MAC {mac} ya está asignada a {other.address}"]})
    for ip, _ in pairs:
        ip.mac = None  # evita choques al intercambiar MACs entre IPs del mismo lote
    db.flush()
    for ip, mac in pairs:
        ip.mac = mac
    db.commit()
    return {"updated": len(pairs),
            "pending": sum(1 for ip, mac in pairs if ip.vm_id and db.get(VM, ip.vm_id).mac != mac)}


def _valid_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


ROUTED_GATEWAY = "169.254.0.1"  # IP que el nodo pone en la tap de cada VM enrutada


ROUTED_GATEWAY6 = "fe80::1"  # ídem en IPv6 (enlace local)


def normalize_pool(body, family: int):
    """Enrutado: /32 o /128 y gateway fijo del nodo. Bridge: gateway obligatorio y de la misma familia."""
    if body.mode == "routed":
        body.gateway = body.gateway or (ROUTED_GATEWAY if family == 4 else ROUTED_GATEWAY6)
        body.prefix = 32 if family == 4 else 128
        body.require_mac = False  # la MAC de la VM nunca sale del nodo
    if family == 6:
        body.require_mac = False  # la MAC la decide la IPv4 de la VM
    body.prefix = body.prefix or (24 if family == 4 else 64)
    if family == 4 and body.prefix > 32:
        raise HTTPException(400, "prefijo IPv4 inválido (máx. 32)")
    if not body.gateway:
        raise HTTPException(400, "falta el gateway")
    try:
        gw = ipaddress.ip_address(body.gateway)
    except ValueError:
        raise HTTPException(400, "gateway inválido")
    if gw.version != family:
        raise HTTPException(400, f"el gateway debe ser IPv{family}, como las IPs del pool")


@app.post("/api/admin/ippools", dependencies=admin)
def create_pool(body: IPPoolIn, db: Session = Depends(get_db)):
    try:
        first, last = ipaddress.ip_address(body.first_ip), ipaddress.ip_address(body.last_ip)
    except ValueError:
        raise HTTPException(400, "IP inválida")
    normalize_pool(body, first.version)
    if first.version != last.version or int(last) < int(first) or int(last) - int(first) > 65535:
        raise HTTPException(400, "rango inválido (máx. 65536 IPs)")
    if body.node_id and not db.get(Node, body.node_id):
        raise HTTPException(400, "nodo inexistente")
    pool = IPPool(**body.model_dump(exclude={"first_ip", "last_ip"}), family=first.version)
    db.add(pool)
    db.flush()
    existing = set(db.scalars(select(IPAddress.address)))
    for n in range(int(first), int(last) + 1):
        addr = str(ipaddress.ip_address(n))
        if addr != body.gateway and addr not in existing:
            db.add(IPAddress(pool_id=pool.id, address=addr))
    db.commit()
    return {"id": pool.id}


@app.get("/api/admin/ippools/{pool_id}/ips", dependencies=admin)
def pool_ips(pool_id: int, db: Session = Depends(get_db)):
    p = get_or_404(db, IPPool, pool_id)
    vms = {v.id: v for v in db.scalars(select(VM).where(VM.id.in_([i.vm_id for i in p.ips if i.vm_id])))}
    stale = stale_addresses(db)
    return [ip_row(i, vms) | {"stale_on": stale.get(i.address) if not i.vm_id else None} for i in p.ips]


@app.delete("/api/admin/ippools/{pool_id}", dependencies=admin)
def delete_pool(pool_id: int, db: Session = Depends(get_db)):
    p = get_or_404(db, IPPool, pool_id)
    if any(i.vm_id for i in p.ips):
        raise HTTPException(409, "el pool tiene IPs asignadas")
    db.delete(p)
    db.commit()
    return {"ok": True}


# ---- usuarios ----
USER_F = ("id", "email", "is_admin", "max_vms")


@app.get("/api/admin/users", dependencies=admin)
def list_users(email: str | None = None, db: Session = Depends(get_db)):
    q = select(User).order_by(User.id)
    if email:
        q = q.where(User.email == email.lower().strip())
    return [row(u, *USER_F) | {"vms": len(u.vms), "has_2fa": bool(u.totp_secret)} for u in db.scalars(q)]


# ---- acceso directo (SSO) desde sistemas externos como WHMCS ----
SSO_TOKENS: dict[str, dict] = {}
SSO_TTL = 120


@app.post("/api/admin/users/{user_id}/sso")
def admin_sso(user_id: int, vm_id: int | None = None, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Enlace de un solo uso (2 minutos) que inicia sesión como ese usuario. Lo usa el área de cliente de WHMCS,
    que ya ha autenticado al cliente. No se permite para administradores (evita escaladas)."""
    u = get_or_404(db, User, user_id)
    if u.is_admin:
        raise HTTPException(403, "no se generan accesos directos para cuentas de administrador")
    if vm_id is not None:
        vm = db.get(VM, vm_id)
        if not vm or vm.user_id != u.id:
            raise HTTPException(404, "VM no encontrada")
    now = time.time()
    for k in [k for k, v in SSO_TOKENS.items() if v["expires"] < now]:
        SSO_TOKENS.pop(k, None)
    token = secrets.token_urlsafe(32)
    SSO_TOKENS[token] = {"user_id": u.id, "vm_id": vm_id, "expires": now + SSO_TTL}
    db.add(Task(user_id=me.id, action="sso", status="done", message=u.email))
    db.commit()
    return {"path": f"/api/auth/sso?token={token}", "expires_in": SSO_TTL}


@app.get("/api/auth/sso", include_in_schema=False)
def sso_login(token: str, request: Request, db: Session = Depends(get_db)):
    from fastapi.responses import RedirectResponse
    t = SSO_TOKENS.pop(token, None)  # de un solo uso
    if not t or t["expires"] < time.time():
        return RedirectResponse("/#/login", status_code=303)
    u = db.get(User, t["user_id"])
    if not u:
        return RedirectResponse("/#/login", status_code=303)
    audit.record("auth.acceso_directo", user=u, via="acceso directo (WHMCS u otro sistema)",
                 ip=request.client.host if request.client else "", vm_id=t["vm_id"])
    r = RedirectResponse(f"/#/vm/{t['vm_id']}" if t["vm_id"] else "/#/", status_code=303)
    # strict sirve: la cookie se fija en esta respuesta y las llamadas a la API salen ya desde el propio panel
    r.set_cookie(COOKIE, make_session(u), httponly=True, samesite="strict",
                 secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    return r


@app.post("/api/admin/users/{user_id}/2fa/reset")
def admin_reset_2fa(user_id: int, request: Request, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Para quien perdió el móvil y los códigos de recuperación."""
    session_only(request)
    u = get_or_404(db, User, user_id)
    u.totp_secret, u.totp_pending, u.recovery_codes, u.totp_last_step = None, None, "", 0
    db.add(Task(user_id=me.id, action="2fa-reset", status="done", message=u.email))
    db.commit()
    return {"ok": True}


# ---- registro de auditoría ----
def audit_out(e: AuditLog) -> dict:
    return {"id": e.id, "created_at": iso(e.created_at), "user_id": e.user_id, "user": e.user_email, "via": e.via,
            "ip": e.ip, "action": e.action, "target": e.target, "vm_id": e.vm_id, "success": e.success,
            "detail": e.detail}


def audit_query(user: str | None, action: str | None, vm_id: int | None, failed: bool, since: str | None,
                until: str | None, ip: str | None):
    q = select(AuditLog)
    if user:
        q = q.where(AuditLog.user_email.contains(user.lower().strip()))
    if action:
        q = q.where(AuditLog.action.contains(action.strip()))
    if vm_id is not None:
        q = q.where(AuditLog.vm_id == vm_id)
    if failed:
        q = q.where(~AuditLog.success)
    if ip:
        q = q.where(AuditLog.ip == ip.strip())
    for value, op in ((since, "ge"), (until, "lt")):
        if value:
            try:
                d = datetime.fromisoformat(value)
            except ValueError:
                raise HTTPException(400, f"fecha inválida: {value}")
            if op == "lt" and len(value) == 10:
                d += timedelta(days=1)  # «hasta» un día incluye ese día entero
            q = q.where(AuditLog.created_at >= d if op == "ge" else AuditLog.created_at < d)
    return q


@app.get("/api/admin/audit", dependencies=admin)
def admin_audit(user: str | None = None, action: str | None = None, vm_id: int | None = None, failed: bool = False,
                since: str | None = None, until: str | None = None, ip: str | None = None, page: int = 1,
                per_page: int = 50, db: Session = Depends(get_db)):
    q = audit_query(user, action, vm_id, failed, since, until, ip)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    per_page = max(1, min(per_page, 500))
    rows = db.scalars(q.order_by(AuditLog.id.desc()).offset((max(page, 1) - 1) * per_page).limit(per_page))
    return {"total": total, "page": page, "per_page": per_page, "items": [audit_out(e) for e in rows]}


@app.get("/api/admin/audit.csv", dependencies=admin)
def admin_audit_csv(user: str | None = None, action: str | None = None, vm_id: int | None = None, failed: bool = False,
                    since: str | None = None, until: str | None = None, ip: str | None = None,
                    db: Session = Depends(get_db)):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "fecha_utc", "usuario", "vía", "ip", "acción", "objetivo", "vm_id", "correcto", "detalle", "hash"])
    q = audit_query(user, action, vm_id, failed, since, until, ip).order_by(AuditLog.id)
    for e in db.scalars(q):
        # celdas que empiezan por = + - @ se neutralizan (inyección de fórmulas al abrir el CSV en una hoja de cálculo)
        cells = [e.id, iso(e.created_at), e.user_email, e.via, e.ip, e.action, e.target, e.vm_id or "",
                 "sí" if e.success else "no", e.detail, e.hash]
        w.writerow(["'" + c if isinstance(c, str) and c[:1] in ("=", "+", "-", "@") else c for c in cells])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="auditoria-vmpanel.csv"'})


@app.get("/api/admin/audit/verify", dependencies=admin)
def admin_audit_verify():
    return audit.verify()


@app.get("/api/me/activity")
def my_activity(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Actividad de la cuenta del propio usuario (inicios de sesión, 2FA, claves...)."""
    q = (select(AuditLog).where((AuditLog.user_id == user.id) | (AuditLog.user_email == user.email))
         .where(AuditLog.action.startswith("auth.") | AuditLog.action.startswith("2fa.")
                | AuditLog.action.startswith("apikey.") | AuditLog.action.startswith("cuenta."))
         .order_by(AuditLog.id.desc()).limit(30))
    return [{k: v for k, v in audit_out(e).items() if k not in ("user_id",)} for e in db.scalars(q)]


@app.get("/api/admin/apikeys", dependencies=admin)
def admin_apikeys(db: Session = Depends(get_db)):
    return [apikey_out(k, True) for k in db.scalars(select(ApiKey).order_by(ApiKey.id))]


@app.post("/api/admin/users", dependencies=admin)
def create_user(body: UserIn, request: Request, db: Session = Depends(get_db)):
    if not body.password:
        raise HTTPException(400, "contraseña requerida")
    email = body.email.lower().strip()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "el email ya existe")
    u = User(email=email, password_hash=hash_password(body.password), is_admin=body.is_admin,
             max_vms=body.max_vms)
    db.add(u)
    db.commit()
    request.state.audit_target = f"usuario {u.email} (#{u.id})"
    return row(u, *USER_F)


@app.put("/api/admin/users/{user_id}", dependencies=admin)
def update_user(user_id: int, body: UserIn, request: Request, me: User = Depends(admin_user),
                db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id)
    if u.id == me.id and not body.is_admin:
        raise HTTPException(400, "no puedes quitarte el rol de admin")
    u.email, u.is_admin, u.max_vms = body.email.lower().strip(), body.is_admin, body.max_vms
    if body.password:
        u.password_hash = hash_password(body.password)
    db.commit()
    request.state.audit_target = f"usuario {u.email} (#{u.id})" + (" · contraseña cambiada" if body.password else "")
    return row(u, *USER_F)


@app.delete("/api/admin/users/{user_id}", dependencies=admin)
def delete_user(user_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id)
    if u.id == me.id:
        raise HTTPException(400, "no puedes borrarte a ti mismo")
    if u.vms:
        raise HTTPException(409, "el usuario tiene VMs")
    for k in db.scalars(select(ApiKey).where(ApiKey.user_id == u.id)):
        db.delete(k)
    db.delete(u)
    db.commit()
    return {"ok": True}


# ---- VMs (admin) ----
def pick_node(db, plan: Plan, virt: str = "kvm") -> Node:
    """Nodo habilitado, con capacidad y que responde (y que tenga ese tipo de virtualización),
    con más RAM libre según sus límites."""
    candidates = []
    for n in db.scalars(select(Node).where(Node.enabled)):
        u = node_usage(db, n.id)
        if n.cpu_limit and u["vcpus"] + plan.vcpus > n.cpu_limit:
            continue
        if n.ram_limit_mb and u["ram_mb"] + plan.ram_mb > n.ram_limit_mb:
            continue
        if n.disk_limit_gb and u["disk_gb"] + plan.disk_gb > n.disk_limit_gb:
            continue
        candidates.append(((n.ram_limit_mb or 10**9) - u["ram_mb"], n))
    for _, n in sorted(candidates, key=lambda c: -c[0]):
        try:
            h = agent_client.call(n, "GET", "/health", timeout=5)
        except agent_client.AgentError:
            continue
        if h.get(virt, virt == "kvm"):  # agentes antiguos no informan: solo KVM
            return n
    raise HTTPException(409, "no hay nodos en línea con recursos libres"
                        + (" y contenedores LXC (Incus)" if virt == "lxc" else ""))


def stale_addresses(db) -> dict[str, str]:
    """IPs liberadas que una VM aún tiene configurada dentro (hasta que se reinstale): {ip: hostname}.
    No se reasignan, o habría dos VMs con la misma IP."""
    out = {}
    for vm in db.scalars(select(VM).where(VM.net_applied.is_not(None), VM.net_applied != "")):
        assigned = {i.address for i in vm.ips}
        for a in vm.net_applied.split(","):
            if a and a not in assigned:
                out[a] = vm.hostname
    return out


def allocate_ip(db, node: Node, family: int = 4, mode: str | None = None, extra: bool = False) -> IPAddress:
    q = (select(IPAddress).join(IPPool).where(IPAddress.vm_id.is_(None), IPPool.family == family)
         .where((IPPool.node_id == node.id) | IPPool.node_id.is_(None))
         .where(~IPPool.require_mac | IPAddress.mac.is_not(None))  # pools con MAC virtual: solo IPs con MAC
         .order_by(IPPool.node_id.is_(None), IPAddress.id))
    if mode:
        q = q.where(IPPool.mode == mode)  # la tarjeta de la VM es o bridge o enrutada, no ambas
    if extra and mode != "routed":
        # una IP adicional en bridge sale con la MAC de la tarjeta: no vale una IP que exija su propia MAC virtual
        q = q.where(~IPPool.require_mac)
    if engine.dialect.name != "sqlite":
        q = q.with_for_update(skip_locked=True)
    stale = stale_addresses(db)
    ip = next((c for c in db.scalars(q.limit(None)) if c.address not in stale), None)
    if not ip:
        raise HTTPException(409, f"no quedan IPv{family} libres para el nodo {node.name}"
                                 + (f" en pools en modo {mode}" if mode else "") + " "
                                 "(no cuentan las IPs sin MAC en pools que la exigen, ni las que están en cuarentena porque "
                                 "otra VM aún las tiene configuradas hasta aplicar su red o reinstalarla)"
                                 + ("; como IP adicional en modo bridge no valen las de pools que exigen MAC virtual "
                                    "(usa un pool enrutado)" if extra and mode != "routed" else ""))
    return ip


@app.post("/api/admin/vms")
def admin_create_vm(body: VMCreate, request: Request, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    owner = get_or_404(db, User, body.user_id)
    plan = get_or_404(db, Plan, body.plan_id)
    tpl = get_or_404(db, OSTemplate, body.template_id)
    if body.external_id:
        dup = db.scalar(select(VM).where(VM.external_id == body.external_id))
        if dup:  # p. ej. WHMCS reintentando la creación: devolver la que ya existe
            return {"vm": vm_out(dup, True), "task_id": None, "password": None, "existing": True}
    if len(owner.vms) >= owner.max_vms:
        raise HTTPException(409, f"el usuario alcanzó su límite de {owner.max_vms} VMs")
    if not tpl.enabled:
        raise HTTPException(400, "plantilla no disponible")
    node = get_or_404(db, Node, body.node_id) if body.node_id else pick_node(db, plan, tpl.virt)
    if body.node_id and tpl.virt == "lxc":
        try:
            ok = agent_client.call(node, "GET", "/health", timeout=10).get("lxc")
        except agent_client.AgentError as e:
            raise HTTPException(502, str(e))
        if not ok:
            raise HTTPException(409, f"el nodo {node.name} no tiene contenedores LXC (instala Incus: install-agent.sh con LXC=1)")
    ip = allocate_ip(db, node) if body.assign_ip else None
    # la MAC virtual del proveedor si la IP la tiene; si no, una aleatoria del rango de QEMU
    mac = ip.mac if ip and ip.mac else "52:54:00:%02x:%02x:%02x" % tuple(secrets.token_bytes(3))
    if ip and ip.mac:
        ensure_mac_not_live(db, ip.mac)
    billing_day = body.billing_day or (traffic.today().day if notify.get_settings(db)["billing_cycle"] == "creation" else 1)
    vm = VM(uuid=str(uuidlib.uuid4()), hostname=body.hostname, user_id=owner.id, node_id=node.id, billing_day=billing_day,
            virt=tpl.virt,
            plan_id=plan.id, template_id=tpl.id, mac=mac, vcpus=plan.vcpus, ram_mb=plan.ram_mb, external_id=body.external_id,
            disk_gb=plan.disk_gb, net_speed_mbps=plan.net_speed_mbps, cpu_percent=plan.cpu_percent,
            status="creating")
    db.add(vm)
    db.flush()
    if ip:
        ip.vm_id = vm.id
    if body.assign_ipv6:
        try:
            allocate_ip(db, node, 6, ip.pool.mode if ip else None).vm_id = vm.id
        except HTTPException:
            pass  # sin pool IPv6 compatible: la VM se crea solo con IPv4
    n_extra = plan.extra_ipv4 if body.extra_ipv4 is None else body.extra_ipv4
    for _ in range(n_extra if ip else 0):
        x = allocate_ip(db, node, 4, ip.pool.mode, extra=True)  # si no hay, 409 y no se crea nada
        x.vm_id, x.extra = vm.id, True
        db.flush()
    db.commit()
    db.refresh(vm)
    for a in vm.ips:
        rdns.on_assign(db, a, vm)
    password = body.password or secrets.token_urlsafe(12)
    request.state.audit_target, request.state.audit_vm_id = f"VM {vm.hostname} (#{vm.id}) de {owner.email}", vm.id
    t = tasks.enqueue(db, "create", vm=vm, user=me, params={"ssh_key": body.ssh_key}, secrets={"password": password})
    return {"vm": vm_out(db.get(VM, vm.id), True), "task_id": t.id, "password": password}


def check_capacity(db, node: Node, vcpus: int, ram_mb: int, disk_gb: int, exclude_vm: VM | None = None):
    u = node_usage(db, node.id)
    if exclude_vm is not None and exclude_vm.node_id == node.id:
        u = {"vcpus": u["vcpus"] - exclude_vm.vcpus, "ram_mb": u["ram_mb"] - exclude_vm.ram_mb,
             "disk_gb": u["disk_gb"] - exclude_vm.disk_gb}
    for limit, used, need, name in ((node.cpu_limit, u["vcpus"], vcpus, "vCPU"),
                                    (node.ram_limit_mb, u["ram_mb"], ram_mb, "MB de RAM"),
                                    (node.disk_limit_gb, u["disk_gb"], disk_gb, "GB de disco")):
        if limit and used + need > limit:
            raise HTTPException(409, f"el nodo {node.name} no tiene capacidad: {used} + {need} > {limit} {name}")


@app.post("/api/admin/vms/{vm_id}/resize")
def admin_resize(vm_id: int, body: VMResize, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Cambia el plan (subir o bajar). El disco nunca se reduce."""
    vm = get_or_404(db, VM, vm_id)
    plan = get_or_404(db, Plan, body.plan_id)
    ensure_operable(vm, me)
    ensure_not_rescue(vm)
    if plan.id == vm.plan_id and (plan.vcpus, plan.ram_mb, plan.disk_gb) == (vm.vcpus, vm.ram_mb, vm.disk_gb):
        raise HTTPException(400, "la VM ya tiene ese plan")
    if plan.disk_gb < vm.disk_gb:
        raise HTTPException(409, f"el plan {plan.name} tiene menos disco ({plan.disk_gb} GB) que la VM ({vm.disk_gb} GB): "
                                 "no se puede reducir un disco sin perder datos")
    check_capacity(db, vm.node, plan.vcpus, plan.ram_mb, plan.disk_gb, exclude_vm=vm)
    was_running = vm.status == "running"
    vm.status = "resizing"
    db.commit()
    t = tasks.enqueue(db, "resize", vm=vm, user=me, params={"plan_id": plan.id, "was_running": was_running})
    return {"task_id": t.id, "restart": was_running and (plan.vcpus, plan.ram_mb) != (vm.vcpus, vm.ram_mb)}




@app.post("/api/admin/vms/{vm_id}/migrate")
def admin_migrate(vm_id: int, body: VMMigrate, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Migración en frío a otro nodo (la VM se apaga durante la copia)."""
    vm = get_or_404(db, VM, vm_id)
    tgt = get_or_404(db, Node, body.node_id)
    ensure_operable(vm, me)
    ensure_not_rescue(vm)
    if tgt.id == vm.node_id:
        raise HTTPException(400, "la VM ya está en ese nodo")
    if not tgt.enabled:
        raise HTTPException(409, f"el nodo {tgt.name} está deshabilitado")
    check_capacity(db, tgt, vm.vcpus, vm.ram_mb, vm.disk_gb)
    health = {}
    for n in (vm.node, tgt):
        try:
            health[n.id] = agent_client.call(n, "GET", "/health", timeout=10)
        except agent_client.AgentError as e:
            raise HTTPException(502, str(e))
    if body.live:
        return _start_live_migration(db, vm, tgt, me, body, health)
    # comprobar ya que habrá IPs libres en el destino para las que no sirvan allí
    replace = tasks.ips_to_replace(vm, tgt.id)
    mode, taken = None, set()
    stale = stale_addresses(db)
    for ip in sorted(replace, key=lambda i: i.pool.family):
        q = select(IPAddress).join(IPPool).where(
            IPAddress.vm_id.is_(None), IPPool.family == ip.pool.family,
            (IPPool.node_id == tgt.id) | IPPool.node_id.is_(None),
            ~IPPool.require_mac | IPAddress.mac.is_not(None)).order_by(IPPool.node_id.is_(None), IPAddress.id)
        if mode:
            q = q.where(IPPool.mode == mode)
        if ip.extra and mode != "routed":
            q = q.where(~IPPool.require_mac)
        cand = next((c for c in db.scalars(q) if c.address not in stale and c.id not in taken), None)
        if not cand:
            raise HTTPException(409, f"el nodo {tgt.name} no tiene IPv{ip.pool.family} libres para sustituir {ip.address}")
        taken.add(cand.id)
        mode = mode or cand.pool.mode
    was_running = vm.status == "running"
    vm.status = "migrating"
    db.commit()
    t = tasks.enqueue(db, "migrate", vm=vm, user=me, message=f"hacia {tgt.name}",
                      params={"node_id": tgt.id, "was_running": was_running})
    return {"task_id": t.id, "new_ips": [ip.address for ip in replace]}


def _start_live_migration(db, vm: VM, tgt: Node, me: User, body: VMMigrate, health: dict):
    """En caliente la VM sigue funcionando y conserva sus IPs: tienen que valer también en el destino."""
    ensure_kvm(vm, "la migración en caliente")
    if vm.status != "running":
        raise HTTPException(409, "la VM tiene que estar encendida (apagada: usa la migración normal)")
    if not all(h.get("live_capable") for h in health.values()):
        raise HTTPException(409, "algún nodo tiene un agente antiguo: actualízalo para migrar en caliente")
    if vm.snapshots:
        raise HTTPException(409, "la VM tiene snapshots: bórralos o usa la migración normal (en frío)")
    if vm.iso_id:
        raise HTTPException(409, "la VM tiene una ISO montada: expúlsala antes de migrar en caliente")
    bad = tasks.ips_to_replace(vm, tgt.id)
    if bad:
        raise HTTPException(409, f"{', '.join(i.address for i in bad)} no {'sirve' if len(bad) == 1 else 'sirven'} en "
                                 f"{tgt.name}: en caliente la VM conserva sus IPs. Usa pools compartidos entre nodos "
                                 "(sin nodo asignado) o la migración normal, que le da IPs nuevas.")
    vm.status = "migrating"
    db.commit()
    t = tasks.enqueue(db, "live_migrate", vm=vm, user=me, action="live-migrate", message=f"en caliente hacia {tgt.name}",
                      params={"node_id": tgt.id, "bandwidth_mib": body.bandwidth_mib})
    return {"task_id": t.id, "new_ips": [], "live": True}


@app.post("/api/admin/nodes/{node_id}/migration-setup", dependencies=admin)
def node_migration_setup(node_id: int, db: Session = Depends(get_db)):
    """Instala en el nodo el certificado para migrar en caliente (lo firma la CA del panel)."""
    n = get_or_404(db, Node, node_id)
    try:
        return livemig.provision(db, n)
    except livemig.PkiError as e:
        raise HTTPException(500, str(e))
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))


@app.post("/api/admin/vms/{vm_id}/apply-network")
def admin_apply_network(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Aplica las IPs/MAC pendientes sin reinstalar (con el agente de QEMU de la VM)."""
    vm = get_or_404(db, VM, vm_id)
    ensure_operable(vm, me)
    ensure_not_rescue(vm)
    if vm.status != "running":
        raise HTTPException(409, "la VM tiene que estar encendida")
    mac = tasks.target_mac(vm)
    if mac != vm.mac:
        ensure_mac_not_live(db, mac, vm.id)
    vm.status = "restoring"  # bloquea otras acciones mientras dura (con cambio de MAC se reinicia)
    db.commit()
    t = tasks.enqueue(db, "apply_network", vm=vm, user=me, action="network-apply", params={"was_running": True})
    return {"task_id": t.id}


@app.post("/api/admin/vms/{vm_id}/ips")
def admin_add_ips(vm_id: int, body: IpAdd, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Añade IPs a la VM. Si no tiene ninguna de esa familia, la primera será su principal; las demás, adicionales.
    Se configuran dentro de la VM con «Aplicar ahora sin reinstalar» (o al reinstalar)."""
    vm = get_or_404(db, VM, vm_id)
    if vm.status in BUSY:
        raise HTTPException(409, f"la VM está ocupada ({vm.status})")
    mode = vm.primary_ip.pool.mode if vm.primary_ip else None
    added = []
    for _ in range(body.count):
        has_family = any(i.pool.family == body.family for i in vm.ips) or any(i.pool.family == body.family for i in added)
        ip = allocate_ip(db, vm.node, body.family, mode, extra=has_family)
        ip.vm_id, ip.extra = vm.id, has_family
        mode = mode or ip.pool.mode
        db.flush()
        added.append(ip)
    t = new_task(db, vm, me, "ip-add")
    t.status, t.message = "done", ", ".join(i.address for i in added)
    db.commit()
    db.refresh(vm)
    for ip in added:
        rdns.on_assign(db, ip, vm)
    return vm_out(db.get(VM, vm.id), True)


@app.delete("/api/admin/vms/{vm_id}/ips/{ip_id}")
def admin_remove_ip(vm_id: int, ip_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Quita una IP. Si era la principal de su familia, la siguiente adicional pasa a principal.
    Hasta aplicar la red (o reinstalar), la IP queda en cuarentena: no se da a otra VM."""
    vm = get_or_404(db, VM, vm_id)
    ip = db.get(IPAddress, ip_id)
    if not ip or ip.vm_id != vm.id:
        raise HTTPException(404, "esa IP no es de esta VM")
    if vm.status in BUSY:
        raise HTTPException(409, f"la VM está ocupada ({vm.status})")
    was_primary = not ip.extra
    rdns.on_release(db, ip)
    ip.vm_id, ip.extra = None, False
    db.flush()
    db.refresh(vm)
    if was_primary:
        nxt = next((i for i in vm.ips if i.pool.family == ip.pool.family), None)
        if nxt:
            nxt.extra = False
    t = new_task(db, vm, me, "ip-remove")
    t.status, t.message = "done", ip.address
    db.commit()
    return vm_out(db.get(VM, vm.id), True)


@app.get("/api/vms/{vm_id}/ips")
def list_vm_ips(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    s = notify.get_settings(db)
    return {"items": [ip_out(i, vm) for i in vm.ips], "pending": vm.net_applied is not None and vm.net_applied != vm.net_signature,
            "can_edit_rdns": user.is_admin or s["rdns_client_edit"] == "true",
            "rdns_live": rdns.configured(s), "require_forward": s["rdns_require_forward"] == "true"}


@app.put("/api/vms/{vm_id}/ips/{ip_id}/rdns")
def set_rdns(vm_id: int, ip_id: int, body: RdnsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    ip = db.get(IPAddress, ip_id)
    if not ip or ip.vm_id != vm.id:
        raise HTTPException(404, "esa IP no es de este servidor")
    s = notify.get_settings(db)
    if not user.is_admin:
        if s["rdns_client_edit"] != "true":
            raise HTTPException(403, "el DNS inverso lo gestiona el administrador")
        if vm.suspended:
            raise HTTPException(403, "VM suspendida, contacta con soporte")
    try:
        value = rdns.valid_name(body.rdns)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if value and not user.is_admin and s["rdns_require_forward"] == "true" and not rdns.resolves_to(value, ip.address):
        raise HTTPException(400, f"{value} no resuelve a {ip.address}: crea antes el registro "
                                 f"{'A' if ip.pool.family == 4 else 'AAAA'} en su DNS")
    rdns.set_ptr(db, ip, value)
    return ip_out(ip, vm)


@app.post("/api/admin/rdns/test", dependencies=admin)
def rdns_test(db: Session = Depends(get_db)):
    s = notify.get_settings(db)
    if not rdns.configured(s):
        raise HTTPException(400, "configura y guarda antes la URL y la clave de la API de PowerDNS")
    try:
        return rdns.test(s)
    except rdns.RdnsError as e:
        raise HTTPException(502, str(e))


@app.post("/api/admin/rdns/resync", dependencies=admin)
def rdns_resync(db: Session = Depends(get_db)):
    """Vuelve a publicar todos los PTR (p. ej. tras configurar PowerDNS)."""
    if not rdns.configured(notify.get_settings(db)):
        raise HTTPException(400, "PowerDNS no está configurado")
    ips = list(db.scalars(select(IPAddress).where(IPAddress.vm_id.is_not(None), IPAddress.rdns != "")))
    for ip in ips:
        rdns.set_ptr(db, ip, ip.rdns)
    return {"queued": len(ips)}


@app.get("/api/admin/rdns.csv", dependencies=admin)
def rdns_csv(db: Session = Depends(get_db)):
    """ip,ptr,servidor (para cargar el DNS inverso en el panel del proveedor si no se usa PowerDNS)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ip", "ptr", "servidor"])
    for ip in db.scalars(select(IPAddress).where(IPAddress.vm_id.is_not(None), IPAddress.rdns != "").order_by(IPAddress.id)):
        cells = [ip.address, ip.rdns, db.get(VM, ip.vm_id).hostname]
        w.writerow(["'" + c if c[:1] in ("=", "+", "-", "@") else c for c in cells])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="rdns.csv"'})


@app.post("/api/admin/vms/{vm_id}/ipv6")
def admin_add_ipv6(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Asigna una IPv6 (mismo modo de red que su IPv4). Dentro de la VM se aplica al reinstalarla."""
    vm = get_or_404(db, VM, vm_id)
    if vm.ipv6:
        raise HTTPException(409, f"la VM ya tiene la IPv6 {vm.ipv6.address}")
    ip = allocate_ip(db, vm.node, 6, vm.ipv4.pool.mode if vm.ipv4 else None)
    ip.vm_id = vm.id
    new_task(db, vm, me, "ipv6-add").message = ip.address
    db.commit()
    db.refresh(vm)
    rdns.on_assign(db, ip, vm)
    return vm_out(vm, True)


@app.delete("/api/admin/vms/{vm_id}/ipv6")
def admin_remove_ipv6(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    if not vm.ipv6:
        raise HTTPException(404, "la VM no tiene IPv6")
    addr = vm.ipv6.address
    rdns.on_release(db, vm.ipv6)
    vm.ipv6.vm_id, vm.ipv6.extra = None, False
    new_task(db, vm, me, "ipv6-remove").message = addr
    db.commit()
    db.expire(vm)
    return vm_out(db.get(VM, vm.id), True)


@app.delete("/api/admin/vms/{vm_id}")
def admin_delete_vm(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    if vm.status == "deleting":
        raise HTTPException(409, "ya se está eliminando")
    reason = lock_reason(vm)
    if reason and vm.status != "error":
        raise HTTPException(409, reason)
    vm.status = "deleting"
    db.commit()
    t = tasks.enqueue(db, "delete", vm=vm, user=me)
    return {"task_id": t.id}


@app.post("/api/admin/vms/{vm_id}/suspend")
def admin_suspend(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    ensure_operable(vm, me)
    try:
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/stop")
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))
    vm.suspended, vm.suspend_reason, vm.status = True, "admin", "stopped"
    new_task(db, vm, me, "suspend").status = "done"
    db.commit()
    return vm_out(vm, True)


@app.post("/api/admin/vms/{vm_id}/unsuspend")
def admin_unsuspend(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    if vm.suspend_reason == "traffic":
        # reactivar a mano una VM suspendida por tráfico: sin límite el resto del mes
        traffic.set_exempt(vm, True)
    vm.suspended, vm.suspend_reason = False, ""
    new_task(db, vm, me, "unsuspend").status = "done"
    db.commit()
    return vm_out(vm, True)


# ---- tráfico ----
def traffic_summary(db, vm: VM) -> dict:
    start, end = traffic.vm_period(vm)
    in_b, out_b = traffic.range_usage(db, [vm.id], start, end).get(vm.id, (0, 0))
    limit = traffic.limit_bytes(vm)
    used = traffic.counted(in_b, out_b)
    return {"in": in_b, "out": out_b, "used": used, "limit": limit,
            "percent": round(used / limit * 100, 1) if limit else None,
            "billing_day": vm.billing_day, "period_start": start.isoformat(),
            "period_end": (end - timedelta(days=1)).isoformat(), "resets_on": end.isoformat(),
            "throttled": vm.throttled, "suspended_traffic": vm.suspend_reason == "traffic",
            "exempt": traffic.is_exempt(vm, start),
            "action": vm.plan.overage_action if vm.plan else "none",
            "throttle_mbps": vm.plan.throttle_mbps if vm.plan else 0}


@app.get("/api/vms/{vm_id}/stats/history")
def vm_stats_history(vm_id: int, range: str = "24h", user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Histórico para las gráficas: 1h, 6h, 24h (puntos de cada minuto) · 7d, 30d, 1y (resúmenes por hora)."""
    vm = own_vm(db, vm_id, user)
    if range not in stats.RANGES:
        raise HTTPException(400, f"rango no válido: usa {', '.join(stats.RANGES)}")
    return {**stats.history(db, vm.id, range), "vcpus": vm.vcpus, "interval": stats.INTERVAL}


@app.get("/api/vms/{vm_id}/traffic")
def vm_traffic(vm_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    vm = own_vm(db, vm_id, user)
    start, end = traffic.vm_period(vm)
    rows = {r.day: r for r in db.scalars(select(TrafficDaily).where(
        TrafficDaily.vm_id == vm.id, TrafficDaily.day >= start, TrafficDaily.day < end))}
    days = []
    d = start
    while d < end:
        r = rows.get(d)
        days.append({"day": d.isoformat(), "in": r.in_bytes if r else 0, "out": r.out_bytes if r else 0,
                     "future": d > traffic.today()})
        d = date.fromordinal(d.toordinal() + 1)
    history, s = [], start  # los últimos 6 ciclos (el actual incluido)
    for _ in range(6):
        e = traffic.vm_period(vm, s)[1]
        i, o = traffic.range_usage(db, [vm.id], s, e).get(vm.id, (0, 0))
        history.append({"month": s.strftime("%Y-%m"), "start": s.isoformat(), "in": i, "out": o,
                        "used": traffic.counted(i, o)})
        s = traffic.vm_period(vm, s - timedelta(days=1))[0]
    return {"month": traffic.period_key(start), "count_mode": config.TRAFFIC_COUNT,
            **traffic_summary(db, vm), "days": days, "history": history}


@app.get("/api/admin/traffic", dependencies=admin)
def admin_traffic(db: Session = Depends(get_db)):
    vms = list(db.scalars(select(VM)))
    usage = traffic.usage(db, vms)
    out = []
    for vm in vms:
        i, o = usage.get(vm.id, (0, 0))
        start, end = traffic.vm_period(vm)
        limit = traffic.limit_bytes(vm)
        used = traffic.counted(i, o)
        out.append({"id": vm.id, "hostname": vm.hostname, "user": vm.user.email, "node": vm.node.name,
                    "in": i, "out": o, "used": used, "limit": limit,
                    "percent": round(used / limit * 100, 1) if limit else None, "throttled": vm.throttled,
                    "suspended_traffic": vm.suspend_reason == "traffic", "billing_day": vm.billing_day,
                    "resets_on": end.isoformat(), "exempt": traffic.is_exempt(vm, start)})
    out.sort(key=lambda r: r["used"], reverse=True)
    return {"month": traffic.month_key(), "count_mode": config.TRAFFIC_COUNT, "items": out}


@app.post("/api/admin/vms/{vm_id}/traffic/reset")
def admin_traffic_reset(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Pone a cero el tráfico del ciclo actual (y levanta la limitación si la había)."""
    vm = get_or_404(db, VM, vm_id)
    start = traffic.vm_period(vm)[0]
    for r in db.scalars(select(TrafficDaily).where(TrafficDaily.vm_id == vm.id, TrafficDaily.day >= start)):
        db.delete(r)
    new_task(db, vm, me, "traffic-reset").status = "done"
    db.commit()
    traffic.enforce(db, vm)
    return traffic_summary(db, vm)


@app.put("/api/admin/vms/{vm_id}/billing-day")
def admin_billing_day(vm_id: int, body: BillingDay, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Cambia el día en que empieza el ciclo de tráfico de la VM (p. ej. el de su fecha de facturación)."""
    vm = get_or_404(db, VM, vm_id)
    old = vm.billing_day
    if body.billing_day != old:
        exempt = traffic.is_exempt(vm)
        vm.billing_day = body.billing_day
        if exempt:  # la exención era para el ciclo en curso: se mantiene en el ciclo nuevo
            traffic.set_exempt(vm, True)
        t = new_task(db, vm, me, "billing-day")
        t.status, t.message = "done", f"ciclo de tráfico: día {old} → día {body.billing_day}"
        db.commit()
        traffic.enforce(db, vm)
    return traffic_summary(db, vm)


@app.post("/api/admin/vms/{vm_id}/traffic/exempt")
def admin_traffic_exempt(vm_id: int, exempt: bool = True, me: User = Depends(admin_user),
                         db: Session = Depends(get_db)):
    """Quita (o vuelve a poner) el límite de tráfico a esta VM durante el ciclo actual."""
    vm = get_or_404(db, VM, vm_id)
    traffic.set_exempt(vm, exempt)
    new_task(db, vm, me, "traffic-exempt" if exempt else "traffic-unexempt").status = "done"
    db.commit()
    traffic.enforce(db, vm)
    return traffic_summary(db, vm)


@app.get("/api/admin/backups", dependencies=admin)
def admin_backups(db: Session = Depends(get_db)):
    items = db.scalars(select(Backup).order_by(Backup.id.desc()).limit(300))
    return {"items": [backup_out(b, True) for b in items], "auto_hour": config.BACKUP_HOUR}


@app.post("/api/admin/backups/run", dependencies=admin)
def admin_run_auto_backups():
    """Lanza ya la ronda de backups automáticos (normalmente diaria)."""
    threading.Thread(target=run_auto_backups, daemon=True).start()
    return {"ok": True}


# ---- destinos remotos de backups ----
STORAGE_FIELDS = {"s3": ("endpoint", "region", "bucket", "access_key", "secret_key", "path_style"),
                  "sftp": ("host", "port", "username", "password", "private_key", "host_fingerprint")}
STORAGE_SECRETS = ("secret_key", "password", "private_key")


def storage_out(s: BackupStorage, db) -> dict:
    cfg = json.loads(s.config or "{}")
    for k in STORAGE_SECRETS:
        cfg["has_" + k] = bool(cfg.get(k))
        cfg.pop(k, None)
    used = db.scalar(select(func.count()).select_from(Backup).where(Backup.storage_id == s.id, Backup.remote_key != ""))
    plans = [p.name for p in db.scalars(select(Plan).where(Plan.backup_storage_id == s.id))]
    return {"id": s.id, "name": s.name, "kind": s.kind, "keep_local": s.keep_local, "backups": used,
            "plans": plans, **cfg}


def storage_config(body: StorageIn, old: dict | None = None) -> str:
    cfg = {"prefix": body.prefix}
    for k in STORAGE_FIELDS[body.kind]:
        v = getattr(body, k)
        if k in STORAGE_SECRETS and not v and old:
            v = old.get(k)  # vacío = conservar el secreto guardado
        cfg[k] = v
    if body.kind == "s3" and not (cfg.get("bucket") and cfg.get("access_key") and cfg.get("secret_key")):
        raise HTTPException(400, "S3 requiere bucket, access key y secret key")
    if body.kind == "sftp" and not (cfg.get("host") and cfg.get("username")
                                    and (cfg.get("password") or cfg.get("private_key"))):
        raise HTTPException(400, "SFTP requiere host, usuario y contraseña o clave privada")
    return json.dumps(cfg)


@app.get("/api/admin/storages", dependencies=admin)
def list_storages(db: Session = Depends(get_db)):
    return [storage_out(s, db) for s in db.scalars(select(BackupStorage).order_by(BackupStorage.id))]


@app.post("/api/admin/storages", dependencies=admin)
def create_storage(body: StorageIn, db: Session = Depends(get_db)):
    s = BackupStorage(name=body.name, kind=body.kind, keep_local=body.keep_local, config=storage_config(body))
    db.add(s)
    db.commit()
    return storage_out(s, db)


@app.put("/api/admin/storages/{sid}", dependencies=admin)
def update_storage(sid: int, body: StorageIn, db: Session = Depends(get_db)):
    s = get_or_404(db, BackupStorage, sid)
    if body.kind != s.kind:
        raise HTTPException(400, "no se puede cambiar el tipo de un destino; crea uno nuevo")
    s.name, s.keep_local = body.name, body.keep_local
    s.config = storage_config(body, json.loads(s.config or "{}"))
    db.commit()
    return storage_out(s, db)


@app.delete("/api/admin/storages/{sid}", dependencies=admin)
def delete_storage(sid: int, db: Session = Depends(get_db)):
    s = get_or_404(db, BackupStorage, sid)
    out = storage_out(s, db)
    if out["backups"] or out["plans"]:
        raise HTTPException(409, "el destino tiene backups o lo usan planes")
    for b in db.scalars(select(Backup).where(Backup.storage_id == sid)):
        b.storage_id = None  # backups locales o fallidos que apuntaban aquí
    db.delete(s)
    db.commit()
    return {"ok": True}


@app.post("/api/admin/storages/{sid}/test", dependencies=admin)
def test_storage(sid: int, db: Session = Depends(get_db)):
    """Prueba el destino desde cada nodo habilitado (son los nodos los que suben los backups)."""
    s = get_or_404(db, BackupStorage, sid)
    results = []
    for n in db.scalars(select(Node).where(Node.enabled)):
        try:
            r = agent_client.call(n, "POST", "/storage/test", tasks.storage_spec(s), timeout=60)
            results.append({"node": n.name, "ok": True, "fingerprint": r.get("fingerprint")})
        except agent_client.AgentError as e:
            results.append({"node": n.name, "ok": False, "error": str(e)})
    if not results:
        raise HTTPException(409, "no hay nodos habilitados desde los que probar")
    return results


# ---- ajustes y emails ----
@app.get("/api/admin/settings", dependencies=admin)
def get_settings_api(db: Session = Depends(get_db)):
    return {**notify.public_settings(db), "events": notify.EVENTS}


@app.put("/api/admin/settings", dependencies=admin)
def put_settings_api(body: SettingsIn, db: Session = Depends(get_db)):
    values = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in body.model_dump().items()}
    notify.save_settings(db, values)
    return notify.public_settings(db)


@app.post("/api/admin/settings/test-email", dependencies=admin)
def test_email(body: TestEmail, db: Session = Depends(get_db)):
    try:
        notify.send_test(db, body.to)
    except Exception as e:  # noqa: BLE001 - se muestra el error SMTP tal cual
        raise HTTPException(400, f"no se pudo enviar: {e}")
    return {"ok": True}


@app.get("/api/admin/emails", dependencies=admin)
def list_emails(db: Session = Depends(get_db)):
    rows = db.scalars(select(EmailOutbox).order_by(EmailOutbox.id.desc()).limit(100))
    return [{"id": m.id, "to": m.to_addr, "subject": m.subject, "event": m.event, "status": m.status,
             "attempts": m.attempts, "error": m.error, "created_at": iso(m.created_at), "sent_at": iso(m.sent_at)}
            for m in rows]


@app.post("/api/admin/emails/{mid}/retry", dependencies=admin)
def retry_email(mid: int, db: Session = Depends(get_db)):
    m = get_or_404(db, EmailOutbox, mid)
    m.status, m.attempts, m.error = "pending", 0, ""
    db.commit()
    notify._wake.set()
    return {"ok": True}


@app.get("/api/admin/tasks", dependencies=admin)
def admin_tasks(db: Session = Depends(get_db)):
    return [task_out(t) for t in db.scalars(select(Task).order_by(Task.id.desc()).limit(100))]


@app.get("/api/admin/options", dependencies=admin)
def admin_options(db: Session = Depends(get_db)):
    """Listas para los formularios de creación."""
    return {"users": [row(u, "id", "email") for u in db.scalars(select(User))],
            "plans": [row(p, *PLAN_F) for p in db.scalars(select(Plan))],
            "templates": [row(t, "id", "name", "virt") for t in db.scalars(select(OSTemplate).where(OSTemplate.enabled))],
            "nodes": [row(n, "id", "name") for n in db.scalars(select(Node).where(Node.enabled))],
            # para explicar por qué no se puede crear: existen pero están desactivados
            "disabled": {"nodes": db.scalar(select(func.count()).select_from(Node).where(~Node.enabled)),
                         "templates": db.scalar(select(func.count()).select_from(OSTemplate)
                                                .where(~OSTemplate.enabled))}}


# ================= backups automáticos =================
_auto_lock = threading.Lock()


def run_auto_backups():
    """Un backup por VM con backups automáticos en su plan, de uno en uno para no saturar los discos."""
    if not _auto_lock.acquire(blocking=False):
        return  # ya hay una ronda en marcha
    try:
        db = SessionLocal()
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=20)
            ids = [vm.id for vm in db.scalars(select(VM).join(Plan).where(Plan.auto_backups_keep > 0))]
        finally:
            db.close()
        for vm_id in ids:
            db = SessionLocal()
            try:
                vm = db.get(VM, vm_id)
                if vm is None or vm.status == "error":
                    continue
                if any(b.kind == "auto" and b.created_at.replace(tzinfo=None) > cutoff for b in vm.backups):
                    continue  # ya tiene el de hoy (o falló hoy: se reintenta mañana)
                if lock_reason(vm) or vm.rescue:
                    logging.info("backup automático de %s pospuesto: %s", vm.hostname, lock_reason(vm) or "modo rescate")
                    continue
                queue_backup(db, vm, None, "auto")  # la cola los ejecuta de uno en uno (LIMITS)
            finally:
                db.close()
    finally:
        _auto_lock.release()


def auto_backup_loop():
    while True:
        try:
            if datetime.now().hour == config.BACKUP_HOUR:
                run_auto_backups()
        except Exception:  # noqa: BLE001
            logging.exception("error en backups automáticos")
        time.sleep(60)


tasks.ALLOCATE = allocate_ip  # la migración reserva IPs con la misma lógica que el panel
tasks.start_workers()

if config.TRAFFIC_INTERVAL > 0:
    traffic.start()
stats.start()  # VMPANEL_STATS_INTERVAL=0 lo desactiva


def audit_retention_loop():
    while True:
        try:
            db = SessionLocal()
            try:
                days = int(notify.get_settings(db).get("audit_days") or 0)
            finally:
                db.close()
            n = audit.purge(days)
            if n:
                logging.info("auditoría: %d entradas de más de %d días borradas", n, days)
        except Exception:  # noqa: BLE001
            logging.exception("error en la retención de auditoría")
        time.sleep(6 * 3600)


threading.Thread(target=audit_retention_loop, daemon=True, name="audit-retention").start()

notify.start()

if config.BACKUP_SCHEDULER:
    threading.Thread(target=auto_backup_loop, daemon=True, name="auto-backups").start()


# ================= frontend =================
app.mount("/static", StaticFiles(directory=STATIC), name="static")
NOVNC_DIR = os.environ.get("VMPANEL_NOVNC_DIR", "/usr/share/novnc")  # apt install novnc
if os.path.isdir(NOVNC_DIR):
    app.mount("/novnc", StaticFiles(directory=NOVNC_DIR), name="novnc")


@app.get("/console/{vm_id}", include_in_schema=False)
def console_page(vm_id: int):
    return FileResponse(os.path.join(STATIC, "console.html"))


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str, request: Request):
    if path.startswith("api/"):
        raise HTTPException(404)
    return FileResponse(os.path.join(STATIC, "index.html"))
