"""Script que reconfigura la red DENTRO de la VM (vía agente de QEMU) sin reinstalarla.

Detecta cómo gestiona la red la VM y escribe la configuración equivalente a la de cloud-init:
  - netplan (Ubuntu, Debian 13):     /etc/netplan/50-cloud-init.yaml + netplan apply (con vuelta atrás)
  - NetworkManager (Alma, Rocky...):  nmcli con mod/up sobre la conexión de eth0
  - ifupdown (Debian 12):             /etc/network/interfaces.d/50-cloud-init + ifdown/ifup
Si cambia la MAC, además sustituye la MAC vieja por la nueva en los archivos de red (la red identifica la
tarjeta por su MAC) y NO aplica nada: el nodo apaga la VM, le cambia la MAC y la vuelve a encender.
"""
import base64
import ipaddress
import json
import shlex

from .cloudinit import build_network_config
from .drivers.base import VMSpec


def _onlink(ip: str, prefix: int, gw: str) -> bool:
    g = ipaddress.ip_address(gw)
    if g.version == 6 and g.is_link_local:
        return False
    return g not in ipaddress.ip_interface(f"{ip}/{prefix}").network


def _nm_args(spec: VMSpec) -> list[str]:
    a = []
    v4dns = [d for d in spec.dns if ipaddress.ip_address(d).version == 4]
    v6dns = [d for d in spec.dns if ipaddress.ip_address(d).version == 6]
    if spec.ip:
        a += ["ipv4.method", "manual", "ipv4.addresses",
              ",".join([f"{spec.ip}/{spec.prefix}"] + [f"{x}/{p}" for x, p in spec.extras(4)])]
        if spec.gateway and _onlink(spec.ip, spec.prefix, spec.gateway):
            a += ["ipv4.gateway", "", "ipv4.routes", f"0.0.0.0/0 {spec.gateway} onlink=true"]
        else:
            a += ["ipv4.gateway", spec.gateway or "", "ipv4.routes", ""]
        a += ["ipv4.dns", ",".join(v4dns)]
    else:
        a += ["ipv4.method", "disabled", "ipv4.addresses", "", "ipv4.gateway", "", "ipv4.routes", ""]
    if spec.ip6:
        a += ["ipv6.method", "manual", "ipv6.addresses",
              ",".join([f"{spec.ip6}/{spec.prefix6}"] + [f"{x}/{p}" for x, p in spec.extras(6)])]
        if spec.gateway6 and _onlink(spec.ip6, spec.prefix6, spec.gateway6):
            a += ["ipv6.gateway", "", "ipv6.routes", f"::/0 {spec.gateway6} onlink=true"]
        else:
            a += ["ipv6.gateway", spec.gateway6 or "", "ipv6.routes", ""]
        a += ["ipv6.dns", ",".join(v6dns)]
    else:
        a += ["ipv6.method", "disabled", "ipv6.addresses", "", "ipv6.gateway", "", "ipv6.routes", ""]
    return a


def _eni(spec: VMSpec) -> str:
    lines = ["# Generado por VMPanel (antes por cloud-init)", "auto lo", "iface lo inet loopback", "",
             "auto eth0"]
    if spec.ip:
        lines += ["iface eth0 inet static", f"    address {spec.ip}/{spec.prefix}"]
        if spec.gateway:
            if _onlink(spec.ip, spec.prefix, spec.gateway):
                lines += [f"    post-up ip route add {spec.gateway} dev eth0 || true",
                          f"    post-up ip route replace default via {spec.gateway} dev eth0 onlink"]
            else:
                lines.append(f"    gateway {spec.gateway}")
        if spec.dns:
            lines.append(f"    dns-nameservers {' '.join(spec.dns)}")
        for x, p in spec.extras(4):  # IPs adicionales
            lines += [f"    post-up ip addr add {x}/{p} dev eth0 || true", f"    pre-down ip addr del {x}/{p} dev eth0 || true"]
    else:
        lines.append("iface eth0 inet manual")
    if spec.ip6:
        lines += ["", "iface eth0 inet6 static", f"    address {spec.ip6}/{spec.prefix6}", "    accept_ra 0"]
        if spec.gateway6:
            if _onlink(spec.ip6, spec.prefix6, spec.gateway6):
                lines.append(f"    post-up ip -6 route replace default via {spec.gateway6} dev eth0 onlink")
            else:
                lines.append(f"    gateway {spec.gateway6}")
        for x, p in spec.extras(6):
            lines += [f"    post-up ip -6 addr add {x}/{p} dev eth0 nodad || true",
                      f"    pre-down ip -6 addr del {x}/{p} dev eth0 || true"]
    return "\n".join(lines) + "\n"


def build_script(spec: VMSpec, old_mac: str | None = None, apply: bool = True, match_mac: bool = True) -> str:
    netplan = json.dumps({"network": json.loads(build_network_config(spec, match_mac))}, indent=2)
    b64 = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    mac_change = bool(old_mac and old_mac.lower() != spec.mac.lower())
    nm_args = " ".join(shlex.quote(x) for x in _nm_args(spec))
    return f"""#!/bin/sh
# VMPanel: reconfigurar la red sin reinstalar
set -u
ROOT="${{ROOT:-}}"
APPLY={1 if apply else 0}
OLD_MAC={shlex.quote(old_mac or "")}
NEW_MAC={shlex.quote(spec.mac)}
NETPLAN_B64={shlex.quote(b64(netplan))}
ENI_B64={shlex.quote(b64(_eni(spec)))}
log() {{ echo "vmpanel: $*"; }}

swap_mac() {{
  [ {1 if mac_change else 0} = 1 ] || return 0
  for f in "$ROOT"/etc/netplan/*.yaml "$ROOT"/etc/udev/rules.d/70-persistent-net.rules \\
           "$ROOT"/etc/systemd/network/*.link "$ROOT"/etc/NetworkManager/system-connections/* \\
           "$ROOT"/etc/sysconfig/network-scripts/ifcfg-* "$ROOT"/etc/network/interfaces.d/*; do
    [ -f "$f" ] && grep -qi "$OLD_MAC" "$f" && sed -i "s/$OLD_MAC/$NEW_MAC/Ig" "$f" && log "MAC cambiada en $f"
  done
  return 0
}}

# ---------- netplan ----------
if command -v netplan >/dev/null 2>&1 && ls "$ROOT"/etc/netplan/*.yaml >/dev/null 2>&1; then
  F="$ROOT/etc/netplan/50-cloud-init.yaml"
  [ -f "$F" ] && cp -p "$F" "$F.vmpanel-bak"
  echo "$NETPLAN_B64" | base64 -d > "$F"; chmod 600 "$F"
  swap_mac
  if [ "$APPLY" = 1 ]; then
    # fuera las IPs viejas (netplan no quita las que no puso él); si falla, la vuelta atrás las repone
    ip -4 addr flush dev eth0 scope global 2>/dev/null; ip -6 addr flush dev eth0 scope global 2>/dev/null
    if ! netplan apply; then
      log "netplan apply falló: restaurando la configuración anterior"
      [ -f "$F.vmpanel-bak" ] && mv "$F.vmpanel-bak" "$F" && netplan apply
      exit 1
    fi
  fi
  rm -f "$F.vmpanel-bak"
  log "red actualizada (netplan)"; exit 0
fi

# ---------- NetworkManager ----------
if command -v nmcli >/dev/null 2>&1 && nmcli -t general status >/dev/null 2>&1; then
  CON=$(nmcli -g NAME,DEVICE connection show | awk -F: '$2=="eth0" {{print $1; exit}}')
  [ -n "$CON" ] || CON=$(nmcli -g NAME,TYPE connection show | awk -F: '$2 ~ /ethernet/ {{print $1; exit}}')
  [ -n "$CON" ] || {{ log "no encuentro la conexión de eth0"; exit 2; }}
  nmcli connection modify "$CON" {nm_args} || exit 1
  swap_mac
  [ {1 if mac_change else 0} = 1 ] && nmcli connection reload
  if [ "$APPLY" = 1 ]; then nmcli connection up "$CON" || exit 1; fi
  log "red actualizada (NetworkManager: $CON)"; exit 0
fi

# ---------- ifupdown ----------
if command -v ifup >/dev/null 2>&1 && [ -f "$ROOT/etc/network/interfaces" ]; then
  F="$ROOT/etc/network/interfaces.d/50-cloud-init"
  mkdir -p "$ROOT/etc/network/interfaces.d"
  [ -f "$F" ] && cp -p "$F" "$F.vmpanel-bak"
  if [ "$APPLY" = 1 ]; then ifdown --force eth0 >/dev/null 2>&1; ip addr flush dev eth0 2>/dev/null; fi
  echo "$ENI_B64" | base64 -d > "$F"
  swap_mac
  if [ "$APPLY" = 1 ] && ! ifup eth0; then
    log "ifup falló: restaurando la configuración anterior"
    [ -f "$F.vmpanel-bak" ] && mv "$F.vmpanel-bak" "$F" && ifup eth0
    exit 1
  fi
  rm -f "$F.vmpanel-bak"
  log "red actualizada (ifupdown)"; exit 0
fi

log "no reconozco el sistema de red de esta VM (ni netplan, ni NetworkManager, ni ifupdown)"
exit 3
"""
