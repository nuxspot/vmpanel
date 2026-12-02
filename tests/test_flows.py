"""Flujos completos por la API: panel -> cola de tareas -> agente simulado (en el mismo proceso)."""
import pytest

from conftest import wait_for


def tasks_of(c, vid, action):
    return [t for t in c.get(f"/api/vms/{vid}/tasks").json() if t["action"] == action]


def test_login_and_permissions(panel, admin, client):
    from fastapi.testclient import TestClient
    anon = TestClient(panel, base_url="http://panel")
    assert anon.get("/api/vms").status_code == 401
    bad = anon.post("/api/auth/login", json={"email": "admin@pruebas.test", "password": "incorrecta"})
    assert bad.status_code in (400, 401)
    assert client.get("/api/admin/nodes").status_code == 403  # un cliente no es admin
    assert admin.get("/api/admin/nodes").status_code == 200


def test_create_vm_and_power_actions(admin, client, vm):
    vid = vm["id"]
    assert vm["status"] == "running" and vm["ips"] and vm["virt"] == "kvm"
    assert tasks_of(admin, vid, "create")[0]["status"] == "done"
    assert client.get(f"/api/vms/{vid}").status_code == 200  # el dueño la ve
    client.post(f"/api/vms/{vid}/action", json={"action": "stop"})
    wait_for(lambda: client.get(f"/api/vms/{vid}?sync=true").json()["status"] == "stopped")
    client.post(f"/api/vms/{vid}/action", json={"action": "start"})
    wait_for(lambda: client.get(f"/api/vms/{vid}?sync=true").json()["status"] == "running")


def test_other_clients_cannot_see_a_vm(panel, admin, vm):
    from app.db import SessionLocal
    from app.models import User
    from app.security import hash_password
    from conftest import _login
    db = SessionLocal()
    if not db.query(User).filter_by(email="otro@pruebas.test").first():
        db.add(User(email="otro@pruebas.test", password_hash=hash_password("otro-clave-1234"), max_vms=1))
        db.commit()
    db.close()
    other = _login(panel, "otro@pruebas.test", "otro-clave-1234")
    assert other.get(f"/api/vms/{vm['id']}").status_code == 404
    assert other.post(f"/api/vms/{vm['id']}/action", json={"action": "stop"}).status_code == 404


def test_root_password_never_stored(panel, admin, vm):
    from app.db import SessionLocal
    from app.models import Task
    db = SessionLocal()
    t = db.query(Task).filter_by(vm_id=vm["id"], kind="create").first()
    assert t.status == "done" and t.secrets == ""  # el secreto se borra al usarlo
    db.close()


def test_snapshots(client, vm):
    vid = vm["id"]
    assert client.post(f"/api/vms/{vid}/snapshots", json={"description": "antes"}).status_code == 200
    wait_for(lambda: [s["status"] for s in client.get(f"/api/vms/{vid}/snapshots").json()["items"]] == ["ready"])
    sid = client.get(f"/api/vms/{vid}/snapshots").json()["items"][0]["id"]
    client.post(f"/api/vms/{vid}/snapshots/{sid}/revert")
    wait_for(lambda: tasks_of(client, vid, "snapshot-revert") and tasks_of(client, vid, "snapshot-revert")[0]["status"] == "done")
    client.delete(f"/api/vms/{vid}/snapshots/{sid}")
    wait_for(lambda: not client.get(f"/api/vms/{vid}/snapshots").json()["items"])


def test_incremental_backup_restore_and_download(client, vm):
    vid = vm["id"]
    ids = []
    for _ in range(2):
        before = {b["id"] for b in client.get(f"/api/vms/{vid}/backups").json()["items"]}
        assert client.post(f"/api/vms/{vid}/backups").status_code == 200
        b = wait_for(lambda: next((x for x in client.get(f"/api/vms/{vid}/backups").json()["items"]
                                   if x["id"] not in before and x["status"] in ("ready", "failed")), None))
        assert b["status"] == "ready" and b["format"] == "incremental"
        ids.append(b)
    assert ids[1]["new_bytes"] < ids[1]["size_bytes"]  # el segundo solo guardó lo nuevo
    client.post(f"/api/vms/{vid}/backups/{ids[0]['id']}/restore")
    wait_for(lambda: client.get(f"/api/vms/{vid}").json()["status"] == "running"
             and tasks_of(client, vid, "backup-restore") and tasks_of(client, vid, "backup-restore")[0]["status"] == "done")
    client.post(f"/api/vms/{vid}/backups/{ids[1]['id']}/download")
    wait_for(lambda: next(x for x in client.get(f"/api/vms/{vid}/backups").json()["items"]
                          if x["id"] == ids[1]["id"])["download"]["state"] == "ready")
    r = client.get(f"/api/vms/{vid}/backups/{ids[1]['id']}/download")
    assert r.status_code == 200 and r.headers["content-disposition"].endswith('.qcow2"') and len(r.content) > 0
    part = client.get(f"/api/vms/{vid}/backups/{ids[1]['id']}/download", headers={"Range": "bytes=10-"})
    assert part.status_code == 206 and part.content == r.content[10:]


def test_resize(admin, vm, infra):
    vid = vm["id"]
    admin.post(f"/api/admin/vms/{vid}/resize", json={"plan_id": infra["big"]["id"]})
    wait_for(lambda: admin.get(f"/api/vms/{vid}").json()["plan"] == "M" and admin.get(f"/api/vms/{vid}").json()["status"] == "running")
    v = admin.get(f"/api/vms/{vid}").json()
    assert (v["vcpus"], v["ram_mb"], v["disk_gb"]) == (2, 2048, 40)


def test_extra_ips_and_rdns(admin, client, vm):
    vid = vm["id"]
    v = admin.post(f"/api/admin/vms/{vid}/ips", json={"family": 4}).json()
    extra = [i for i in v["ip_list"] if not i["primary"]]
    assert len(extra) == 1 and v["ips_pending"]
    admin.post(f"/api/admin/vms/{vid}/apply-network")
    wait_for(lambda: not admin.get(f"/api/vms/{vid}").json()["ips_pending"] and admin.get(f"/api/vms/{vid}").json()["status"] == "running")
    ips = client.get(f"/api/vms/{vid}/ips").json()
    assert ips["can_edit_rdns"] and ips["items"][0]["rdns"] == vm["hostname"]  # PTR por defecto: el nombre
    ip_id = extra[0]["id"]
    assert client.put(f"/api/vms/{vid}/ips/{ip_id}/rdns", json={"rdns": "no válido"}).status_code == 400
    r = client.put(f"/api/vms/{vid}/ips/{ip_id}/rdns", json={"rdns": "Mail.Example.com"})
    assert r.status_code == 200 and r.json()["rdns"] == "mail.example.com" and r.json()["rdns_status"] == "manual"
    csv = admin.get("/api/admin/rdns.csv").text
    assert f"{extra[0]['address']},mail.example.com" in csv
    admin.delete(f"/api/admin/vms/{vid}/ips/{ip_id}")
    assert extra[0]["address"] not in admin.get(f"/api/vms/{vid}").json()["ips"]


def test_billing_day_and_exemption(admin, vm):
    vid = vm["id"]
    r = admin.put(f"/api/admin/vms/{vid}/billing-day", json={"billing_day": 15})
    assert r.status_code == 200 and r.json()["billing_day"] == 15 and r.json()["period_start"].endswith("-15")
    assert admin.put(f"/api/admin/vms/{vid}/billing-day", json={"billing_day": 32}).status_code == 422
    r = admin.post(f"/api/admin/vms/{vid}/traffic/exempt?exempt=true")
    assert r.json()["exempt"] is True


def test_settings_accept_empty_fields(admin):
    """El formulario manda los campos vacíos como null: antes daba 422 y no se podía guardar nada."""
    s = {k: v for k, v in admin.get("/api/admin/settings").json().items() if k != "events" and not k.startswith("has_")}
    s.update(smtp_host=None, panel_url=None, rescue_template=None, backup_format="full")
    r = admin.put("/api/admin/settings", json=s)
    assert r.status_code == 200, r.text
    assert r.json()["backup_format"] == "full"
    admin.put("/api/admin/settings", json={**s, "backup_format": "incremental"})


def test_container_rules(admin, infra):
    bad = admin.post("/api/admin/templates", json={"name": "X", "filename": "images:ubuntu/24.04", "virt": "kvm"})
    assert bad.status_code == 422  # una plantilla KVM es un archivo, no una imagen de Incus
    ct = admin.post("/api/admin/templates", json={"name": "Ubuntu CT", "filename": "images:ubuntu/24.04/cloud", "virt": "lxc"})
    assert ct.status_code == 200
    me = admin.get("/api/me").json()
    r = admin.post("/api/admin/vms", json={"hostname": "ct.example.com", "user_id": me["id"], "plan_id": infra["plan"]["id"],
                                           "template_id": ct.json()["id"], "node_id": infra["node"]["id"]})
    assert r.status_code == 409 and "LXC" in r.json()["detail"]  # el agente simulado no tiene Incus


def test_stats_history_endpoint(client, vm):
    r = client.get(f"/api/vms/{vm['id']}/stats/history?range=24h")
    assert r.status_code == 200 and r.json()["step"] == 300
    assert client.get(f"/api/vms/{vm['id']}/stats/history?range=2y").status_code == 400


def test_delete_vm_releases_everything(admin, vm):
    vid = vm["id"]
    ips = vm["ips"]
    admin.delete(f"/api/admin/vms/{vid}")
    wait_for(lambda: admin.get(f"/api/vms/{vid}").status_code == 404)
    pools = admin.get("/api/admin/ippools").json()
    assert all(p["used"] >= 0 for p in pools)
    from app.db import SessionLocal
    from app.models import IPAddress
    db = SessionLocal()
    assert all(db.query(IPAddress).filter_by(address=a).one().vm_id is None for a in ips)
    db.close()


def test_audit_chain_is_intact(admin):
    from app import audit
    assert audit.verify().get("ok", True) is True


@pytest.mark.parametrize("path", ["/api/admin/overview", "/api/admin/traffic", "/api/admin/backups", "/api/admin/tasks",
                                  "/api/admin/audit"])
def test_admin_pages_load(admin, infra, path):
    assert admin.get(path).status_code == 200
