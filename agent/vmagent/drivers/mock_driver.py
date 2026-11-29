"""Driver simulado para desarrollar el panel sin KVM. Guarda el estado en un JSON."""
import json
import os
import random
import threading
import time

from .. import config
from .base import DriverError, VMSpec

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
                "libvirt_version": 0, "vms": len(vms)}

    def list_templates(self):
        return ["ubuntu-24.04.img", "ubuntu-22.04.img", "debian-12.qcow2", "almalinux-9.qcow2"]

    def create(self, spec: VMSpec):
        time.sleep(2)  # simula la copia del disco
        with _lock:
            d = self._load()
            d[spec.uuid] = {"state": "running", "ram_mb": spec.ram_mb, "disk_gb": spec.disk_gb,
                            "vcpus": spec.vcpus}
            self._save(d)

    def reinstall(self, spec: VMSpec):
        self.delete(spec.uuid)
        self.create(spec)

    def action(self, uuid, action):
        with _lock:
            d = self._load()
            if uuid not in d:
                raise DriverError("VM no encontrada en el nodo")
            d[uuid]["state"] = {"start": "running", "reboot": "running"}.get(action, "stopped")
            self._save(d)

    def delete(self, uuid):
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
