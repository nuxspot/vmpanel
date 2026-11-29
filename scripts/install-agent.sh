#!/usr/bin/env bash
# Instala el agente VMPanel en un nodo Ubuntu 22.04/24.04 con KVM.
# Uso: sudo PANEL_IP=1.2.3.4 ./scripts/install-agent.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Ejecuta como root (sudo)"; exit 1; }

PORT="${PORT:-8443}"
BRIDGE="${BRIDGE:-br0}"
PANEL_IP="${PANEL_IP:-}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Instalando paquetes (KVM, libvirt, cloud-init tools)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients \
  python3-libvirt python3-venv cloud-image-utils cpu-checker openssl
systemctl enable --now libvirtd
kvm-ok || echo "AVISO: KVM no disponible. Activa VT-x/AMD-V en la BIOS."

echo "==> Copiando el agente a /opt/vmpanel/agent"
install -d -m 755 /opt/vmpanel /var/lib/vmpanel /var/lib/vmpanel/disks /var/lib/vmpanel/templates /var/lib/vmpanel/backups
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
  echo "AVISO: el bridge '$BRIDGE' no existe. Las VMs necesitan uno para tener IP pública."
  echo "       Mira scripts/netplan-bridge-example.yaml"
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
