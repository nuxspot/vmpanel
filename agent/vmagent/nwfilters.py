"""Filtros anti-suplantación de libvirt (nwfilter) con soporte IPv6.

El «clean-traffic» de libvirt descarta todo lo que no sea IPv4/ARP (no-other-l2-traffic), así que una VM
con IPv6 no tendría conectividad. Y su «no-ipv6-spoofing» bloquea el NDP desde direcciones de enlace
local, sin el cual la VM no encuentra su gateway. Estos filtros mantienen la misma protección y permiten:
  - origen fe80::/10 (enlace local: NDP, nunca se enruta)
  - origen :: con ICMPv6 (detección de direcciones duplicadas)
  - origen = la IPv6 de la VM ($IPV6)
Uso: VMs solo IPv4 -> clean-traffic (el de libvirt); IPv4+IPv6 -> vmpanel-clean-traffic;
     solo IPv6 -> vmpanel-clean-traffic-v6.
"""

FILTERS = {
    "vmpanel-no-ipv6-spoofing": """<filter name='vmpanel-no-ipv6-spoofing' chain='ipv6-ip' priority='-610'>
  <rule direction='out' action='return' priority='100'>
    <ipv6 srcipaddr='fe80::' srcipmask='10'/>
  </rule>
  <rule direction='out' action='return' priority='110'>
    <ipv6 srcipaddr='::' srcipmask='128' protocol='icmpv6'/>
  </rule>
  <rule direction='out' action='return' priority='500'>
    <ipv6 srcipaddr='$IPV6'/>
  </rule>
  <rule direction='out' action='drop' priority='1000'/>
</filter>""",
    "vmpanel-clean-traffic": """<filter name='vmpanel-clean-traffic' chain='root'>
  <filterref filter='no-mac-spoofing'/>
  <filterref filter='no-ip-spoofing'/>
  <rule direction='out' action='accept' priority='-650'>
    <mac protocolid='ipv4'/>
  </rule>
  <filterref filter='allow-incoming-ipv4'/>
  <filterref filter='no-arp-spoofing'/>
  <rule action='accept' direction='inout' priority='-500'>
    <mac protocolid='arp'/>
  </rule>
  <filterref filter='vmpanel-no-ipv6-spoofing'/>
  <rule direction='out' action='accept' priority='-600'>
    <mac protocolid='ipv6'/>
  </rule>
  <filterref filter='allow-incoming-ipv6'/>
  <filterref filter='no-other-l2-traffic'/>
  <filterref filter='qemu-announce-self'/>
</filter>""",
    "vmpanel-clean-traffic-v6": """<filter name='vmpanel-clean-traffic-v6' chain='root'>
  <filterref filter='no-mac-spoofing'/>
  <filterref filter='vmpanel-no-ipv6-spoofing'/>
  <rule direction='out' action='accept' priority='-600'>
    <mac protocolid='ipv6'/>
  </rule>
  <filterref filter='allow-incoming-ipv6'/>
  <filterref filter='no-other-l2-traffic'/>
  <filterref filter='qemu-announce-self'/>
</filter>""",
}


def ensure(conn):
    """Define (o actualiza) los filtros en libvirt. Idempotente; el orden importa (dependencias primero)."""
    for xml in FILTERS.values():
        conn.nwfilterDefineXML(xml)


def filterref_xml(ip: str | None, ip6: str | None, extra4=(), extra6=()) -> str:
    """Con IPs adicionales, el parámetro se repite (libvirt crea las reglas para cada valor)."""
    from xml.sax.saxutils import quoteattr

    if not ip and not ip6:
        return ""
    name = "clean-traffic" if not ip6 else ("vmpanel-clean-traffic" if ip else "vmpanel-clean-traffic-v6")
    params = ""
    if ip:
        for a in [ip, *extra4]:
            params += f"<parameter name='IP' value={quoteattr(a)}/>"
    if ip6:
        for a in [ip6, *extra6]:
            params += f"<parameter name='IPV6' value={quoteattr(a)}/>"
    return f"<filterref filter='{name}'>{params}</filterref>"
