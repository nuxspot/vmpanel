#!/usr/bin/env bash
# Instala el agente VMPanel en un nodo Ubuntu 22.04/24.04: KVM, libvirt y el agente.
# Uso: sudo PANEL_IP=1.2.3.4 ./scripts/install-agent.sh
#      sudo PANEL_IP=1.2.3.4 CREATE_BRIDGE=1 ./scripts/install-agent.sh   (crea también el bridge br0)
# Variables: PORT (8443), BRIDGE (br0), IFACE (interfaz física para el bridge; por defecto la de la ruta
#            por defecto), CREATE_BRIDGE=1, SKIP_KVM_CHECK=1 (no recomendado: las VMs no arrancarán sin KVM)
# Discos de las VMs (por defecto archivos qcow2 en /var/lib/vmpanel/disks):
#   STORAGE=lvm LVM_VG=vg0 LVM_THINPOOL=vmpool [LVM_THINPOOL_SIZE=90%FREE]   LVM thin (con snapshots)
#   STORAGE=lvm LVM_VG=vg0                                                   LVM normal (sin snapshots)
#   STORAGE=zfs ZFS_DATASET=tank/vmpanel                                     zvols de ZFS (con snapshots)
# Contenedores LXC (además de VMs KVM): LXC=1 instala Incus. Su pool usa el mismo almacenamiento (LVM thin, ZFS)
#   o un directorio si los discos son qcow2. LXC_ONLY=1: solo contenedores (nodos sin virtualización por hardware).
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Ejecuta como root (sudo)"; exit 1; }

PORT="${PORT:-8443}"
BRIDGE="${BRIDGE:-br0}"
PANEL_IP="${PANEL_IP:-}"
CREATE_BRIDGE="${CREATE_BRIDGE:-0}"
SKIP_KVM_CHECK="${SKIP_KVM_CHECK:-0}"
CPUINFO="${CPUINFO:-/proc/cpuinfo}"  # configurable solo para pruebas
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
STORAGE="${STORAGE:-}"            # vacío = no cambiar (en una instalación nueva: file)
LVM_VG="${LVM_VG:-}"
LVM_THINPOOL="${LVM_THINPOOL:-}"
LVM_THINPOOL_SIZE="${LVM_THINPOOL_SIZE:-}"
ZFS_DATASET="${ZFS_DATASET:-}"
LVM_CONF="${LVM_CONF:-/etc/lvm/lvm.conf}"  # configurable solo para pruebas
LXC="${LXC:-0}"
LXC_ONLY="${LXC_ONLY:-0}"
[ "$LXC_ONLY" = "1" ] && { LXC=1; SKIP_KVM_CHECK=1; }

case "$STORAGE" in
  ""|file) ;;
  lvm) [ -n "$LVM_VG" ] || { echo "STORAGE=lvm necesita LVM_VG (grupo de volúmenes)"; exit 1; } ;;
  zfs) [ -n "$ZFS_DATASET" ] || { echo "STORAGE=zfs necesita ZFS_DATASET (p. ej. tank/vmpanel)"; exit 1; } ;;
  *) echo "STORAGE debe ser file, lvm o zfs"; exit 1 ;;
esac

LVM_FILTER='"r|^/dev/zd[0-9]|", "r|^/dev/zvol/|", "r|^/dev/mapper/.*-vm--[0-9a-f]{8}--|", "r|^/dev/[^/]+/vm-[0-9a-f]{8}-|", "r|^/dev/disk/by-id/dm-.*-vm--[0-9a-f]{8}--|"'
# El nodo no debe leer el LVM que haya DENTRO de los discos de las VMs (lo activaría y podría bloquearlos o
# dañarlos): se excluyen los volúmenes vm-* y los zvols del escaneo de LVM.
lvm_protect_guests() {
  local conf="$1"
  [ -f "$conf" ] || return 0
  grep -q "vmpanel: discos de las VMs" "$conf" && return 0
  if grep -Eq '^[[:space:]]*global_filter[[:space:]]*=' "$conf"; then
    echo "    AVISO: $conf ya tiene global_filter. Añade a mano el rechazo de los discos de las VMs:"
    echo "           $LVM_FILTER"
    return 0
  fi
  # sin «a|.*|» final: aceptaría el volumen por otro de sus nombres (/dev/dm-N); lo que no casa se acepta igual
  local esc
  esc="$(printf '%s' "$LVM_FILTER" | sed 's/[\/&|]/\\&/g')"
  sed -i "0,/^devices {/s//devices {\\n\\t# vmpanel: discos de las VMs (no escanear el LVM de dentro de las VMs)\\n\\tglobal_filter = [ $esc ]/" "$conf"
  echo "    LVM del nodo protegido: no leerá el LVM de dentro de las VMs"
}

kvm_fail() {
  echo
  echo "ERROR: este servidor no puede ejecutar máquinas virtuales con KVM."
  echo "       $1"
  echo
  echo "       (Si sabes lo que haces, SKIP_KVM_CHECK=1 instala igualmente, pero las VMs no arrancarán.)"
  exit 1
}

# ---------- 1. ¿Hay virtualización por hardware? (antes de instalar nada) ----------
if [ "$SKIP_KVM_CHECK" != "1" ]; then
  echo "==> Comprobando la virtualización por hardware"
  [ "$(uname -m)" = "x86_64" ] || kvm_fail "Arquitectura $(uname -m): VMPanel solo soporta x86_64."
  if systemd-detect-virt --container >/dev/null 2>&1; then
    kvm_fail "Esto es un contenedor ($(systemd-detect-virt --container)), no un servidor: KVM no funciona dentro de contenedores."
  fi
  VIRT="$(systemd-detect-virt --vm 2>/dev/null || true)"
  if ! grep -Eqw 'vmx|svm' "$CPUINFO"; then
    if [ -n "$VIRT" ] && [ "$VIRT" != "none" ]; then
      kvm_fail "Este servidor ya es una máquina virtual ($VIRT) y su proveedor no le da virtualización anidada.
       Usa un servidor dedicado (bare metal) o un VPS con «nested virtualization» activada."
    fi
    kvm_fail "El procesador no muestra VT-x (Intel) ni AMD-V (AMD). Actívalo en la BIOS/UEFI:
       suele llamarse «Intel Virtualization Technology», «VT-x», «SVM Mode» o «AMD-V»."
  fi
  if [ -n "$VIRT" ] && [ "$VIRT" != "none" ]; then
    echo "    Aviso: servidor virtual ($VIRT) con virtualización anidada: funcionará, pero más lento que en dedicado."
  fi
fi

# ---------- 2. bridge de red (opcional) ----------
if [ "$CREATE_BRIDGE" = "1" ]; then
  echo "==> Creando el bridge $BRIDGE"
  BRIDGE="$BRIDGE" IFACE="${IFACE:-}" bash "$SRC_DIR/scripts/create-bridge.sh"
fi

echo "==> Instalando paquetes (KVM, libvirt, cloud-init tools)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients \
  python3-libvirt python3-venv cloud-image-utils cpu-checker openssl iptables iproute2
systemctl enable --now libvirtd

# ---------- almacenamiento LVM / ZFS ----------
if [ "$STORAGE" = "lvm" ]; then
  echo "==> Almacenamiento LVM ($LVM_VG${LVM_THINPOOL:+, thin pool $LVM_THINPOOL})"
  apt-get install -y -q lvm2 thin-provisioning-tools
  vgs "$LVM_VG" >/dev/null 2>&1 || { echo "ERROR: no existe el grupo de volúmenes $LVM_VG (créalo con vgcreate)"; exit 1; }
  if [ -n "$LVM_THINPOOL" ] && ! lvs "$LVM_VG/$LVM_THINPOOL" >/dev/null 2>&1; then
    [ -n "$LVM_THINPOOL_SIZE" ] || { echo "ERROR: no existe el thin pool $LVM_VG/$LVM_THINPOOL. Créalo, o indica LVM_THINPOOL_SIZE (p. ej. 90%FREE o 500G)"; exit 1; }
    case "$LVM_THINPOOL_SIZE" in
      *%*) lvcreate -y --type thin-pool -l "$LVM_THINPOOL_SIZE" -n "$LVM_THINPOOL" "$LVM_VG" ;;
      *)   lvcreate -y --type thin-pool -L "$LVM_THINPOOL_SIZE" -n "$LVM_THINPOOL" "$LVM_VG" ;;
    esac
  fi
  lvm_protect_guests "$LVM_CONF"
elif [ "$STORAGE" = "zfs" ]; then
  echo "==> Almacenamiento ZFS ($ZFS_DATASET)"
  apt-get install -y -q zfsutils-linux
  zpool list "${ZFS_DATASET%%/*}" >/dev/null 2>&1 || { echo "ERROR: no existe el pool ZFS ${ZFS_DATASET%%/*} (créalo con zpool create)"; exit 1; }
  zfs list "$ZFS_DATASET" >/dev/null 2>&1 || zfs create -p "$ZFS_DATASET"
  apt-get install -y -q lvm2 >/dev/null 2>&1 || true
  lvm_protect_guests "$LVM_CONF"
fi

# ---------- 3. ¿Funciona KVM de verdad? ----------
if [ "$SKIP_KVM_CHECK" != "1" ]; then
  if grep -qw vmx /proc/cpuinfo; then modprobe kvm_intel 2>/dev/null || true; else modprobe kvm_amd 2>/dev/null || true; fi
  if [ ! -e /dev/kvm ]; then
    kvm_fail "El procesador soporta virtualización pero el módulo KVM no carga (no existe /dev/kvm).
       Suele ser la BIOS/UEFI con la virtualización bloqueada. Mira: dmesg | grep -i kvm"
  fi
  kvm-ok >/dev/null 2>&1 || kvm_fail "kvm-ok informa de un problema: $(kvm-ok 2>&1 | tail -2 | tr '\n' ' ')"
  echo "    KVM disponible: $(grep -qw vmx /proc/cpuinfo && echo Intel VT-x || echo AMD-V)"
fi

# ---------- contenedores LXC (Incus) ----------
if [ "$LXC" = "1" ]; then
  echo "==> Contenedores LXC: instalando Incus"
  apt-get install -y -q incus
  systemctl enable --now incus.socket incus.service >/dev/null 2>&1 || true
  if ! incus storage show vmpanel >/dev/null 2>&1; then
    if [ "$STORAGE" = "zfs" ]; then
      incus storage create vmpanel zfs source="$ZFS_DATASET/incus"
    elif [ "$STORAGE" = "lvm" ] && [ -n "$LVM_THINPOOL" ]; then
      incus storage create vmpanel lvm source="$LVM_VG" lvm.thinpool_name="$LVM_THINPOOL" lvm.vg.force_reuse=true
    else
      install -d -m 711 /var/lib/vmpanel/containers
      incus storage create vmpanel dir source=/var/lib/vmpanel/containers
      echo "    Aviso: pool en directorio: el tamaño de disco del plan no se aplica como límite (usa ZFS o LVM thin)."
    fi
  fi
  echo "    Incus listo: pool «vmpanel»"
fi

echo "==> Copiando el agente a /opt/vmpanel/agent"
install -d -m 755 /opt/vmpanel /var/lib/vmpanel /var/lib/vmpanel/disks /var/lib/vmpanel/templates /var/lib/vmpanel/backups /var/lib/vmpanel/isos
install -d -m 700 /etc/vmpanel
rm -rf /opt/vmpanel/agent
cp -r "$SRC_DIR/agent" /opt/vmpanel/agent
# --system-site-packages para usar python3-libvirt de apt
python3 -m venv --system-site-packages /opt/vmpanel/agent/venv
/opt/vmpanel/agent/venv/bin/pip install -q --upgrade pip
/opt/vmpanel/agent/venv/bin/pip install -q -r /opt/vmpanel/agent/requirements.txt

if [ ! -f /etc/vmpanel/agent.env ]; then
  echo "==> Generando token"
  cat > /etc/vmpanel/agent.env <<ENV
VMAGENT_TOKEN=$(openssl rand -hex 32)
VMAGENT_DRIVER=libvirt
VMAGENT_BRIDGE=${BRIDGE}
VMAGENT_STORAGE_DIR=/var/lib/vmpanel/disks
VMAGENT_TEMPLATE_DIR=/var/lib/vmpanel/templates
VMAGENT_BACKUP_DIR=/var/lib/vmpanel/backups
ENV
  chmod 600 /etc/vmpanel/agent.env
fi

set_env() {  # clave=valor en agent.env (sustituye o añade)
  if grep -q "^$1=" /etc/vmpanel/agent.env; then sed -i "s|^$1=.*|$1=$2|" /etc/vmpanel/agent.env
  else echo "$1=$2" >> /etc/vmpanel/agent.env; fi
}
if [ "$LXC" = "1" ]; then
  set_env VMAGENT_LXC_POOL vmpanel
  set_env VMAGENT_LXC 1
  [ "$LXC_ONLY" = "1" ] && set_env VMAGENT_DRIVER lxc
fi
if [ -n "$STORAGE" ]; then
  set_env VMAGENT_STORAGE "$STORAGE"
  set_env VMAGENT_LVM_VG "$LVM_VG"
  set_env VMAGENT_LVM_THINPOOL "$LVM_THINPOOL"
  set_env VMAGENT_ZFS_DATASET "$ZFS_DATASET"
fi

NODE_IP="$(hostname -I | awk '{print $1}')"
if [ ! -f /etc/vmpanel/agent.crt ]; then
  echo "==> Generando certificado TLS autofirmado"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
    -keyout /etc/vmpanel/agent.key -out /etc/vmpanel/agent.crt -subj "/CN=$(hostname -f)" \
    -addext "subjectAltName=IP:${NODE_IP},DNS:$(hostname -f),DNS:$(hostname)" \
    -addext "basicConstraints=critical,CA:FALSE" -addext "keyUsage=digitalSignature" \
    -addext "extendedKeyUsage=serverAuth" 2>/dev/null
  chmod 600 /etc/vmpanel/agent.key
fi

cat > /etc/systemd/system/vmpanel-agent.service <<UNIT
[Unit]
Description=VMPanel node agent
After=network-online.target libvirtd.service
Wants=network-online.target

[Service]
EnvironmentFile=/etc/vmpanel/agent.env
WorkingDirectory=/opt/vmpanel/agent
ExecStart=/opt/vmpanel/agent/venv/bin/uvicorn vmagent.main:app --host 0.0.0.0 --port ${PORT} \\
  --ssl-keyfile /etc/vmpanel/agent.key --ssl-certfile /etc/vmpanel/agent.crt
Restart=always

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now vmpanel-agent
systemctl restart vmpanel-agent

if command -v ufw >/dev/null && ufw status | grep -q active; then
  if [ -n "$PANEL_IP" ]; then
    ufw allow from "$PANEL_IP" to any port "$PORT" proto tcp
  else
    echo "AVISO: ufw activo. Permite solo la IP del panel: ufw allow from <IP_PANEL> to any port $PORT proto tcp"
  fi
fi

if ! ip link show "$BRIDGE" >/dev/null 2>&1; then
  echo
  echo "AVISO: el bridge '$BRIDGE' no existe. Solo lo necesitan los pools de IP en modo «bridge». Créalo con:"
  echo "       sudo ./scripts/create-bridge.sh          (copia tu red actual y se deshace solo si algo falla)"
  echo "       o usa pools en modo «enrutado», que no necesitan bridge ni MAC virtuales."
fi

source /etc/vmpanel/agent.env
echo
echo "================ Datos para añadir el nodo en el panel ================"
echo "URL del agente : https://${NODE_IP}:${PORT}"
echo "Token          : ${VMAGENT_TOKEN}"
echo "Bridge         : ${BRIDGE}"
echo "Certificado TLS (pégalo entero en el panel):"
cat /etc/vmpanel/agent.crt
echo "======================================================================="
echo "Siguiente paso: sudo ./scripts/download-templates.sh"
