"""Driver simulado para desarrollar el panel sin KVM. Guarda el estado en un JSON."""
import json
import os
import random
import shutil
import threading
import time
from contextlib import contextmanager

from .. import config
from .base import DriverError, VMSpec, backup_path, check_snap_name, migration_files, migration_path

_lock = threading.Lock()
STATE_FILE = os.environ.get("VMAGENT_MOCK_STATE", "/tmp/vmagent-mock.json")


class MockDriver:
    def _load(self):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                return json.load(f)
        return {}

    def _save(self, data):
        with open(STATE_FILE, "w") as f:
            json.dump(data, f)

    def node_info(self):
        vms = self._load()
        return {"driver": "mock", "hostname": "mock-node", "cpu_model": "Mock CPU", "cpus": 16,
                "ram_mb": 65536, "ram_free_mb": 65536 - sum(v["ram_mb"] for v in vms.values()),
                "disk_total_gb": 2000, "disk_free_gb": 2000 - sum(v["disk_gb"] for v in vms.values()),
                "libvirt_version": 0, "vms": len(vms), "storage": "qcow2 (simulado)"}

    def list_templates(self):
        return ["ubuntu-24.04.img", "ubuntu-22.04.img", "debian-12.qcow2", "almalinux-9.qcow2"]

    def create(self, spec: VMSpec):
        time.sleep(float(os.environ.get("VMAGENT_MOCK_SLOW", "2")))  # simula la copia del disco
        # disco y seed "reales" (pequeños) para poder probar la migración entre nodos
        for name in ("disk.qcow2", "seed.iso"):
            p = migration_path(spec.uuid, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(spec.uuid.encode() + os.urandom(512 * 1024 if name == "disk.qcow2" else 4096))
        with _lock:
            d = self._load()
            d[spec.uuid] = {"state": "running", "ram_mb": spec.ram_mb, "disk_gb": spec.disk_gb,
                            "vcpus": spec.vcpus, "net_speed_mbps": spec.net_speed_mbps,
                            "net": {"mode": spec.network_mode, "ip": spec.ip, "prefix": spec.prefix,
                                    "gateway": spec.gateway, "mac": spec.mac, "ip6": spec.ip6,
                                    "prefix6": spec.prefix6 if spec.ip6 else None,
                                    "gateway6": spec.gateway6, "extra_ips": spec.extra_ips}}
            self._save(d)

    def reinstall(self, spec: VMSpec):
        self.delete(spec.uuid, purge_backups=False)  # los backups sobreviven a la reinstalación
        self.create(spec)

    def action(self, uuid, action):
        with _lock:
            d = self._load()
            if uuid not in d:
                raise DriverError("VM no encontrada en el nodo")
            new_state = {"start": "running", "reboot": "running"}.get(action, "stopped")
            if new_state != d[uuid]["state"] and "tap" in d[uuid]:
                n = int(d[uuid]["tap"]["dev"][4:]) + 1
                d[uuid]["tap"] = {"dev": f"vnet{n}", "rx": 0, "tx": 0}
            d[uuid]["state"] = new_state
            self._save(d)

    def delete(self, uuid, purge_backups=True):
        for name in ("disk.qcow2", "seed.iso"):
            p = migration_path(uuid, name)
            if os.path.exists(p):
                os.remove(p)
        if purge_backups:
            shutil.rmtree(os.path.join(config.BACKUP_DIR, uuid), ignore_errors=True)
        with _lock:
            d = self._load()
            d.pop(uuid, None)
            self._save(d)

    def status(self, uuid):
        d = self._load()
        if uuid not in d:
            raise DriverError("VM no encontrada en el nodo")
        return {"state": d[uuid]["state"], "vnc_port": None}

    def vnc_port(self, uuid):
        # para probar el proxy de consola: VMAGENT_MOCK_VNC_PORT=5900 con un servidor VNC real o falso
        port = os.environ.get("VMAGENT_MOCK_VNC_PORT")
        return int(port) if port and uuid in self._load() else None

    def stats(self, uuid):
        v = self._load().get(uuid)
        if not v:
            raise DriverError("VM no encontrada en el nodo")
        if v["state"] != "running":
            return {"state": v["state"]}
        return {"state": "running", "cpu_percent": round(random.uniform(1, 40), 1),
                "ram_used_mb": int(v["ram_mb"] * random.uniform(0.2, 0.7)), "ram_total_mb": v["ram_mb"],
                "disk_read_bytes": random.randint(10**8, 10**10), "disk_write_bytes": random.randint(10**8, 10**10),
                "net_rx_bytes": random.randint(10**8, 10**11), "net_tx_bytes": random.randint(10**8, 10**10)}

    # ---- snapshots / backups simulados ----
    def _vm(self, d, uuid):
        if uuid not in d:
            raise DriverError("VM no encontrada en el nodo")
        return d[uuid]

    def snapshot_list(self, uuid):
        v = self._vm(self._load(), uuid)
        return list(v.get("snapshots", {}).values())

    def snapshot_create(self, uuid, name, description=""):
        check_snap_name(name)
        time.sleep(1)
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            v.setdefault("snapshots", {})[name] = {
                "name": name, "description": description, "created": int(time.time()),
                "state": "running" if v["state"] == "running" else "shutoff"}
            self._save(d)

    def snapshot_revert(self, uuid, name):
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            if name not in v.get("snapshots", {}):
                raise DriverError("snapshot no encontrado")
            v["state"] = "running"
            self._save(d)

    def snapshot_delete(self, uuid, name):
        with _lock:
            d = self._load()
            self._vm(d, uuid).get("snapshots", {}).pop(name, None)
            self._save(d)

    def backup_create(self, uuid, backup_id):
        if os.environ.get("VMAGENT_MOCK_BACKUP_FAIL"):
            raise DriverError("fallo simulado de backup")
        time.sleep(float(os.environ.get("VMAGENT_MOCK_SLOW", "2")))
        with _lock:
            self._vm(self._load(), uuid)
        # archivo real (pequeño) para poder probar la subida/descarga remota
        path = backup_path(uuid, backup_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(uuid.encode() + os.urandom(256 * 1024))
        return {"size_bytes": os.path.getsize(path)}

    def backup_restore(self, uuid, backup_id, disk_gb, src=None):
        src = src or backup_path(uuid, backup_id)
        if not os.path.isfile(src):
            raise DriverError("el archivo de backup no existe en el nodo")
        with open(src, "rb") as f:
            if not f.read(36) == uuid.encode():
                raise DriverError("el backup no corresponde a esta VM")
        time.sleep(float(os.environ.get("VMAGENT_MOCK_SLOW", "2")))
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            v["snapshots"] = {}
            v["state"] = "running"
            self._save(d)

    @contextmanager
    def backup_source(self, uuid):
        """El «disco» simulado es un archivo raw: antes de cada backup se «escribe» algo en él."""
        with _lock:
            self._vm(self._load(), uuid)
        time.sleep(float(os.environ.get("VMAGENT_MOCK_SLOW", "2")))
        disk = migration_path(uuid, "disk.qcow2")
        size = os.path.getsize(disk)
        with open(disk, "r+b") as f:  # cambia ~64 KiB en un sitio al azar (sin tocar la cabecera)
            f.seek(random.randrange(64, max(65, size - 65536)))
            f.write(os.urandom(65536))
        yield disk, "raw"

    def restore_disk(self, uuid, src, fmt, disk_gb):
        with open(src, "rb") as f:
            if f.read(36) != uuid.encode():
                raise DriverError("el backup no corresponde a esta VM")
        time.sleep(float(os.environ.get("VMAGENT_MOCK_SLOW", "2")))
        shutil.copyfile(src, migration_path(uuid, "disk.qcow2"))
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            v["snapshots"] = {}
            v["state"] = "running"
            self._save(d)

    def export_image(self, src, fmt, dest):
        shutil.copyfile(src, dest)

    def backup_delete(self, uuid, backup_id):
        p = backup_path(uuid, backup_id)
        if os.path.exists(p):
            os.remove(p)

    # ---- estadísticas para las gráficas (contadores que crecen con el tiempo) ----
    _counters: dict = {}

    def all_stats(self):
        import math
        now = time.time()
        out = {}
        for uuid, v in self._load().items():
            if v.get("state") != "running":
                continue
            c = self._counters.setdefault(uuid, {"t": now, "cpu_ns": 0, "rd": 0, "wr": 0, "rx": 0, "tx": 0,
                                                 "seed": random.random() * 6})
            dt, c["t"] = now - c["t"], now
            wave = (math.sin(now / 300 + c["seed"]) + 1) / 2  # carga que sube y baja
            c["cpu_ns"] += int(dt * 1e9 * v["vcpus"] * (0.05 + 0.6 * wave * random.uniform(0.7, 1.0)))
            c["rd"] += int(dt * random.uniform(0, 4e6) * wave)
            c["wr"] += int(dt * random.uniform(0, 2e6))
            c["rx"] += int(dt * random.uniform(1e4, 3e6) * wave)
            c["tx"] += int(dt * random.uniform(1e4, 8e5))
            out[uuid] = {"cpu_ns": c["cpu_ns"], "vcpus": v["vcpus"], "mem_total_mb": v["ram_mb"],
                         "mem_used_mb": int(v["ram_mb"] * (0.3 + 0.4 * wave)),
                         "rd_bytes": c["rd"], "wr_bytes": c["wr"], "rx_bytes": c["rx"], "tx_bytes": c["tx"]}
        return out

    # ---- tráfico simulado ----
    def raw_traffic(self, only_uuid=None):
        """Cada lectura suma tráfico aleatorio (VMAGENT_MOCK_TRAFFIC_MB de media por lectura)."""
        avg = float(os.environ.get("VMAGENT_MOCK_TRAFFIC_MB", "50")) * 1024**2
        out = {}
        with _lock:
            d = self._load()
            for uuid, v in d.items():
                if v["state"] != "running" or (only_uuid and uuid != only_uuid):
                    continue
                t = v.setdefault("tap", {"dev": "vnet0", "rx": 0, "tx": 0})
                factor = 0.02 if 0 < v.get("net_speed_mbps", 0) <= 10 else 1.0  # limitada: casi nada
                t["rx"] += int(random.uniform(0.2, 0.6) * avg * factor)
                t["tx"] += int(random.uniform(0.6, 1.4) * avg * factor)
                out[uuid] = (t["dev"], t["rx"], t["tx"])
            self._save(d)
        return out

    def set_net_speed(self, uuid, mbps):
        with _lock:
            d = self._load()
            self._vm(d, uuid)["net_speed_mbps"] = mbps
            self._save(d)

    # ---- agente de QEMU simulado ----
    def guest_info(self, uuid):
        v = self._vm(self._load(), uuid)
        if v["state"] != "running" or os.environ.get("VMAGENT_MOCK_NO_GUEST"):
            return {"available": False}
        return {"available": True, "os": "Ubuntu 24.04.1 LTS", "hostname": "mock"}

    def _require_guest(self, uuid):
        if not self.guest_info(uuid)["available"]:
            raise DriverError("la VM no tiene el agente de QEMU activo (qemu-guest-agent)")

    def set_password(self, uuid, password):
        self._require_guest(uuid)
        with _lock:
            d = self._load()
            self._vm(d, uuid)["password_changed"] = int(time.time())
            self._save(d)

    def apply_network(self, uuid, spec):
        self._require_guest(uuid)
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            old = v.get("net", {})
            if old.get("mode") and old["mode"] != spec.network_mode:
                raise DriverError("cambiar entre modo bridge y enrutado requiere reinstalar la VM")
            rebooted = bool(old.get("mac")) and old["mac"] != spec.mac
            v["net"] = {"mode": spec.network_mode, "ip": spec.ip, "prefix": spec.prefix, "gateway": spec.gateway,
                        "mac": spec.mac, "ip6": spec.ip6, "prefix6": spec.prefix6 if spec.ip6 else None,
                        "gateway6": spec.gateway6, "extra_ips": spec.extra_ips}
            self._save(d)
        time.sleep(1)
        return {"ok": True, "rebooted": rebooted}

    # ---- cambio de plan simulado ----
    def resize(self, uuid, vcpus, ram_mb, disk_gb, cpu_percent, net_speed_mbps):
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            if disk_gb < v["disk_gb"]:
                raise DriverError(f"no se puede reducir el disco ({v['disk_gb']} GB -> {disk_gb} GB)")
            rebooted = v["state"] == "running" and (v["vcpus"], v["ram_mb"]) != (vcpus, ram_mb)
            grown = disk_gb > v["disk_gb"]
            v.update(vcpus=vcpus, ram_mb=ram_mb, disk_gb=disk_gb, cpu_percent=cpu_percent, net_speed_mbps=net_speed_mbps)
            self._save(d)
        time.sleep(1)
        return {"rebooted": rebooted, "disk_grown": grown, "fs_grown": grown and not rebooted}

    # ---- migración simulada ----
    def export_prepare(self, uuid):
        v = self._vm(self._load(), uuid)
        if v["state"] == "running":
            raise DriverError("la VM tiene que estar apagada para exportarla")
        snaps = [f"<domainsnapshot><name>{n}</name><description>{s.get('description','')}</description></domainsnapshot>"
                 for n, s in v.get("snapshots", {}).items()]
        return {"files": migration_files(uuid), "snapshots": snaps}

    def define_imported(self, spec, snapshots, start):
        import xml.etree.ElementTree as ET
        if os.environ.get("VMAGENT_MOCK_IMPORT_FAIL"):
            raise DriverError("fallo simulado al definir la VM importada")
        with open(migration_path(spec.uuid, "disk.qcow2"), "rb") as f:
            if f.read(36) != spec.uuid.encode():
                raise DriverError("el disco recibido no corresponde a esta VM")
        with _lock:
            d = self._load()
            snaps = {}
            for x in snapshots:
                r = ET.fromstring(x)
                snaps[r.findtext("name")] = {"name": r.findtext("name"), "description": r.findtext("description") or "",
                                             "created": int(time.time()), "state": "shutoff"}
            d[spec.uuid] = {"state": "running" if start else "stopped", "ram_mb": spec.ram_mb, "disk_gb": spec.disk_gb,
                            "vcpus": spec.vcpus, "net_speed_mbps": spec.net_speed_mbps, "snapshots": snaps,
                            "net": {"mode": spec.network_mode, "ip": spec.ip, "prefix": spec.prefix, "gateway": spec.gateway,
                                    "mac": spec.mac, "ip6": spec.ip6, "prefix6": spec.prefix6 if spec.ip6 else None,
                                    "gateway6": spec.gateway6, "extra_ips": spec.extra_ips}}
            self._save(d)

    # ---- migración en caliente simulada ----
    @staticmethod
    def _live_state(update=None):
        path = STATE_FILE + ".live.json"
        data = json.load(open(path)) if os.path.exists(path) else {}
        if update:
            update(data)
            with open(path, "w") as f:
                json.dump(data, f)
        return data

    def disk_size(self, uuid):
        return os.path.getsize(migration_path(uuid, "disk.qcow2"))

    def live_check(self, uuid):
        v = self._vm(self._load(), uuid)
        if v["state"] != "running":
            raise DriverError("la VM tiene que estar encendida (apagada: usa la migración normal)")
        if v.get("rescue"):
            raise DriverError("la VM está en modo rescate")
        if v.get("snapshots"):
            raise DriverError("la VM tiene snapshots: bórralos o usa la migración normal (en frío)")
        if v.get("iso"):
            raise DriverError("la VM tiene una ISO montada: expúlsala antes de migrar en caliente")

    def live_prepare(self, spec, disk_bytes):
        with _lock:
            if spec.uuid in self._load():
                raise DriverError("la VM ya existe en el nodo destino")
            self._live_state(lambda x: x.__setitem__(spec.uuid, {"spec": spec.__dict__, "disk_bytes": disk_bytes}))
        p = migration_path(spec.uuid, "disk.qcow2")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:  # «disco vacío»; QEMU lo rellenaría al migrar
            f.truncate(disk_bytes)
        return {"disk_xml": f"<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='{p}'/>"
                            "<target dev='vda' bus='virtio'/></disk>", "bridge": spec.bridge or "br0", "storage": "file"}

    def live_migrate(self, uuid, dest_host, disk_xml, bridge, bandwidth_mib=0, progress=None):
        self.live_check(uuid)
        slow = float(os.environ.get("VMAGENT_MOCK_SLOW", "2"))
        total = self.disk_size(uuid)
        steps = 5
        for i in range(1, steps + 1):  # la VM sigue encendida mientras tanto
            time.sleep(slow / steps)
            if progress is not None:
                progress.update(disk_total=total, disk_done=total * i // steps, memory_total=1 << 30,
                                memory_done=(1 << 30) * i // steps, iteration=i, seconds=int(slow * i / steps))
        if os.environ.get("VMAGENT_MOCK_LIVE_FAIL"):
            raise DriverError("la migración en caliente falló: simulado")
        # el destino de verdad recibiría el contenido del disco: aquí se deja en un archivo de intercambio
        handoff = os.path.join(os.path.dirname(STATE_FILE), f"live-{uuid}.disk")
        shutil.copyfile(migration_path(uuid, "disk.qcow2"), handoff)
        with _lock:
            d = self._load()
            d.pop(uuid, None)
            self._save(d)
        for name in ("disk.qcow2", "seed.iso"):
            path = migration_path(uuid, name)
            if os.path.exists(path):
                os.remove(path)
        return {"seconds": int(slow)}

    def live_finish(self, uuid):
        with _lock:
            pend = self._live_state().get(uuid)
            self._live_state(lambda x: x.pop(uuid, None))
            d = self._load()
            if uuid not in d:
                if not pend:
                    raise DriverError("la VM no está en el destino")
                s = pend["spec"]
                d[uuid] = {"state": "running", "ram_mb": s["ram_mb"], "disk_gb": s["disk_gb"], "vcpus": s["vcpus"],
                           "net_speed_mbps": s["net_speed_mbps"], "snapshots": {},
                           "net": {"mode": s["network_mode"], "ip": s["ip"], "prefix": s["prefix"], "gateway": s["gateway"],
                                   "mac": s["mac"], "ip6": s["ip6"], "prefix6": s["prefix6"] if s["ip6"] else None,
                                   "gateway6": s["gateway6"], "extra_ips": s.get("extra_ips", [])}}
            self._save(d)
        handoff = os.path.join(os.path.dirname(STATE_FILE), f"live-{uuid}.disk")
        if os.path.exists(handoff):
            shutil.move(handoff, migration_path(uuid, "disk.qcow2"))
        return {"state": "running"}

    def live_abort(self, uuid):
        with _lock:
            d = self._load()
            if uuid in d and d[uuid]["state"] == "running":
                raise DriverError("la VM está encendida en el destino: no se deshace")
            self._live_state(lambda x: x.pop(uuid, None))
            d.pop(uuid, None)
            self._save(d)
        for name in ("disk.qcow2", "seed.iso"):
            path = migration_path(uuid, name)
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(os.path.join(config.BACKUP_DIR, uuid), ignore_errors=True)

    # ---- ISOs y rescate simulados (las ISOs son archivos reales en ISO_DIR) ----
    def list_isos(self):
        os.makedirs(config.ISO_DIR, exist_ok=True)
        return [{"filename": f, "size": os.path.getsize(os.path.join(config.ISO_DIR, f))}
                for f in sorted(os.listdir(config.ISO_DIR)) if f.lower().endswith(".iso")]

    def delete_iso(self, filename):
        p = os.path.join(config.ISO_DIR, filename)
        if os.path.exists(p):
            os.remove(p)

    def mount_iso(self, uuid, filename, boot, restart):
        if filename and not os.path.isfile(os.path.join(config.ISO_DIR, filename)):
            raise DriverError(f"la ISO {filename} no está en este nodo")
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            boot_changed = bool(filename and boot) != v.get("boot_iso", False)
            v["iso"], v["boot_iso"] = filename, bool(filename and boot)
            self._save(d)
        need = v["state"] == "running" and bool(filename) and boot_changed and boot
        return {"live": v["state"] == "running", "restarted": need and restart, "pending_restart": need and not restart}

    def in_rescue(self, uuid):
        return bool(self._vm(self._load(), uuid).get("rescue"))

    def enter_rescue(self, uuid, spec, template):
        if template not in self.list_templates():
            raise DriverError(f"plantilla no encontrada en el nodo: {template}")
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            if v.get("rescue"):
                raise DriverError("la VM ya está en modo rescate")
            v["rescue"] = {"template": template, "hostname": spec.hostname}
            v["state"] = "running"
            self._save(d)
        time.sleep(1)

    def exit_rescue(self, uuid):
        with _lock:
            d = self._load()
            v = self._vm(d, uuid)
            if not v.get("rescue"):
                raise DriverError("la VM no está en modo rescate")
            v.pop("rescue")
            v["state"] = "running"
            self._save(d)
        time.sleep(1)
