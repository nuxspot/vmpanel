import os

AGENT_TOKEN = os.environ.get("VMAGENT_TOKEN", "")
DRIVER = os.environ.get("VMAGENT_DRIVER", "libvirt")  # libvirt | mock
LIBVIRT_URI = os.environ.get("VMAGENT_LIBVIRT_URI", "qemu:///system")
STORAGE_DIR = os.environ.get("VMAGENT_STORAGE_DIR", "/var/lib/vmpanel/disks")
TEMPLATE_DIR = os.environ.get("VMAGENT_TEMPLATE_DIR", "/var/lib/vmpanel/templates")
# backups: puedes montar aquí un NFS o un disco externo
BACKUP_DIR = os.environ.get("VMAGENT_BACKUP_DIR", "/var/lib/vmpanel/backups")
DEFAULT_BRIDGE = os.environ.get("VMAGENT_BRIDGE", "br0")
VNC_LISTEN = "127.0.0.1"  # nunca exponer VNC directamente: se accede vía proxy websocket
