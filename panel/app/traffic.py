"""Contador de tráfico mensual: recoge los totales de los agentes, los guarda por día
y aplica la acción del plan (limitar velocidad o suspender) al superar el límite."""
import logging
import threading
import time
from datetime import date, datetime, timezone

from sqlalchemy import func, select

from . import agent_client, config
from .db import SessionLocal
from .models import VM, Node, Task, TrafficDaily

log = logging.getLogger("vmpanel.traffic")
BUSY = ("creating", "reinstalling", "deleting", "restoring")
GB = 1024 ** 3


def today() -> date:
    return datetime.now(timezone.utc).date()


def month_start(d: date | None = None) -> date:
    return (d or today()).replace(day=1)


def next_month(d: date) -> date:
    return d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)


def month_key(d: date | None = None) -> str:
    return (d or today()).strftime("%Y-%m")


def counted(in_b: int, out_b: int) -> int:
    return out_b if config.TRAFFIC_COUNT == "out" else in_b + out_b


def limit_bytes(vm: VM) -> int:
    return vm.plan.bandwidth_gb * GB if vm.plan and vm.plan.bandwidth_gb else 0


def month_usage(db, vm_ids, start: date | None = None) -> dict[int, tuple[int, int]]:
    """{vm_id: (in, out)} del mes que empieza en `start` (por defecto el actual)."""
    start = start or month_start()
    rows = db.execute(select(TrafficDaily.vm_id, func.sum(TrafficDaily.in_bytes), func.sum(TrafficDaily.out_bytes))
                      .where(TrafficDaily.vm_id.in_(list(vm_ids)), TrafficDaily.day >= start,
                             TrafficDaily.day < next_month(start))
                      .group_by(TrafficDaily.vm_id))
    return {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in rows}


# ---------------- recogida ----------------
def collect(db):
    day = today()
    for node in db.scalars(select(Node)):
        if not node.vms:
            continue
        try:
            totals = agent_client.call(node, "GET", "/traffic", timeout=20)
        except agent_client.AgentError as e:
            log.warning("tráfico: %s", e)
            continue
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


# ---------------- límite ----------------
def _log(db, vm, action, message):
    db.add(Task(vm_id=vm.id, action=action, status="done", message=message))


def enforce(db, only_vm: VM | None = None):
    vms = [only_vm] if only_vm else list(db.scalars(select(VM)))
    usage = month_usage(db, [v.id for v in vms])
    for vm in vms:
        if vm.status in BUSY:
            continue  # se reintenta en el siguiente ciclo
        limit = limit_bytes(vm)
        used = counted(*usage.get(vm.id, (0, 0)))
        exempt = vm.traffic_override_month == month_key()
        over = bool(limit) and used >= limit and not exempt
        action = vm.plan.overage_action if vm.plan else "none"
        msg = f"{used / GB:.1f} GB de {limit / GB:.0f} GB" if limit else ""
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
                if vm.throttled:  # mes nuevo, reseteo, más límite o exención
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
