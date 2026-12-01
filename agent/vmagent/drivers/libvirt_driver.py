"""Driver KVM vía libvirt. Discos qcow2, LVM o ZFS (ver storage.py), plantillas cloud en TEMPLATE_DIR."""
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from xml.sax.saxutils import escape, quoteattr

import libvirt  # python3-libvirt

from .. import config, guest, guestnet, nwfilters, routing, storage
from ..cloudinit import build_seed_iso
from .base import (DriverError, VMSpec, backup_path, check_snap_name, migration_files, qemu_img,
                   virtual_size)

STATE_NAMES = {
    libvirt.VIR_DOMAIN_NOSTATE: "unknown", libvirt.VIR_DOMAIN_RUNNING: "running",
    libvirt.VIR_DOMAIN_BLOCKED: "running", libvirt.VIR_DOMAIN_PAUSED: "paused",
    libvirt.VIR_DOMAIN_SHUTDOWN: "stopping", libvirt.VIR_DOMAIN_SHUTOFF: "stopped",
    libvirt.VIR_DOMAIN_CRASHED: "crashed", libvirt.VIR_DOMAIN_PMSUSPENDED: "suspended",
}
log = logging.getLogger("vmagent.libvirt")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _extra_addrs(spec: VMSpec) -> list[str]:
    return [a for fam in (4, 6) for a, _ in spec.extras(fam)]


def _dom_name(uuid: str) -> str:
    return f"vm-{uuid}"


class LibvirtDriver:
    def __init__(self):
        os.makedirs(config.STORAGE_DIR, exist_ok=True)
        os.makedirs(config.TEMPLATE_DIR, exist_ok=True)
        os.makedirs(config.BACKUP_DIR, mode=0o755, exist_ok=True)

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

    def _disk(self, uuid, dom=None) -> storage.Disk:
        """El disco de la VM según su definición (en modo rescate, la guardada antes de entrar)."""
        saved = self._rescue_paths(uuid)[2]
        xml = None
        if os.path.exists(saved):
            with open(saved) as f:
                xml = f.read()
        elif dom is not None:
            xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
        else:
            conn = self._conn()
            try:
                xml = conn.lookupByName(_dom_name(uuid)).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
            except libvirt.libvirtError:
                pass
            finally:
                conn.close()
        if xml is None:
            found = storage.probe(uuid)
            if not found:
                raise DriverError("disco de la VM no encontrado en el nodo")
            return found[0]
        for d in ET.fromstring(xml).findall("./devices/disk[@device='disk']"):
            if d.find("target").get("dev") == "vda":
                src = d.find("source")
                block = d.get("type") == "block"
                return storage.from_source(uuid, src.get("dev" if block else "file"), block)
        raise DriverError("la VM no tiene disco vda")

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
            space = storage.node_space()
            return {
                "driver": "libvirt", "hostname": conn.getHostname(), "cpu_model": model,
                "cpus": cpus, "ram_mb": mem_mb, "ram_free_mb": free_mem,
                "disk_total_gb": space["total_gb"], "disk_free_gb": space["free_gb"],
                "storage": storage.storage_label(),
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
        _, seed = self._paths(spec.uuid)
        tpl = self._template_path(spec.template)
        disk = storage.default_disk(spec.uuid)
        if disk.exists():  # restos de un intento anterior de crear esta misma VM
            disk.delete_all()
        disk.create_from(tpl, storage.image_format(tpl), spec.disk_gb * 1024**3)
        build_seed_iso(spec, seed)
        return disk, seed

    def _domain_xml(self, spec: VMSpec, disk: storage.Disk, seed: str) -> str:
        bridge = spec.bridge or config.DEFAULT_BRIDGE
        routed = spec.network_mode == "routed"
        if routed and not ((spec.ip and spec.gateway) or (spec.ip6 and spec.gateway6)):
            raise DriverError("el modo enrutado necesita una IP y el gateway de las VMs")
        bw = ""
        if spec.net_speed_mbps:
            kbytes = spec.net_speed_mbps * 125  # Mbit/s -> KB/s
            bw = f"<bandwidth><inbound average='{kbytes}'/><outbound average='{kbytes}'/></bandwidth>"
        # nwfilter: impide falsificar MAC/IP/ARP desde la VM (IPv6 incluida, ver nwfilters.py)
        anti_spoof = nwfilters.filterref_xml(spec.ip, spec.ip6, [a for a, _ in spec.extras(4)], [a for a, _ in spec.extras(6)])
        cputune = ""
        if spec.cpu_percent:
            quota = int(100000 * spec.cpu_percent / 100)
            cputune = f"<cputune><period>100000</period><quota>{quota}</quota></cputune>"
        if routed:
            # tap propia sin bridge; libvirt la crea y la borra con la VM (managed)
            nic = (f"<interface type='ethernet'><mac address={quoteattr(spec.mac)}/>"
                   f"<target dev='{routing.tap_name(spec.uuid)}' managed='yes'/><model type='virtio'/>"
                   f"{bw}{anti_spoof}</interface>")
        else:
            nic = (f"<interface type='bridge'><mac address={quoteattr(spec.mac)}/>"
                   f"<source bridge={quoteattr(bridge)}/><model type='virtio'/>{bw}{anti_spoof}</interface>")
        return f"""
<domain type='kvm'>
  <name>{_dom_name(spec.uuid)}</name>
  <uuid>{spec.uuid}</uuid>
  <title>{escape(spec.hostname)}</title>
  {"<metadata>" + routing.metadata_xml(spec.ip, spec.gateway, spec.ip6, spec.gateway6, _extra_addrs(spec)) + "</metadata>" if routed else ""}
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
    {disk.disk_xml()}
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file={quoteattr(seed)}/>
      <target dev='sda' bus='sata'/><readonly/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <target dev='sdb' bus='sata'/><readonly/>
    </disk>
    {nic}
    <serial type='pty'><target port='0'/></serial>
    <console type='pty'><target type='serial' port='0'/></console>
    <channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>
    <input type='tablet' bus='usb'/>
    <graphics type='vnc' port='-1' autoport='yes' listen='{config.VNC_LISTEN}'>
      <listen type='address' address='{config.VNC_LISTEN}'/>
    </graphics>
    <video><model type='virtio'/></video>
    <memballoon model='virtio'><stats period='10'/></memballoon>
    <rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>
  </devices>
</domain>"""

    def create(self, spec: VMSpec):
        disk, seed = self._prepare_disks(spec)
        conn = self._conn()
        try:
            if spec.ip6:
                nwfilters.ensure(conn)
            dom = conn.defineXML(self._domain_xml(spec, disk, seed))
            dom.setAutostart(1)
            dom.create()
            self._after_start(dom)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def reinstall(self, spec: VMSpec):
        self.delete(spec.uuid, purge_backups=False)  # los backups sobreviven a la reinstalación
        self.create(spec)

    # ---------- ISOs ----------
    @staticmethod
    def _iso_path(filename: str) -> str:
        if not SAFE_NAME.match(filename) or not filename.lower().endswith(".iso"):
            raise DriverError("nombre de ISO inválido")
        return os.path.join(config.ISO_DIR, filename)

    def list_isos(self):
        os.makedirs(config.ISO_DIR, exist_ok=True)
        return [{"filename": f, "size": os.path.getsize(os.path.join(config.ISO_DIR, f))}
                for f in sorted(os.listdir(config.ISO_DIR)) if SAFE_NAME.match(f) and f.lower().endswith(".iso")]

    def delete_iso(self, filename: str):
        p = self._iso_path(filename)
        if os.path.exists(p):
            os.remove(p)

    @staticmethod
    def _set_boot(root, iso_first: bool) -> None:
        """Orden de arranque por dispositivo: ISO (sdb) y luego disco, o solo disco.
        (La ISO de cloud-init en sda no es arrancable: por eso no vale <boot dev='cdrom'/>.)"""
        os_el = root.find("os")
        for b in os_el.findall("boot"):
            os_el.remove(b)
        for d in root.findall("./devices/disk"):
            for b in d.findall("boot"):
                d.remove(b)
        if iso_first:
            disks = {d.find("target").get("dev"): d for d in root.findall("./devices/disk")}
            ET.SubElement(disks["sdb"], "boot", order="1")
            ET.SubElement(disks["vda"], "boot", order="2")
        else:
            ET.SubElement(os_el, "boot", dev="hd")

    def mount_iso(self, uuid: str, filename: str | None, boot: bool, restart: bool) -> dict:
        """Monta (o expulsa con filename=None) una ISO en el segundo lector y fija el orden de arranque."""
        source = f"<source file={quoteattr(self._iso_path(filename))}/>" if filename else ""
        if filename and not os.path.isfile(self._iso_path(filename)):
            raise DriverError(f"la ISO {filename} no está en este nodo")
        disk_xml = (f"<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>{source}"
                    f"<target dev='sdb' bus='sata'/><readonly/></disk>")
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            active = bool(dom.isActive())
            has_sdb = "sdb" in self._cdroms(dom)
            out = {"live": False, "restarted": False, "pending_restart": False}
            if has_sdb:
                flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG | (libvirt.VIR_DOMAIN_AFFECT_LIVE if active else 0)
                dom.updateDeviceFlags(disk_xml, flags)
                out["live"] = active
            else:  # VMs anteriores sin segundo lector: se añade a la definición (efectivo al arrancar)
                dom.attachDeviceFlags(disk_xml, libvirt.VIR_DOMAIN_AFFECT_CONFIG)
            before = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
            root = ET.fromstring(before)
            self._set_boot(root, bool(filename and boot))
            boot_changed = self._boot_signature(ET.fromstring(before)) != self._boot_signature(root)
            if boot_changed:
                conn.defineXML(ET.tostring(root, encoding="unicode"))
            # reiniciar solo si hace falta para ARRANCAR desde la ISO (o para que aparezca el lector nuevo);
            # al expulsar, el orden de arranque nuevo ya vale para el próximo arranque
            if active and filename and ((boot_changed and boot) or not has_sdb):
                if restart:
                    self._shutdown_wait(dom)
                    dom = conn.lookupByName(_dom_name(uuid))
                    dom.create()
                    self._after_start(dom)
                    out["restarted"] = True
                else:
                    out["pending_restart"] = True
            return out
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    @staticmethod
    def _boot_signature(root) -> tuple:
        os_boot = tuple(b.get("dev") for b in root.findall("./os/boot"))
        dev_boot = tuple(sorted((d.find("target").get("dev"), b.get("order"))
                                for d in root.findall("./devices/disk") for b in d.findall("boot")))
        return os_boot, dev_boot

    # ---------- modo rescate ----------
    def _rescue_paths(self, uuid: str):
        base = os.path.join(config.STORAGE_DIR, uuid)
        return f"{base}-rescue.qcow2", f"{base}-rescue-seed.iso", f"{base}-prerescue.xml"

    def in_rescue(self, uuid: str) -> bool:
        return os.path.exists(self._rescue_paths(uuid)[2])

    def enter_rescue(self, uuid: str, spec: VMSpec, template: str):
        """Arranca un sistema limpio (capa sobre la plantilla) con la misma red y el disco original como vdb."""
        rdisk, rseed, saved = self._rescue_paths(uuid)
        if os.path.exists(saved):
            raise DriverError("la VM ya está en modo rescate")
        tpl = self._template_path(template)
        fmt = json.loads(qemu_img("info", "--output=json", tpl))["format"]
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            original = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
            qemu_img("create", "-f", "qcow2", "-b", tpl, "-F", fmt, rdisk)
            if virtual_size(rdisk) < 10 * 1024**3:
                qemu_img("resize", rdisk, "10G")
            build_seed_iso(spec, rseed)
            root = ET.fromstring(original)
            disks = {d.find("target").get("dev"): d for d in root.findall("./devices/disk")}
            vdb = copy.deepcopy(disks["vda"])          # el disco del cliente, intacto, como segundo disco
            vdb.find("target").set("dev", "vdb")
            devices = root.find("devices")
            idx = list(devices).index(disks["vda"])
            devices.remove(disks["vda"])                # vda: el sistema de rescate (qcow2 sobre la plantilla)
            devices.insert(idx, ET.fromstring(storage.FileDisk(uuid, rdisk).disk_xml()))
            devices.insert(idx + 1, vdb)
            src = disks["sda"].find("source")
            if src is None:
                src = ET.SubElement(disks["sda"], "source")
            src.set("file", rseed)
            self._set_boot(root, False)
            with open(saved, "w") as f:
                f.write(original)
            try:
                self._shutdown_wait(dom)
                conn.defineXML(ET.tostring(root, encoding="unicode"))
                dom = conn.lookupByName(_dom_name(uuid))
                dom.create()
                self._after_start(dom)
            except Exception:
                conn.defineXML(original)  # dejarla como estaba
                os.remove(saved)
                raise
        except Exception as e:  # noqa: BLE001 - cualquier fallo: no dejar archivos de rescate a medias
            for p in (rdisk, rseed):
                if os.path.exists(p) and not os.path.exists(saved):
                    os.remove(p)
            raise e if isinstance(e, DriverError) else DriverError(str(e))
        finally:
            conn.close()

    def exit_rescue(self, uuid: str):
        rdisk, rseed, saved = self._rescue_paths(uuid)
        if not os.path.exists(saved):
            raise DriverError("la VM no está en modo rescate")
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            self._shutdown_wait(dom)
            with open(saved) as f:
                conn.defineXML(f.read())
            for p in (rdisk, rseed, saved):
                if os.path.exists(p):
                    os.remove(p)
            dom = conn.lookupByName(_dom_name(uuid))
            dom.create()
            self._after_start(dom)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    @staticmethod
    def _cdroms(dom) -> list[str]:
        root = ET.fromstring(dom.XMLDesc(0))
        return [d.find("target").get("dev") for d in root.findall("./devices/disk[@device='cdrom']")]

    # ---------- migración entre nodos ----------
    def _export_tmp(self, uuid: str) -> str:
        return os.path.join(config.STORAGE_DIR, f"{uuid}-export.qcow2")

    def export_prepare(self, uuid: str) -> dict:
        """La VM debe estar apagada. Devuelve sus archivos y la definición de sus snapshots.
        Con LVM/ZFS el disco se vuelca a un qcow2 temporal (el destino puede usar otro almacenamiento);
        los snapshots de volumen no viajan."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            if dom.isActive():
                raise DriverError("la VM tiene que estar apagada para exportarla")
            disk = self._disk(uuid, dom)
            snaps = [s.getXMLDesc(0) for s in dom.listAllSnapshots()] if disk.snapshots == "internal" else []
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()
        files = migration_files(uuid)
        portable = True
        if disk.kind != "file":
            tmp = self._export_tmp(uuid)
            qemu_img("convert", "-f", "raw", "-O", "qcow2", disk.path, tmp + ".part")
            os.replace(tmp + ".part", tmp)
            files["disk.qcow2"] = tmp
            portable = disk.snapshots != "volume" or not disk.snap_names()
        return {"files": files, "snapshots": snaps, "snapshots_portable": portable}

    def export_cleanup(self, uuid: str):
        for p in (self._export_tmp(uuid), self._export_tmp(uuid) + ".part"):
            if os.path.exists(p):
                os.remove(p)

    def define_imported(self, spec: VMSpec, snapshots: list[str], start: bool) -> dict:
        """Tras copiar los archivos: pasar el disco al almacenamiento de este nodo, definir la VM, redefinir
        sus snapshots (si siguen siendo qcow2: viven dentro del archivo) y arrancarla."""
        received, seed = self._paths(spec.uuid)
        qemu_img("check", received)
        disk = storage.default_disk(spec.uuid)
        kept = True
        if disk.kind != "file":
            if disk.exists():
                disk.delete_all()
            disk.create_from(received, "qcow2", virtual_size(received))
            os.remove(received)
            kept, snapshots = not snapshots, []
        else:
            disk = storage.FileDisk(spec.uuid, received)
        conn = self._conn()
        try:
            if spec.ip6:
                nwfilters.ensure(conn)
            dom = conn.defineXML(self._domain_xml(spec, disk, seed))
            dom.setAutostart(1)
            for xml in snapshots:
                dom.snapshotCreateXML(xml, libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE)
            if start:
                dom.create()
                self._after_start(dom)
        except libvirt.libvirtError as e:
            if disk.kind != "file":
                disk.delete_all()
            raise DriverError(str(e))
        finally:
            conn.close()
        return {"snapshots_kept": kept, "storage": disk.kind}

    # ---------- migración en caliente ----------
    def disk_size(self, uuid: str) -> int:
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            if dom.isActive():
                return dom.blockInfo("vda")[0]  # qemu-img no puede abrir un disco en uso
            return self._disk(uuid, dom).size()
        finally:
            conn.close()

    def live_check(self, uuid: str):
        """Lo que impide migrar en caliente (se comprueba antes de copiar nada)."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            if not dom.isActive():
                raise DriverError("la VM tiene que estar encendida (apagada: usa la migración normal)")
            if self.in_rescue(uuid):
                raise DriverError("la VM está en modo rescate")
            disk = self._disk(uuid, dom)
            if dom.listAllSnapshots() or (disk.snapshots == "volume" and disk.snap_names()):
                raise DriverError("la VM tiene snapshots: bórralos o usa la migración normal (en frío)")
            for d in ET.fromstring(dom.XMLDesc(0)).findall("./devices/disk[@device='cdrom']"):
                if d.find("target").get("dev") == "sdb" and d.find("source") is not None:
                    raise DriverError("la VM tiene una ISO montada: expúlsala antes de migrar en caliente")
        finally:
            conn.close()

    def live_prepare(self, spec: VMSpec, disk_bytes: int) -> dict:
        """Destino: disco vacío en el almacenamiento de este nodo y filtros de red. Devuelve el <disk> y el bridge
        que el origen pondrá en la definición que manda."""
        conn = self._conn()
        try:
            try:
                conn.lookupByName(_dom_name(spec.uuid))
                raise DriverError("la VM ya existe en el nodo destino")
            except libvirt.libvirtError:
                pass
            if spec.ip6:
                nwfilters.ensure(conn)
        finally:
            conn.close()
        disk = storage.default_disk(spec.uuid)
        if disk.exists():
            disk.delete_all()  # restos de un intento anterior
        disk.create_empty(disk_bytes)
        return {"disk_xml": disk.disk_xml(), "bridge": spec.bridge or config.DEFAULT_BRIDGE, "storage": disk.kind}

    @staticmethod
    def _retarget(xml: str, disk_xml: str, bridge: str) -> str:
        """La definición de la VM con el disco y el bridge del destino."""
        root = ET.fromstring(xml)
        devices = root.find("devices")
        for i, d in enumerate(list(devices)):
            if d.tag == "disk" and d.get("device") == "disk" and d.find("target").get("dev") == "vda":
                new = ET.fromstring(disk_xml)
                for keep in ("address", "boot", "alias"):  # misma posición en el bus (ABI estable)
                    el = d.find(keep)
                    if el is not None:
                        new.append(el)
                devices.remove(d)
                devices.insert(i, new)
                break
        for iface in devices.findall("interface[@type='bridge']"):
            iface.find("source").set("bridge", bridge)
        return ET.tostring(root, encoding="unicode")

    def live_migrate(self, uuid: str, dest_host: str, disk_xml: str, bridge: str, bandwidth_mib: int = 0,
                     progress: dict | None = None) -> dict:
        """Origen: migración en caliente con copia del disco (NBD) cifrada con TLS, de libvirt a libvirt."""
        from .. import livemig
        self.live_check(uuid)
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            flags_xml = libvirt.VIR_DOMAIN_XML_MIGRATABLE | libvirt.VIR_DOMAIN_XML_SECURE
            live_xml = self._retarget(dom.XMLDesc(flags_xml), disk_xml, bridge)
            persist_xml = self._retarget(dom.XMLDesc(flags_xml | libvirt.VIR_DOMAIN_XML_INACTIVE), disk_xml, bridge)
            host = livemig.host_for_uri(dest_host)
            params = {libvirt.VIR_MIGRATE_PARAM_DEST_XML: live_xml,
                      libvirt.VIR_MIGRATE_PARAM_PERSIST_XML: persist_xml,
                      libvirt.VIR_MIGRATE_PARAM_MIGRATE_DISKS: ["vda"],  # los CD (cloud-init) ya están copiados
                      libvirt.VIR_MIGRATE_PARAM_URI: f"tcp://{host}"}
            if bandwidth_mib:
                params[libvirt.VIR_MIGRATE_PARAM_BANDWIDTH] = int(bandwidth_mib)
            flags = (libvirt.VIR_MIGRATE_LIVE | libvirt.VIR_MIGRATE_PEER2PEER | libvirt.VIR_MIGRATE_PERSIST_DEST
                     | libvirt.VIR_MIGRATE_UNDEFINE_SOURCE | libvirt.VIR_MIGRATE_NON_SHARED_DISK
                     | libvirt.VIR_MIGRATE_TLS | libvirt.VIR_MIGRATE_AUTO_CONVERGE)
            result: dict = {}

            def run():
                c2 = self._conn()  # conexión propia: la principal se usa para leer el progreso
                try:
                    c2.lookupByName(_dom_name(uuid)).migrateToURI3(f"qemu+tls://{host}/system", params, flags)
                except libvirt.libvirtError as e:
                    result["error"] = str(e)
                finally:
                    c2.close()
            import threading
            t = threading.Thread(target=run, daemon=True)
            started = time.monotonic()
            t.start()
            while t.is_alive():
                t.join(2)
                if progress is not None:
                    try:
                        st = dom.jobStats()
                        progress.update(
                            memory_total=st.get("memory_total", 0), memory_done=st.get("memory_processed", 0),
                            disk_total=st.get("disk_total", 0), disk_done=st.get("disk_processed", 0),
                            dirty_rate=st.get("memory_dirty_rate", 0), iteration=st.get("memory_iteration", 0),
                            seconds=int(time.monotonic() - started))
                    except libvirt.libvirtError:
                        pass  # el trabajo terminó entre medias
            if "error" in result:
                raise DriverError(f"la migración en caliente falló: {result['error']}")
            # la VM ya vive en el destino (y no está definida aquí): fuera su disco y la ISO de cloud-init
            disk.delete_all()
            for path in (self._paths(uuid)[1], storage.meta_path(uuid)):
                if os.path.exists(path):
                    os.remove(path)
            return {"seconds": int(time.monotonic() - started)}
        finally:
            conn.close()

    def live_finish(self, uuid: str) -> dict:
        """Destino: tras migrar, arranque automático y rutas del modo enrutado."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            if not dom.isActive():
                raise DriverError("la VM no está encendida en el destino")
            dom.setAutostart(1)
            self._after_start(dom)
            return {"state": "running"}
        finally:
            conn.close()

    def live_abort(self, uuid: str):
        """Destino: deshacer la preparación si la migración no llegó a completarse."""
        conn = self._conn()
        try:
            try:
                dom = conn.lookupByName(_dom_name(uuid))
                if dom.isActive():
                    raise DriverError("la VM está encendida en el destino: no se deshace")
                dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)
            except libvirt.libvirtError:
                pass
        finally:
            conn.close()
        for d in storage.probe(uuid):
            d.delete_all()
        for path in (self._paths(uuid)[1],):
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(os.path.join(config.BACKUP_DIR, uuid), ignore_errors=True)

    # ---------- cambio de plan ----------
    def resize(self, uuid: str, vcpus: int, ram_mb: int, disk_gb: int, cpu_percent: int, net_speed_mbps: int) -> dict:
        """Aplica nuevos recursos. Disco: solo crecer (en caliente). CPU %/red: en caliente.
        vCPU/RAM: cambian la definición y, si la VM está encendida, se apaga ordenadamente y se arranca."""
        out = {"rebooted": False, "disk_grown": False, "fs_grown": False}
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            active = bool(dom.isActive())
            current = dom.blockInfo("vda")[0] if active else disk.size()
            target = disk_gb * 1024**3
            if target < current:
                raise DriverError(f"no se puede reducir el disco ({current // 1024**3} GB -> {disk_gb} GB)")
            if target > current:
                if active:
                    if disk.live_grow_device:  # LVM/ZFS: primero el volumen, luego se avisa a QEMU
                        disk.grow(target)
                    dom.blockResize("vda", target, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
                else:
                    disk.grow(target)
                out["disk_grown"] = True

            flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG | (libvirt.VIR_DOMAIN_AFFECT_LIVE if active else 0)
            quota = int(100000 * cpu_percent / 100) if cpu_percent else -1  # -1 = sin límite
            dom.setSchedulerParametersFlags({"vcpu_period": 100000, "vcpu_quota": quota}, flags)

            root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            cur_vcpus = int(root.findtext("vcpu"))
            mem = root.find("memory")
            cur_mb = int(mem.text) // 1024 if mem.get("unit", "KiB") == "KiB" else int(mem.text)
            if (cur_vcpus, cur_mb) != (vcpus, ram_mb):
                root.find("vcpu").text = str(vcpus)
                for tag in ("memory", "currentMemory"):
                    el = root.find(tag)
                    if el is not None:
                        el.set("unit", "MiB")
                        el.text = str(ram_mb)
                conn.defineXML(ET.tostring(root, encoding="unicode"))
                if active:  # vCPU/RAM solo cambian con un arranque en frío (reset no basta)
                    self._shutdown_wait(dom)
                    dom = conn.lookupByName(_dom_name(uuid))
                    dom.create()
                    self._after_start(dom)
                    out["rebooted"] = True
            if out["disk_grown"] and active and not out["rebooted"]:
                # ampliar partición y sistema de archivos ya (cloud-init lo hace en cada arranque de todos modos)
                try:
                    code, _, _ = guest.run_script(dom, "cloud-init single --name growpart --frequency always >/dev/null 2>&1; "
                                                       "cloud-init single --name resizefs --frequency always >/dev/null 2>&1; exit 0")
                    out["fs_grown"] = code == 0
                except DriverError:
                    pass  # sin agente de QEMU: se amplía en el próximo arranque
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()
        self.set_net_speed(uuid, net_speed_mbps)
        return out

    # ---------- agente de QEMU: contraseña y red sin reinstalar ----------
    def guest_info(self, uuid: str) -> dict:
        conn = self._conn()
        try:
            return guest.info(self._dom(conn, uuid))
        finally:
            conn.close()

    def set_password(self, uuid: str, password: str):
        conn = self._conn()
        try:
            guest.set_password(self._dom(conn, uuid), "root", password)
        finally:
            conn.close()

    def apply_network(self, uuid: str, spec: VMSpec) -> dict:
        """Cambia IPs/MAC de una VM encendida sin reinstalarla (necesita el agente de QEMU dentro)."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            guest.require(dom)
            root = ET.fromstring(dom.XMLDesc(0))
            iface = root.find("./devices/interface")
            current_mode = "routed" if iface.get("type") == "ethernet" else "bridge"
            if spec.network_mode != current_mode:
                raise DriverError("cambiar entre modo bridge y enrutado requiere reinstalar la VM")
            old_mac = iface.find("mac").get("address").lower()
            mac_change = spec.mac.lower() != old_mac
            if spec.network_mode == "routed" and not ((spec.ip and spec.gateway) or (spec.ip6 and spec.gateway6)):
                raise DriverError("el modo enrutado necesita una IP y el gateway de las VMs")

            # 1) dentro de la VM (si cambia la MAC solo se escribe: se aplica al arrancar con la MAC nueva)
            if spec.ip6:
                nwfilters.ensure(conn)
            if not mac_change:
                self._update_host_network(dom, spec)  # rutas nuevas antes de que la VM cambie de IP
            code, out, err = guest.run_script(dom, guestnet.build_script(spec, old_mac, apply=not mac_change))
            if code != 0:
                if not mac_change:
                    self._restore_host_network(dom, root)
                raise DriverError(f"no se pudo cambiar la red dentro de la VM: {(err or out).strip()[-300:]}")

            # 2) cambio de MAC: apagar ordenadamente, redefinir con la MAC nueva y arrancar
            if mac_change:
                self._shutdown_wait(dom)
                xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
                conn.defineXML(self._with_network(xml, spec))
                dom = conn.lookupByName(_dom_name(uuid))
                dom.create()
                self._after_start(dom)
            return {"ok": True, "rebooted": mac_change, "detail": out.strip()[-300:]}
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def _with_network(self, domain_xml: str, spec: VMSpec) -> str:
        """Devuelve el XML del dominio con la MAC, el filtro y los metadatos de red de spec."""
        root = ET.fromstring(domain_xml)
        iface = root.find("./devices/interface")
        iface.find("mac").set("address", spec.mac)
        for fr in iface.findall("filterref"):
            iface.remove(fr)
        ref = nwfilters.filterref_xml(spec.ip, spec.ip6, [a for a, _ in spec.extras(4)], [a for a, _ in spec.extras(6)])
        if ref:
            iface.append(ET.fromstring(ref))
        md = root.find("metadata")
        if md is not None:
            for el in list(md):
                if el.tag.startswith(f"{{{routing.NS}}}"):
                    md.remove(el)
        if spec.network_mode == "routed":
            if md is None:
                md = ET.SubElement(root, "metadata")
            md.append(ET.fromstring(routing.metadata_xml(spec.ip, spec.gateway, spec.ip6, spec.gateway6, _extra_addrs(spec))))
        return ET.tostring(root, encoding="unicode")

    def _update_host_network(self, dom, spec: VMSpec):
        """Sin reiniciar: filtro anti-suplantación con las IPs nuevas, metadatos y rutas (modo enrutado)."""
        flags = libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG
        new_xml = self._with_network(dom.XMLDesc(0), spec)
        new_iface = ET.tostring(ET.fromstring(new_xml).find("./devices/interface"), encoding="unicode")
        dom.updateDeviceFlags(new_iface, flags)
        if spec.network_mode == "routed":
            md = routing.metadata_xml(spec.ip, spec.gateway, spec.ip6, spec.gateway6, _extra_addrs(spec))
            dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, md, "vmpanel", routing.NS, flags)
        else:
            dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, None, None, routing.NS, flags)
        if spec.network_mode == "routed":  # rutas nuevas y fuera las viejas (sin depender de releer el XML)
            routing.apply(routing.tap_name(spec.uuid), spec.ip, spec.gateway, spec.ip6, spec.gateway6, _extra_addrs(spec))

    def _restore_host_network(self, dom, old_root):
        try:
            flags = libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG
            dom.updateDeviceFlags(ET.tostring(old_root.find("./devices/interface"), encoding="unicode"), flags)
            md = old_root.find(f"./metadata/{{{routing.NS}}}net")
            if md is not None:
                dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, ET.tostring(md, encoding="unicode"),
                                "vmpanel", routing.NS, flags)
            self._after_start(dom)
        except Exception as e:  # noqa: BLE001
            log.warning("no se pudo restaurar la red del host: %s", e)

    def _shutdown_wait(self, dom, timeout=90):
        if not dom.isActive():
            return
        dom.shutdown()
        deadline = time.monotonic() + timeout
        while dom.isActive() and time.monotonic() < deadline:
            time.sleep(1)
        if dom.isActive():
            dom.destroy()  # no respondió al apagado ordenado

    # ---------- red enrutada ----------
    def _after_start(self, dom):
        """Tras encender una VM: si es enrutada, configurar su tap (gateway y ruta /32) al momento."""
        try:  # memoria «en uso» vista desde dentro de la VM para las gráficas (también en VMs antiguas)
            dom.setMemoryStatsPeriod(10, libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG)
        except (libvirt.libvirtError, AttributeError):
            pass
        try:
            cfg = routing.routed_config(dom.XMLDesc(0))
            if cfg:
                routing.apply(cfg["tap"], cfg["ip"], cfg["gateway"], cfg["ip6"], cfg["gateway6"], cfg["extra"])
        except Exception as e:  # noqa: BLE001 - el bucle de reconciliación lo reintentará
            log.warning("red enrutada: %s", e)

    def start_routing(self):
        import threading
        threading.Thread(target=routing.loop, args=(self._conn, config.ROUTED_INTERVAL),
                         daemon=True, name="routing").start()

    def action(self, uuid: str, action: str):
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            running = dom.isActive()
            if action == "start":
                if not running:
                    dom.create()
                    self._after_start(dom)
            elif action == "stop":  # apagado forzado
                if running:
                    dom.destroy()
            elif action == "shutdown":  # apagado ACPI
                if running:
                    dom.shutdown()
            elif action == "reboot":
                if running:
                    dom.reset(0)  # la tap se conserva
                else:
                    dom.create()
                    self._after_start(dom)
            else:
                raise DriverError("acción desconocida")
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def delete(self, uuid: str, purge_backups: bool = True):
        conn = self._conn()
        disks = []
        try:
            try:
                dom = conn.lookupByName(_dom_name(uuid))
            except libvirt.libvirtError:
                dom = None  # ya no existe
            if dom is not None:
                disks = [self._disk(uuid, dom)]
                if dom.isActive():
                    dom.destroy()
                dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
                                  | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA)
        finally:
            conn.close()
        for d in disks or storage.probe(uuid):
            d.delete_all()
        for p in (*self._paths(uuid), *self._rescue_paths(uuid), self._export_tmp(uuid), storage.meta_path(uuid)):
            if os.path.exists(p):
                os.remove(p)
        if purge_backups:
            shutil.rmtree(os.path.join(config.BACKUP_DIR, uuid), ignore_errors=True)

    # ---------- tráfico y velocidad de red ----------
    def raw_traffic(self, only_uuid=None):
        """{uuid: (dispositivo_tap, rx_bytes, tx_bytes)} de las VMs encendidas."""
        conn = self._conn()
        try:
            out = {}
            for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE):
                name = dom.name()
                if not name.startswith("vm-"):
                    continue
                uuid = name[3:]
                if only_uuid and uuid != only_uuid:
                    continue
                tgt = ET.fromstring(dom.XMLDesc(0)).find("./devices/interface/target")
                if tgt is None:
                    continue
                try:
                    st = dom.interfaceStats(tgt.get("dev"))
                except libvirt.libvirtError:
                    continue  # la VM se apagó entre medias
                out[uuid] = (tgt.get("dev"), st[0], st[4])
            return out
        finally:
            conn.close()

    def set_net_speed(self, uuid: str, mbps: int):
        """Cambia el límite de red en caliente y en la definición (0 = sin límite)."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            mac = ET.fromstring(dom.XMLDesc(0)).find("./devices/interface/mac").get("address")
            kbytes = mbps * 125
            params = {"inbound.average": kbytes, "outbound.average": kbytes}
            flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
            if dom.isActive():
                flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
            dom.setInterfaceParameters(mac, params, flags)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    # ---------- snapshots ----------
    # qcow2: internos (libvirt), con la RAM si la VM está encendida.
    # LVM thin / ZFS: del volumen (solo disco); con la VM encendida se congelan los sistemas de archivos
    # (agente de QEMU) durante el instante del snapshot. Los datos (descripción, fecha) van en un JSON.
    def snapshot_list(self, uuid: str):
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            if disk.snapshots == "volume":
                meta = storage.meta_load(uuid)
                return [{"name": n, "state": meta.get(n, {}).get("state", "shutoff"),
                         "created": meta.get(n, {}).get("created", 0),
                         "description": meta.get(n, {}).get("description", "")} for n in disk.snap_names()]
            if disk.snapshots == "none":
                return []
            out = []
            for snap in dom.listAllSnapshots():
                root = ET.fromstring(snap.getXMLDesc())
                out.append({"name": snap.getName(), "state": root.findtext("state"),
                            "created": int(root.findtext("creationTime") or 0),
                            "description": root.findtext("description") or ""})
            return out
        finally:
            conn.close()

    def snapshot_create(self, uuid: str, name: str, description: str = ""):
        check_snap_name(name)
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            if disk.snapshots == "none":
                raise DriverError("este almacenamiento no admite snapshots (LVM sin thin pool); usa backups")
            if disk.snapshots == "volume":
                active = bool(dom.isActive())
                frozen = False
                if active:
                    try:
                        frozen = dom.fsFreeze() > 0
                    except libvirt.libvirtError:
                        pass  # sin agente de QEMU: snapshot «como si se fuera la luz» (coherente a nivel de disco)
                try:
                    disk.snap_create(name)
                finally:
                    if frozen:
                        try:
                            dom.fsThaw()
                        except libvirt.libvirtError as e:
                            log.error("no se pudo descongelar %s: %s", uuid, e)
                meta = storage.meta_load(uuid)
                meta[name] = {"description": description[:200], "created": int(time.time()),
                              "state": "running" if active else "shutoff"}
                storage.meta_save(uuid, meta)
                return
            # con la VM encendida se guarda también la RAM (checkpoint completo);
            # el CD de cloud-init es de solo lectura y se excluye
            memory = "internal" if dom.isActive() else "no"
            skip = "".join(f"<disk name='{t}' snapshot='no'/>" for t in self._cdroms(dom))
            xml = (f"<domainsnapshot><name>{name}</name><description>{escape(description[:200])}</description>"
                   f"<memory snapshot='{memory}'/><disks><disk name='vda' snapshot='internal'/>"
                   f"{skip}</disks></domainsnapshot>")
            dom.snapshotCreateXML(xml, libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_ATOMIC)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def snapshot_revert(self, uuid: str, name: str) -> list[str]:
        """Vuelve al snapshot y deja la VM encendida. Devuelve los snapshots que se han perdido
        (ZFS solo puede volver al último: los posteriores se destruyen)."""
        check_snap_name(name)
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            if disk.snapshots == "volume":
                if name not in disk.snap_names():
                    raise DriverError("snapshot no encontrado")
                if dom.isActive():
                    dom.destroy()  # solo hay disco: la VM arranca de nuevo desde él
                removed = disk.snap_revert(name)
                if removed:
                    meta = storage.meta_load(uuid)
                    for n in removed:
                        meta.pop(n, None)
                    storage.meta_save(uuid, meta)
                dom.create()
                self._after_start(dom)
                return removed
            snap = dom.snapshotLookupByName(name)
            state = ET.fromstring(snap.getXMLDesc()).findtext("state")
            if dom.isActive() and state == "shutoff":
                dom.destroy()  # snapshot tomado en frío: apagar antes de volver a él
            dom.revertToSnapshot(snap, libvirt.VIR_DOMAIN_SNAPSHOT_REVERT_RUNNING)
            self._after_start(dom)
            return []
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def snapshot_delete(self, uuid: str, name: str):
        check_snap_name(name)
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            if disk.snapshots == "volume":
                disk.snap_delete(name)
                meta = storage.meta_load(uuid)
                if meta.pop(name, None) is not None:
                    storage.meta_save(uuid, meta)
                return
            try:
                snap = dom.snapshotLookupByName(name)
            except libvirt.libvirtError:
                return  # ya no existe
            snap.delete(0)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    # ---------- backups (copia completa comprimida) ----------
    def backup_create(self, uuid: str, backup_id: int):
        final = backup_path(uuid, backup_id)
        os.makedirs(os.path.dirname(final), mode=0o755, exist_ok=True)
        tmp, part = final + ".tmp", final + ".part"
        try:
            conn = self._conn()
            try:
                dom = self._dom(conn, uuid)
                if dom.isActive():
                    self._live_backup(dom, tmp)  # en caliente, sin parar la VM
                    source, fmt = tmp, "qcow2"
                else:
                    d = self._disk(uuid, dom)
                    source, fmt = d.path, d.fmt
            finally:
                conn.close()
            qemu_img("convert", "-c", "-f", fmt, "-O", "qcow2", source, part)
            os.replace(part, final)
        finally:
            for p in (tmp, part):
                if os.path.exists(p):
                    os.remove(p)
        return {"size_bytes": os.path.getsize(final)}

    def _live_backup(self, dom, target: str):
        if os.path.exists(target):
            os.remove(target)
        skip = "".join(f"<disk name='{t}' backup='no'/>" for t in self._cdroms(dom))
        xml = (f"<domainbackup mode='push'><disks>"
               f"<disk name='vda' backup='yes' type='file'><driver type='qcow2'/><target file={quoteattr(target)}/></disk>"
               f"{skip}</disks></domainbackup>")
        try:
            dom.backupBegin(xml, None, 0)
            while dom.jobInfo()[0] != libvirt.VIR_DOMAIN_JOB_NONE:
                time.sleep(2)
            try:
                stats = dom.jobStats(libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED)
            except libvirt.libvirtError:
                stats = {}
        except libvirt.libvirtError as e:
            raise DriverError(f"backup en caliente falló: {e}")
        if stats.get("type") in (libvirt.VIR_DOMAIN_JOB_FAILED, libvirt.VIR_DOMAIN_JOB_CANCELLED):
            raise DriverError("backup en caliente falló o se canceló (¿se apagó la VM?)")
        if not os.path.exists(target):
            raise DriverError("backup en caliente no generó el archivo")
        qemu_img("check", target)

    @contextmanager
    def backup_source(self, uuid: str):
        """Imagen coherente del disco para un backup incremental: el disco tal cual si la VM está apagada,
        o una copia en caliente (backup de libvirt) si está encendida. Devuelve (ruta, formato)."""
        tmp = os.path.join(config.BACKUP_DIR, uuid, ".live.qcow2")
        os.makedirs(os.path.dirname(tmp), mode=0o700, exist_ok=True)
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            live = bool(dom.isActive())
            if live:
                self._live_backup(dom, tmp)
        finally:
            conn.close()
        try:
            yield (tmp, "qcow2") if live else (disk.path, disk.fmt)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def backup_restore(self, uuid: str, backup_id: int, disk_gb: int, src: str | None = None):
        src = src or backup_path(uuid, backup_id)
        if not os.path.isfile(src):
            raise DriverError("el archivo de backup no existe en el nodo")
        self.restore_disk(uuid, src, "qcow2", disk_gb)

    def restore_disk(self, uuid: str, src: str, fmt: str, disk_gb: int):
        """Sustituye el disco de la VM por la imagen src (formato explícito: nunca se adivina)."""
        conn = self._conn()
        try:
            dom = self._dom(conn, uuid)
            disk = self._disk(uuid, dom)
            if dom.isActive():
                dom.destroy()
            # los snapshots internos viven en el disco que se va a sustituir
            for snap in dom.listAllSnapshots():
                snap.delete(libvirt.VIR_DOMAIN_SNAPSHOT_DELETE_METADATA_ONLY)
            disk.replace_from(src, fmt, disk_gb * 1024**3)  # LVM/ZFS: también borra sus snapshots
            dom.create()
            self._after_start(dom)
        except libvirt.libvirtError as e:
            raise DriverError(str(e))
        finally:
            conn.close()

    def export_image(self, src: str, fmt: str, dest: str):
        """Imagen descargable para el cliente: qcow2 comprimido."""
        qemu_img("convert", "-c", "-f", fmt, "-O", "qcow2", src, dest)

    def backup_delete(self, uuid: str, backup_id: int):
        p = backup_path(uuid, backup_id)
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

    def all_stats(self) -> dict:
        """Contadores acumulados de todas las VMs encendidas, en una sola llamada a libvirt (para las gráficas):
        {uuid: {cpu_ns, vcpus, mem_used_mb, mem_total_mb, rd_bytes, wr_bytes, rx_bytes, tx_bytes}}."""
        conn = self._conn()
        try:
            wanted = (libvirt.VIR_DOMAIN_STATS_CPU_TOTAL | libvirt.VIR_DOMAIN_STATS_BALLOON | libvirt.VIR_DOMAIN_STATS_VCPU
                      | libvirt.VIR_DOMAIN_STATS_INTERFACE | libvirt.VIR_DOMAIN_STATS_BLOCK)
            out = {}
            for dom, st in conn.getAllDomainStats(wanted, libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE):
                name = dom.name()
                if not name.startswith("vm-"):
                    continue
                total_kb = st.get("balloon.current", 0)
                if "balloon.available" in st and "balloon.unused" in st:  # lo que ve la VM (agente de balloon)
                    used_kb = st["balloon.available"] - st["balloon.unused"]
                else:
                    used_kb = st.get("balloon.rss", 0)  # sin datos del invitado: memoria que ocupa en el host
                rd = wr = rx = tx = 0
                for i in range(st.get("block.count", 0)):
                    if st.get(f"block.{i}.name", "").startswith("vd"):  # discos, no los CD
                        rd += st.get(f"block.{i}.rd.bytes", 0)
                        wr += st.get(f"block.{i}.wr.bytes", 0)
                for i in range(st.get("net.count", 0)):
                    rx += st.get(f"net.{i}.rx.bytes", 0)
                    tx += st.get(f"net.{i}.tx.bytes", 0)
                out[name[3:]] = {"cpu_ns": st.get("cpu.time", 0), "vcpus": st.get("vcpu.current", 1),
                                 "mem_used_mb": max(0, used_kb) // 1024, "mem_total_mb": total_kb // 1024,
                                 "rd_bytes": rd, "wr_bytes": wr, "rx_bytes": rx, "tx_bytes": tx}
            return out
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
