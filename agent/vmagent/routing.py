"""Modo de red enrutado (sin bridge).

Cada VM enrutada tiene una interfaz tap propia en el host (vr-xxxxxxxxxx). En el host:
  - la tap tiene la IP de gateway de las VMs (169.254.0.1/32 por defecto; la misma en todas las taps)
  - hay una ruta  IP_DE_LA_VM/32 -> tap
  - ip_forward=1 y proxy_arp en la interfaz de salida: el host responde a los ARP del router del
    proveedor por las IPs de las VMs, así fuera solo se ve la MAC del servidor (no hacen falta MAC virtuales)
Dentro de la VM:  IP/32  y  ruta por defecto vía 169.254.0.1 on-link.

Las rutas desaparecen con la tap al apagar la VM, así que se vuelven a aplicar al arrancarla y en un
bucle de reconciliación (sobrevive a reinicios del host y de libvirt). La configuración de cada VM se
guarda en el propio XML de libvirt (<metadata>), sin estado aparte.
"""
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

from . import config

log = logging.getLogger("vmagent.routing")
NS = "https://vmpanel.local/xmlns/net/1"
TAP_RE = re.compile(r"^vr-[0-9a-f]{10}$")
_lock = threading.Lock()
_host_ready = False


def tap_name(uuid: str) -> str:
    return "vr-" + uuid.replace("-", "")[:10]  # máx. 15 caracteres en Linux


def metadata_xml(ip: str, gateway: str) -> str:
    ipaddress.ip_address(ip)
    ipaddress.ip_address(gateway)
    return f"<vmpanel:net xmlns:vmpanel='{NS}'><vmpanel:routed ip='{ip}' gateway='{gateway}'/></vmpanel:net>"


def routed_config(domain_xml: str) -> dict | None:
    """Lee de la definición de la VM si es enrutada: {"tap", "ip", "gateway"}."""
    root = ET.fromstring(domain_xml)
    r = root.find(f"./metadata/{{{NS}}}net/{{{NS}}}routed")
    if r is None:
        return None
    tgt = root.find("./devices/interface[@type='ethernet']/target")
    if tgt is None or not TAP_RE.match(tgt.get("dev", "")):
        return None
    return {"tap": tgt.get("dev"), "ip": r.get("ip"), "gateway": r.get("gateway")}


# ---------------- host ----------------
def _ip(*args, check=True):
    return subprocess.run(["ip", *args], check=check, capture_output=True, text=True)


def _sysctl(key: str, value: str):
    path = "/proc/sys/" + key.replace(".", "/")
    try:
        with open(path) as f:
            if f.read().strip() == value:
                return
        with open(path, "w") as f:
            f.write(value)
    except OSError as e:
        log.warning("no se pudo ajustar %s: %s", key, e)


def uplinks() -> list[str]:
    """Interfaces de salida: la configurada o las de las rutas por defecto IPv4."""
    if config.ROUTED_UPLINK:
        return [config.ROUTED_UPLINK]
    out = _ip("-j", "-4", "route", "show", "default", check=False).stdout or "[]"
    return sorted({r["dev"] for r in json.loads(out) if r.get("dev")})


def _firewall():
    """Si hay firewall (ufw deja FORWARD en DROP), permitir el tráfico de las taps de las VMs."""
    if not shutil_which("iptables"):
        return
    for rule in (["-i", "vr-+", "-j", "ACCEPT"], ["-o", "vr-+", "-j", "ACCEPT"]):
        if subprocess.run(["iptables", "-C", "FORWARD", *rule], capture_output=True).returncode != 0:
            subprocess.run(["iptables", "-I", "FORWARD", "1", *rule], capture_output=True)


def shutil_which(cmd):
    from shutil import which
    return which(cmd)


def setup_host():
    """Idempotente: reenvío de paquetes, proxy ARP en la salida y reglas de firewall."""
    global _host_ready
    _sysctl("net.ipv4.ip_forward", "1")
    for dev in uplinks():
        _sysctl(f"net.ipv4.conf.{dev}.proxy_arp", "1")
        _sysctl(f"net.ipv4.neigh.{dev}.proxy_delay", "0")  # responder al instante (por defecto hasta 0,8 s)
    _firewall()
    _host_ready = True


def apply(tap: str, ip: str, gateway: str):
    """Configura la tap de una VM encendida: gateway en la tap y ruta /32 hacia la VM."""
    if not TAP_RE.match(tap):
        raise ValueError(f"tap inválida: {tap}")
    ipaddress.ip_address(ip)
    ipaddress.ip_address(gateway)
    with _lock:
        if not _host_ready:
            setup_host()
        if not os.path.exists(f"/sys/class/net/{tap}"):
            return False  # la VM aún no ha arrancado o ya se apagó
        _ip("link", "set", "dev", tap, "up")
        _ip("addr", "replace", f"{gateway}/32", "dev", tap)
        _ip("route", "replace", f"{ip}/32", "dev", tap)
        # la VM solo debe hablar con el host por esta tap (sin proxy ARP hacia dentro)
        _sysctl(f"net.ipv4.conf.{tap}.proxy_arp", "0")
        return True


def reconcile(conn):
    """Reaplica la red de todas las VMs enrutadas encendidas."""
    import libvirt

    host_checked = False
    for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE):
        try:
            cfg = routed_config(dom.XMLDesc(0))
        except Exception:  # noqa: BLE001
            continue
        if cfg:
            if not host_checked:
                # cada ciclo: por si algo (ufw reload, otro script) ha deshecho los ajustes del host
                with _lock:
                    setup_host()
                host_checked = True
            try:
                apply(cfg["tap"], cfg["ip"], cfg["gateway"])
            except (subprocess.CalledProcessError, ValueError) as e:
                log.warning("red enrutada de %s: %s", dom.name(), getattr(e, "stderr", e))


def loop(open_conn, interval=10):
    while True:
        try:
            conn = open_conn()
            try:
                reconcile(conn)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - libvirt reiniciándose, etc.
            log.exception("error reconciliando la red enrutada")
        time.sleep(interval)
