"""Contador de tráfico por VM, persistente.

Los contadores de la interfaz tap del host se reinician cada vez que la VM se apaga
y se enciende (tap nueva). Aquí se muestrean cada minuto y se acumulan en totales
monótonos que se guardan en disco, así el panel solo tiene que restar.

Desde el punto de vista de la VM:  in  = bytes que la VM recibe  (tx de la tap)
                                   out = bytes que la VM envía   (rx de la tap)
"""
import json
import logging
import os
import threading
import time

from . import config

log = logging.getLogger("vmagent.traffic")
_lock = threading.Lock()


class TrafficCounter:
    def __init__(self, driver, path=None):
        self.driver = driver
        self.path = path or config.TRAFFIC_FILE
        self.state = self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.path)

    def sample(self, only_uuid=None):
        """Lee los contadores actuales y acumula la diferencia desde la última lectura."""
        with _lock:
            try:
                raw = self.driver.raw_traffic(only_uuid)
            except Exception:  # noqa: BLE001 - libvirt caído: se reintenta en el siguiente ciclo
                log.exception("no se pudieron leer los contadores de red")
                return
            for uuid, (dev, rx, tx) in raw.items():
                s = self.state.setdefault(uuid, {"in": 0, "out": 0, "dev": None, "rx": 0, "tx": 0})
                if dev != s["dev"] or rx < s["rx"] or tx < s["tx"]:
                    # interfaz nueva (la VM se reinició): el contador empezó de cero
                    d_rx, d_tx = rx, tx
                else:
                    d_rx, d_tx = rx - s["rx"], tx - s["tx"]
                s["out"] += d_rx
                s["in"] += d_tx
                s.update(dev=dev, rx=rx, tx=tx)
            self._save()

    def totals(self):
        with _lock:
            return {u: {"in": s["in"], "out": s["out"]} for u, s in self.state.items()}

    def forget(self, uuid):
        with _lock:
            if self.state.pop(uuid, None) is not None:
                self._save()

    def loop(self, interval=60):
        while True:
            self.sample()
            time.sleep(interval)

    def start(self, interval=60):
        threading.Thread(target=self.loop, args=(interval,), daemon=True, name="traffic").start()
