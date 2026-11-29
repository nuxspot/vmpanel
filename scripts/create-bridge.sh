#!/usr/bin/env bash
# Crea el bridge para las VMs copiando la configuración de red actual, con vuelta atrás automática.
#
# Uso:  sudo ./scripts/create-bridge.sh
#       sudo BRIDGE=br0 IFACE=eno1 ./scripts/create-bridge.sh     (IFACE: por defecto la de la ruta por defecto)
#       sudo DRY_RUN=1 ./scripts/create-bridge.sh                 (solo enseña lo que haría)
#
# Seguridad: antes de aplicar se programa con systemd una vuelta atrás a los ROLLBACK_SECONDS (180 por
# defecto). Si pierdes la conexión, en ese tiempo se restaura la configuración anterior sola. Si todo va
# bien, el script te pide que confirmes escribiendo "si" (o confirma solo con ASSUME_YES=1).
set -euo pipefail

BRIDGE="${BRIDGE:-br0}"
IFACE="${IFACE:-}"
ROLLBACK_SECONDS="${ROLLBACK_SECONDS:-180}"
ASSUME_YES="${ASSUME_YES:-0}"
DRY_RUN="${DRY_RUN:-0}"
# rutas configurables solo para pruebas
NETPLAN_DIR="${NETPLAN_DIR:-/etc/netplan}"
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups}"
CLOUD_CFG_DIR="${CLOUD_CFG_DIR:-/etc/cloud/cloud.cfg.d}"
HERE="$(cd "$(dirname "$0")" && pwd)"
OUR_FILE="$NETPLAN_DIR/01-vmpanel-bridge.yaml"
CLOUD_FILE="$CLOUD_CFG_DIR/99-vmpanel-disable-network-config.cfg"

say()  { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "ejecuta como root (sudo)"
command -v netplan >/dev/null || fail "no hay netplan: este script es para Ubuntu Server"
command -v python3 >/dev/null || fail "falta python3"

if ip link show "$BRIDGE" >/dev/null 2>&1; then
  say "El bridge $BRIDGE ya existe; no hay nada que hacer."
  exit 0
fi
if systemctl is-active --quiet NetworkManager 2>/dev/null && ! systemctl is-active --quiet systemd-networkd 2>/dev/null; then
  fail "la red la gestiona NetworkManager (instalación de escritorio). Crea el bridge con nmcli o la interfaz gráfica."
fi

# ---------- 1. generar la configuración nueva ----------
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
if ! python3 "$HERE/lib/make_bridge.py" --bridge "$BRIDGE" ${IFACE:+--iface "$IFACE"} >"$TMP/bridge.yaml" 2>"$TMP/info"; then
  cat "$TMP/info" >&2
  exit 1
fi
PHYS="$(sed -n 's/^VMPANEL_IFACE=//p' "$TMP/info")"
GW4="$(sed -n 's/^VMPANEL_GW4=//p' "$TMP/info")"

say "Configuración detectada (se copiará a $BRIDGE):"
grep -v '^VMPANEL_' "$TMP/info" | sed 's/^/    /'
if [ "$DRY_RUN" = "1" ]; then
  say "DRY_RUN: este sería $OUR_FILE:"
  cat "$TMP/bridge.yaml"
  exit 0
fi

# ---------- 2. copia de seguridad y vuelta atrás programada ----------
TS="$(date +%Y%m%d-%H%M%S)"
BK="$BACKUP_ROOT/vmpanel-netplan-$TS"
mkdir -p "$BK/netplan"
cp -a "$NETPLAN_DIR/." "$BK/netplan/" 2>/dev/null || true
CREATED_CLOUD=0
[ -d "$CLOUD_CFG_DIR" ] && [ ! -f "$CLOUD_FILE" ] && CREATED_CLOUD=1

cat >"$BK/rollback.sh" <<EOF
#!/bin/sh
# Restaura la red anterior a VMPanel ($TS). Se puede ejecutar a mano: sudo sh $BK/rollback.sh
rm -f "$OUR_FILE"
[ "$CREATED_CLOUD" = "1" ] && rm -f "$CLOUD_FILE"
cp -a "$BK/netplan/." "$NETPLAN_DIR/"
# networkd no borra las interfaces virtuales que desaparecen del YAML: hay que hacerlo a mano
ip link set "$BRIDGE" down 2>/dev/null
ip link del "$BRIDGE" 2>/dev/null
netplan apply
date > "$BK/ROLLED_BACK"
EOF
chmod 700 "$BK/rollback.sh"

UNIT="vmpanel-net-rollback-$TS"
say "Programando vuelta atrás automática en ${ROLLBACK_SECONDS}s (copia en $BK)"
systemd-run --unit "$UNIT" --on-active="${ROLLBACK_SECONDS}s" --description "VMPanel: deshacer bridge" \
  /bin/sh "$BK/rollback.sh" >/dev/null

rollback_now() {
  say "Deshaciendo: restaurando la configuración anterior…"
  systemctl stop "$UNIT.timer" 2>/dev/null || true
  /bin/sh "$BK/rollback.sh"
  say "Configuración anterior restaurada."
}

# ---------- 3. aplicar ----------
trap '' HUP   # si se corta el SSH, seguir; y si el script muere, el temporizador deshace el cambio
for f in "$NETPLAN_DIR"/*.yaml "$NETPLAN_DIR"/*.yml; do
  [ -e "$f" ] && rm -f "$f"
done
install -m 600 "$TMP/bridge.yaml" "$OUR_FILE"
if [ "$CREATED_CLOUD" = "1" ]; then
  # que cloud-init no regenere su netplan en el próximo arranque y borre el bridge
  echo "network: {config: disabled}" >"$CLOUD_FILE"
fi
say "Aplicando la nueva red (la conexión puede cortarse unos segundos)…"
if ! netplan apply; then
  rollback_now
  fail "netplan apply falló"
fi

# ---------- 4. comprobar ----------
checks_ok() {
  ip -j -4 addr show dev "$BRIDGE" 2>/dev/null | python3 -c 'import json,sys
d=json.load(sys.stdin); sys.exit(0 if d and any(a.get("scope")=="global" for a in d[0].get("addr_info",[])) else 1)' || return 1
  ip -j -4 route show default 2>/dev/null | python3 -c "import json,sys
sys.exit(0 if any(r.get('dev')=='$BRIDGE' for r in json.load(sys.stdin)) else 1)" || return 1
  for target in $GW4 1.1.1.1 8.8.8.8; do
    ping -c1 -W2 "$target" >/dev/null 2>&1 && return 0
  done
  return 1
}
ok=0
for _ in $(seq 1 15); do
  if checks_ok; then ok=1; break; fi
  sleep 2
done
if [ "$ok" != "1" ]; then
  rollback_now
  fail "con el bridge no hay conectividad (IP, ruta por defecto o ping). No se ha cambiado nada."
fi
say "El bridge $BRIDGE tiene IP, ruta por defecto y conectividad."

# ---------- 5. confirmar ----------
confirmed=0
if [ "$ASSUME_YES" = "1" ] || [ ! -t 0 ]; then
  confirmed=1
else
  wait_s=$((ROLLBACK_SECONDS > 40 ? ROLLBACK_SECONDS - 20 : 20))
  echo
  echo "Si estás leyendo esto, la conexión sigue viva."
  if read -r -t "$wait_s" -p "Escribe 'si' para conservar el bridge (tienes ${wait_s}s): " ans && [[ "${ans,,}" =~ ^(si|sí|s|yes|y)$ ]]; then
    confirmed=1
  fi
fi
if [ "$confirmed" != "1" ]; then
  rollback_now
  fail "no se confirmó el cambio"
fi
systemctl stop "$UNIT.timer" 2>/dev/null || true
say "Bridge $BRIDGE listo sobre $PHYS. Copia de la configuración anterior: $BK"
say "Para deshacerlo más adelante: sudo sh $BK/rollback.sh"
echo
echo "AVISO: muchos proveedores de servidores dedicados (Hetzner, OVH, etc.) bloquean en el switch las MAC"
echo "       que no conocen. Si es tu caso, pide MAC virtuales para las IPs adicionales de las VMs."
