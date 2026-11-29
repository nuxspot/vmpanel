#!/usr/bin/env python3
"""Genera un netplan que mueve la configuración de red de la interfaz principal a un bridge.

Copia lo que hay ahora mismo en la interfaz (no lo que dicen los YAML), así funciona igual
con configuraciones de cloud-init, del instalador de Ubuntu o hechas a mano:
  - IPs fijas (IPv4/IPv6, varias), o DHCP si la IP actual es dinámica
  - gateway por defecto IPv4/IPv6, con on-link si el gateway está fuera de la subred (Hetzner, OVH...)
  - DNS actuales
  - el bridge usa la MAC de la tarjeta física (el DHCP del proveedor seguirá dando la misma IP)

Uso:  make_bridge.py --bridge br0 [--iface eno1] [--from-dir DIR]   (YAML por stdout, resumen por stderr)
      --from-dir lee addr.json, route4.json, route6.json, dns.txt de DIR (para pruebas)
"""
import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys


def ip_json(*args):
    out = subprocess.run(["ip", "-j", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out or "[]")


def current_dns():
    for path in ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"):
        try:
            with open(path) as f:
                servers = re.findall(r"^\s*nameserver\s+(\S+)", f.read(), re.M)
        except OSError:
            continue
        servers = [s for s in servers if not s.startswith("127.")]  # 127.0.0.53 es el stub local
        if servers:
            return servers
    return []


def load(args):
    if args.from_dir:
        def rd(name, default):
            p = os.path.join(args.from_dir, name)
            if not os.path.exists(p):
                return default
            with open(p) as f:
                return json.load(f) if name.endswith(".json") else f.read().split()
        return rd("addr.json", []), rd("route4.json", []), rd("route6.json", []), rd("dns.txt", [])
    return ip_json("addr", "show"), ip_json("-4", "route", "show", "default"), \
        ip_json("-6", "route", "show", "default"), current_dns()


def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bridge", default="br0")
    ap.add_argument("--iface")
    ap.add_argument("--from-dir")
    args = ap.parse_args()
    if not re.match(r"^[A-Za-z0-9_.-]{1,15}$", args.bridge):
        fail("nombre de bridge inválido")

    addrs, routes4, routes6, dns = load(args)
    links = {a["ifname"]: a for a in addrs}
    if args.bridge in links:
        fail(f"ya existe una interfaz llamada {args.bridge}")

    iface = args.iface
    if not iface:
        if not routes4:
            fail("no hay ruta por defecto IPv4; indica la interfaz con IFACE=...")
        iface = routes4[0]["dev"]
    link = links.get(iface)
    if link is None:
        fail(f"la interfaz {iface} no existe")
    if link.get("link_type") != "ether" or iface.startswith(("br", "bond", "vlan", "virbr", "docker", "veth")) \
            or "." in iface:
        fail(f"{iface} no es una tarjeta ethernet física simple (bond/VLAN/bridge no soportados: configúralo a mano)")
    mac = link.get("address")
    if not mac:
        fail(f"no se pudo leer la MAC de {iface}")

    static4, static6, dhcp4, dhcp6 = [], [], False, False
    for a in link.get("addr_info", []):
        if a.get("scope") != "global":
            continue
        cidr = f"{a['local']}/{a['prefixlen']}"
        dynamic = a.get("dynamic", False)
        if a["family"] == "inet":
            if dynamic:
                dhcp4 = True
            else:
                static4.append(cidr)
        elif a["family"] == "inet6":
            if dynamic or a.get("mngtmpaddr"):
                dhcp6 = True  # SLAAC/DHCPv6: se vuelve a obtener solo
            else:
                static6.append(cidr)
    if not (static4 or dhcp4):
        fail(f"{iface} no tiene IPv4 global; no sé cómo configurar el bridge")

    routes = []
    gw4 = next((r.get("gateway") for r in routes4 if r.get("dev") == iface and r.get("gateway")), None)
    if gw4 and not dhcp4:
        nets = [ipaddress.ip_interface(c).network for c in static4]
        r = {"to": "default", "via": gw4}
        if not any(ipaddress.ip_address(gw4) in n for n in nets):
            r["on-link"] = True  # gateway fuera de la subred (típico de /32)
        routes.append(r)
    if not dhcp4 and not gw4:
        fail(f"{iface} tiene IP fija pero no encuentro el gateway IPv4")
    gw6 = next((r.get("gateway") for r in routes6 if r.get("dev") == iface and r.get("gateway")), None)
    if gw6 and static6 and not dhcp6:
        r6 = {"to": "default", "via": gw6}
        if not ipaddress.ip_address(gw6).is_link_local and \
                not any(ipaddress.ip_address(gw6) in ipaddress.ip_interface(c).network for c in static6):
            r6["on-link"] = True
        routes.append(r6)

    # ---- YAML ----
    q = json.dumps  # cadenas entre comillas: YAML válido y sin sorpresas
    y = ["# Generado por VMPanel (scripts/create-bridge.sh). La configuración anterior está en",
         "# /var/backups/vmpanel-netplan-*/",
         "network:", "  version: 2", "  renderer: networkd", "  ethernets:",
         f"    {iface}:", "      match:", f"        macaddress: {q(mac)}", f"      set-name: {q(iface)}",
         "      dhcp4: false", "      dhcp6: false", "      accept-ra: false",
         "  bridges:", f"    {args.bridge}:", f"      interfaces: [{q(iface)}]", f"      macaddress: {q(mac)}",
         f"      dhcp4: {'true' if dhcp4 else 'false'}", f"      dhcp6: {'true' if dhcp6 else 'false'}"]
    if dhcp6:
        y.append("      accept-ra: true")
    if static4 or static6:
        y.append("      addresses:")
        y += [f"        - {q(c)}" for c in static4 + static6]
    if routes:
        y.append("      routes:")
        for r in routes:
            y.append(f"        - to: {r['to']}")
            y.append(f"          via: {q(r['via'])}")
            if r.get("on-link"):
                y.append("          on-link: true")
    if dns and not dhcp4:
        y.append("      nameservers:")
        y.append(f"        addresses: [{', '.join(q(d) for d in dns)}]")
    y += ["      parameters:", "        stp: false", "        forward-delay: 0"]
    print("\n".join(y))

    print(f"interfaz: {iface} ({mac})", file=sys.stderr)
    print(f"IPv4: {'DHCP' if dhcp4 else ', '.join(static4)}" + (f"  gateway {gw4}" if gw4 and not dhcp4 else ""),
          file=sys.stderr)
    if static6 or dhcp6:
        print(f"IPv6: {'SLAAC/DHCPv6' if dhcp6 else ', '.join(static6)}" + (f"  gateway {gw6}" if gw6 else ""),
              file=sys.stderr)
    if dns and not dhcp4:
        print(f"DNS: {', '.join(dns)}", file=sys.stderr)
    # para el script: interfaz y gateway a comprobar tras aplicar
    print(f"VMPANEL_IFACE={iface}", file=sys.stderr)
    print(f"VMPANEL_GW4={gw4 or ''}", file=sys.stderr)


if __name__ == "__main__":
    main()
