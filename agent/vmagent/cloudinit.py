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


def build_user_data(spec: VMSpec) -> str:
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
        "runcmd:",
        "  - [systemctl, restart, ssh]",
        "  - [systemctl, restart, sshd]",
        "growpart:", "  mode: auto", "  devices: ['/']",
    ]
    return "\n".join(lines) + "\n"


def build_network_config(spec: VMSpec) -> str:
    if not spec.ip:
        eth = {"dhcp4": True}
    else:
        eth = {"dhcp4": False, "addresses": [f"{spec.ip}/{spec.prefix}"],
               "nameservers": {"addresses": spec.dns}}
        if spec.gateway:
            route = {"to": "default", "via": spec.gateway}
            # IPs failover/adicionales (Hetzner, OVH...) suelen ser /32 con el gateway fuera de la subred
            if ipaddress.ip_address(spec.gateway) not in ipaddress.ip_interface(f"{spec.ip}/{spec.prefix}").network:
                route["on-link"] = True
            eth["routes"] = [route]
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
