"""Cliente HTTP hacia los agentes de nodo."""
import ssl

import httpx

from . import config
from .models import Node


class AgentError(Exception):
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
        raise AgentError(f"nodo {node.name} no responde: {e}") from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise AgentError(f"nodo {node.name}: {detail}")
    return r.json()


def ws_url(node: Node, path: str) -> str:
    base = node.api_url.rstrip("/")
    return ("wss://" + base[8:] if base.startswith("https://") else "ws://" + base.removeprefix("http://")) + path
