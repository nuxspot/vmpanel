"""Histórico de rendimiento de las VMs (para las gráficas).

Cada VMPANEL_STATS_INTERVAL segundos (60 por defecto) el panel pide a cada nodo los contadores acumulados de sus
VMs encendidas (una sola llamada por nodo) y guarda la tasa desde la lectura anterior: un punto por VM y minuto.
Como un RRD:
  - los puntos de cada minuto se guardan VMPANEL_STATS_RAW_HOURS horas (48);
  - cada hora se resumen (media y máximo) y esos resúmenes se guardan VMPANEL_STATS_DAYS días (400).
Una VM apagada no tiene puntos: en la gráfica aparece como un hueco.
"""
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from . import agent_client
from .db import SessionLocal
from .models import VM, Node, Setting, VMStat, VMStatHourly

log = logging.getLogger("vmpanel.stats")
INTERVAL = int(os.environ.get("VMPANEL_STATS_INTERVAL", "60"))
RAW_HOURS = int(os.environ.get("VMPANEL_STATS_RAW_HOURS", "48"))
KEEP_DAYS = int(os.environ.get("VMPANEL_STATS_DAYS", "400"))
ROLLED = "stats_rolled_until"  # Setting: hasta qué hora (UTC) están hechos los resúmenes

_prev: dict[tuple[int, str], tuple[float, dict]] = {}  # (nodo, uuid) -> (instante, contadores)
_lock = threading.Lock()


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # la base de datos guarda UTC sin zona


def rates(prev: dict, cur: dict, dt: float) -> dict | None:
    """Tasas entre dos lecturas. None si los contadores bajaron (VM reiniciada o migrada: se empieza de nuevo)."""
    keys = ("cpu_ns", "rd_bytes", "wr_bytes", "rx_bytes", "tx_bytes")
    if dt <= 0 or any(cur.get(k, 0) < prev.get(k, 0) for k in keys):
        return None
    d = {k: cur.get(k, 0) - prev.get(k, 0) for k in keys}
    vcpus = max(1, cur.get("vcpus") or 1)
    return {"cpu": round(min(100.0, d["cpu_ns"] / (dt * 1e9 * vcpus) * 100), 2),
            "mem_mb": cur.get("mem_used_mb", 0), "mem_total_mb": cur.get("mem_total_mb", 0),
            "disk_r": int(d["rd_bytes"] / dt), "disk_w": int(d["wr_bytes"] / dt),
            "net_rx": int(d["rx_bytes"] / dt), "net_tx": int(d["tx_bytes"] / dt)}


def collect(db) -> int:
    """Una ronda: lee todos los nodos y guarda un punto por VM. Devuelve cuántos puntos guardó."""
    saved = 0
    now_ts = utcnow()
    for node in db.scalars(select(Node).where(Node.enabled)):
        try:
            data = agent_client.call(node, "GET", "/stats", timeout=20)
        except agent_client.AgentError as e:
            log.debug("estadísticas de %s: %s", node.name, e)
            continue
        t = time.monotonic()
        by_uuid = {vm.uuid: vm for vm in node.vms}
        with _lock:
            for uuid, cur in data.items():
                vm = by_uuid.get(uuid)
                key = (node.id, uuid)
                prev = _prev.get(key)
                _prev[key] = (t, cur)
                if vm is None or prev is None:
                    continue
                r = rates(prev[1], cur, t - prev[0])
                if r is not None:
                    db.add(VMStat(vm_id=vm.id, ts=now_ts, **r))
                    saved += 1
            for key in [k for k in _prev if k[0] == node.id and k[1] not in data]:
                _prev.pop(key, None)  # apagada: al volver se empieza de cero
    db.commit()
    return saved


# ---------------- resúmenes por hora y limpieza ----------------
def _get(db, key):
    row = db.get(Setting, key)
    return row.value if row else ""


def rollup(db, until: datetime | None = None) -> int:
    """Resume en vm_stats_hourly las horas completas que falten. Devuelve cuántas filas creó."""
    end = (until or utcnow()).replace(minute=0, second=0, microsecond=0)  # solo horas ya cerradas
    done = _get(db, ROLLED)
    if done:
        start = datetime.fromisoformat(done)
    else:
        first = db.scalar(select(func.min(VMStat.ts)))
        if first is None:
            return 0
        start = first.replace(minute=0, second=0, microsecond=0)
    created = 0
    hour = start
    while hour < end:
        nxt = hour + timedelta(hours=1)
        rows = db.execute(
            select(VMStat.vm_id, func.count(), func.avg(VMStat.cpu), func.max(VMStat.cpu), func.avg(VMStat.mem_mb),
                   func.max(VMStat.mem_mb), func.max(VMStat.mem_total_mb), func.avg(VMStat.disk_r), func.max(VMStat.disk_r),
                   func.avg(VMStat.disk_w), func.max(VMStat.disk_w), func.avg(VMStat.net_rx), func.max(VMStat.net_rx),
                   func.avg(VMStat.net_tx), func.max(VMStat.net_tx))
            .where(VMStat.ts >= hour, VMStat.ts < nxt).group_by(VMStat.vm_id)).all()
        existing = {v for (v,) in db.execute(select(VMStatHourly.vm_id).where(VMStatHourly.hour == hour))}
        for r in rows:
            if r[0] in existing:
                continue
            db.add(VMStatHourly(vm_id=r[0], hour=hour, samples=r[1], cpu=round(r[2], 2), cpu_max=r[3],
                                mem_mb=int(r[4]), mem_max_mb=r[5], mem_total_mb=r[6] or 0,
                                disk_r=int(r[7]), disk_r_max=r[8], disk_w=int(r[9]), disk_w_max=r[10],
                                net_rx=int(r[11]), net_rx_max=r[12], net_tx=int(r[13]), net_tx_max=r[14]))
            created += 1
        row = db.get(Setting, ROLLED)
        if row is None:
            db.add(Setting(key=ROLLED, value=nxt.isoformat()))
        else:
            row.value = nxt.isoformat()
        db.commit()
        hour = nxt
    return created


def prune(db):
    now = utcnow()
    db.execute(delete(VMStat).where(VMStat.ts < now - timedelta(hours=RAW_HOURS)))
    db.execute(delete(VMStatHourly).where(VMStatHourly.hour < now - timedelta(days=KEEP_DAYS)))
    alive = select(VM.id)
    db.execute(delete(VMStat).where(VMStat.vm_id.not_in(alive)))  # de VMs que ya no existen
    db.execute(delete(VMStatHourly).where(VMStatHourly.vm_id.not_in(alive)))
    db.commit()


def forget(db, vm_id: int):
    db.execute(delete(VMStat).where(VMStat.vm_id == vm_id))
    db.execute(delete(VMStatHourly).where(VMStatHourly.vm_id == vm_id))


# ---------------- consulta para las gráficas ----------------
RANGES = {"1h": (3600, "raw"), "6h": (6 * 3600, "raw"), "24h": (86400, "raw"), "7d": (7 * 86400, "hourly"),
          "30d": (30 * 86400, "hourly"), "1y": (365 * 86400, "hourly")}
MAX_POINTS = 400
NICE_STEPS = (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800)
FIELDS = ("cpu", "mem_mb", "disk_r", "disk_w", "net_rx", "net_tx")


def history(db, vm_id: int, rng: str) -> dict:
    seconds, source = RANGES[rng]
    now = utcnow()
    since = now - timedelta(seconds=seconds)
    if source == "raw":
        rows = db.scalars(select(VMStat).where(VMStat.vm_id == vm_id, VMStat.ts >= since).order_by(VMStat.ts)).all()
        base = INTERVAL
        pts = [(r.ts, {f: getattr(r, f) for f in FIELDS}, {f: getattr(r, f) for f in FIELDS}, r.mem_total_mb) for r in rows]
    else:
        rows = db.scalars(select(VMStatHourly).where(VMStatHourly.vm_id == vm_id, VMStatHourly.hour >= since)
                          .order_by(VMStatHourly.hour)).all()
        base = 3600
        maxes = {"cpu": "cpu_max", "mem_mb": "mem_max_mb", "disk_r": "disk_r_max", "disk_w": "disk_w_max",
                 "net_rx": "net_rx_max", "net_tx": "net_tx_max"}
        pts = [(r.hour, {f: getattr(r, f) for f in FIELDS}, {f: getattr(r, maxes[f]) for f in FIELDS}, r.mem_total_mb)
               for r in rows]
        # las horas aún sin resumir (la actual y las de los últimos minutos) salen de los puntos por minuto
        done = _get(db, ROLLED)
        cut = max(datetime.fromisoformat(done) if done else since, since)
        recent = db.scalars(select(VMStat).where(VMStat.vm_id == vm_id, VMStat.ts >= cut).order_by(VMStat.ts)).all()
        pts += [(r.ts, {f: getattr(r, f) for f in FIELDS}, {f: getattr(r, f) for f in FIELDS}, r.mem_total_mb) for r in recent]
    # paso «redondo» (5 min, 1 h, 1 día...) para no pasar de MAX_POINTS puntos
    step = next(x for x in NICE_STEPS if x >= base and x * MAX_POINTS >= seconds)
    buckets: dict[int, list] = {}
    for ts, avg, mx, total in pts:
        k = int(ts.replace(tzinfo=timezone.utc).timestamp()) // step * step
        buckets.setdefault(k, []).append((avg, mx, total))
    points = []
    for k in sorted(buckets):
        b = buckets[k]
        p = {"t": k}
        for f in FIELDS:
            p[f] = round(sum(x[0][f] for x in b) / len(b), 2)
            p[f + "_max"] = max(x[1][f] for x in b)
        points.append(p)
    summary = {}
    for f in FIELDS:
        vals = [p[f] for p in points]
        summary[f] = {"avg": round(sum(vals) / len(vals), 2) if vals else None,
                      "max": max((p[f + "_max"] for p in points), default=None),
                      "last": vals[-1] if vals else None}
    mem_total = max((x[3] for x in pts), default=0)
    return {"range": rng, "step": step, "from": int(since.replace(tzinfo=timezone.utc).timestamp()),
            "to": int(now.replace(tzinfo=timezone.utc).timestamp()), "mem_total_mb": mem_total,
            "points": points, "summary": summary}


# ---------------- bucle ----------------
def loop():
    last_hourly = 0.0
    while True:
        started = time.monotonic()
        db = SessionLocal()
        try:
            collect(db)
            if time.monotonic() - last_hourly > 600:  # resúmenes y limpieza cada 10 minutos
                rollup(db)
                prune(db)
                last_hourly = time.monotonic()
        except Exception:  # noqa: BLE001
            log.exception("error recogiendo estadísticas")
            db.rollback()
        finally:
            db.close()
        time.sleep(max(1.0, INTERVAL - (time.monotonic() - started)))


def start():
    if INTERVAL > 0:
        threading.Thread(target=loop, daemon=True, name="stats").start()
