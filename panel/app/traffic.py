"""Contador de tráfico mensual: recoge los totales de los agentes, los guarda por día
y aplica la acción del plan (limitar velocidad o suspender) al superar el límite.

Cada VM tiene su ciclo de facturación (vm.billing_day): el tráfico se cuenta desde ese día de un mes hasta el
mismo día del siguiente (si el mes no tiene ese día, el último del mes: el 31 cae el 28/29 de febrero)."""
import calendar
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select

from . import agent_client, audit, config, notify
from .db import SessionLocal
from .models import VM, Node, Task, TrafficDaily

log = logging.getLogger("vmpanel.traffic")
BUSY = ("creating", "reinstalling", "deleting", "restoring", "resizing", "migrating", "rescuing")
GB = 1024 ** 3


def today() -> date:
    return datetime.now(timezone.utc).date()


def month_start(d: date | None = None) -> date:
    return (d or today()).replace(day=1)


def next_month(d: date) -> date:
    return d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)


def month_key(d: date | None = None) -> str:
    return (d or today()).strftime("%Y-%m")


def anchor(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def prev_month(d: date) -> date:
    return d.replace(year=d.year - 1, month=12, day=1) if d.month == 1 else d.replace(month=d.month - 1, day=1)


def period(billing_day: int | None, d: date | None = None) -> tuple[date, date]:
    """(inicio, fin) del ciclo que contiene el día d; fin es el inicio del siguiente (excluido)."""
    d, day = d or today(), max(1, min(31, billing_day or 1))
    start = anchor(d.year, d.month, day)
    if d < start:
        p = prev_month(d)
        start = anchor(p.year, p.month, day)
    n = next_month(start.replace(day=1))
    return start, anchor(n.year, n.month, day)


def vm_period(vm: VM, d: date | None = None) -> tuple[date, date]:
    return period(vm.billing_day, d)


def period_key(start: date) -> str:
    """Identifica un ciclo. Los que empiezan el día 1 conservan el formato de mes ("2026-11")."""
    return start.strftime("%Y-%m") if start.day == 1 else start.isoformat()


def is_exempt(vm: VM, start: date | None = None) -> bool:
    start = start or vm_period(vm)[0]
    key = period_key(start)
    return key in (vm.traffic_override_period, vm.traffic_override_month)


def set_exempt(vm: VM, exempt: bool):
    vm.traffic_override_period = period_key(vm_period(vm)[0]) if exempt else ""
    vm.traffic_override_month = ""


def range_usage(db, vm_ids, start: date, end: date) -> dict[int, tuple[int, int]]:
    rows = db.execute(select(TrafficDaily.vm_id, func.sum(TrafficDaily.in_bytes), func.sum(TrafficDaily.out_bytes))
                      .where(TrafficDaily.vm_id.in_(list(vm_ids)), TrafficDaily.day >= start, TrafficDaily.day < end)
                      .group_by(TrafficDaily.vm_id))
    return {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in rows}


def usage(db, vms) -> dict[int, tuple[int, int]]:
    """{vm_id: (in, out)} del ciclo actual de cada VM (una consulta por fecha de inicio distinta)."""
    groups: dict[tuple[date, date], list[int]] = {}
    for vm in vms:
        groups.setdefault(vm_period(vm), []).append(vm.id)
    out = {}
    for (start, end), ids in groups.items():
        out.update(range_usage(db, ids, start, end))
    return out


def counted(in_b: int, out_b: int) -> int:
    return out_b if config.TRAFFIC_COUNT == "out" else in_b + out_b


def limit_bytes(vm: VM) -> int:
    return vm.plan.bandwidth_gb * GB if vm.plan and vm.plan.bandwidth_gb else 0


def month_usage(db, vm_ids, start: date | None = None) -> dict[int, tuple[int, int]]:
    """{vm_id: (in, out)} del mes natural que empieza en `start` (por defecto el actual)."""
    start = start or month_start()
    return range_usage(db, vm_ids, start, next_month(start))


# ---------------- recogida ----------------
def collect(db):
    day = today()
    for node in db.scalars(select(Node).where(Node.enabled)):
        try:
            totals = agent_client.call(node, "GET", "/traffic", timeout=20)
        except agent_client.AgentError as e:
            log.warning("tráfico: %s", e)
            node_failed(db, node, str(e))
            continue
        node_ok(db, node)
        for vm in node.vms:
            t = totals.get(vm.uuid)
            if not t:
                continue
            # si el agente perdió su estado (totales menores que lo visto), se cuenta desde cero
            d_in = t["in"] - vm.traffic_in_seen if t["in"] >= vm.traffic_in_seen else t["in"]
            d_out = t["out"] - vm.traffic_out_seen if t["out"] >= vm.traffic_out_seen else t["out"]
            vm.traffic_in_seen, vm.traffic_out_seen = t["in"], t["out"]
            if d_in or d_out:
                row = db.scalar(select(TrafficDaily).where(TrafficDaily.vm_id == vm.id, TrafficDaily.day == day))
                if row is None:
                    row = TrafficDaily(vm_id=vm.id, day=day, in_bytes=0, out_bytes=0)
                    db.add(row)
                row.in_bytes += d_in
                row.out_bytes += d_out
        db.commit()


# ---------------- estado de los nodos ----------------
OFFLINE_AFTER = 2  # lecturas fallidas seguidas antes de avisar


def node_failed(db, node: Node, error: str):
    node.fail_count += 1
    if node.fail_count >= OFFLINE_AFTER and not node.offline_notified:
        node.offline_notified = True
        notify.notify_admins(db, "node_offline", f"Nodo {node.name} no responde",
                             f"El nodo {node.name} ({node.api_url}) no responde desde hace "
                             f"{node.fail_count} comprobaciones seguidas.\n\nÚltimo error: {error}\n\n"
                             f"Sus {len(node.vms)} servidores pueden estar afectados.", path="/#/admin/nodes")
    db.commit()


def node_ok(db, node: Node):
    if node.offline_notified:
        notify.notify_admins(db, "node_offline", f"Nodo {node.name} de nuevo en línea",
                             f"El nodo {node.name} vuelve a responder.", path="/#/admin/nodes")
    node.fail_count, node.offline_notified = 0, False
    db.commit()


# ---------------- límite ----------------
def _log(db, vm, action, message):
    db.add(Task(vm_id=vm.id, action=action, status="done", message=message))
    audit.record(f"sistema.{action}", via="sistema", target=f"VM {vm.hostname} (#{vm.id})", vm_id=vm.id, detail=message)


def enforce(db, only_vm: VM | None = None):
    vms = [only_vm] if only_vm else list(db.scalars(select(VM)))
    used_by = usage(db, vms)
    for vm in vms:
        if vm.status in BUSY:
            continue  # se reintenta en el siguiente ciclo
        limit = limit_bytes(vm)
        used = counted(*used_by.get(vm.id, (0, 0)))
        exempt = is_exempt(vm)
        over = bool(limit) and used >= limit and not exempt
        action = vm.plan.overage_action if vm.plan else "none"
        msg = f"{used / GB:.1f} GB de {limit / GB:.0f} GB" if limit else ""
        if limit and not exempt:
            warn_user(db, vm, used, limit, action)
        try:
            if over and action == "throttle" and not vm.throttled:
                agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/netspeed", {"mbps": vm.plan.throttle_mbps})
                vm.throttled = True
                _log(db, vm, "traffic-limit", f"velocidad reducida a {vm.plan.throttle_mbps} Mbit/s ({msg})")
            elif over and action == "suspend" and not vm.suspended:
                agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/stop")
                vm.suspended, vm.suspend_reason, vm.status = True, "traffic", "stopped"
                _log(db, vm, "traffic-suspend", f"suspendida por exceso de tráfico ({msg})")
            elif not over:
                if vm.throttled:  # ciclo nuevo, reseteo, más límite o exención
                    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/netspeed", {"mbps": vm.net_speed_mbps})
                    vm.throttled = False
                    _log(db, vm, "traffic-restore", "velocidad de red restaurada")
                if vm.suspended and vm.suspend_reason == "traffic":
                    agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/start")
                    vm.suspended, vm.suspend_reason, vm.status = False, "", "running"
                    _log(db, vm, "traffic-restore", "reactivada: tráfico dentro del límite")
        except agent_client.AgentError as e:
            log.warning("tráfico: no se pudo aplicar el límite a %s: %s", vm.hostname, e)
        db.commit()


def warn_user(db, vm: VM, used: int, limit: int, action: str):
    """Avisos al cliente al 80 % y al 100 % (una vez por ciclo y VM)."""
    pct = used / limit * 100
    start, end = vm_period(vm)
    month = period_key(start)
    until = end.strftime("%d/%m")
    detail = (f"{vm.hostname} ha usado {used / GB:.1f} GB de {limit / GB:.0f} GB en el periodo actual "
              f"({start.strftime('%d/%m')}–{(end - timedelta(days=1)).strftime('%d/%m')}, {pct:.0f} %).")
    consequence = {
        "throttle": f"la velocidad de red se reducirá a {vm.plan.throttle_mbps} Mbit/s hasta el {until}",
        "suspend": f"el servidor se suspenderá hasta el {until}",
        "none": "no se aplicará ninguna restricción",
    }.get(action, "")
    path = f"/#/vm/{vm.id}"
    if pct >= 100:
        applied = {"throttle": f"La velocidad de red se ha reducido a {vm.plan.throttle_mbps} Mbit/s hasta el {until}.",
                   "suspend": f"El servidor se ha suspendido hasta el {until}.",
                   "none": "Tu plan no aplica restricciones."}.get(action, "")
        notify.notify_user(db, vm.user, "traffic_100", f"Has superado el tráfico de {vm.hostname}",
                           f"{detail}\n\n{applied}", dedup=f"{vm.uuid}:{month}", path=path,
                           cc_admins=action == "suspend")
    elif pct >= 80:
        notify.notify_user(db, vm.user, "traffic_80", f"{vm.hostname} ha usado el {pct:.0f} % de su tráfico",
                           f"{detail}\n\nSi llega al 100 %, {consequence}.", dedup=f"{vm.uuid}:{month}", path=path)


def run_once():
    db = SessionLocal()
    try:
        collect(db)
        enforce(db)
    finally:
        db.close()


def loop():
    while True:
        try:
            run_once()
        except Exception:  # noqa: BLE001
            log.exception("error en el contador de tráfico")
        time.sleep(config.TRAFFIC_INTERVAL)


def start():
    threading.Thread(target=loop, daemon=True, name="traffic").start()
