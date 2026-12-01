"""DNS inverso (PTR) de las IPs.

El valor deseado se guarda en ip_addresses.rdns. Si hay un servidor PowerDNS configurado (Ajustes → DNS inverso),
una tarea de la cola lo publica por su API (las tareas «rdns» van de una en una y en orden, y siempre aplican el
valor ACTUAL de la IP, así que un cambio y su vuelta atrás no se pisan). Sin PowerDNS, el valor queda guardado y
se puede exportar en CSV para cargarlo en el panel del proveedor (Hetzner, OVH...).
"""
import ipaddress
import re
import socket

import httpx

from . import notify

HOSTNAME = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}\.?$")


class RdnsError(Exception):
    def __init__(self, msg, transient=False):
        super().__init__(msg)
        self.transient = transient  # la cola reintenta (servidor DNS caído)


def configured(settings: dict) -> bool:
    return settings.get("rdns_provider") == "powerdns" and bool(settings.get("pdns_url")) \
        and bool(settings.get("pdns_api_key"))


def valid_name(value: str) -> str:
    """Normaliza un nombre para PTR ("" = sin PTR). Lanza ValueError si no es un nombre de host válido."""
    v = (value or "").strip().lower().rstrip(".")
    if v and not HOSTNAME.match(v):
        raise ValueError("nombre no válido: debe ser un nombre de host completo (p. ej. mail.ejemplo.com)")
    return v


def resolves_to(name: str, address: str) -> bool:
    """¿El nombre resuelve (A/AAAA) a esa IP? (confirmación directa: evita PTR a dominios ajenos)."""
    try:
        infos = socket.getaddrinfo(name, None)
    except OSError:
        return False
    want = ipaddress.ip_address(address)
    return any(ipaddress.ip_address(i[4][0].split("%")[0]) == want for i in infos)


def ptr_name(address: str) -> str:
    return ipaddress.ip_address(address).reverse_pointer + "."


# ---------------- PowerDNS ----------------
def _client(s: dict) -> httpx.Client:
    return httpx.Client(base_url=s["pdns_url"].rstrip("/") + f"/api/v1/servers/{s.get('pdns_server') or 'localhost'}",
                        headers={"X-API-Key": s["pdns_api_key"]}, timeout=20)


def _call(c: httpx.Client, method: str, path: str, **kw):
    try:
        r = c.request(method, path, **kw)
    except httpx.HTTPError as e:
        raise RdnsError(f"PowerDNS no responde: {e}", transient=True) from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", r.text)
        except ValueError:
            detail = r.text
        raise RdnsError(f"PowerDNS {r.status_code}: {str(detail)[:300]}", transient=r.status_code >= 500)
    return r.json() if r.content else None


def find_zone(zones: list[dict], ptr: str) -> dict | None:
    """La zona inversa más específica que contiene el PTR (p. ej. 1.217.95.in-addr.arpa.)."""
    best = None
    for z in zones:
        name = z["name"].lower()
        if (ptr == name or ptr.endswith("." + name)) and (best is None or len(name) > len(best["name"])):
            best = z
    return best


def publish(address: str, value: str, settings: dict | None = None):
    """Crea, cambia (value) o borra (value vacío) el PTR de una IP en PowerDNS."""
    s = settings or {}
    ptr = ptr_name(address)
    with _client(s) as c:
        zones = _call(c, "GET", "/zones") or []
        zone = find_zone(zones, ptr)
        if not zone:
            if not value:
                return  # nada que borrar
            raise RdnsError(f"PowerDNS no tiene ninguna zona inversa para {address} (crea la zona de su red, "
                            f"p. ej. {ptr.split('.', 1)[1]})")
        rr = {"name": ptr, "type": "PTR", "changetype": "DELETE"}
        if value:
            rr.update(changetype="REPLACE", ttl=int(s.get("rdns_ttl") or 3600),
                      records=[{"content": value.rstrip(".") + ".", "disabled": False}])
        _call(c, "PATCH", f"/zones/{zone['id']}", json={"rrsets": [rr]})


def test(settings: dict) -> dict:
    with _client(settings) as c:
        zones = _call(c, "GET", "/zones") or []
    rev = [z["name"] for z in zones if z["name"].endswith((".in-addr.arpa.", ".ip6.arpa."))]
    return {"zones": len(zones), "reverse_zones": rev[:50]}


# ---------------- uso desde el panel ----------------
def default_for(db, vm) -> str:
    s = notify.get_settings(db)
    if s.get("rdns_default") != "hostname":
        return ""
    try:
        return valid_name(vm.hostname) if "." in vm.hostname else ""
    except ValueError:
        return ""


def set_ptr(db, ip, value: str):
    """Guarda el valor deseado y encola su publicación (si hay PowerDNS)."""
    from . import tasks
    ip.rdns = value
    if configured(notify.get_settings(db)):
        ip.rdns_status = "pending"
        db.commit()
        tasks.enqueue(db, "rdns", action="rdns", params={"address": ip.address},
                      message=f"{ip.address} → {value or '(sin PTR)'}")
    else:
        ip.rdns_status = "manual" if value else ""
        db.commit()


def on_assign(db, ip, vm, value: str | None = None):
    """Al dar una IP a una VM: su PTR (el indicado, o el nombre de la VM si así se ha configurado)."""
    v = default_for(db, vm) if value is None else value
    if v or ip.rdns:
        set_ptr(db, ip, v)


def on_release(db, ip):
    """Al liberar una IP: fuera su PTR (si no, la IP siguiente cliente heredaría el nombre del anterior)."""
    if ip.rdns:
        set_ptr(db, ip, "")
