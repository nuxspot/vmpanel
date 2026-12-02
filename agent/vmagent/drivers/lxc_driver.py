"""Contenedores LXC con Incus (o LXD, que tiene la misma API) a través de su línea de comandos.

Cada servidor es la instancia «ct-<uuid>», sin perfiles (todo lo pone este driver):
  - disco raíz en el pool VMAGENT_LXC_POOL (con tamaño máximo si el pool lo admite: zfs, btrfs, lvm);
  - eth0: modo enrutado -> NIC «routed» de Incus (gateway 169.254.0.1 / fe80::1, como las VMs) con la interfaz
    del host «vr-...», así le valen las mismas reglas de firewall; modo bridge -> NIC «bridged» al bridge del nodo
    con filtros anti-suplantación de MAC (y de IP cuando no hay IPs adicionales de esa familia);
  - cloud-init (imágenes «/cloud» de images.linuxcontainers.org): contraseña de root, clave SSH y red.
No tienen consola VNC, modo rescate, ISOs ni migración en caliente (se informa al intentarlo).
"""
import json
import os
import re
import shutil
import subprocess
import time

from .. import cloudinit, config, guestnet, routing
from .base import DriverError, VMSpec, backup_path, check_snap_name, migration_files, migration_path

IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:/._-]{0,200}$")
NOT_FOR_CT = "no disponible en contenedores"


def cli() -> str | None:
    want = os.environ.get("VMAGENT_LXC_CLI", "")
    for c in ([want] if want else ["incus", "lxc"]):
        if c and shutil.which(c):
            return c
    return None


def name(uuid: str) -> str:
    return "ct-" + uuid


class LxcDriver:
    def __init__(self):
        self.cli = cli()
        if not self.cli:
            raise DriverError("no está instalado Incus ni LXD")
        self.pool = os.environ.get("VMAGENT_LXC_POOL", "default")
        self._known: tuple[float, set] = (0.0, set())

    # ---------- utilidades ----------
    def run(self, *args, input_: str | None = None, timeout: int = 600, check: bool = True) -> str:
        try:
            # sin entrada: stdin vacío (si no, «incus init» espera leer una configuración por stdin)
            r = subprocess.run([self.cli, *args], input=input_, capture_output=True, text=True, timeout=timeout,
                               stdin=None if input_ is not None else subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise DriverError(f"{self.cli} {args[0]}: no terminó a tiempo")
        if check and r.returncode != 0:
            raise DriverError(f"{self.cli} {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()[-400:]}")
        return r.stdout

    def query(self, path: str, method: str = "GET", data: dict | None = None):
        args = ["query", "-X", method, path]
        if data is not None:
            args += ["--data", json.dumps(data)]
        out = self.run(*args)
        return json.loads(out) if out.strip() else None

    def owns(self, uuid: str) -> bool:
        """¿Es un contenedor de este nodo? (lista en caché unos segundos: se consulta en cada operación)"""
        t, names = self._known
        if time.monotonic() - t > 5:
            try:
                names = {n.rsplit("/", 1)[-1] for n in self.query("/1.0/instances") or []}
            except DriverError:
                names = set()
            self._known = (time.monotonic(), names)
        return name(uuid) in names

    def _forget_cache(self):
        self._known = (0.0, set())

    def _state(self, uuid: str) -> dict:
        try:
            return self.query(f"/1.0/instances/{name(uuid)}/state")
        except DriverError as e:
            if "not found" in str(e).lower():
                raise DriverError("VM no encontrada en el nodo")
            raise

    def _running(self, uuid: str) -> bool:
        return self._state(uuid).get("status") == "Running"

    # ---------- configuración ----------
    @staticmethod
    def _nic(spec: VMSpec) -> dict:
        v4 = [a for a in [spec.ip, *(x for x, _ in spec.extras(4))] if a]
        v6 = [a for a in [spec.ip6, *(x for x, _ in spec.extras(6))] if a]
        speed = {}
        if spec.net_speed_mbps:
            speed = {"limits.ingress": f"{spec.net_speed_mbps}Mbit", "limits.egress": f"{spec.net_speed_mbps}Mbit"}
        if spec.network_mode == "routed":
            if not (v4 or v6):
                raise DriverError("el modo enrutado necesita una IP")
            nic = {"type": "nic", "nictype": "routed", "name": "eth0", "host_name": routing.tap_name(spec.uuid),
                   "hwaddr": spec.mac}
            uplink = routing.uplinks(4) or routing.uplinks(6)
            if uplink:
                nic["parent"] = uplink[0]  # proxy ARP/NDP en la salida (Incus lo pone y lo quita)
            if v4:
                nic["ipv4.address"] = ",".join(v4)
            if v6:
                nic["ipv6.address"] = ",".join(v6)
            return {**nic, **speed}
        nic = {"type": "nic", "nictype": "bridged", "name": "eth0", "parent": spec.bridge or config.DEFAULT_BRIDGE,
               "hwaddr": spec.mac, "security.mac_filtering": "true"}
        # filtro de IP de Incus: admite una IP por familia; con adicionales, solo el de MAC
        if spec.ip and not spec.extras(4):
            nic.update({"ipv4.address": spec.ip, "security.ipv4_filtering": "true"})
        if spec.ip6 and not spec.extras(6):
            nic.update({"ipv6.address": spec.ip6, "security.ipv6_filtering": "true"})
        return {**nic, **speed}

    @staticmethod
    def _limits(vcpus: int, ram_mb: int, cpu_percent: int) -> dict:
        out = {"limits.cpu": str(vcpus), "limits.memory": f"{ram_mb}MiB"}
        # cpu_percent es por vCPU (como en KVM): N vCPU al X % = N*X ms de cada 100 ms
        out["limits.cpu.allowance"] = f"{cpu_percent * vcpus}ms/100ms" if cpu_percent else ""
        return out

    def _set(self, uuid: str, cfg: dict):
        args = []
        for k, v in cfg.items():
            if v == "":
                self.run("config", "unset", name(uuid), k, check=False)
            else:
                args.append(f"{k}={v}")
        if args:
            self.run("config", "set", name(uuid), *args)

    def _put_device(self, uuid: str, dev: str, cfg: dict):
        """Sustituye un dispositivo entero (para cambiar el tipo de NIC o quitar claves)."""
        inst = self.query(f"/1.0/instances/{name(uuid)}")
        devices = dict(inst.get("devices") or {})
        devices[dev] = cfg
        self.query(f"/1.0/instances/{name(uuid)}", "PATCH", {"devices": devices})

    # ---------- ciclo de vida ----------
    def create(self, spec: VMSpec):
        image = spec.template
        if not IMAGE_RE.match(image):
            raise DriverError("imagen de contenedor inválida")
        n = name(spec.uuid)
        self._forget_cache()
        if self.owns(spec.uuid):  # restos de un intento anterior
            self.run("delete", "-f", n)
        self.run("init", image, n, "--no-profiles", "-s", self.pool, timeout=3600)
        self._forget_cache()
        try:
            self._put_device(spec.uuid, "root", {"type": "disk", "path": "/", "pool": self.pool, "size": f"{spec.disk_gb}GiB"})
            self._put_device(spec.uuid, "eth0", self._nic(spec))
            self._set(spec.uuid, {**self._limits(spec.vcpus, spec.ram_mb, spec.cpu_percent), "boot.autostart": "true",
                                  "cloud-init.user-data": cloudinit.build_user_data(spec, guest_agent=False),
                                  "cloud-init.network-config": cloudinit.build_network_config(spec, match_mac=False),
                                  "user.vmpanel": "1"})
            self.run("start", n)
        except Exception:
            self.run("delete", "-f", n, check=False)
            self._forget_cache()
            raise

    def reinstall(self, spec: VMSpec):
        self.delete(spec.uuid, purge_backups=False)
        self.create(spec)

    def delete(self, uuid: str, purge_backups: bool = True):
        self.run("delete", "-f", name(uuid), check=False)
        self._forget_cache()
        for p in (migration_path(uuid, "disk.qcow2"), self._meta(uuid)):
            if os.path.exists(p):
                os.remove(p)
        if purge_backups:
            shutil.rmtree(os.path.join(config.BACKUP_DIR, uuid), ignore_errors=True)

    def action(self, uuid: str, action: str):
        n = name(uuid)
        running = self._running(uuid)
        if action == "start":
            if not running:
                self.run("start", n)
        elif action == "stop":
            if running:
                self.run("stop", "-f", n)
        elif action == "shutdown":
            if running:
                self.run("stop", n, "--timeout", "90")  # apagado ordenado; si no responde, se fuerza
        elif action == "reboot":
            self.run("restart", n) if running else self.run("start", n)
        else:
            raise DriverError("acción desconocida")

    def status(self, uuid: str):
        st = self._state(uuid).get("status", "")
        return {"state": {"Running": "running", "Stopped": "stopped", "Frozen": "paused"}.get(st, st.lower() or "unknown"),
                "vnc_port": None}

    def vnc_port(self, uuid: str):
        return None

    # ---------- estadísticas y tráfico ----------
    @staticmethod
    def _mem_mb(value: str) -> int:
        m = re.match(r"^(\d+)\s*([KMGT]i?B)?$", (value or "").strip())
        if not m:
            return 0
        mult = {"KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024, "TiB": 1 << 20, "TB": 1 << 20}
        return int(int(m.group(1)) * mult.get(m.group(2) or "", 1 / (1 << 20)))

    def _instances(self) -> list[dict]:
        return [i for i in self.query("/1.0/instances?recursion=2") or [] if i["name"].startswith("ct-")]

    def all_stats(self) -> dict:
        out = {}
        for i in self._instances():
            st = i.get("state") or {}
            if st.get("status") != "Running":
                continue
            eth = ((st.get("network") or {}).get("eth0") or {}).get("counters") or {}
            cfg = i.get("config") or {}
            out[i["name"][3:]] = {
                "cpu_ns": (st.get("cpu") or {}).get("usage", 0), "vcpus": int(cfg.get("limits.cpu") or 1),
                "mem_used_mb": (st.get("memory") or {}).get("usage", 0) // (1 << 20),
                "mem_total_mb": self._mem_mb(cfg.get("limits.memory", "")),
                "rd_bytes": 0, "wr_bytes": 0,  # Incus no da E/S de disco por contenedor
                "rx_bytes": eth.get("bytes_received", 0), "tx_bytes": eth.get("bytes_sent", 0)}
        return out

    def raw_traffic(self, only_uuid=None):
        out = {}
        for i in self._instances():
            uuid = i["name"][3:]
            if only_uuid and uuid != only_uuid:
                continue
            st = i.get("state") or {}
            eth = (st.get("network") or {}).get("eth0")
            if st.get("status") == "Running" and eth:
                c = eth.get("counters") or {}
                out[uuid] = (eth.get("host_name") or uuid, c.get("bytes_received", 0), c.get("bytes_sent", 0))
        return out

    def stats(self, uuid: str):
        def sample():
            st = self._state(uuid)
            return st, time.monotonic()
        s1, t1 = sample()
        if s1.get("status") != "Running":
            return {"state": "stopped"}
        time.sleep(0.5)
        s2, t2 = sample()
        cfg = self.query(f"/1.0/instances/{name(uuid)}").get("config") or {}
        vcpus = int(cfg.get("limits.cpu") or 1)
        cpu = (s2["cpu"]["usage"] - s1["cpu"]["usage"]) / ((t2 - t1) * 1e9 * vcpus) * 100
        eth = (s2.get("network") or {}).get("eth0", {}).get("counters", {})
        return {"state": "running", "cpu_percent": round(max(0.0, cpu), 1),
                "ram_used_mb": s2["memory"]["usage"] // (1 << 20), "ram_total_mb": self._mem_mb(cfg.get("limits.memory", "")),
                "disk_read_bytes": 0, "disk_write_bytes": 0,
                "net_rx_bytes": eth.get("bytes_received", 0), "net_tx_bytes": eth.get("bytes_sent", 0)}

    def set_net_speed(self, uuid: str, mbps: int):
        dev = (self.query(f"/1.0/instances/{name(uuid)}").get("devices") or {}).get("eth0")
        if not dev:
            return
        for k in ("limits.ingress", "limits.egress"):
            if mbps:
                dev[k] = f"{mbps}Mbit"
            else:
                dev.pop(k, None)
        self._put_device(uuid, "eth0", dev)

    # ---------- dentro del contenedor ----------
    def _exec(self, uuid: str, cmd: list[str], input_: str | None = None, timeout: int = 120) -> tuple[int, str, str]:
        if not self._running(uuid):
            raise DriverError("el contenedor está apagado")
        try:
            r = subprocess.run([self.cli, "exec", name(uuid), "--", *cmd], input=input_, capture_output=True, text=True,
                               timeout=timeout, stdin=None if input_ is not None else subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise DriverError("el comando dentro del contenedor no terminó a tiempo")
        return r.returncode, r.stdout, r.stderr

    def guest_info(self, uuid: str) -> dict:
        try:
            code, out, _ = self._exec(uuid, ["cat", "/etc/os-release"], timeout=15)
        except DriverError:
            return {"available": False}
        osname = next((line.split("=", 1)[1].strip('"') for line in out.splitlines() if line.startswith("PRETTY_NAME=")), None)
        return {"available": code == 0, "os": osname, "container": True}

    def set_password(self, uuid: str, password: str):
        code, out, err = self._exec(uuid, ["chpasswd"], input_=f"root:{password}\n")
        if code != 0:
            raise DriverError(f"no se pudo cambiar la contraseña: {(err or out).strip()[-200:]}")

    def apply_network(self, uuid: str, spec: VMSpec) -> dict:
        dev = (self.query(f"/1.0/instances/{name(uuid)}").get("devices") or {}).get("eth0") or {}
        mode = "routed" if dev.get("nictype") == "routed" else "bridge"
        if spec.network_mode != mode:
            raise DriverError("cambiar entre modo bridge y enrutado requiere reinstalar")
        old_mac = (dev.get("hwaddr") or "").lower()
        mac_change = bool(old_mac) and old_mac != spec.mac.lower()
        spec.uuid = uuid
        new = self._nic(spec)
        for k in ("limits.ingress", "limits.egress"):  # conservar el límite de velocidad actual
            if k in dev:
                new[k] = dev[k]
        self._set(uuid, {"cloud-init.network-config": cloudinit.build_network_config(spec, match_mac=False)})
        script = lambda apply: guestnet.build_script(spec, old_mac, apply=apply, match_mac=False)  # noqa: E731
        if mac_change:  # se escribe la configuración, se apaga, se cambia la tarjeta y arranca con todo nuevo
            code, out, err = self._exec(uuid, ["sh", "-s"], input_=script(False))
            if code != 0:
                raise DriverError(f"no se pudo cambiar la red dentro del contenedor: {(err or out).strip()[-300:]}")
            self.run("stop", name(uuid), "--timeout", "60")
            self._put_device(uuid, "eth0", new)
            self.run("start", name(uuid))
            return {"ok": True, "rebooted": True, "detail": out.strip()[-300:]}
        # primero la tarjeta (Incus la vuelve a conectar en caliente) y luego la red dentro, sobre la tarjeta nueva
        self._put_device(uuid, "eth0", new)
        time.sleep(1)
        code, out, err = self._exec(uuid, ["sh", "-s"], input_=script(True))
        if code != 0:
            raise DriverError(f"no se pudo cambiar la red dentro del contenedor: {(err or out).strip()[-300:]}")
        return {"ok": True, "rebooted": False, "detail": out.strip()[-300:]}

    # ---------- plan ----------
    def disk_size(self, uuid: str) -> int:
        root = (self.query(f"/1.0/instances/{name(uuid)}").get("devices") or {}).get("root") or {}
        return self._mem_mb(root.get("size", "0")) * (1 << 20)

    def resize(self, uuid: str, vcpus: int, ram_mb: int, disk_gb: int, cpu_percent: int, net_speed_mbps: int) -> dict:
        """En un contenedor todo cambia en caliente, sin reiniciar."""
        current = self.disk_size(uuid)
        if current and disk_gb * (1 << 30) < current:
            raise DriverError(f"no se puede reducir el disco ({current >> 30} GB -> {disk_gb} GB)")
        self._set(uuid, self._limits(vcpus, ram_mb, cpu_percent))
        grown = disk_gb * (1 << 30) > current
        if grown:
            inst = self.query(f"/1.0/instances/{name(uuid)}")
            root = dict((inst.get("devices") or {}).get("root") or {"type": "disk", "path": "/", "pool": self.pool})
            root["size"] = f"{disk_gb}GiB"
            self._put_device(uuid, "root", root)
        self.set_net_speed(uuid, net_speed_mbps)
        return {"rebooted": False, "disk_grown": grown, "fs_grown": grown}

    # ---------- snapshots (del sistema de archivos del contenedor) ----------
    def _meta(self, uuid: str) -> str:
        return os.path.join(config.STORAGE_DIR, f"{uuid}-ct-snapshots.json")

    def _meta_load(self, uuid):
        try:
            with open(self._meta(uuid)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _meta_save(self, uuid, data):
        os.makedirs(config.STORAGE_DIR, exist_ok=True)
        with open(self._meta(uuid), "w") as f:
            json.dump(data, f)

    def snapshot_list(self, uuid: str):
        meta = self._meta_load(uuid)
        out = []
        for s in self.query(f"/1.0/instances/{name(uuid)}/snapshots?recursion=1") or []:
            m = meta.get(s["name"], {})
            out.append({"name": s["name"], "state": m.get("state", "shutoff"), "created": m.get("created", 0),
                        "description": m.get("description", "")})
        return out

    def snapshot_create(self, uuid: str, sname: str, description: str = ""):
        check_snap_name(sname)
        running = self._running(uuid)
        self.run("snapshot", "create", name(uuid), sname)
        meta = self._meta_load(uuid)
        meta[sname] = {"description": description[:200], "created": int(time.time()),
                       "state": "running" if running else "shutoff"}
        self._meta_save(uuid, meta)

    def snapshot_revert(self, uuid: str, sname: str) -> list:
        check_snap_name(sname)
        if self._running(uuid):
            self.run("stop", "-f", name(uuid))
        self.run("snapshot", "restore", name(uuid), sname)
        self.run("start", name(uuid))
        return []

    def snapshot_delete(self, uuid: str, sname: str):
        check_snap_name(sname)
        self.run("snapshot", "delete", name(uuid), sname, check=False)
        meta = self._meta_load(uuid)
        if meta.pop(sname, None) is not None:
            self._meta_save(uuid, meta)

    # ---------- backups: exportación completa de Incus (tar.gz) ----------
    chunked = False  # los backups incrementales por bloques son para discos de VM

    def backup_create(self, uuid: str, backup_id: int):
        final = backup_path(uuid, backup_id)  # nombre interno; el contenido es el tar.gz de Incus
        os.makedirs(os.path.dirname(final), mode=0o755, exist_ok=True)
        part = final + ".part"
        try:
            self.run("export", name(uuid), part, "--instance-only", "--compression", "gzip", timeout=24 * 3600)
            os.replace(part, final)
        finally:
            if os.path.exists(part):
                os.remove(part)
        return {"size_bytes": os.path.getsize(final), "format": "full"}

    def backup_restore(self, uuid: str, backup_id: int, disk_gb: int, src: str | None = None):
        src = src or backup_path(uuid, backup_id)
        if not os.path.isfile(src):
            raise DriverError("el archivo de backup no existe en el nodo")
        n = name(uuid)
        tmp = f"{n}-restaurando"  # se importa aparte: si falla, el contenedor actual sigue intacto
        self.run("delete", "-f", tmp, check=False)
        self.run("import", src, tmp, "-s", self.pool, timeout=24 * 3600)
        self.run("delete", "-f", n)
        self.run("rename", tmp, n)
        self._forget_cache()
        meta = self._meta(uuid)
        if os.path.exists(meta):
            os.remove(meta)
        self.run("start", n)

    def backup_delete(self, uuid: str, backup_id: int):
        p = backup_path(uuid, backup_id)
        if os.path.exists(p):
            os.remove(p)

    # ---------- migración en frío entre nodos ----------
    def export_prepare(self, uuid: str) -> dict:
        if self._running(uuid):
            raise DriverError("el contenedor tiene que estar apagado para exportarlo")
        tmp = migration_path(uuid, "disk.qcow2")  # nombre interno de la migración; contenido: exportación de Incus
        self.run("export", name(uuid), tmp + ".part", "--compression", "gzip", timeout=24 * 3600)  # con snapshots
        os.replace(tmp + ".part", tmp)
        files = migration_files(uuid)
        return {"files": files, "snapshots": [], "snapshots_portable": True}

    def export_cleanup(self, uuid: str):
        p = migration_path(uuid, "disk.qcow2")
        if os.path.exists(p):
            os.remove(p)

    def define_imported(self, spec: VMSpec, snapshots: list[str], start: bool) -> dict:
        received = migration_path(spec.uuid, "disk.qcow2")
        self.run("import", received, name(spec.uuid), "-s", self.pool, timeout=24 * 3600)
        os.remove(received)
        self._forget_cache()
        self._put_device(spec.uuid, "eth0", self._nic(spec))  # bridge e IPs de este nodo
        self._set(spec.uuid, {**self._limits(spec.vcpus, spec.ram_mb, spec.cpu_percent),
                              "cloud-init.network-config": cloudinit.build_network_config(spec, match_mac=False)})
        if start:
            self.run("start", name(spec.uuid))
        return {"snapshots_kept": True, "storage": "lxc"}

    # ---------- lo que no tienen los contenedores ----------
    def live_check(self, uuid):
        raise DriverError("los contenedores no se migran en caliente: usa la migración normal")

    def in_rescue(self, uuid):
        return False

    def enter_rescue(self, *a, **k):
        raise DriverError(f"modo rescate {NOT_FOR_CT}")

    def exit_rescue(self, *a, **k):
        raise DriverError(f"modo rescate {NOT_FOR_CT}")

    def mount_iso(self, *a, **k):
        raise DriverError(f"ISOs {NOT_FOR_CT}")

    def node_info(self) -> dict:
        info = self.query("/1.0") or {}
        return {"lxc": True, "lxc_cli": self.cli, "lxc_version": (info.get("environment") or {}).get("server_version")}
