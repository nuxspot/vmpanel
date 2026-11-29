import asyncio
import ipaddress
import logging
import os
import secrets
import uuid as uuidlib

import websockets
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import agent_client, config, tasks
from .db import Base, SessionLocal, engine, get_db
from .models import VM, IPAddress, IPPool, Node, OSTemplate, Plan, Task, User
from .schemas import (ChangePassword, IPPoolIn, Login, NodeIn, PlanIn, TemplateIn, UserIn,
                      VMAction, VMCreate, VMHostname, VMReinstall)
from .security import (COOKIE, admin_user, current_user, hash_password, make_session,
                       user_from_token, verify_password)

logging.basicConfig(level=logging.INFO)
Base.metadata.create_all(engine)
app = FastAPI(title="VMPanel", docs_url="/api/docs", redoc_url=None)


def recover_interrupted():
    """Las tareas corren en hilos: si el panel se reinició a mitad, márcalas como fallidas."""
    db = SessionLocal()
    try:
        for t in db.scalars(select(Task).where(Task.status.in_(("pending", "running")))):
            t.status, t.message = "failed", "interrumpida por reinicio del panel"
        for vm in db.scalars(select(VM).where(VM.status.in_(BUSY))):
            vm.status = "error"
        db.commit()
    finally:
        db.close()
STATIC = os.path.join(os.path.dirname(__file__), "static")
BUSY = ("creating", "reinstalling", "deleting")
recover_interrupted()


# ================= serialización =================
def vm_out(vm: VM, admin=False):
    d = {"id": vm.id, "uuid": vm.uuid, "hostname": vm.hostname, "status": vm.status,
         "suspended": vm.suspended, "vcpus": vm.vcpus, "ram_mb": vm.ram_mb, "disk_gb": vm.disk_gb,
         "net_speed_mbps": vm.net_speed_mbps, "ips": [i.address for i in vm.ips],
         "plan": vm.plan.name if vm.plan else None, "os": vm.template.name if vm.template else None,
         "template_id": vm.template_id, "created_at": vm.created_at.isoformat(),
         "gateway": vm.ips[0].pool.gateway if vm.ips else None}
    if admin:
        d.update(node=vm.node.name, node_id=vm.node_id, user=vm.user.email, user_id=vm.user_id, mac=vm.mac)
    return d


def task_out(t: Task):
    return {"id": t.id, "vm_id": t.vm_id, "action": t.action, "status": t.status, "message": t.message,
            "created_at": t.created_at.isoformat(), "updated_at": t.updated_at.isoformat()}


def row(obj, *fields):
    return {f: getattr(obj, f) for f in fields}


NODE_F = ("id", "name", "api_url", "bridge", "tls_cert", "enabled", "cpu_limit", "ram_limit_mb", "disk_limit_gb")
PLAN_F = ("id", "name", "vcpus", "ram_mb", "disk_gb", "net_speed_mbps", "cpu_percent", "bandwidth_gb")
TPL_F = ("id", "name", "filename", "enabled")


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
@app.post("/api/auth/login")
def login(body: Login, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == body.email.lower().strip()))
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "credenciales incorrectas")
    response.set_cookie(COOKIE, make_session(user), httponly=True, samesite="strict",
                        secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    return {"ok": True}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "is_admin": user.is_admin}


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


def ensure_operable(vm: VM, user: User):
    if vm.status in BUSY:
        raise HTTPException(409, f"la VM está ocupada ({vm.status})")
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
    tpl = db.get(OSTemplate, body.template_id)
    if not tpl or not tpl.enabled:
        raise HTTPException(400, "plantilla no disponible")
    password = body.password or secrets.token_urlsafe(12)
    vm.template_id, vm.status = tpl.id, "reinstalling"
    db.commit()
    t = new_task(db, vm, user, "reinstall")
    tasks.start(t.id, vm.id, tasks.do_reinstall(password, body.ssh_key))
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


@app.get("/api/templates")
def public_templates(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [row(t, "id", "name") for t in db.scalars(select(OSTemplate).where(OSTemplate.enabled))]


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
            return agent_client.ws_url(vm.node, f"/vms/{vm.uuid}/vnc"), vm.node.api_token, ctx
        finally:
            db.close()

    info = await run_in_threadpool(lookup)
    if not info:
        await ws.close(code=4401)
        return
    url, token, ssl_ctx = info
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
            "tasks_failed": count(Task, Task.status == "failed")}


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
@app.get("/api/admin/ippools", dependencies=admin)
def list_pools(db: Session = Depends(get_db)):
    out = []
    for p in db.scalars(select(IPPool)):
        used = sum(1 for i in p.ips if i.vm_id)
        out.append(row(p, "id", "name", "node_id", "gateway", "prefix", "dns")
                   | {"total": len(p.ips), "used": used})
    return out


@app.post("/api/admin/ippools", dependencies=admin)
def create_pool(body: IPPoolIn, db: Session = Depends(get_db)):
    try:
        first, last = ipaddress.ip_address(body.first_ip), ipaddress.ip_address(body.last_ip)
        ipaddress.ip_address(body.gateway)
    except ValueError:
        raise HTTPException(400, "IP inválida")
    if first.version != last.version or int(last) < int(first) or int(last) - int(first) > 65535:
        raise HTTPException(400, "rango inválido (máx. 65536 IPs)")
    if body.node_id and not db.get(Node, body.node_id):
        raise HTTPException(400, "nodo inexistente")
    pool = IPPool(**body.model_dump(exclude={"first_ip", "last_ip"}))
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
    vms = {v.id: v.hostname for v in db.scalars(select(VM).where(VM.id.in_([i.vm_id for i in p.ips if i.vm_id])))}
    return [{"id": i.id, "address": i.address, "vm_id": i.vm_id, "vm": vms.get(i.vm_id)} for i in p.ips]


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
def list_users(db: Session = Depends(get_db)):
    return [row(u, *USER_F) | {"vms": len(u.vms)} for u in db.scalars(select(User).order_by(User.id))]


@app.post("/api/admin/users", dependencies=admin)
def create_user(body: UserIn, db: Session = Depends(get_db)):
    if not body.password:
        raise HTTPException(400, "contraseña requerida")
    email = body.email.lower().strip()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "el email ya existe")
    u = User(email=email, password_hash=hash_password(body.password), is_admin=body.is_admin,
             max_vms=body.max_vms)
    db.add(u)
    db.commit()
    return row(u, *USER_F)


@app.put("/api/admin/users/{user_id}", dependencies=admin)
def update_user(user_id: int, body: UserIn, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id)
    if u.id == me.id and not body.is_admin:
        raise HTTPException(400, "no puedes quitarte el rol de admin")
    u.email, u.is_admin, u.max_vms = body.email.lower().strip(), body.is_admin, body.max_vms
    if body.password:
        u.password_hash = hash_password(body.password)
    db.commit()
    return row(u, *USER_F)


@app.delete("/api/admin/users/{user_id}", dependencies=admin)
def delete_user(user_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id)
    if u.id == me.id:
        raise HTTPException(400, "no puedes borrarte a ti mismo")
    if u.vms:
        raise HTTPException(409, "el usuario tiene VMs")
    db.delete(u)
    db.commit()
    return {"ok": True}


# ---- VMs (admin) ----
def pick_node(db, plan: Plan) -> Node:
    """Nodo habilitado, con capacidad y que responde, con más RAM libre según sus límites."""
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
            agent_client.call(n, "GET", "/health", timeout=5)
            return n
        except agent_client.AgentError:
            continue
    raise HTTPException(409, "no hay nodos en línea con recursos libres")


def allocate_ip(db, node: Node) -> IPAddress:
    q = (select(IPAddress).join(IPPool).where(IPAddress.vm_id.is_(None))
         .where((IPPool.node_id == node.id) | IPPool.node_id.is_(None))
         .order_by(IPPool.node_id.is_(None), IPAddress.id).limit(1))
    if engine.dialect.name != "sqlite":
        q = q.with_for_update(skip_locked=True)
    ip = db.scalar(q)
    if not ip:
        raise HTTPException(409, f"no quedan IPs libres para el nodo {node.name}")
    return ip


@app.post("/api/admin/vms")
def admin_create_vm(body: VMCreate, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    owner = get_or_404(db, User, body.user_id)
    plan = get_or_404(db, Plan, body.plan_id)
    tpl = get_or_404(db, OSTemplate, body.template_id)
    if len(owner.vms) >= owner.max_vms:
        raise HTTPException(409, f"el usuario alcanzó su límite de {owner.max_vms} VMs")
    node = get_or_404(db, Node, body.node_id) if body.node_id else pick_node(db, plan)
    mac = "52:54:00:%02x:%02x:%02x" % tuple(secrets.token_bytes(3))
    vm = VM(uuid=str(uuidlib.uuid4()), hostname=body.hostname, user_id=owner.id, node_id=node.id,
            plan_id=plan.id, template_id=tpl.id, mac=mac, vcpus=plan.vcpus, ram_mb=plan.ram_mb,
            disk_gb=plan.disk_gb, net_speed_mbps=plan.net_speed_mbps, cpu_percent=plan.cpu_percent,
            status="creating")
    db.add(vm)
    db.flush()
    if body.assign_ip:
        allocate_ip(db, node).vm_id = vm.id
    db.commit()
    password = body.password or secrets.token_urlsafe(12)
    t = new_task(db, vm, me, "create")
    tasks.start(t.id, vm.id, tasks.do_create(password, body.ssh_key))
    return {"vm": vm_out(db.get(VM, vm.id), True), "task_id": t.id, "password": password}


@app.delete("/api/admin/vms/{vm_id}")
def admin_delete_vm(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    if vm.status == "deleting":
        raise HTTPException(409, "ya se está eliminando")
    vm.status = "deleting"
    db.commit()
    t = new_task(db, vm, me, "delete")
    tasks.start(t.id, vm.id, tasks.do_delete())
    return {"task_id": t.id}


@app.post("/api/admin/vms/{vm_id}/suspend")
def admin_suspend(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    ensure_operable(vm, me)
    try:
        agent_client.call(vm.node, "POST", f"/vms/{vm.uuid}/stop")
    except agent_client.AgentError as e:
        raise HTTPException(502, str(e))
    vm.suspended, vm.status = True, "stopped"
    new_task(db, vm, me, "suspend").status = "done"
    db.commit()
    return vm_out(vm, True)


@app.post("/api/admin/vms/{vm_id}/unsuspend")
def admin_unsuspend(vm_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    vm = get_or_404(db, VM, vm_id)
    vm.suspended = False
    new_task(db, vm, me, "unsuspend").status = "done"
    db.commit()
    return vm_out(vm, True)


@app.get("/api/admin/tasks", dependencies=admin)
def admin_tasks(db: Session = Depends(get_db)):
    return [task_out(t) for t in db.scalars(select(Task).order_by(Task.id.desc()).limit(100))]


@app.get("/api/admin/options", dependencies=admin)
def admin_options(db: Session = Depends(get_db)):
    """Listas para los formularios de creación."""
    return {"users": [row(u, "id", "email") for u in db.scalars(select(User))],
            "plans": [row(p, *PLAN_F) for p in db.scalars(select(Plan))],
            "templates": [row(t, "id", "name") for t in db.scalars(select(OSTemplate).where(OSTemplate.enabled))],
            "nodes": [row(n, "id", "name") for n in db.scalars(select(Node).where(Node.enabled))]}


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
