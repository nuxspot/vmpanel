"""Genera la ISO NoCloud de cloud-init (user-data, meta-data, network-config)."""
import ipaddress
import json
import os
import subprocess
import tempfile

from .drivers.base import VMSpec


def sha512_crypt(password: str) -> str:
    out = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password.encode(),
                         check=True, capture_output=True)
    return out.stdout.decode().strip()


def _yaml_str(s: str) -> str:
    # JSON es un subconjunto válido de YAML: escapado seguro para cualquier cadena
    return json.dumps(s)


# el servicio se llama «ssh» en Debian/Ubuntu y «sshd» en Alma/Rocky: uno de los dos falla, y si runcmd falla
# cloud-init da todo el arranque por erróneo
SSH_RESTART = "  - [sh, -c, 'systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || true']"


def build_user_data(spec: VMSpec, guest_agent: bool = True) -> str:
    """guest_agent=False en contenedores: no hay agente de QEMU (el nodo entra con «incus exec»)."""
    lines = ["#cloud-config", f"hostname: {_yaml_str(spec.hostname.split('.')[0])}",
             f"fqdn: {_yaml_str(spec.hostname)}", "manage_etc_hosts: true",
             "ssh_pwauth: true", "disable_root: false", "users:", "  - name: root"]
    if spec.password:
        lines.append(f"    hashed_passwd: {_yaml_str(sha512_crypt(spec.password))}")
        lines.append("    lock_passwd: false")
    if spec.ssh_key:
        lines.append("    ssh_authorized_keys:")
        lines.append(f"      - {_yaml_str(spec.ssh_key.strip())}")
    lines += [
        "write_files:",
        "  - path: /etc/ssh/sshd_config.d/00-vmpanel.conf",
        "    content: |",
        "      PermitRootLogin yes",
        "      PasswordAuthentication yes",
    ]
    if guest_agent:
        lines += [
            # agente de QEMU: permite al panel cambiar la contraseña o la red sin reinstalar
            "packages: [qemu-guest-agent]",
            "runcmd:",
            SSH_RESTART,
            # Alma/Rocky/RHEL traen el agente con guest-exec/guest-file bloqueados: desbloquear
            "  - [sh, -c, 'if [ -f /etc/sysconfig/qemu-ga ]; then sed -i -E \"s/^(BLACKLIST_RPC|FILTER_RPC_ARGS)=.*/\\\\1=/\" /etc/sysconfig/qemu-ga; fi']",
            "  - [systemctl, enable, --now, qemu-guest-agent]",
            "  - [systemctl, restart, qemu-guest-agent]",
            "growpart:", "  mode: auto", "  devices: ['/']",
        ]
    else:
        lines += ["runcmd:", SSH_RESTART]
    return "\n".join(lines) + "\n"


def _route(ip: str, prefix: int, gateway: str) -> dict:
    route = {"to": "default", "via": gateway}
    gw = ipaddress.ip_address(gateway)
    # IPs failover/adicionales (Hetzner, OVH...) suelen ser /32 o /128 con el gateway fuera de la subred;
    # un gateway link-local (fe80::1) no lo necesita
    # (en IPv6 un gateway fe80::... siempre está en el enlace; en IPv4 169.254.0.1 sí necesita on-link)
    if not (gw.version == 6 and gw.is_link_local) and gw not in ipaddress.ip_interface(f"{ip}/{prefix}").network:
        route["on-link"] = True
    return route


def build_network_config(spec: VMSpec, match_mac: bool = True) -> str:
    """match_mac=False en contenedores: su veth no tiene MAC «permanente» y netplan no la reconocería;
    allí la interfaz se llama siempre eth0 (la nombra Incus)."""
    if not spec.ip and not spec.ip6:
        eth = {"dhcp4": True}
    else:
        addresses, routes = [], []
        if spec.ip:
            addresses.append(f"{spec.ip}/{spec.prefix}")
            if spec.gateway:
                routes.append(_route(spec.ip, spec.prefix, spec.gateway))
        if spec.ip6:
            addresses.append(f"{spec.ip6}/{spec.prefix6}")
            if spec.gateway6:
                routes.append(_route(spec.ip6, spec.prefix6, spec.gateway6))
        # IPs adicionales: más direcciones en la misma tarjeta (salen por el gateway de la principal)
        addresses += [f"{a}/{p}" for fam in (4, 6) for a, p in spec.extras(fam)]
        # IPs fijas asignadas por el panel: sin DHCP (en modo enrutado no hay servidor y el arranque esperaría)
        eth = {"dhcp4": False, "addresses": addresses, "nameservers": {"addresses": spec.dns}}
        if spec.ip6:
            eth["accept-ra"] = False  # IPv6 fija: sin direcciones extra por SLAAC
        if routes:
            eth["routes"] = routes
    if match_mac:
        eth["match"] = {"macaddress": spec.mac}
        eth["set-name"] = "eth0"
    return json.dumps({"version": 2, "ethernets": {"eth0": eth}}, indent=2) + "\n"


def build_seed_iso(spec: VMSpec, out_path: str) -> None:
    with tempfile.TemporaryDirectory() as d:
        ud, md, nc = (os.path.join(d, n) for n in ("user-data", "meta-data", "network-config"))
        with open(ud, "w") as f:
            f.write(build_user_data(spec))
        with open(md, "w") as f:
            f.write(json.dumps({"instance-id": f"{spec.uuid}-{os.urandom(4).hex()}",
                                "local-hostname": spec.hostname}) + "\n")
        with open(nc, "w") as f:
            f.write(build_network_config(spec))
        subprocess.run(["cloud-localds", "--network-config", nc, out_path, ud, md],
                       check=True, capture_output=True)
