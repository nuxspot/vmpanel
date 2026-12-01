"""Registro de auditoría: quién hizo qué, cuándo y desde dónde.

- Un middleware registra toda petición que modifica algo (POST/PUT/DELETE) con el usuario, si fue por sesión
  o por clave de API, la IP, la acción, el objetivo y el resultado. NUNCA se guarda el cuerpo de la petición.
- Los inicios de sesión, 2FA, acceso directo, consola, etc. se registran explícitamente con record().
- Cadena de hashes: cada fila incluye el hash de la anterior; verify() detecta filas editadas o borradas.
"""
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .db import SessionLocal
from .models import VM, AuditLog

log = logging.getLogger("vmpanel.audit")
_lock = threading.Lock()

# acciones legibles para las rutas que modifican algo: (método, plantilla de ruta) -> nombre
ACTIONS = {
    ("POST", "/api/admin/vms"): "vm.crear",
    ("DELETE", "/api/admin/vms/{vm_id}"): "vm.eliminar",
    ("POST", "/api/vms/{vm_id}/action"): "vm.energía",
    ("POST", "/api/vms/{vm_id}/reinstall"): "vm.reinstalar",
    ("POST", "/api/vms/{vm_id}/hostname"): "vm.hostname",
    ("POST", "/api/vms/{vm_id}/password"): "vm.contraseña_root",
    ("POST", "/api/vms/{vm_id}/iso"): "vm.iso",
    ("POST", "/api/vms/{vm_id}/rescue"): "vm.rescate_entrar",
    ("DELETE", "/api/vms/{vm_id}/rescue"): "vm.rescate_salir",
    ("POST", "/api/vms/{vm_id}/snapshots"): "vm.snapshot_crear",
    ("POST", "/api/vms/{vm_id}/snapshots/{snap_id}/revert"): "vm.snapshot_revertir",
    ("DELETE", "/api/vms/{vm_id}/snapshots/{snap_id}"): "vm.snapshot_borrar",
    ("POST", "/api/vms/{vm_id}/backups"): "vm.backup_crear",
    ("POST", "/api/vms/{vm_id}/backups/{backup_id}/restore"): "vm.backup_restaurar",
    ("POST", "/api/vms/{vm_id}/backups/{backup_id}/download"): "vm.backup_preparar_descarga",
    ("PUT", "/api/admin/vms/{vm_id}/billing-day"): "vm.ciclo_facturacion",
    ("POST", "/api/admin/vms/{vm_id}/ips"): "vm.ip_añadir",
    ("DELETE", "/api/admin/vms/{vm_id}/ips/{ip_id}"): "vm.ip_quitar",
    ("PUT", "/api/vms/{vm_id}/ips/{ip_id}/rdns"): "vm.rdns",
    ("POST", "/api/admin/rdns/resync"): "rdns.republicar",
    ("DELETE", "/api/vms/{vm_id}/backups/{backup_id}"): "vm.backup_borrar",
    ("POST", "/api/admin/vms/{vm_id}/suspend"): "vm.suspender",
    ("POST", "/api/admin/vms/{vm_id}/unsuspend"): "vm.reactivar",
    ("POST", "/api/admin/vms/{vm_id}/resize"): "vm.cambiar_plan",
    ("POST", "/api/admin/vms/{vm_id}/migrate"): "vm.migrar",
    ("POST", "/api/admin/vms/{vm_id}/apply-network"): "vm.aplicar_red",
    ("POST", "/api/admin/vms/{vm_id}/ipv6"): "vm.ipv6_asignar",
    ("DELETE", "/api/admin/vms/{vm_id}/ipv6"): "vm.ipv6_quitar",
    ("POST", "/api/admin/vms/{vm_id}/traffic/reset"): "vm.tráfico_reset",
    ("POST", "/api/admin/vms/{vm_id}/traffic/exempt"): "vm.tráfico_exención",
    ("POST", "/api/me/password"): "cuenta.contraseña",
    ("POST", "/api/me/notifications"): "cuenta.avisos",
    ("POST", "/api/admin/users"): "usuario.crear",
    ("PUT", "/api/admin/users/{user_id}"): "usuario.editar",
    ("DELETE", "/api/admin/users/{user_id}"): "usuario.eliminar",
    ("POST", "/api/admin/users/{user_id}/2fa/reset"): "usuario.2fa_quitar",
    ("PUT", "/api/admin/settings"): "ajustes.guardar",
    ("POST", "/api/me/2fa/setup"): "2fa.preparar",
    ("POST", "/api/me/2fa/enable"): "2fa.activar",
    ("POST", "/api/me/2fa/disable"): "2fa.desactivar",
    ("POST", "/api/me/2fa/recovery"): "2fa.códigos_nuevos",
    ("POST", "/api/me/apikeys"): "apikey.crear",
    ("DELETE", "/api/me/apikeys/{key_id}"): "apikey.revocar",
    ("POST", "/api/admin/users/{user_id}/sso"): "usuario.acceso_directo_emitir",
    ("POST", "/api/admin/nodes"): "nodo.crear",
    ("PUT", "/api/admin/nodes/{node_id}"): "nodo.editar",
    ("DELETE", "/api/admin/nodes/{node_id}"): "nodo.eliminar",
    ("POST", "/api/admin/plans"): "plan.crear",
    ("PUT", "/api/admin/plans/{obj_id}"): "plan.editar",
    ("DELETE", "/api/admin/plans/{obj_id}"): "plan.eliminar",
    ("POST", "/api/admin/templates"): "plantilla.crear",
    ("PUT", "/api/admin/templates/{obj_id}"): "plantilla.editar",
    ("DELETE", "/api/admin/templates/{obj_id}"): "plantilla.eliminar",
    ("POST", "/api/admin/ippools"): "ip.pool_crear",
    ("PUT", "/api/admin/ippools/{pool_id}"): "ip.pool_editar",
    ("DELETE", "/api/admin/ippools/{pool_id}"): "ip.pool_eliminar",
    ("POST", "/api/admin/ippools/{pool_id}/macs"): "ip.macs_importar",
    ("PUT", "/api/admin/ips/{ip_id}"): "ip.mac",
    ("POST", "/api/admin/storages"): "backup.destino_crear",
    ("PUT", "/api/admin/storages/{sid}"): "backup.destino_editar",
    ("DELETE", "/api/admin/storages/{sid}"): "backup.destino_eliminar",
    ("POST", "/api/admin/isos"): "iso.añadir",
    ("PUT", "/api/admin/isos/{iso_id}"): "iso.editar",
    ("DELETE", "/api/admin/isos/{iso_id}"): "iso.eliminar",
    ("POST", "/api/admin/backups/run"): "backup.ronda_automática",
}
SKIP_PREFIXES = ("/api/auth/",)  # se registran explícitamente (con el email aunque falle)


def _hash(prev: str, row: dict) -> str:
    payload = json.dumps({k: row[k] for k in sorted(row)}, ensure_ascii=False, default=str, sort_keys=True)
    return hashlib.sha256((prev + "|" + payload).encode()).hexdigest()


def _fields(e: AuditLog) -> dict:
    ts = e.created_at if e.created_at.tzinfo else e.created_at.replace(tzinfo=timezone.utc)
    return {"created_at": ts.strftime("%Y-%m-%dT%H:%M:%S.%f"), "user_id": e.user_id, "user_email": e.user_email,
            "via": e.via, "ip": e.ip, "action": e.action, "target": e.target, "vm_id": e.vm_id,
            "success": bool(e.success), "detail": e.detail}


def record(action: str, *, user=None, user_email: str = "", via: str = "", ip: str = "", target: str = "",
           vm_id: int | None = None, success: bool = True, detail: str = ""):
    """Añade una entrada (en su propia sesión de base de datos; nunca hace fallar la petición)."""
    try:
        with _lock:  # la cadena necesita un orden estricto
            db = SessionLocal()
            try:
                last = db.scalar(select(AuditLog.hash).order_by(AuditLog.id.desc()).limit(1)) or ""
                e = AuditLog(created_at=datetime.now(timezone.utc), user_id=getattr(user, "id", None),
                             user_email=getattr(user, "email", None) or user_email, via=via[:120], ip=ip[:64],
                             action=action[:80], target=target[:255], vm_id=vm_id, success=success,
                             detail=detail[:2000], prev_hash=last)
                e.hash = _hash(last, _fields(e))
                db.add(e)
                db.commit()
            finally:
                db.close()
    except Exception:  # noqa: BLE001
        log.exception("no se pudo escribir en el registro de auditoría")


def client_ip(request) -> str:
    return request.client.host if request.client else ""


def actor(request) -> tuple:
    """(usuario, vía) según lo que dejó la autenticación en request.state."""
    user = getattr(request.state, "user", None)
    key = getattr(request.state, "api_key_name", None)
    return user, (f"clave de API «{key}»" if key else ("sesión" if user else ""))


def describe_target(path_params: dict) -> tuple[str, int | None]:
    vm_id = path_params.get("vm_id")
    if vm_id is None:
        for k in ("user_id", "node_id", "obj_id", "pool_id", "sid", "iso_id", "key_id", "ip_id"):
            if k in path_params:
                return f"{k.replace('_id', '')} #{path_params[k]}", None
        return "", None
    try:
        vm_id = int(vm_id)
    except ValueError:
        return "", None
    db = SessionLocal()
    try:
        vm = db.get(VM, vm_id)
        return (f"VM {vm.hostname} (#{vm_id})" if vm else f"VM #{vm_id}"), vm_id
    finally:
        db.close()


async def middleware(request, call_next):
    """Registra las peticiones que modifican algo. Las de solo lectura no (serían demasiadas)."""
    start = time.monotonic()
    response = await call_next(request)
    if request.method not in ("POST", "PUT", "PATCH", "DELETE") or not request.url.path.startswith("/api/"):
        return response
    if request.url.path.startswith(SKIP_PREFIXES) or getattr(request.state, "audited", False):
        return response
    route = request.scope.get("route")
    template = getattr(route, "path", request.url.path)
    action = ACTIONS.get((request.method, template)) or f"{request.method} {template}"
    user, via = actor(request)
    if user is None and response.status_code in (401, 403):
        via = "sin autenticar"
    target, vm_id = describe_target(request.scope.get("path_params") or {})
    # el endpoint puede precisar el objetivo (p. ej. la VM o el usuario recién creados)
    target = getattr(request.state, "audit_target", None) or target
    vm_id = getattr(request.state, "audit_vm_id", None) or vm_id
    detail = f"HTTP {response.status_code} · {int((time.monotonic() - start) * 1000)} ms"
    if request.query_params:
        detail += " · " + "&".join(f"{k}={v}" for k, v in request.query_params.items() if k not in ("token",))
    from fastapi.concurrency import run_in_threadpool
    await run_in_threadpool(record, action, user=user, via=via, ip=client_ip(request), target=target,
                            vm_id=vm_id, success=response.status_code < 400, detail=detail)
    return response


def verify() -> dict:
    """Recorre la cadena. Devuelve la primera fila alterada o el hueco donde faltan filas."""
    db = SessionLocal()
    try:
        prev, count, first = None, 0, None
        for e in db.execute(select(AuditLog).order_by(AuditLog.id)).scalars():
            if first is None:
                first = e.id
                prev = e.prev_hash  # la retención borra las más antiguas: se confía en el primer eslabón que queda
            if e.prev_hash != prev:
                return {"ok": False, "checked": count, "bad_id": e.id,
                        "reason": "falta una o más filas justo antes (borradas)"}
            if _hash(prev, _fields(e)) != e.hash:
                return {"ok": False, "checked": count, "bad_id": e.id, "reason": "contenido modificado"}
            prev, count = e.hash, count + 1
        return {"ok": True, "checked": count, "first_id": first}
    finally:
        db.close()


def purge(days: int):
    """Retención: borra las entradas con más de `days` días."""
    if days <= 0:
        return 0
    db = SessionLocal()
    try:
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
        old = list(db.scalars(select(AuditLog).where(AuditLog.created_at < cutoff)))
        for e in old:
            db.delete(e)
        db.commit()
        return len(old)
    finally:
        db.close()

