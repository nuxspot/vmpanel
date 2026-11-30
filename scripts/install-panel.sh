#!/usr/bin/env bash
# Instala el panel VMPanel en Ubuntu 22.04/24.04 (puede ser el mismo servidor que un nodo o uno aparte).
# Uso: sudo DOMAIN=panel.ejemplo.com EMAIL=tu@ejemplo.com ./scripts/install-panel.sh
#      (sin DOMAIN se sirve por HTTP en el puerto 80; solo para pruebas)
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Ejecuta como root (sudo)"; exit 1; }

DOMAIN="${DOMAIN:-}"
EMAIL="${EMAIL:-}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Instalando paquetes"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3-venv novnc nginx openssl
[ -n "$DOMAIN" ] && apt-get install -y -q certbot python3-certbot-nginx

echo "==> Copiando el panel a /opt/vmpanel/panel"
id vmpanel >/dev/null 2>&1 || useradd --system --home /var/lib/vmpanel --shell /usr/sbin/nologin vmpanel
install -d -m 755 /opt/vmpanel
install -d -m 750 -o vmpanel -g vmpanel /var/lib/vmpanel/panel
install -d -m 755 /etc/vmpanel
rm -rf /opt/vmpanel/panel
cp -r "$SRC_DIR/panel" /opt/vmpanel/panel
rm -f /opt/vmpanel/panel/vmpanel.db
python3 -m venv /opt/vmpanel/panel/venv
/opt/vmpanel/panel/venv/bin/pip install -q --upgrade pip
/opt/vmpanel/panel/venv/bin/pip install -q -r /opt/vmpanel/panel/requirements.txt

if [ ! -f /etc/vmpanel/panel.env ]; then
  COOKIE_SECURE=true; [ -z "$DOMAIN" ] && COOKIE_SECURE=false
  cat > /etc/vmpanel/panel.env <<ENV
VMPANEL_SECRET_KEY=$(openssl rand -hex 32)
VMPANEL_DATABASE_URL=sqlite:////var/lib/vmpanel/panel/vmpanel.db
VMPANEL_COOKIE_SECURE=${COOKIE_SECURE}
VMPANEL_NOVNC_DIR=/usr/share/novnc
ENV
  chown root:vmpanel /etc/vmpanel/panel.env
  chmod 640 /etc/vmpanel/panel.env
fi

cat > /etc/systemd/system/vmpanel-panel.service <<UNIT
[Unit]
Description=VMPanel web panel
After=network-online.target

[Service]
User=vmpanel
Group=vmpanel
EnvironmentFile=/etc/vmpanel/panel.env
WorkingDirectory=/opt/vmpanel/panel
ExecStart=/opt/vmpanel/panel/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers
Restart=always
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/vmpanel/panel

[Install]
WantedBy=multi-user.target
UNIT

echo "==> Configurando nginx"
cat > /etc/nginx/sites-available/vmpanel <<NGINX
server {
    listen 80;
    server_name ${DOMAIN:-_};
    client_max_body_size 10m;

    location ~ ^/api/vms/[0-9]+/console\$ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$http_host;
        proxy_read_timeout 3600s;
    }
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$http_host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
NGINX
ln -sf /etc/nginx/sites-available/vmpanel /etc/nginx/sites-enabled/vmpanel
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl reload nginx

systemctl daemon-reload
systemctl enable --now vmpanel-panel
systemctl restart vmpanel-panel

if [ -n "$DOMAIN" ]; then
  echo "==> Obteniendo certificado Let's Encrypt para $DOMAIN"
  CERTBOT_ARGS=(--nginx -d "$DOMAIN" --non-interactive --agree-tos --redirect --keep-until-expiring)
  if [ -n "$EMAIL" ]; then
    CERTBOT_ARGS+=(-m "$EMAIL")
  else
    CERTBOT_ARGS+=(--register-unsafely-without-email)
  fi
  certbot "${CERTBOT_ARGS[@]}"
fi

echo
echo "==> Crear el usuario administrador"
read -rp "Email del administrador: " ADMIN_EMAIL
cd /opt/vmpanel/panel
sudo -u vmpanel env $(grep -v '^#' /etc/vmpanel/panel.env | xargs) \
  /opt/vmpanel/panel/venv/bin/python cli.py create-admin "$ADMIN_EMAIL"

echo
if [ -n "$DOMAIN" ]; then
  echo "Panel listo en: https://$DOMAIN"
else
  echo "Panel listo en: http://$(hostname -I | awk '{print $1}')"
fi
