"""Lógica del panel sin peticiones HTTP: ciclos de tráfico, gráficas, rDNS, secretos de las tareas, TOTP, CA."""
import shutil
from datetime import date, timedelta

import pytest


@pytest.mark.parametrize("day,today,start,end", [
    (1, date(2026, 11, 30), date(2026, 11, 1), date(2026, 12, 1)),
    (15, date(2026, 11, 3), date(2026, 10, 15), date(2026, 11, 15)),
    (31, date(2026, 2, 27), date(2026, 1, 31), date(2026, 2, 28)),   # febrero no tiene 31: el último del mes
    (31, date(2026, 3, 30), date(2026, 2, 28), date(2026, 3, 31)),
    (29, date(2028, 2, 29), date(2028, 2, 29), date(2028, 3, 29)),   # bisiesto
    (15, date(2026, 12, 20), date(2026, 12, 15), date(2027, 1, 15)),  # cambio de año
])
def test_billing_period(panel, day, today, start, end):
    from app import traffic
    assert traffic.period(day, today) == (start, end)


def test_billing_periods_are_contiguous(panel):
    from app import traffic
    for day in (1, 15, 28, 29, 30, 31):
        d = date(2026, 1, 1)
        s, e = traffic.period(day, d)
        for _ in range(14):  # 14 ciclos seguidos sin huecos ni solapes
            s2, e2 = traffic.period(day, e)
            assert s2 == e and e2 > s2
            s, e = s2, e2


def test_stats_rates(panel):
    from app import stats
    prev = {"cpu_ns": 0, "rd_bytes": 0, "wr_bytes": 0, "rx_bytes": 0, "tx_bytes": 0}
    cur = {"cpu_ns": 60e9, "vcpus": 2, "mem_used_mb": 900, "mem_total_mb": 2048, "rd_bytes": 6e6, "wr_bytes": 0,
           "rx_bytes": 1.2e8, "tx_bytes": 6e5}
    r = stats.rates(prev, cur, 60)
    assert r["cpu"] == 50.0 and r["disk_r"] == 100000 and r["net_rx"] == 2000000
    assert stats.rates(cur, prev, 60) is None  # contadores que bajan (reinicio): no hay valores negativos


def test_stats_rollup_and_history(panel):
    from app import stats
    from app.db import SessionLocal
    from app.models import VMStat, VMStatHourly
    db = SessionLocal()
    now = stats.utcnow()
    for m in range(3 * 60):
        ts = now - timedelta(minutes=m)
        db.add(VMStat(vm_id=999001, ts=ts, cpu=float(ts.hour), mem_mb=1000, mem_total_mb=2048, disk_r=1, disk_w=1,
                      net_rx=100, net_tx=10))
    db.commit()
    assert stats.rollup(db) >= 2
    assert stats.rollup(db) == 0  # sin duplicados
    h = stats.history(db, 999001, "1h")
    assert h["step"] == 60 and 55 <= len(h["points"]) <= 61
    long = stats.history(db, 999001, "7d")
    assert long["step"] == 3600 and long["points"] and long["summary"]["cpu"]["max"] is not None
    stats.forget(db, 999001)
    db.commit()
    assert db.query(VMStat).filter_by(vm_id=999001).count() == 0
    assert db.query(VMStatHourly).filter_by(vm_id=999001).count() == 0
    db.close()


def test_rdns_helpers(panel):
    from app import rdns
    assert rdns.ptr_name("95.217.1.50") == "50.1.217.95.in-addr.arpa."
    zones = [{"id": "z1", "name": "217.95.in-addr.arpa."}, {"id": "z2", "name": "1.217.95.in-addr.arpa."}]
    assert rdns.find_zone(zones, "50.1.217.95.in-addr.arpa.")["id"] == "z2"  # la más específica
    assert rdns.find_zone(zones, "1.1.1.1.in-addr.arpa.") is None
    assert rdns.valid_name("Mail.Example.COM.") == "mail.example.com"
    assert rdns.valid_name("") == ""
    for bad in ("no valido", "sin-punto", "a..b.com"):
        with pytest.raises(ValueError):
            rdns.valid_name(bad)


def test_task_secrets_are_sealed(panel):
    from app import tasks
    blob = tasks.seal({"password": "Secreta-123"})
    assert "Secreta" not in blob
    assert tasks.unseal(blob) == {"password": "Secreta-123"}
    tampered = blob[:-4] + ("AAAA" if not blob.endswith("AAAA") else "BBBB")
    with pytest.raises(tasks.TaskError):
        tasks.unseal(tampered)


def test_totp_rfc6238(panel):
    import base64
    from app import totp
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp.code_at(secret, 59 // 30, digits=8) == "94287082"  # vector de la RFC 6238
    code = totp.code_at(secret, 1000)
    assert totp.verify(secret, code, now=1000 * 30 + 5) == 1000
    assert totp.verify(secret, code, last_step=1000, now=1000 * 30 + 5) is None  # no se reutiliza


@pytest.mark.skipif(not shutil.which("openssl"), reason="sin openssl")
def test_migration_ca_signs_only_expected_names(panel):
    from app import livemig as P
    from app.db import SessionLocal
    from vmagent import livemig as A
    db = SessionLocal()
    cert = P.sign(db, A.csr("vmpanel-node-1"), "vmpanel-node-1", ["10.0.0.11"])
    assert "BEGIN CERTIFICATE" in cert
    with pytest.raises(P.PkiError):
        P.sign(db, A.csr("vmpanel-node-2"), "vmpanel-node-1", ["10.0.0.11"])  # nombre distinto al esperado
    ca, _ = P.ensure_ca(db)
    st = A.install(ca, cert, [])
    assert st["configured"] and st["addresses"] == ["10.0.0.11"]
    from app.models import Setting
    assert "PRIVATE KEY" not in db.get(Setting, P.CA_KEY).value  # la clave de la CA, cifrada
    db.close()
