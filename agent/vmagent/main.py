"""API del agente de nodo. Solo debe ser accesible por el panel (firewall + TLS + token)."""
import asyncio
import hmac
import re
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import config
from .drivers import get_driver
from .drivers.base import DriverError, VMSpec

app = FastAPI(title="VMPanel Agent", docs_url=None, redoc_url=None)
driver = get_driver()
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _check_token(token: Optional[str]) -> bool:
    return bool(config.AGENT_TOKEN) and token is not None and hmac.compare_digest(token, config.AGENT_TOKEN)


def auth(authorization: str = Header(default="")):
    token = authorization.removeprefix("Bearer ").strip()
    if not _check_token(token):
        raise HTTPException(401, "token inválido")


def valid_uuid(uuid: str) -> str:
    if not UUID_RE.match(uuid):
        raise HTTPException(400, "uuid inválido")
    return uuid


class CreateVM(BaseModel):
    uuid: str
    hostname: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
    vcpus: int = Field(ge=1, le=128)
    ram_mb: int = Field(ge=256)
    disk_gb: int = Field(ge=1)
    template: str
    mac: str = Field(pattern=r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
    ip: Optional[str] = None
    prefix: int = 24
    gateway: Optional[str] = None
    dns: list[str] = ["1.1.1.1", "8.8.8.8"]
    password: Optional[str] = None
    ssh_key: Optional[str] = None
    bridge: Optional[str] = None
    net_speed_mbps: int = 0
    cpu_percent: int = 0


def _run(fn, *a):
    try:
        return fn(*a)
    except DriverError as e:
        raise HTTPException(400, str(e))


@app.get("/health", dependencies=[Depends(auth)])
async def health():
    return await run_in_threadpool(_run, driver.node_info)


@app.get("/templates", dependencies=[Depends(auth)])
async def templates():
    return await run_in_threadpool(driver.list_templates)


@app.post("/vms", dependencies=[Depends(auth)])
async def create_vm(body: CreateVM):
    valid_uuid(body.uuid)
    await run_in_threadpool(_run, driver.create, VMSpec(**body.model_dump()))
    return {"ok": True}


@app.post("/vms/{uuid}/reinstall", dependencies=[Depends(auth)])
async def reinstall_vm(uuid: str, body: CreateVM):
    valid_uuid(uuid)
    if body.uuid != uuid:
        raise HTTPException(400, "uuid no coincide")
    await run_in_threadpool(_run, driver.reinstall, VMSpec(**body.model_dump()))
    return {"ok": True}


@app.post("/vms/{uuid}/{action}", dependencies=[Depends(auth)])
async def vm_action(uuid: str, action: str):
    valid_uuid(uuid)
    if action not in ("start", "stop", "shutdown", "reboot"):
        raise HTTPException(400, "acción inválida")
    await run_in_threadpool(_run, driver.action, uuid, action)
    return {"ok": True}


@app.delete("/vms/{uuid}", dependencies=[Depends(auth)])
async def delete_vm(uuid: str):
    valid_uuid(uuid)
    await run_in_threadpool(_run, driver.delete, uuid)
    return {"ok": True}


@app.get("/vms/{uuid}", dependencies=[Depends(auth)])
async def vm_status(uuid: str):
    return await run_in_threadpool(_run, driver.status, valid_uuid(uuid))


@app.get("/vms/{uuid}/stats", dependencies=[Depends(auth)])
async def vm_stats(uuid: str):
    return await run_in_threadpool(_run, driver.stats, valid_uuid(uuid))


@app.websocket("/vms/{uuid}/vnc")
async def vnc_proxy(ws: WebSocket, uuid: str):
    """Websocket <-> TCP VNC local (127.0.0.1). El panel conecta aquí y reenvía al navegador."""
    token = ws.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not _check_token(token) or not UUID_RE.match(uuid):
        await ws.close(code=4401)
        return
    try:
        port = await run_in_threadpool(driver.vnc_port, uuid)
    except DriverError:
        port = None
    if not port:
        await ws.close(code=4404)
        return
    await ws.accept()
    reader, writer = await asyncio.open_connection(config.VNC_LISTEN, port)

    async def ws_to_tcp():
        try:
            while True:
                data = await ws.receive_bytes()
                writer.write(data)
                await writer.drain()
        except (WebSocketDisconnect, RuntimeError, KeyError):
            pass

    async def tcp_to_ws():
        while True:
            data = await reader.read(65536)
            if not data:
                break
            await ws.send_bytes(data)

    tasks = [asyncio.create_task(ws_to_tcp()), asyncio.create_task(tcp_to_ws())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        writer.close()
        try:
            await ws.close()
        except Exception:
            pass
