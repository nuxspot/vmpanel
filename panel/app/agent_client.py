"""Cliente HTTP hacia los agentes de nodo."""
import ssl
import time

import httpx

from . import config
from .models import Node


class AgentError(Exception):
    def __init__(self, msg, status: int | None = None, transient: bool = False):
        super().__init__(msg)
        self.status = status
        # transitorio: el nodo no responde o está ocupado con otra operación de esa VM -> se puede reintentar
        self.transient = transient or status in (409, 502, 503, 504)


class AgentNotFound(AgentError):
    pass


def ssl_context(node: Node):
    """Si el nodo tiene certificado guardado se confía solo en él (pinning); si no, en la config global."""
    if node.tls_cert and node.tls_cert.strip():
        return ssl.create_default_context(cadata=node.tls_cert.strip())
    v = config.tls_verify()
    if v is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context(cafile=v if isinstance(v, str) else None)


def _client(node: Node, timeout=30.0) -> httpx.Client:
    try:
        verify = ssl_context(node) if node.api_url.startswith("https://") else True
    except (ssl.SSLError, ValueError) as e:
        raise AgentError(f"certificado TLS del nodo {node.name} inválido: {e}") from e
    return httpx.Client(base_url=node.api_url.rstrip("/"), timeout=timeout,
                        headers={"Authorization": f"Bearer {node.api_token}"}, verify=verify)


def call(node: Node, method: str, path: str, json=None, timeout=30.0):
    try:
        with _client(node, timeout) as c:
            r = c.request(method, path, json=json)
    except httpx.HTTPError as e:
        raise AgentError(f"nodo {node.name} no responde: {e}", transient=True) from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        cls = AgentNotFound if r.status_code == 404 else AgentError
        raise cls(f"nodo {node.name}: {detail}", status=r.status_code)
    return r.json()


def wait_job(node: Node, job_id: str, timeout: float = 12 * 3600, interval: float = 3.0):
    """Espera a que termine un trabajo largo del agente (backup/restauración)."""
    deadline = time.monotonic() + timeout
    errors = 0
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            job = call(node, "GET", f"/jobs/{job_id}", timeout=15)
            errors = 0
        except AgentNotFound:
            raise
        except AgentError:
            errors += 1  # cortes breves de red: reintentar unas cuantas veces
            if errors >= 20:
                raise
            continue
        if job["status"] == "done":
            return job.get("result") or {}
        if job["status"] == "failed":
            raise AgentError(f"nodo {node.name}: {job.get('error')}")
    raise AgentError("tiempo de espera agotado")


def ws_url(node: Node, path: str) -> str:
    base = node.api_url.rstrip("/")
    return ("wss://" + base[8:] if base.startswith("https://") else "ws://" + base.removeprefix("http://")) + path


def open_stream(node, path: str, headers: dict | None = None, timeout: float = 60.0):
    """Abre una descarga del agente sin leerla: devuelve (respuesta, cerrar). Para servir archivos grandes."""
    c = _client(node, httpx.Timeout(timeout, read=600))
    try:
        r = c.send(c.build_request("GET", path, headers=headers or {}), stream=True)
    except httpx.HTTPError as e:
        c.close()
        raise AgentError(f"nodo {node.name} no responde: {e}", transient=True) from e

    def close():
        r.close()
        c.close()
    if r.status_code >= 400:
        r.read()
        close()
        cls = AgentNotFound if r.status_code == 404 else AgentError
        raise cls(f"nodo {node.name}: {r.status_code}", status=r.status_code)
    return r, close
