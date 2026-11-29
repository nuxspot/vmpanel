"""Driver KVM vía libvirt. Discos qcow2 en STORAGE_DIR, plantillas cloud en TEMPLATE_DIR."""
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import libvirt  # python3-libvirt

from .. import config
from ..cloudinit import build_seed_iso
from .base import DriverError, VMSpec

STATE_NAMES = {
    libvirt.VIR_DOMAIN_NOSTATE: "unknown", libvirt.VIR_DOMAIN_RUNNING: "running",
    libvirt.VIR_DOMAIN_BLOCKED: "running", libvirt.VIR_DOMAIN_PAUSED: "paused",
    libvirt.VIR_DOMAIN_SHUTDOWN: "stopping", libvirt.VIR_DOMAIN_SHUTOFF: "stopped",
    libvirt.VIR_DOMAIN_CRASHED: "crashed", libvirt.VIR_DOMAIN_PMSUSPENDED: "suspended",
}
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _dom_name(uuid: str) -> str:
    return f"vm-{uuid}"


class LibvirtDriver:
    def __init__(self):
        os.makedirs(config.STORAGE_DIR, exist_ok=True)
        os.makedirs(config.TEMPLATE_DIR, exist_ok=True)

    # ---------- utilidades ----------
    def _conn(self):
        conn = libvirt.open(config.LIBVIRT_URI)
        if conn is None:
            raise DriverError("no se pudo conectar a libvirt")
        return conn

    def _dom(self, conn, uuid):
        try:
            return conn.lookupByName(_dom_name(uuid))
        except libvirt.libvirtError:
            raise DriverError("VM no encontrada en el nodo")

    def _paths(self, uuid):
        return (os.path.join(config.STORAGE_DIR, f"{uuid}.qcow2"),
                os.path.join(config.STORAGE_DIR, f"{uuid}-seed.iso"))

    def _template_path(self, template):
        if not SAFE_NAME.match(template):
            raise DriverError("nombre de plantilla inválido")
        path = os.path.join(config.TEMPLATE_DIR, template)
        if not os.path.isfile(path):
            raise DriverError(f"plantilla no encontrada en el nodo: {template}")
        return path

    # ---------- información del nodo ----------
    def node_info(self):
        conn = self._conn()
        try:
            model, mem_mb, cpus, *_ = conn.getInfo()
            free_mem = conn.getFreeMemory() // (1024 * 1024)
            st = os.statvfs(config.STORAGE_DIR)
            return {
                "driver": "libvirt", "hostname": conn.getHostname(), "cpu_model": model,
                "cpus": cpus, "ram_mb": mem_mb, "ram_free_mb": free_mem,
                "disk_total_gb": st.f_blocks * st.f_frsize // 1024**3,
                "disk_free_gb": st.f_bavail * st.f_frsize // 1024**3,
                "libvirt_version": conn.getLibVersion(),
                "vms": len(conn.listAllDomains()),
            }
        finally:
            conn.close()

    def list_templates(self):
        return sorted(f for f in os.listdir(config.TEMPLATE_DIR)
                      if SAFE_NAME.match(f) and f.endswith((".img", ".qcow2")))

    # ---------- ciclo de vida ----------
    def _prepare_disks(self, spec: VMSpec):
        disk, seed = self._paths(spec.uuid)
        tpl = self._template_path(spec.template)
        # copia completa (no backing file) para que la VM no dependa de la plantilla
        subprocess.run(["qemu-img", "convert", "-O", "qcow2", tpl, disk], check=True, capture_output=True)
        subprocess.run(["qemu-img", "resize", disk, f"{spec.disk_gb}G"], check=True, capture_output=True)
        build_seed_iso(spec, seed)
        return disk, seed

    def _domain_xml(self, spec: VMSpec, disk: str, seed: str) -> str:
        bridge = spec.bridge or config.DEFAULT_BRIDGE
        bw = ""
        if spec.net_speed_mbps:
            kbytes = spec.net_speed_mbps * 125  # Mbit/s -> KB/s
            bw = f"<bandwidth><inbound average='{kbytes}'/><outbound average='{kbytes}'/></bandwidth>"
        anti_spoof = ""
        if spec.ip:
            # nwfilter clean-traffic: impide falsificar IP/MAC/ARP desde la VM
            anti_spoof = (f"<filterref filter='clean-traffic'>"
                          f"<parameter name='IP' value={quoteattr(spec.ip)}/></filterref>")
        cputune = ""
        if spec.cpu_percent:
            quota = int(100000 * spec.cpu_percent / 100)
            cputune = f"<cputune><period>100000</period><quota>{quota}</quota></cputune>"
        return f"""
<domain type='kvm'>
  <name>{_dom_name(spec.uuid)}</name>
  <uuid>{spec.uuid}</uuid>
  <title>{escape(spec.hostname)}</title>
  <memory unit='MiB'>{spec.ram_mb}</memory>
  <currentMemory unit='MiB'>{spec.ram_mb}</currentMemory>
  <vcpu placement='static'>{spec.vcpus}</vcpu>
  {cputune}
  <os><type arch='x86_64' machine='q35'>hvm</type><boot dev='hd'/></os>
  <features><acpi/><apic/></features>
  <cpu mode='host-passthrough' check='none'/>
  <clock offset='utc'/>
  <on_poweroff>destroy</on_poweroff><on_reboot>restart</on_reboot><on_crash>restart</on_crash>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2' cache='none' discard='unmap'/>
      <source file={quoteattr(disk)}/>
      <target dev='vda' bus='virtio'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file={quoteattr(seed)}/>
      <target dev='sda' bus='sata'/><readonly/>
    </disk>
    <interface type='bridge'>
      <mac address={quoteattr(spec.mac)}/>
      <source bridge={quoteattr(bridge)}/>
      <model type='virtio'/>
      {bw}{anti_spoof}
    </interface>
    <serial type='pty'><target port='0'/></serial>
    <console type='pty'><target type='serial' port='0'/></console>
    <channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>
    <input type='tablet' bus='usb'/>
    <graphics type='vnc' port='-1' autoport='yes' listen='{config.VNC_LISTEN}'>
      <listen type='address' address='{config.VNC_LISTEN}'/>
    </graphics>
    <video><model type='virtio'/></video>
    <memballoon model='virtio'/>
    <rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>
  </devices>
</domain>"""

    def create(self, spec: VMSpec):
        disk, seed = self._prepare_disks(spec)
        conn = self._conn()
        try:
            dom = conn.defineXML(self._domain_xml(spec, disk, seed))
            dom.setAutostart(1)
            dom.create()
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def reinstall(self, spec: VMSpec):
        self.delete(spec.uuid)
        self.create(spec)

    def action(self, uuid: str, action: str):
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            running = dom.isActive()
            if action == "start":
                if not running:
                    dom.create()
            elif action == "stop":  # apagado forzado
                if running:
                    dom.destroy()
            elif action == "shutdown":  # apagado ACPI
                if running:
                    dom.shutdown()
            elif action == "reboot":
                if running:
                    dom.reset(0)
                else:
                    dom.create()
            else:
                raise DriverError("acción desconocida")
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def delete(self, uuid: str):
        conn = self._conn()
        try:
            try:
                dom = conn.lookupByName(_dom_name(uuid))
                if dom.isActive():
                    dom.destroy()
                dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)
            except libvirt.libvirtError:
                pass  # ya no existe
        finally:
            conn.close()
        for p in self._paths(uuid):
            if os.path.exists(p):
                os.remove(p)

    def status(self, uuid: str):
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            state, _ = dom.state()
            return {"state": STATE_NAMES.get(state, "unknown"), "vnc_port": self._vnc_port(dom)}
        finally:
            conn.close()

    def _vnc_port(self, dom):
        root = ET.fromstring(dom.XMLDesc(0))
        g = root.find("./devices/graphics[@type='vnc']")
        if g is None:
            return None
        port = int(g.get("port", "-1"))
        return port if port > 0 else None

    def vnc_port(self, uuid: str):
        conn = self._conn()
        try:
            return self._vnc_port(self._dom(conn, uuid))
        finally:
            conn.close()

    def stats(self, uuid: str):
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            if not dom.isActive():
                return {"state": "stopped"}

            def sample():
                state, maxmem, mem, ncpu, cputime = dom.info()
                return cputime, time.monotonic(), ncpu

            c1, t1, ncpu = sample()
            time.sleep(0.5)
            c2, t2, _ = sample()
            cpu_pct = (c2 - c1) / ((t2 - t1) * 1e9 * ncpu) * 100
            mem = dom.memoryStats()
            used_mb = None
            if "available" in mem and "unused" in mem:
                used_mb = (mem["available"] - mem["unused"]) // 1024
            rd_req, rd_bytes, wr_req, wr_bytes, _ = dom.blockStats("vda")
            root = ET.fromstring(dom.XMLDesc(0))
            tgt = root.find("./devices/interface/target")
            net = dom.interfaceStats(tgt.get("dev")) if tgt is not None else (0,) * 8
            return {
                "state": "running", "cpu_percent": round(max(0.0, cpu_pct), 1),
                "ram_used_mb": used_mb, "ram_total_mb": mem.get("actual", 0) // 1024,
                "disk_read_bytes": rd_bytes, "disk_write_bytes": wr_bytes,
                "net_rx_bytes": net[0], "net_tx_bytes": net[4],
            }
        finally:
            conn.close()
