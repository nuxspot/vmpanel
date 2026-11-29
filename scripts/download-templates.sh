#!/usr/bin/env bash
# Descarga imágenes cloud oficiales a /var/lib/vmpanel/templates (ejecutar en cada nodo).
# Uso: sudo ./scripts/download-templates.sh [ubuntu-24.04 debian-12 ...]   (sin argumentos = todas)
set -euo pipefail
DIR=/var/lib/vmpanel/templates
mkdir -p "$DIR"
declare -A URLS=(
  [ubuntu-24.04.img]="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
  [ubuntu-22.04.img]="https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img"
  [debian-12.qcow2]="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2"
  [debian-13.qcow2]="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2"
  [almalinux-9.qcow2]="https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2"
  [rocky-9.qcow2]="https://dl.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2"
)
want=("$@")
for file in "${!URLS[@]}"; do
  name="${file%.*}"
  if [ ${#want[@]} -gt 0 ] && [[ ! " ${want[*]} " =~ " ${name} " ]]; then continue; fi
  echo "==> $file"
  curl -fL --retry 3 -o "$DIR/$file.part" "${URLS[$file]}"
  mv "$DIR/$file.part" "$DIR/$file"
done
echo
echo "Plantillas en $DIR:"; ls -lh "$DIR"
echo "Ahora créalas en el panel (Plantillas de SO) con el mismo nombre de archivo, p. ej. ubuntu-24.04.img"
