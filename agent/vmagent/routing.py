"""Modo de red enrutado (sin bridge), IPv4 e IPv6.

Cada VM enrutada tiene una interfaz tap propia en el host (vr-xxxxxxxxxx). En el host:
  IPv4: la tap tiene 169.254.0.1/32 (gateway de las VMs), ruta IP/32 -> tap, ip_forward=1 y proxy ARP
        en la interfaz de salida (el host responde a los ARP del router del proveedor por las IPs de las VMs).
  IPv6: la tap tiene fe80::1/64 (gateway de las VMs), ruta IP6/128 -> tap, forwarding=1, y una entrada de
        proxy NDP por dirección en la interfaz de salida (para /64 «en el enlace» como Hetzner u OVH;
        con subredes enrutadas al servidor no estorba). accept_ra=2 en la salida para que el host no pierda
        su propia IPv6 si la obtiene por RA (con forwarding activado Linux ignora los RA si accept_ra=1).
  Firewall: cadena VMPANEL-FWD (primera regla de FORWARD, en iptables e ip6tables) que deja pasar el
        tráfico de las taps; en IPv6 además cada VM solo puede enviar con su propia dirección
        (en IPv4 eso lo hace el filtro clean-traffic de libvirt).
Dentro de la VM:  IP/32 vía 169.254.0.1 on-link   e   IP6/128 vía fe80::1.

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
PROC_SYS = os.environ.get("VMAGENT_PROC_SYS", "/proc/sys")        # configurables solo para pruebas
SYS_NET = os.environ.get("VMAGENT_SYS_NET", "/sys/class/net")
TAP_RE = re.compile(r"^vr-[0-9a-f]{10}$")
_lock = threading.Lock()


def tap_name(uuid: str) -> str:
    return "vr-" + uuid.replace("-", "")[:10]  # máx. 15 caracteres en Linux


def metadata_xml(ip=None, gateway=None, ip6=None, gateway6=None, extra=()) -> str:
    """extra: IPs adicionales (sin prefijo; en modo enrutado cada una es una ruta /32 o /128)."""
    attrs = []
    for name, value, version in (("ip", ip, 4), ("gateway", gateway, 4), ("ip6", ip6, 6), ("gateway6", gateway6, 6)):
        if value:
            if ipaddress.ip_address(value).version != version:
                raise ValueError(f"{name} no es IPv{version}: {value}")
            attrs.append(f"{name}='{value}'")
    if not ((ip and gateway) or (ip6 and gateway6)):
        raise ValueError("el modo enrutado necesita una IP con su gateway")
    if extra:
        attrs.append("extra='" + " ".join(str(ipaddress.ip_address(e)) for e in extra) + "'")
    return f"<vmpanel:net xmlns:vmpanel='{NS}'><vmpanel:routed {' '.join(attrs)}/></vmpanel:net>"


def routed_config(domain_xml: str) -> dict | None:
    """Lee de la definición de la VM si es enrutada: {"tap", "ip", "gateway", "ip6", "gateway6"}."""
    root = ET.fromstring(domain_xml)
    r = root.find(f"./metadata/{{{NS}}}net/{{{NS}}}routed")
    if r is None:
        return None
    tgt = root.find("./devices/interface[@type='ethernet']/target")
    if tgt is None or not TAP_RE.match(tgt.get("dev", "")):
        return None
    return {"tap": tgt.get("dev"), "ip": r.get("ip"), "gateway": r.get("gateway"),
            "ip6": r.get("ip6"), "gateway6": r.get("gateway6"), "extra": (r.get("extra") or "").split()}


# ---------------- host ----------------
def _ip(*args, check=True):
    return subprocess.run(["ip", *args], check=check, capture_output=True, text=True)


def _read_sysctl(key: str) -> str | None:
    try:
        with open(f"{PROC_SYS}/" + key.replace(".", "/")) as f:
            return f.read().strip()
    except OSError:
        return None


def _sysctl(key: str, value: str):
    path = f"{PROC_SYS}/" + key.replace(".", "/")
    try:
        with open(path) as f:
            if f.read().strip() == value:
                return
        with open(path, "w") as f:
            f.write(value)
    except OSError as e:
        log.warning("no se pudo ajustar %s: %s", key, e)


def uplinks(family: int = 4) -> list[str]:
    """Interfaces de salida: la configurada o las de las rutas por defecto de esa familia."""
    if config.ROUTED_UPLINK:
        return [config.ROUTED_UPLINK]
    out = _ip("-j", f"-{family}", "route", "show", "default", check=False).stdout or "[]"
    return sorted({r["dev"] for r in json.loads(out) if r.get("dev")})


def setup_host(v4=True, v6=False):
    """Idempotente: reenvío de paquetes, proxy ARP/NDP en la salida."""
    if v4:
        _sysctl("net.ipv4.ip_forward", "1")
        for dev in uplinks(4):
            _sysctl(f"net.ipv4.conf.{dev}.proxy_arp", "1")
            _sysctl(f"net.ipv4.neigh.{dev}.proxy_delay", "0")  # responder al instante (por defecto hasta 0,8 s)
    if v6:
        for dev in uplinks(6) or uplinks(4):
            if _read_sysctl(f"net.ipv6.conf.{dev}.accept_ra") == "1":
                _sysctl(f"net.ipv6.conf.{dev}.accept_ra", "2")  # antes de activar forwarding
            _sysctl(f"net.ipv6.conf.{dev}.proxy_ndp", "1")
            _sysctl(f"net.ipv6.neigh.{dev}.proxy_delay", "0")
        _sysctl("net.ipv6.conf.all.forwarding", "1")


def apply(tap: str, ip=None, gateway=None, ip6=None, gateway6=None, extra=()) -> bool:
    """Configura la tap de una VM encendida: gateways en la tap y rutas /32 y /128 hacia la VM
    (también para sus IPs adicionales, que dependen de la principal de su familia)."""
    if not TAP_RE.match(tap):
        raise ValueError(f"tap inválida: {tap}")
    for v in (ip, gateway, ip6, gateway6, *extra):
        if v:
            ipaddress.ip_address(v)
    extra4 = [e for e in extra if ip and gateway and ipaddress.ip_address(e).version == 4]
    extra6 = [e for e in extra if ip6 and gateway6 and ipaddress.ip_address(e).version == 6]
    with _lock:
        setup_host(v4=bool(ip), v6=bool(ip6))
        if not os.path.exists(f"{SYS_NET}/{tap}"):
            return False  # la VM aún no ha arrancado o ya se apagó
        _ip("link", "set", "dev", tap, "up")
        if ip and gateway:
            _ip("addr", "replace", f"{gateway}/32", "dev", tap)
            for a in [ip, *extra4]:
                _ip("route", "replace", f"{a}/32", "dev", tap)
            # la VM solo debe hablar con el host por esta tap (sin proxy ARP hacia dentro)
            _sysctl(f"net.ipv4.conf.{tap}.proxy_arp", "0")
        if ip6 and gateway6:
            _sysctl(f"net.ipv6.conf.{tap}.accept_ra", "0")
            gw6 = ipaddress.ip_address(gateway6)
            _ip("-6", "addr", "replace", f"{gateway6}/{64 if gw6.is_link_local else 128}", "dev", tap, "nodad")
            for a in [ip6, *extra6]:
                _ip("-6", "route", "replace", f"{a}/128", "dev", tap)
                for dev in uplinks(6) or uplinks(4):
                    _ip("-6", "neigh", "replace", "proxy", a, "dev", dev)
        _prune_routes(tap, {ip, *extra4} if ip else set(), {ip6, *extra6} if ip6 else set())
        return True


def _prune_routes(tap: str, keep4: set, keep6: set):
    """Quita rutas de host hacia la tap que ya no corresponden (cambio de IP en caliente)."""
    for fam, keep in ((4, keep4), (6, keep6)):
        out = _ip("-j", f"-{fam}", "route", "show", "dev", tap, check=False).stdout or "[]"
        for r in json.loads(out):
            dst = r.get("dst", "")
            try:
                net = ipaddress.ip_network(dst if "/" in dst else f"{dst}/{32 if fam == 4 else 128}", strict=False)
            except ValueError:
                continue  # "default", etc.
            if net.prefixlen != net.max_prefixlen or net.network_address.is_link_local:
                continue  # solo rutas de host que pusimos nosotros (no fe80::/64 ni otras)
            if str(net.network_address) not in {str(ipaddress.ip_address(k)) for k in keep}:
                _ip(f"-{fam}", "route", "del", str(net), "dev", tap, check=False)


# ---------------- proxy NDP: limpiar entradas de VMs apagadas o borradas ----------------
def _state_path():
    return config.ROUTED_STATE


def _load_state() -> dict:
    try:
        with open(_state_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state: dict):
    os.makedirs(os.path.dirname(_state_path()) or ".", exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, _state_path())


def sync_ndp_proxies(wanted: set[str]):
    """Quita las entradas de proxy NDP que añadimos para VMs que ya no están encendidas."""
    state = _load_state()
    for entry in sorted(set(state.get("ndp_proxy", [])) - wanted):
        dev, addr = entry.split("|", 1)
        _ip("-6", "neigh", "del", "proxy", addr, "dev", dev, check=False)
    state["ndp_proxy"] = sorted(wanted)
    _save_state(state)


# ---------------- firewall ----------------
CHAIN = "VMPANEL-FWD"


def _iptables(cmd, *args):
    return subprocess.run([cmd, "-w", *args], capture_output=True, text=True)


def _sync_chain(cmd: str, rules: list[list[str]]):
    """Deja la cadena VMPANEL-FWD con exactamente estas reglas y saltando a ella desde FORWARD (1ª regla)."""
    if not shutil_which(cmd):
        return
    _iptables(cmd, "-N", CHAIN)  # falla si ya existe: da igual
    current = [line.split()[2:] for line in _iptables(cmd, "-S", CHAIN).stdout.splitlines()
               if line.startswith(f"-A {CHAIN} ")]
    # iptables -S reordena las opciones (-s antes de -i...): comparar sin depender del orden,
    # para no vaciar y rellenar la cadena en cada ciclo (dejaría huecos sin filtrar)
    if [_canon(r) for r in current] != [_canon(r) for r in rules]:
        _iptables(cmd, "-F", CHAIN)
        for r in rules:
            _iptables(cmd, "-A", CHAIN, *r)
    first = _iptables(cmd, "-S", "FORWARD").stdout.splitlines()
    first = [line for line in first if line.startswith("-A FORWARD")][:1]
    if first != [f"-A FORWARD -j {CHAIN}"]:
        for _ in range(20):  # quitar saltos duplicados o mal colocados
            if _iptables(cmd, "-D", "FORWARD", "-j", CHAIN).returncode != 0:
                break
        _iptables(cmd, "-I", "FORWARD", "1", "-j", CHAIN)
    # versiones anteriores añadían estas reglas sueltas en FORWARD
    for old in (["-i", "vr-+", "-j", "ACCEPT"], ["-o", "vr-+", "-j", "ACCEPT"]):
        for _ in range(20):
            if _iptables(cmd, "-D", "FORWARD", *old).returncode != 0:
                break


def _canon(rule: list[str]) -> tuple:
    pairs = [(rule[i], rule[i + 1]) for i in range(0, len(rule) - 1, 2)]
    return tuple(sorted(pairs))


def sync_firewall(v6_vms: list[tuple[str, str]]):
    _sync_chain("iptables", [["-i", "vr-+", "-j", "ACCEPT"], ["-o", "vr-+", "-j", "ACCEPT"]])
    rules6 = [["-s", f"{ip6}/128", "-i", tap, "-j", "ACCEPT"] for tap, ip6 in sorted(v6_vms)]  # orden de iptables -S
    rules6 += [["-i", "vr-+", "-j", "DROP"],  # IPv6 con origen que no es el de la VM: suplantación
               ["-o", "vr-+", "-j", "ACCEPT"]]
    _sync_chain("ip6tables", rules6)


def shutil_which(cmd):
    from shutil import which
    return which(cmd)


# ---------------- reconciliación ----------------
def reconcile(conn):
    """Reaplica la red de todas las VMs enrutadas encendidas y limpia lo que sobra."""
    import libvirt

    v6_vms, ndp = [], set()
    any_routed = False
    for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE):
        try:
            cfg = routed_config(dom.XMLDesc(0))
        except Exception:  # noqa: BLE001
            continue
        if not cfg:
            continue
        any_routed = True
        try:
            if apply(cfg["tap"], cfg["ip"], cfg["gateway"], cfg["ip6"], cfg["gateway6"], cfg["extra"]) and cfg["ip6"]:
                for a in [cfg["ip6"], *(e for e in cfg["extra"] if ipaddress.ip_address(e).version == 6)]:
                    v6_vms.append((cfg["tap"], str(ipaddress.ip_address(a))))
                    for dev in uplinks(6) or uplinks(4):
                        ndp.add(f"{dev}|{a}")
        except (subprocess.CalledProcessError, ValueError) as e:
            log.warning("red enrutada de %s: %s", dom.name(), getattr(e, "stderr", e))
    with _lock:
        sync_ndp_proxies(ndp)
        if any_routed or _load_state().get("firewall"):
            sync_firewall(v6_vms)
            state = _load_state()
            state["firewall"] = True
            _save_state(state)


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
