"""Pruebas automáticas de VMPanel (pytest).

Panel y agente corren en el mismo proceso: el panel habla con el agente simulado (VMAGENT_DRIVER=mock) a través de
un TestClient en lugar de HTTP real, así que no hacen falta KVM, servidores ni puertos. Todo lo que se escribe va
a un directorio temporal.

    pip install -r panel/requirements.txt -r agent/requirements.txt pytest
    pytest -q
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="vmpanel-tests-")
AGENT_TOKEN = "token-de-pruebas-1234567890"

# antes de importar nada del panel o del agente: su configuración se lee al importar
os.environ.update({
    "VMAGENT_TOKEN": AGENT_TOKEN, "VMAGENT_DRIVER": "mock", "VMAGENT_LXC": "0", "VMAGENT_MOCK_SLOW": "0.05",
    "VMAGENT_MOCK_STATE": f"{TMP}/mock.json", "VMAGENT_STORAGE_DIR": f"{TMP}/disks", "VMAGENT_BACKUP_DIR": f"{TMP}/backups",
    "VMAGENT_ISO_DIR": f"{TMP}/isos", "VMAGENT_TEMPLATE_DIR": f"{TMP}/templates", "VMAGENT_TRAFFIC_FILE": f"{TMP}/traffic.json",
    "VMAGENT_ROUTED_STATE": f"{TMP}/routed.json", "VMAGENT_PKI_ROOT": f"{TMP}/pki", "VMAGENT_MOCK_TRAFFIC_MB": "0",
    "VMAGENT_CHUNK_KB": "64",
    "VMPANEL_DATABASE_URL": f"sqlite:///{TMP}/panel.db", "VMPANEL_SECRET_KEY": "clave-de-pruebas-de-32-caracteres-o-mas",
    "VMPANEL_COOKIE_SECURE": "false", "VMPANEL_TRAFFIC_INTERVAL": "0", "VMPANEL_STATS_INTERVAL": "0",
    "VMPANEL_BACKUP_SCHEDULER": "false", "VMPANEL_TASK_RETRY_DELAYS": "1,1",
})
for d in ("disks", "backups", "isos", "templates", "pki"):
    os.makedirs(f"{TMP}/{d}", exist_ok=True)
sys.path[:0] = [os.path.join(ROOT, "panel"), os.path.join(ROOT, "agent")]

import pytest  # noqa: E402


def wait_for(cond, timeout=20.0, step=0.05):
    """Espera a que cond() sea verdadera (las tareas del panel y los trabajos del agente van en hilos)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = cond()
        if r:
            return r
        time.sleep(step)
    raise AssertionError("no se cumplió a tiempo")


@pytest.fixture(scope="session")
def agent_app():
    from vmagent import main as agent_main
    return agent_main.app


@pytest.fixture(scope="session")
def panel(agent_app):
    """El panel, con su base de datos y un admin, hablando con el agente simulado dentro del proceso."""
    from fastapi.testclient import TestClient

    from app import agent_client
    from app.db import SessionLocal, migrate
    from app.models import User
    from app.security import hash_password

    agent = TestClient(agent_app, base_url="http://agente")  # sin «with»: no arranca sus bucles de fondo

    class Shared:  # agent_client usa «with _client(...) as c» y c.close(): el cliente compartido no se cierra
        def __init__(self, node):
            self.headers = {"Authorization": f"Bearer {node.api_token}"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        def request(self, method, path, **kw):
            return agent.request(method, path, headers=self.headers, **kw)

        def build_request(self, method, path, headers=None):
            return agent.build_request(method, path, headers={**self.headers, **(headers or {})})

        def send(self, req, stream=False):
            return agent.send(req, stream=stream)

    agent_client._client = lambda node, timeout=30.0: Shared(node)
    migrate()
    db = SessionLocal()
    if not db.query(User).filter_by(email="admin@pruebas.test").first():
        db.add(User(email="admin@pruebas.test", password_hash=hash_password("admin-clave-123"), is_admin=True, max_vms=100))
        db.add(User(email="cliente@pruebas.test", password_hash=hash_password("cliente-clave-123"), max_vms=10))
        db.commit()
    db.close()
    from app.main import app
    return app


def _login(app, email, password):
    from fastapi.testclient import TestClient
    c = TestClient(app, base_url="http://panel")
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture(scope="session")
def admin(panel):
    return _login(panel, "admin@pruebas.test", "admin-clave-123")


@pytest.fixture(scope="session")
def client(panel):
    return _login(panel, "cliente@pruebas.test", "cliente-clave-123")


@pytest.fixture(scope="session")
def infra(admin):
    """Nodo (el agente simulado), planes, plantillas y pools de IP."""
    n = admin.post("/api/admin/nodes", json={"name": "nodo1", "api_url": "http://agente", "api_token": AGENT_TOKEN})
    assert n.status_code == 200, n.text
    plan = admin.post("/api/admin/plans", json={"name": "S", "vcpus": 1, "ram_mb": 1024, "disk_gb": 20, "max_snapshots": 5,
                                                "max_backups": 5, "bandwidth_gb": 100}).json()
    big = admin.post("/api/admin/plans", json={"name": "M", "vcpus": 2, "ram_mb": 2048, "disk_gb": 40}).json()
    tpl = admin.post("/api/admin/templates", json={"name": "Ubuntu 24.04", "filename": "ubuntu-24.04.img"}).json()
    admin.post("/api/admin/ippools", json={"name": "Enrutado", "mode": "routed", "first_ip": "95.217.1.10", "last_ip": "95.217.1.60"})
    admin.post("/api/admin/ippools", json={"name": "V6", "mode": "routed", "family": 6, "first_ip": "2a01:4f8::10",
                                           "last_ip": "2a01:4f8::30"})
    return {"node": n.json(), "plan": plan, "big": big, "tpl": tpl}


@pytest.fixture()
def vm(admin, client, infra):
    """Un servidor recién creado (del cliente), encendido."""
    me = client.get("/api/me").json()
    r = admin.post("/api/admin/vms", json={"hostname": f"vm{time.monotonic_ns() % 10**8}.example.com", "user_id": me["id"],
                                           "plan_id": infra["plan"]["id"], "template_id": infra["tpl"]["id"]})
    assert r.status_code == 200, r.text
    vid = r.json()["vm"]["id"]
    wait_for(lambda: admin.get(f"/api/vms/{vid}").json()["status"] == "running")
    return admin.get(f"/api/vms/{vid}").json()
