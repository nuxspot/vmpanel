import os

AGENT_TOKEN = os.environ.get("VMAGENT_TOKEN", "")
DRIVER = os.environ.get("VMAGENT_DRIVER", "libvirt")  # libvirt | mock
LIBVIRT_URI = os.environ.get("VMAGENT_LIBVIRT_URI", "qemu:///system")
STORAGE_DIR = os.environ.get("VMAGENT_STORAGE_DIR", "/var/lib/vmpanel/disks")
TEMPLATE_DIR = os.environ.get("VMAGENT_TEMPLATE_DIR", "/var/lib/vmpanel/templates")
ISO_DIR = os.environ.get("VMAGENT_ISO_DIR", "/var/lib/vmpanel/isos")
# backups: puedes montar aquí un NFS o un disco externo
BACKUP_DIR = os.environ.get("VMAGENT_BACKUP_DIR", "/var/lib/vmpanel/backups")
TRAFFIC_FILE = os.environ.get("VMAGENT_TRAFFIC_FILE", "/var/lib/vmpanel/traffic.json")
TRAFFIC_INTERVAL = int(os.environ.get("VMAGENT_TRAFFIC_INTERVAL", "60"))
# modo enrutado: interfaz de salida donde activar proxy ARP (vacío = la de la ruta por defecto)
ROUTED_UPLINK = os.environ.get("VMAGENT_ROUTED_UPLINK", "")
ROUTED_STATE = os.environ.get("VMAGENT_ROUTED_STATE", "/var/lib/vmpanel/routed-state.json")
ROUTED_INTERVAL = int(os.environ.get("VMAGENT_ROUTED_INTERVAL", "10"))
DEFAULT_BRIDGE = os.environ.get("VMAGENT_BRIDGE", "br0")
VNC_LISTEN = "127.0.0.1"  # nunca exponer VNC directamente: se accede vía proxy websocket
# discos de las VMs nuevas: file (qcow2 en STORAGE_DIR) | lvm | zfs
STORAGE = os.environ.get("VMAGENT_STORAGE", "file")
LVM_VG = os.environ.get("VMAGENT_LVM_VG", "")
LVM_THINPOOL = os.environ.get("VMAGENT_LVM_THINPOOL", "")   # vacío = LVM normal (sin snapshots)
ZFS_DATASET = os.environ.get("VMAGENT_ZFS_DATASET", "")     # p. ej. tank/vmpanel
