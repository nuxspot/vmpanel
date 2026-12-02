# VMPanel

Panel de control de servidores virtuales (VPS) para **Ubuntu + KVM/libvirt** (VMs) **e Incus** (contenedores LXC), hecho desde cero.
Tiene un área de administrador para gestionar nodos, planes, plantillas de SO, IPs, usuarios y VMs,
y un área de cliente para encender, apagar, reinstalar, ver estadísticas y abrir la consola VNC
en el navegador.

```
 Navegador ──HTTPS──▶  Panel (FastAPI + SPA)  ──HTTPS + token──▶  Agente (nodo 1)  ──libvirt──▶ KVM
   noVNC   ◀──WSS───   proxy de consola       ◀──────WSS────────  proxy VNC 127.0.0.1           VMs
                       BD (SQLite/PostgreSQL)                     Agente (nodo 2) ...
```

| Componente | Ruta | Qué hace |
|---|---|---|
| Panel | `panel/` | API REST, autenticación, base de datos, cola de tareas, frontend y proxy websocket de la consola |
| Agente | `agent/` | Corre en cada nodo KVM: crea discos qcow2, ISO de cloud-init, define VMs en libvirt, estadísticas, proxy VNC |
| Scripts | `scripts/` | Instaladores para Ubuntu, descarga de imágenes cloud y ejemplo de bridge |
| WHMCS | `whmcs/` | Módulo de aprovisionamiento para vender VPS con WHMCS (ver `whmcs/README.md`) |

## Funciones

**Administrador**
- Nodos múltiples con límites de vCPU, RAM y disco (overcommit) y estado en vivo.
- Planes: vCPU, RAM, disco, velocidad de red (Mbit/s) y límite de CPU (%).
- Plantillas de SO a partir de imágenes cloud: Ubuntu, Debian, AlmaLinux, Rocky; VMs KVM o contenedores LXC (Incus).
- Pools de IP por nodo o globales, con asignación automática.
- Creación de VMs con elección automática del nodo más libre.
- Usuarios con límite de VMs, suspensión y reactivación, borrado, registro de tareas.
- Backups automáticos diarios por plan con rotación, y vista global de backups y espacio ocupado.
- Cambio de plan (subir o bajar) y migración de VMs entre nodos.
- Biblioteca de ISOs (descarga en los nodos con SHA-256), públicas o solo para administradores.
- Backups remotos en S3 (Amazon, Backblaze B2, Wasabi, Cloudflare R2, MinIO…) o SFTP, asignados por plan.
- Avisos por email: tráfico al 80 % y al 100 %, backups fallidos y nodos caídos o recuperados.
- Contador de tráfico mensual con límite por plan: reduce la velocidad o suspende al superarlo, y lo
  levanta solo el día 1. Incluye puesta a cero y excepción por VM.

**Cliente**
- Encender, reiniciar, apagar (ACPI) y forzar el apagado.
- Consola VNC en el navegador (noVNC): Ctrl+Alt+Supr, pegar texto, pantalla completa.
- Estadísticas de CPU, RAM, disco y red.
- Reinstalación del SO con nueva contraseña root y clave SSH opcional.
- **Snapshots**: puntos de restauración rápidos para volver atrás en segundos.
- **Backups**: incrementales con deduplicación por bloques (o completos), creados a mano o automáticamente, restauración con un clic y descarga por el cliente.
- **Tráfico**: consumo del mes con gráfico diario, historial de 6 meses y avisos al 80 % y al 100 %.
- **Cambio de la contraseña de root sin reinstalar** (con el agente de QEMU).
- **ISOs**: montar una ISO y arrancar desde ella para instalar un sistema propio por la consola VNC.
- **Modo rescate**: sistema limpio con la misma IP y acceso SSH, con el disco del cliente en `/dev/vdb`.
- **Avisos por email**, que cada cliente puede desactivar en «Mi cuenta».
- Cambio de contraseña de la cuenta.

**Seguridad**
- El VNC escucha solo en 127.0.0.1 del nodo y se accede a través del panel, con la autenticación del usuario.
- Agente protegido con token y TLS (certificado autofirmado fijado por nodo).
- Anti-spoofing de IP/MAC/ARP con el nwfilter `clean-traffic` de libvirt.
- Contraseñas con scrypt, cookie de sesión `HttpOnly` + `SameSite=Strict`, comprobación de `Origin` en el websocket.
- Verificación en dos pasos (TOTP) con códigos de recuperación, y límite de intentos de inicio de sesión.
- Claves de API con hash, opción de solo lectura y lista de IPs permitidas.
- Registro de auditoría encadenado (detecta filas editadas o borradas), con exportación CSV.
- Las sesiones se invalidan al cambiar la contraseña.

## Instalación en Ubuntu 22.04 / 24.04

Necesitas al menos un servidor con virtualización por hardware (VT-x/AMD-V). El panel y el nodo
pueden estar en la misma máquina o separados.

### 1. Nodo KVM (en cada servidor físico)

```bash
git clone https://github.com/nuxspot/vmpanel.git && cd vmpanel
sudo PANEL_IP=<IP_DEL_PANEL> CREATE_BRIDGE=1 ./scripts/install-agent.sh
sudo ./scripts/download-templates.sh ubuntu-24.04 debian-12
```

El instalador hace esto:

1. **Comprueba la virtualización por hardware antes de instalar nada.** Si no está disponible, se detiene
   y explica el motivo:
   - Está desactivada en la BIOS/UEFI (VT-x o AMD-V).
   - El servidor ya es un VPS sin virtualización anidada.
   - Es un contenedor.
2. **Con `CREATE_BRIDGE=1`, crea el bridge `br0`** que necesitan las VMs para tener IP pública (ver abajo).
3. **Instala KVM/QEMU, libvirt y cloud-image-utils**, comprueba que existe `/dev/kvm` e instala el agente
   como servicio con TLS y token.

Al terminar, muestra la **URL**, el **token** y el **certificado TLS** del nodo. Los necesitarás en el panel.

#### Bridge de red (`scripts/create-bridge.sh`)

Solo hace falta para los pools de IP en modo **bridge**. Si vas a usar solo pools **enrutados**, puedes omitir
`CREATE_BRIDGE=1`: ver «Modo de red enrutado» más abajo.

Se puede ejecutar solo (`sudo ./scripts/create-bridge.sh`) o desde el instalador con `CREATE_BRIDGE=1`.
`DRY_RUN=1` muestra lo que haría sin tocar nada.

- **Copia la configuración actual de la interfaz principal al bridge:** IPs fijas (varias, IPv4/IPv6) o DHCP,
  gateway (con `on-link` en redes /32 tipo Hetzner u OVH) y DNS. El bridge usa la MAC de la tarjeta física, así
  que el DHCP del proveedor le sigue dando la misma IP.
- **Antes de aplicar:**
  - Guarda una copia de `/etc/netplan` en `/var/backups/vmpanel-netplan-<fecha>/`.
  - Programa con systemd una **vuelta atrás automática a los 3 minutos** (`ROLLBACK_SECONDS`), que funciona
    aunque se corte el SSH.
- **Después de aplicar:**
  - Comprueba la IP, la ruta por defecto y la conectividad. Si algo falla, deshace el cambio al momento.
  - Si lo ejecutas en una terminal, pide que escribas `si` para conservarlo. Si no respondes, también se
    deshace.
- **Desactiva la configuración de red de cloud-init**, para que no sobrescriba el bridge al reiniciar.
- **Para deshacerlo más tarde:** `sudo sh /var/backups/vmpanel-netplan-<fecha>/rollback.sh`.
- **No soporta bonds, VLANs ni servidores con NetworkManager.** En esos casos configura el bridge a mano;
  tienes un ejemplo en `scripts/netplan-bridge-example.yaml`.
- **MACs bloqueadas:** muchos proveedores de dedicados (Hetzner, OVH…) bloquean en el switch las MAC que no
  conocen. En ese caso usa **MAC virtuales** (ver «MAC virtuales» más abajo).

### 2. Panel

```bash
sudo DOMAIN=panel.tudominio.com EMAIL=tu@correo.com ./scripts/install-panel.sh
```

El script instala nginx, Let's Encrypt, noVNC y el servicio `vmpanel-panel`, y te pide el email
del administrador. Sin `DOMAIN` se sirve por HTTP; úsalo solo para pruebas.

### 3. Puesta en marcha

1. **Nodos → Añadir**: pega la URL, el token y el certificado que mostró `install-agent.sh`.
2. **Plantillas de SO → Añadir**: por ejemplo, nombre `Ubuntu 24.04 LTS` y archivo `ubuntu-24.04.img`.
3. **Planes → Añadir**: por ejemplo, 1 vCPU, 1024 MB y 25 GB.
4. **Pools de IP → Añadir**: el rango de IPs públicas, el gateway y la máscara.
5. **Usuarios → Añadir**: crea la cuenta del cliente.
6. **Servidores virtuales → Crear servidor**.

## Contenedores LXC

Además de VMs KVM, los nodos pueden alojar **contenedores LXC** (con [Incus](https://linuxcontainers.org/incus/), o LXD).
Comparten el núcleo del nodo: arrancan en segundos y gastan menos memoria, a cambio de no poder llevar otro sistema
operativo ni núcleo propio.

```bash
sudo PANEL_IP=1.2.3.4 LXC=1 ./scripts/install-agent.sh
```

- `LXC=1` instala Incus y crea su pool «vmpanel» sobre el mismo almacenamiento que las VMs (LVM thin o ZFS; si los
  discos son qcow2, un directorio, donde el tamaño de disco del plan no actúa como límite). `LXC_ONLY=1` instala un
  nodo solo de contenedores, para servidores sin virtualización por hardware. Si ya tienes LXD, el agente lo usa.
- **Plantillas:** en **Plantillas de SO** elige el tipo «Contenedor LXC» y una imagen de Incus con cloud-init, p. ej.
  `images:ubuntu/24.04/cloud` o `images:debian/12/cloud` (el nodo la descarga de images.linuxcontainers.org la
  primera vez). Un servidor es del tipo de su plantilla y no cambia al reinstalarlo.
- **Funciona igual que en las VMs:** crear y reinstalar (contraseña de root y clave SSH por cloud-init), encender y
  apagar, cambiar la contraseña, cambiar de plan (todo en caliente, sin reinicio), IPs adicionales y cambios de IP
  sin reinstalar, límites de CPU y velocidad de red, tráfico, snapshots, backups (locales y remotos, descargables
  como `.tar.gz`), migración en frío entre nodos y gráficas (sin E/S de disco, que Incus no da por contenedor).
- **Red:** en modo enrutado usan la NIC «routed» de Incus con el mismo gateway que las VMs (169.254.0.1) y las mismas
  reglas de firewall; en modo bridge se conectan al bridge del nodo con filtro de MAC (y de IP si no tienen IPs
  adicionales de esa familia).
- **No tienen:** consola VNC, ISOs, modo rescate ni migración en caliente. Se accede por SSH.
- Los backups de un contenedor son siempre exportaciones completas de Incus (los incrementales son para discos de VM).

## Almacenamiento: qcow2, LVM o ZFS

Cada nodo elige dónde se crean los discos de las VMs nuevas:

| | qcow2 (por defecto) | LVM thin | LVM normal | ZFS (zvol) |
|---|---|---|---|---|
| Disco | archivo en `/var/lib/vmpanel/disks` | volumen thin (solo ocupa lo escrito) | volumen de tamaño fijo | zvol disperso |
| Rendimiento | bueno | mejor (sin capa qcow2) | mejor | mejor |
| Snapshots | internos, **con RAM** si está encendida | del volumen, al instante (solo disco) | ❌ | del volumen, al instante (solo disco) |
| Volver a un snapshot | a cualquiera | a cualquiera | — | **solo al último**: los posteriores se borran |

Se configura al instalar el agente (el grupo de volúmenes o el pool de ZFS tienen que existir):

```bash
sudo PANEL_IP=1.2.3.4 STORAGE=lvm LVM_VG=vg0 LVM_THINPOOL=vmpool LVM_THINPOOL_SIZE=90%FREE ./scripts/install-agent.sh
```

```bash
sudo PANEL_IP=1.2.3.4 STORAGE=zfs ZFS_DATASET=tank/vmpanel ./scripts/install-agent.sh
```

- `LVM_THINPOOL_SIZE` crea el thin pool si no existe (`90%FREE` o un tamaño como `500G`). Sin `LVM_THINPOOL`
  se usa LVM normal: cada disco reserva todo su tamaño y se borra a ceros al crearlo (puede tardar).
- El instalador añade un `global_filter` a `/etc/lvm/lvm.conf` para que el nodo **no lea el LVM que haya dentro
  de los discos de las VMs**; si no, lo activaría al arrancar y podría bloquear o dañar esos discos. Los zvols se
  crean con `volmode=dev` (el nodo no lee sus particiones).
- Los snapshots de LVM/ZFS se toman con los sistemas de archivos de la VM **congelados** un instante (agente de
  QEMU), así quedan coherentes; sin agente son como un corte de luz. Al volver a uno, la VM se reinicia.
- **Las VMs que ya existen siguen donde están**: el panel lee de su definición dónde está cada disco. Para pasar
  una VM al almacenamiento nuevo, reinstálala o migrala a otro nodo.
- **Migrar entre nodos** funciona entre almacenamientos distintos (qcow2 ↔ LVM ↔ ZFS). Los snapshots solo viajan
  de qcow2 a qcow2; en los demás casos se eliminan (el panel lo indica en la tarea). Con LVM/ZFS el origen vuelca
  el disco a un qcow2 temporal en `/var/lib/vmpanel/disks`: necesita espacio libre allí para los datos del disco.
- Los backups (completos e incrementales), el modo rescate, las ISOs y el cambio de plan funcionan igual. Al ampliar
  el disco en caliente, primero se amplía el volumen y luego se avisa a la VM.
- El espacio libre que muestra el panel es el del thin pool, el grupo de volúmenes o el dataset de ZFS.

## Snapshots y backups

| | Snapshots | Backups |
|---|---|---|
| Qué son | Instantáneas internas qcow2 (libvirt) dentro del disco de la VM, o del volumen con LVM thin / ZFS | Copia del disco en `/var/lib/vmpanel/backups/<uuid>/` del nodo: incremental (por defecto) o completa |
| Con la VM encendida | qcow2: guardan también la RAM (la VM se pausa unos segundos); LVM/ZFS: solo el disco | En caliente con `backupBegin` de libvirt, sin parar la VM |
| Velocidad | Segundos | Minutos (depende del tamaño del disco) |
| Protegen de un fallo del disco o del nodo | ❌ | ✅ si el directorio de backups está en otro disco o en un NFS |
| Al reinstalar | Se pierden | Se conservan |
| Al restaurar un backup | Se pierden | — |
| Límite | `max_snapshots` del plan | `max_backups` (manuales) + `auto_backups_keep` (diarios) del plan |

- **Backups automáticos:** si el plan tiene `auto_backups_keep > 0`, el panel hace una ronda diaria a la hora
  `VMPANEL_BACKUP_HOUR` (hora local del servidor del panel, por defecto las 3). Hace un backup por VM, de uno en
  uno, y borra los automáticos más antiguos que superen el límite. Desde **Admin → Backups** se puede lanzar una ronda manual.
- **Guardar los backups fuera del nodo:** monta un NFS o un disco aparte en `/var/lib/vmpanel/backups` antes de
  instalar, o apunta `VMAGENT_BACKUP_DIR` a otra ruta en `/etc/vmpanel/agent.env`. Si los backups están en el mismo
  disco que las VMs, no te protegen de que falle ese disco.
- Mientras hay un backup, una restauración o una operación de snapshot en curso, la VM queda bloqueada para otras
  acciones (encender, apagar, reinstalar, etc.).
- El panel ejecuta los backups automáticos en su propio proceso. Ejecútalo con **un solo worker** de uvicorn
  (así lo deja `install-panel.sh`); con varios workers la ronda se lanzaría varias veces.

### Backups incrementales

Por defecto (**Admin → Ajustes → Backups → Formato**) los backups son incrementales con deduplicación:

- El disco se trocea en bloques de 4 MiB. Cada bloque se guarda **comprimido y una sola vez** (su nombre es su
  SHA-256); un backup es solo la lista de bloques (`<id>.manifest`). Los huecos y los bloques a cero no ocupan.
- El primer backup de una VM guarda todo el disco; los siguientes **solo guardan y suben los bloques que han
  cambiado** (en la lista de backups se ve como «+120 MB nuevos»). Si el destino es remoto, solo viajan esos bloques.
- **Cada backup se restaura por sí solo** y se puede borrar cualquiera, en cualquier orden: al borrar, se eliminan
  los bloques que ya no usa ningún otro backup de esa VM (en el nodo y en el remoto).
- Al restaurar se comprueba el SHA-256 de cada bloque: un bloque dañado hace fallar la restauración en vez de
  devolver un disco corrupto. Si un bloque no está en el nodo, se lee del destino remoto.
- El nodo sigue leyendo el disco entero en cada backup (calcula el SHA-256 de cada bloque, que es rápido),
  pero solo comprime y escribe lo nuevo. Al restaurar o preparar una descarga necesita espacio temporal libre
  para los datos del disco (sin contar los huecos).
- Los backups completos anteriores siguen funcionando igual. Con el formato **Completo** cada backup es un
  qcow2 comprimido independiente (más espacio, pero un solo archivo).

### Descarga de backups por el cliente

En cada backup listo hay un botón **Descargar**. El nodo prepara un **qcow2 comprimido** del disco (en los
incrementales lo reconstruye; en los completos usa el propio archivo) y aparece el botón **⬇** con el tamaño.
La descarga pasa por el panel (los nodos no tienen que ser accesibles para los clientes), se puede reanudar si se
corta y queda en el registro de auditoría. El archivo preparado se borra del nodo a las 24 horas
(`VMAGENT_EXPORT_KEEP_HOURS`). Se desactiva para los clientes en **Admin → Ajustes → Backups**.

El qcow2 se puede arrancar con cualquier KVM/Proxmox, o convertir: `qemu-img convert -O raw backup.qcow2 disco.img`.

## Backups remotos

En **Admin → Destinos de backup** se añaden destinos **S3 / compatibles** (endpoint, bucket, claves, prefijo)
o **SFTP** (host, usuario, contraseña o clave privada, ruta). Después se asigna un destino a cada plan.

- Cada nodo sube el backup directamente al destino al terminarlo, así que el destino debe ser accesible desde
  los nodos. El botón **Probar** comprueba la escritura, la lectura y el borrado desde cada nodo.
- Con **Conservar también la copia en el nodo**, el backup queda en ambos sitios y la restauración es más rápida.
  Sin esa opción, solo queda en remoto y el nodo lo descarga al restaurar.
- Si la subida falla, el backup se conserva en el nodo, se marca con el motivo y se avisa por email a los
  administradores.
- Al borrar un backup o una VM se borran también las copias remotas. La rotación de los backups automáticos
  también se aplica en remoto.
- **SFTP:** fija la **huella del servidor** con «Probar» → «Fijar esta huella». Así el nodo se niega a enviar
  backups a un servidor que se haga pasar por el tuyo.
- **Credenciales:** se guardan en la base de datos del panel y nunca se devuelven al navegador. Viajan al
  agente cifradas por TLS en cada operación; el agente no las guarda. Usa credenciales con permisos solo sobre
  ese bucket o esa ruta.

## Avisos por email

En **Admin → Ajustes** se configura el SMTP (servidor, puerto, STARTTLS o SSL, usuario y remitente), la URL del
panel para los enlaces y los emails de administración. Desde ahí se envía un email de prueba y se ve el
registro de envíos. Los emails fallidos se reintentan y se pueden volver a enviar a mano.

| Aviso | Destinatario | Cuándo |
|---|---|---|
| Tráfico al 80 % | Cliente | Una vez al mes por VM |
| Tráfico superado | Cliente (+ admins si se suspende) | Una vez al mes por VM, con la acción aplicada |
| Backup fallido | Admins (+ cliente si era un backup manual suyo) | Cada fallo, o cuando falla solo la subida remota |
| Nodo caído / recuperado | Admins | Tras dos lecturas fallidas seguidas, y al volver |

Cada aviso se puede desactivar globalmente, y cada cliente puede desactivar los suyos en «Mi cuenta».

## MAC virtuales (Hetzner, OVH…)

Muchos proveedores de servidores dedicados solo dejan pasar por el switch las MAC que conocen. Para las IPs
adicionales de las VMs, el proveedor te da una **MAC virtual** por IP (en Hetzner: Robot → IPs → «Solicitar MAC
separada»; en OVH: «Añadir una MAC virtual», tipo `ovh`).

1. En **Admin → Pools de IP** crea el pool. Para IPs sueltas o failover usa **prefijo 32** y el gateway que
   indica el proveedor. La VM configurará la ruta con `on-link`, necesaria cuando el gateway está fuera de la
   subred.
2. Marca **«El proveedor exige MAC virtuales»**. Así el panel nunca asigna una IP que no tenga MAC.
3. En **Ver IPs → Importar MACs** pega las líneas `IP MAC`, tal como las da el proveedor. Se admiten `:` o `-`
   y el orden `MAC IP`. La importación es todo o nada, y valida formato, duplicados y que cada IP pertenezca
   al pool. También se puede editar una a una.

Al crear una VM, su tarjeta de red usa la MAC de su IP. En pools sin MAC se usa una aleatoria, como antes.

**Cambiar la MAC de una IP que ya usa una VM** se aplica al **reinstalar** esa VM; hasta entonces el panel lo
marca como pendiente. El panel no deja que dos VMs encendidas compartan MAC: si intercambias MACs entre dos
VMs, apaga una antes de reinstalar la otra.

## Modo de red enrutado (sin bridge)

Cada pool de IP tiene un **modo de red**:

| | Bridge | Enrutado |
|---|---|---|
| Cómo sale la VM | Directamente a la red del proveedor, por `br0` | El nodo enruta su IP /32 hacia ella |
| Necesita `br0` | Sí | No |
| MAC virtuales | Si el proveedor las exige | No: fuera del nodo solo se ve la MAC del servidor |
| IPs | IPv4 e IPv6, cualquier máscara | IPv4 /32 e IPv6 /128 por VM |
| Gateway dentro de la VM | El del proveedor | `169.254.0.1` (on-link) y `fe80::1` |

**Cómo funciona el modo enrutado:**
- Cada VM tiene su propia interfaz en el nodo (`vr-xxxxxxxxxx`), sin bridge.
- En esa interfaz, el agente pone la IP `169.254.0.1`, que es el gateway de las VMs, y añade una ruta
  `IP_DE_LA_VM/32` hacia ella.
- En la interfaz de salida del nodo activa el reenvío de paquetes y el **proxy ARP**: el nodo responde al router
  del proveedor por las IPs de sus VMs. Así funciona tanto con **IPs adicionales sueltas** (Hetzner y
  similares) como con **subredes enrutadas** al servidor.
- Si el nodo tiene un firewall que bloquea el reenvío (ufw lo hace por defecto), el agente añade reglas que
  permiten el tráfico de las interfaces de las VMs.
- La configuración de red va guardada en la propia definición de la VM, y el agente la vuelve a aplicar al
  arrancarla y cada 10 segundos. Sobrevive a reinicios del nodo y de libvirt, y a un `ufw reload`.
- Un mismo nodo puede tener a la vez pools con bridge y pools enrutados.
- Si la interfaz de salida no es la de la ruta por defecto, indícala con `VMAGENT_ROUTED_UPLINK` en
  `/etc/vmpanel/agent.env`.

### IPv6

Crea un pool con un rango IPv6, en el **mismo modo** que el pool IPv4. Por ejemplo, de tu /64:
`2001:db8:1::100` – `2001:db8:1::1ff`. Al crear una VM se le asigna una IPv4 y, si hay un pool IPv6 compatible
(mismo modo y nodo) con direcciones libres, también una IPv6. Desde la ficha de la VM se puede **asignar o
quitar la IPv6** a VMs ya creadas. El panel marca el cambio como pendiente hasta que se reinstala la VM, porque
la configuración de red de dentro se genera al instalarla.

**IPv6 en modo enrutado:**
- **En el nodo:** cada VM tiene `fe80::1` en su interfaz y una ruta `/128` hacia ella. Además el nodo responde
  por ella al router del proveedor con **proxy NDP**. Esto hace falta en Hetzner u OVH, cuya /64 está «en el
  enlace»; con una subred enrutada al servidor no estorba.
- **Al apagar o borrar la VM** se quitan sus entradas de proxy NDP.
- **`accept_ra=2`:** el agente lo pone en la interfaz de salida, para que el nodo no pierda su propia IPv6 si la
  obtiene por anuncios del router. Con el reenvío IPv6 activado, Linux deja de aceptarlos.

**Anti-suplantación:**
- El filtro `clean-traffic` de libvirt descarta todo el tráfico IPv6. Por eso las VMs con IPv6 usan filtros
  propios (`vmpanel-clean-traffic`, `vmpanel-clean-traffic-v6`), que el agente instala solo. Una VM solo puede
  enviar desde su IPv6 o desde direcciones de enlace local (necesarias para NDP).
- En modo enrutado lo refuerza además la cadena de firewall `VMPANEL-FWD`.

**Cuarentena de IPs:** una IP que se quita de una VM no se asigna a otra hasta que la primera se reinstale o se
borre. Así nunca hay dos VMs con la misma IP configurada. La lista de IPs del pool lo indica.

No se puede cambiar el modo de un pool que tiene IPs asignadas. Para pasar VMs de un modo a otro, crea un pool
nuevo y reinstálalas en él.

## IPs adicionales y DNS inverso (rDNS)

**IPs adicionales.** Además de su IPv4 e IPv6 principales, un servidor puede tener más IPs:

- El plan indica cuántas IPv4 adicionales recibe al crearse (`extra_ipv4`); la API y el módulo de WHMCS
  (opción configurable «IPs adicionales») pueden pedir otro número. Si no hay suficientes libres, no se crea.
- En la página del servidor, **Direcciones IP → + IPv4 adicional / + IPv6** y **Quitar**. Los cambios se aplican
  dentro de la VM con **Aplicar ahora sin reinstalar** (agente de QEMU) o al reinstalar. Si se quita la principal,
  la siguiente adicional pasa a ser la principal. Una IP quitada no se da a otro servidor hasta que se aplica la
  red o se reinstala (cuarentena).
- Dentro de la VM son direcciones extra en la misma tarjeta (netplan, NetworkManager o ifupdown) y salen por el
  gateway de la principal. El filtro anti-suplantación las permite todas.
- **Modo enrutado:** cada adicional es una ruta /32 (o /128 con proxy NDP) hacia la VM; es la forma recomendada
  para las IPs adicionales de Hetzner/OVH (no necesitan MAC virtual).
- **Modo bridge:** las adicionales salen con la MAC de la tarjeta de la VM, así que no se usan IPs de pools que
  exigen MAC virtual (el panel lo indica). Valen IPs de la misma red o subredes enrutadas al servidor.
- Al migrar, las adicionales también se sustituyen por IPs del destino, conservando su papel y su PTR.

**DNS inverso.** Cada IP tiene su PTR. En **Ajustes → DNS inverso**:

- **PowerDNS (API):** el panel crea, cambia y borra los PTR él solo, en la zona inversa más específica que tenga
  PowerDNS (`1.217.95.in-addr.arpa.`, `8.f.4.0.1.0.a.2.ip6.arpa.`…; hay que crearlas antes). Si PowerDNS no
  responde, lo reintenta. El botón **Probar PowerDNS** lista las zonas inversas que ve.
- **Sin PowerDNS:** los PTR se guardan y se exportan con **Exportar CSV** para cargarlos en el panel del proveedor.
- Por defecto, cada IP nueva recibe como PTR el nombre del servidor. Al liberar una IP (quitarla, borrar el
  servidor o migrarlo) se borra su PTR, para que el siguiente cliente no herede el nombre del anterior.
- Los clientes pueden cambiar el PTR de sus IPs (se puede desactivar). Opcionalmente se exige que el nombre
  resuelva ya a esa IP (confirmación directa), para que nadie ponga en su IP el nombre de un dominio ajeno.

## Cambiar de plan y migrar entre nodos

En la ficha de la VM (administración):

**Cambiar plan.** Se puede subir o bajar de plan:
- **Disco:** solo puede **crecer**, porque reducirlo rompería el sistema de archivos. Por eso el selector solo
  ofrece planes con disco suficiente. Se amplía en caliente, y la partición y el sistema de archivos crecen
  al momento con el agente de QEMU, o en el siguiente arranque mediante cloud-init.
- **Límite de CPU y velocidad de red:** cambian en caliente.
- **vCPU y RAM:** la VM se apaga ordenadamente y vuelve a arrancar (1-2 minutos), porque un reinicio normal no
  basta para aplicarlos.
- **Antes de empezar** se comprueba que el nodo tenga capacidad según sus límites. El límite de tráfico del
  nuevo plan se aplica al momento (subir de plan levanta una limitación).

**Migrar a otro nodo.** Es una migración en frío: la VM está sin servicio mientras se copia.
1. **Antes de empezar:** se comprueba que ambos nodos respondan, que el destino tenga capacidad y que haya IPs
   para sustituir las que no sirvan allí.
2. **En el origen:** la VM se apaga ordenadamente. El nodo emite un **ticket temporal** (6 horas, solo para los
   archivos de esa VM).
3. **La copia:** el destino descarga con ese ticket el disco, la ISO de cloud-init y los **backups locales**,
   verificando el certificado TLS del origen y el tamaño de cada archivo. Los nodos nunca conocen el token de
   control de los demás. El destino debe poder conectar con el puerto del agente del origen.
4. **En el destino:** se define la VM, se **redefinen sus snapshots** (viajan dentro del disco) y se arranca si
   estaba encendida.
5. **Las IPs:** si pertenecen a un pool de un nodo concreto (el origen), se sustituyen por IPs libres del
   destino y se configuran dentro de la VM con el agente de QEMU. Las de pools globales (sin nodo) se conservan.
   Recuerda que muchos proveedores asocian las IPs adicionales a un servidor concreto.
6. **Al terminar:** se borran del origen el disco y los backups locales. Los backups remotos (S3/SFTP) no se
   tocan.

**Si algo falla**, se limpia el destino, se devuelven las IPs y la VM vuelve a arrancar en el origen.

### Migración en caliente

Con la casilla **En caliente** del diálogo de migrar, la VM **sigue funcionando** mientras se copian su disco y su
memoria; al final se pausa una fracción de segundo y continúa en el destino con las mismas IPs y conexiones.

- **Cómo:** libvirt a libvirt, con copia del disco incluida (no hace falta almacenamiento compartido) y todo el
  tráfico **cifrado con TLS**. Funciona entre almacenamientos distintos (qcow2 ↔ LVM ↔ ZFS). Primero se copian la ISO
  de cloud-init y los backups locales con el mismo ticket temporal de la migración normal.
- **Certificados:** el panel hace de autoridad de certificación privada. La primera vez, cada nodo genera su clave
  (nunca sale del nodo), el panel le firma un certificado con su dirección y el nodo activa libvirt TLS
  (`libvirtd-tls.socket`, puerto 16514; libvirtd se reinicia sin afectar a las VMs). Libvirt solo acepta conexiones
  de nodos con certificado de esa CA. Si el nodo ya tenía certificados de libvirt propios, no se tocan y se avisa.
- **Red entre nodos:** cada nodo tiene que llegar a los demás por TCP **16514** (libvirt) y **49152-49215** (datos
  de QEMU). Si hay una red privada entre nodos, pon su IP en **Nodos → Editar → IP para migrar en caliente**. Con ufw
  activo, el nodo abre esos puertos solo a los otros nodos.
- **Requisitos:** la VM encendida, sin snapshots y sin ISO montada, y que **sus IPs valgan en el destino** (pools
  globales, sin nodo asignado, en la misma red o enrutadas a ambos nodos). Si no, usa la migración normal.
- Opcionalmente se limita la velocidad de la copia (MB/s) para no saturar la red. El progreso (disco, memoria y
  pasadas) se ve en las tareas de la VM. Las VMs con mucha escritura en memoria se ralentizan un poco al final
  para que la copia converja (auto-converge).
- **Si falla** a mitad, la VM sigue en el origen sin interrupción y el destino se limpia. Si el panel se reinicia
  durante la migración, al volver comprueba dónde está la VM y termina o deshace.

## Verificación en dos pasos y claves de API

**2FA (TOTP).** Se activa en **Mi cuenta**: se escanea el QR con cualquier app de autenticación (Google
Authenticator, Authy, 1Password, Bitwarden…) y se guardan los **10 códigos de recuperación**.
- **Al iniciar sesión**, después de la contraseña se pide el código. Cada código vale una sola vez, se tolera
  ±30 s de desfase de reloj, y los códigos de recuperación también son de un solo uso.
- **Si un usuario pierde el móvil y los códigos**, un administrador puede quitarle el 2FA desde **Usuarios**.
- **Límite de intentos:** 10 fallos en 15 minutos (por IP o por cuenta) bloquean temporalmente el inicio de
  sesión.

**Claves de API.** Se crean en **Mi cuenta → Claves de API**. La clave se muestra una sola vez y solo se guarda
su hash.
- **Permisos:** una clave tiene los mismos permisos que su usuario. Con la de un administrador, la API completa
  (la que usará el módulo de WHMCS).
- **Opciones:** **solo lectura** e **IPs o redes permitidas**. Recomendado para integraciones.
- **Seguridad:** una clave no puede crear otras claves ni tocar el 2FA; eso solo se hace desde una sesión del
  navegador. Los administradores ven y pueden revocar todas las claves en **Ajustes**.
- **Documentación interactiva** de todos los endpoints: `/api/docs`.

```bash
curl -H "Authorization: Bearer vmp_xxxxxxxxxxxx_..." https://panel.ejemplo.com/api/vms
```

## Registro de auditoría

**Admin → Auditoría** muestra quién hizo qué, cuándo, desde qué IP y con qué resultado:

- **Qué se registra:**
  - **Toda petición que modifica algo:** crear, borrar, encender, reinstalar, cambiar planes, ajustes, usuarios…
    También los intentos sin permiso o sin autenticar.
  - **Accesos:** inicios de sesión (correctos y fallidos, con el motivo), cierres de sesión, acceso directo
    desde WHMCS y apertura de la consola VNC.
  - **Acciones automáticas del sistema**, como la limitación o suspensión por tráfico.
- **Cómo se hizo:** cada entrada dice si fue con **sesión** o con qué **clave de API** («clave de API «WHMCS»»).
- **Nunca se guarda el cuerpo de las peticiones**, así que no quedan contraseñas ni claves.
- **Filtros** por usuario, acción, VM, IP, fechas y «solo fallidas», y **exportación CSV**. Las celdas que podrían
  ejecutarse como fórmula en una hoja de cálculo se neutralizan. Desde la ficha de una VM, «Historial de
  auditoría» abre su historial.
- **Integridad:** cada entrada guarda el hash de la anterior. **«Verificar integridad»** detecta entradas
  editadas o borradas directamente en la base de datos. Protege frente a manipulaciones puntuales; frente a
  alguien con control total del servidor del panel, exporta el CSV periódicamente a otro sitio.
- **Retención:** 365 días por defecto (**Ajustes → Registro de auditoría**; 0 = siempre).
- **Para cada usuario:** en **Mi cuenta** ve la actividad reciente de su cuenta (inicios de sesión con IP, 2FA,
  claves), para detectar accesos que no reconozca.

## ISOs y modo rescate

**ISOs.** En **Admin → ISOs** se añaden por URL, con SHA-256 opcional (recomendado):
- **Descarga:** cada nodo la descarga en `/var/lib/vmpanel/isos/`. «Descargar donde falte» la lleva a los nodos
  añadidos después.
- **Visibilidad:** las ISOs públicas las ven los clientes; las privadas, solo los administradores. Cada VM solo
  ofrece las ISOs que ya están en su nodo.
- **Montar:** en la ficha de la VM. La ISO se monta en caliente en un segundo lector de CD, que traen las VMs
  nuevas; en las antiguas se añade al reiniciar.
- **«Arrancar desde la ISO»:** reinicia la VM con la ISO como primer dispositivo de arranque. Después se instala
  o se trabaja por la **consola VNC**. Al expulsar la ISO, el siguiente arranque vuelve a ser desde el disco.

**Modo rescate.** Lo puede activar el propio cliente desde su VM:
1. **Configuración previa:** en **Ajustes → Modo rescate** elige una plantilla (por ejemplo Debian 12) y una
   **alternativa de otra distribución** (por ejemplo Ubuntu). Si la VM se creó con la misma plantilla que el
   rescate, se usa la alternativa. Dos discos de la misma imagen comparten el UUID del sistema de archivos y el
   rescate podría arrancar el disco del cliente.
2. **Al entrar:** la VM se apaga y arranca un sistema limpio, creado como capa sobre la plantilla (instantáneo,
   10 GB), con **la misma IP, una contraseña root nueva** y la clave SSH opcional.
3. **El disco del cliente** queda conectado **sin modificar** como `/dev/vdb`: `mount /dev/vdb1 /mnt`.
4. **Mientras dura:** se bloquean snapshots, backups (también los automáticos), reinstalación, cambio de plan,
   migración y montaje de ISOs. Encender, apagar y la consola siguen disponibles.
5. **«Salir del modo rescate»:** restaura la definición original, borra el sistema de rescate y arranca desde el
   disco del cliente.

## Agente de QEMU: cambios sin reinstalar

Las VMs nuevas instalan `qemu-guest-agent` en el primer arranque, mediante cloud-init. En Alma y Rocky también
se desbloquean las funciones que vienen bloqueadas de serie. Con él, el nodo puede actuar dentro de la VM
por un canal interno, sin red ni SSH:

- **Cambiar la contraseña de root**, desde la ficha de la VM. Lo puede hacer el propio cliente.
- **Aplicar cambios de red sin reinstalar** (IPv4, IPv6 o MAC virtual), con el botón «Aplicar ahora sin
  reinstalar» que aparece cuando hay un cambio pendiente:
  - **En la VM:** detecta si usa netplan (Ubuntu, Debian 13), NetworkManager (Alma, Rocky) o ifupdown (Debian 12),
    escribe la configuración equivalente a la de cloud-init y la aplica. Si falla, restaura la anterior.
  - **En el nodo:** actualiza el filtro anti-suplantación y, en modo enrutado, las rutas (quita las de las IPs
    antiguas) y los metadatos.
  - **Si cambia la MAC:** escribe la configuración dentro de la VM, la apaga ordenadamente, le cambia la MAC y la
    vuelve a encender.
  - **Cambiar entre modo bridge y enrutado** sigue requiriendo reinstalar.

**VMs creadas con versiones anteriores del panel:** no tienen el agente. Instálalo dentro de la VM:

```bash
apt install -y qemu-guest-agent && systemctl start qemu-guest-agent
```

En Alma o Rocky usa `dnf install -y qemu-guest-agent` y vacía `FILTER_RPC_ARGS` en `/etc/sysconfig/qemu-ga`.
La alternativa es reinstalar la VM. La ficha de la VM indica si el agente está activo.

**Seguridad:** el agente permite que el nodo ejecute órdenes como root dentro de la VM. Es lo mismo que hacen
Proxmox y Virtualizor, y quien controla el nodo ya controla la VM igualmente (su disco y su memoria).

## Contador de tráfico mensual

- **Cómo se mide.** Cada minuto el agente lee los contadores de la interfaz de red de cada VM en el host. Los acumula
  en `/var/lib/vmpanel/traffic.json`, así que los totales no se pierden aunque la VM se apague o el agente se
  reinicie. El panel recoge esos totales cada `VMPANEL_TRAFFIC_INTERVAL` segundos (5 minutos por defecto) y los guarda por día.
- **Qué se cuenta.** Por defecto, entrada + salida desde el punto de vista de la VM. Con `VMPANEL_TRAFFIC_COUNT=out`
  solo cuenta la salida.
- **Periodo (ciclo de facturación).** Cada servidor tiene su día de ciclo: el tráfico se cuenta desde ese día de
  un mes hasta el anterior del mes siguiente (UTC). Con el día 1 es el mes natural. Si un mes no tiene ese día, se
  usa el último del mes (un ciclo del día 31 empieza el 28/29 de febrero, el 30 de abril…).
  - En **Ajustes → Ciclo del tráfico** se elige el de los servidores nuevos: mes natural (día 1) o desde el día de
    alta de cada uno. Los que ya existen conservan el día 1 (como hasta ahora).
  - El módulo de WHMCS lo fija con la **fecha de vencimiento** del servicio, para que el tráfico se reinicie el mismo
    día que se factura. La API acepta `billing_day` al crear una VM.
  - El administrador lo cambia en la página del servidor (**Tráfico → Se reinicia → Cambiar**). El ciclo actual pasa a
    ser el del día nuevo; si el servidor tenía «sin límite este periodo», lo conserva.
  - El cliente ve las fechas de su periodo, cuándo se reinicia y el historial por periodos; los avisos por email
    indican hasta qué día dura la limitación.
- **Límite.** Es el campo `bandwidth_gb` del plan (0 = ilimitado). Al superarlo se aplica `overage_action`:
  - `throttle`: baja la velocidad a `throttle_mbps` en caliente y la mantiene aunque se reinstale.
  - `suspend`: apaga la VM y la marca como suspendida por tráfico.
  - `none`: solo informa.
- **Al empezar el ciclo nuevo**, o al poner a cero el tráfico, subir el límite del plan o marcar la VM como
  "sin límite este periodo", el panel devuelve la velocidad normal y reactiva las VMs suspendidas por tráfico.
  Si un administrador reactiva a mano una VM suspendida por tráfico, queda sin límite el resto de ese periodo.
- **Al actualizar desde una versión anterior:** `bandwidth_gb` era informativo y ahora se aplica, con
  `throttle` por defecto. Revisa tus planes.

## Gráficas de rendimiento

En la página de cada servidor, **Rendimiento** muestra CPU, memoria, disco (lectura/escritura) y red
(entrada/salida) de la última hora, 6 h, 24 h, 7 días, 30 días o el último año. Al pasar el ratón (o con las flechas
del teclado) se ven los valores de ese momento; en los periodos largos, también el pico. **Ver tabla** muestra la
media, el máximo y el último valor de cada métrica.

- Cada `VMPANEL_STATS_INTERVAL` segundos (60) el panel pide a cada nodo, en una sola llamada, los contadores de todas
  sus VMs encendidas y guarda la tasa desde la lectura anterior. Una VM apagada no tiene datos: la línea se corta.
- Como un RRD: los puntos de cada minuto se guardan `VMPANEL_STATS_RAW_HOURS` horas (48) y cada hora se resume
  (media y máximo) en una tabla que se conserva `VMPANEL_STATS_DAYS` días (400). Unas 1.440 filas por VM y día
  que se borran solas; con muchos servidores conviene PostgreSQL o subir el intervalo.
- **CPU** en % de los vCPU de la VM (100 % = todos al máximo). **Memoria** en uso vista desde dentro de la VM (driver
  de balloon, que traen todas las imágenes cloud; si no informa, la que ocupa en el nodo). Disco y red, en bytes/s
  y bit/s.

## Cola de tareas

Las operaciones largas (crear, reinstalar, snapshots, backups, restaurar, cambiar de plan, migrar, modo
rescate, descargar ISOs, aplicar red, eliminar) se guardan como tareas en la base de datos y las ejecutan
4 hilos del panel:

- **Reanudables**: si el panel se reinicia o se cae a mitad de una tarea, al arrancar la retoma donde
  iba en vez de darla por fallida. Las que lanzan un trabajo en el nodo (backups, restauraciones,
  migraciones…) guardan el id de ese trabajo y simplemente esperan a que termine: no se repite la copia
  ni se crea la VM dos veces. Una migración retoma el paso en el que estaba (reserva de IPs, apagado,
  copia, importación, limpieza). Tras 3 reanudaciones seguidas, la tarea se da por fallida.
- **Reintentos**: si el nodo no responde o está ocupado, la tarea queda «pendiente» y se reintenta a los
  30 s, 1, 2 y 5 minutos (`VMPANEL_TASK_RETRY_DELAYS`); si el nodo vuelve, se completa sola.
- **En orden**: las tareas de una misma VM se ejecutan de una en una y en el orden en que se pidieron;
  los backups automáticos van de uno en uno para no saturar los nodos.
- **Secretos protegidos**: la contraseña de root de una creación/reinstalación o del modo rescate se
  guarda cifrada con `VMPANEL_SECRET_KEY` y se borra en cuanto la tarea la usa. Si cambias esa clave
  con tareas pendientes, esas tareas fallan (no se pueden leer sus datos).

El resumen del administrador muestra cuántas tareas hay en curso o en cola, y cada VM su historial.

## Desarrollo sin KVM (modo simulado)

```bash
pip install -r panel/requirements.txt -r agent/requirements.txt
# Terminal 1: agente simulado
cd agent && VMAGENT_TOKEN=devtoken-1234567890abcdef VMAGENT_DRIVER=mock uvicorn vmagent.main:app --port 8443
# Terminal 2: panel
cd panel && VMPANEL_SECRET_KEY=dev VMPANEL_COOKIE_SECURE=false uvicorn app.main:app --port 8000
cd panel && python cli.py create-admin admin@test.com
```

Abre http://127.0.0.1:8000 y añade el nodo con la URL `http://127.0.0.1:8443` y el token `devtoken-1234567890abcdef`.
La documentación de la API está en `/api/docs`.

## Pruebas automáticas

```bash
pip install -r panel/requirements.txt -r agent/requirements.txt -r tests/requirements.txt
```

```bash
python -m pytest -q
```

Unas 50 pruebas en medio minuto, sin KVM ni servidores: el panel habla con el agente simulado dentro del mismo
proceso. Cubren la red que se genera para las VMs y los contenedores, los backups por bloques (con corrupción
incluida), el almacenamiento, los certificados de la migración en caliente, los ciclos de tráfico, las gráficas, el
rDNS, el 2FA y los flujos completos por la API (crear, snapshots, backups y descargas, cambio de plan, IPs
adicionales, ajustes, borrar). GitHub las ejecuta en cada cambio con Python 3.10 (Ubuntu 22.04) y 3.12 (Ubuntu 24.04).

## Variables de entorno

| Variable | Por defecto | Descripción |
|---|---|---|
| `VMPANEL_DATABASE_URL` | `sqlite:///./vmpanel.db` | También admite `postgresql://user:pass@host/db` |
| `VMPANEL_SECRET_KEY` | aleatoria | Firma las sesiones. **Fíjala**, o las sesiones se cerrarán al reiniciar |
| `VMPANEL_COOKIE_SECURE` | `true` | Pon `false` solo si sirves el panel por HTTP |
| `VMPANEL_AGENT_TLS_VERIFY` | `true` | Para nodos sin certificado guardado: `true`, `false` o la ruta a un CA bundle |
| `VMPANEL_NOVNC_DIR` | `/usr/share/novnc` | Ruta de noVNC (`apt install novnc`) |
| `VMPANEL_BACKUP_HOUR` | `3` | Hora local (0-23) de la ronda diaria de backups automáticos |
| `VMPANEL_BACKUP_SCHEDULER` | `true` | Pon `false` para desactivar los backups automáticos |
| `VMPANEL_TRAFFIC_INTERVAL` | `300` | Segundos entre lecturas del tráfico de los nodos (`0` lo desactiva) |
| `VMPANEL_TASK_RETRY_DELAYS` | `30,60,120,300` | Segundos de espera entre reintentos de una tarea cuando el nodo no responde (uno por reintento) |
| `VMPANEL_STATS_INTERVAL` | `60` | Segundos entre lecturas para las gráficas de rendimiento (`0` las desactiva) |
| `VMPANEL_STATS_RAW_HOURS` / `VMPANEL_STATS_DAYS` | `48` / `400` | Horas que se guardan los puntos por minuto / días que se guardan los resúmenes por hora |
| `VMPANEL_TRAFFIC_COUNT` | `both` | Qué cuenta para el límite: `both` (entrada + salida) u `out` (solo salida) |
| `VMAGENT_MOCK_SLOW` | `2` | Solo en modo simulado: segundos que tardan crear, backup y restaurar |
| `VMAGENT_EXPORT_KEEP_HOURS` | `24` | Horas que se conserva en el nodo un backup preparado para descargar |
| `VMAGENT_CHUNK_KB` | `4096` | Tamaño de bloque de los backups incrementales (no lo cambies con backups existentes: dejarían de compartir bloques) |
| `VMAGENT_LXC` / `VMAGENT_LXC_POOL` | `auto` / `default` | Contenedores con Incus/LXD si está instalado (`0` = no) y su pool (el instalador crea «vmpanel») |
| `VMAGENT_TOKEN` | — | Token compartido con el panel (obligatorio) |
| `VMAGENT_DRIVER` | `libvirt` | `libvirt` o `mock` |
| `VMAGENT_BRIDGE` | `br0` | Bridge por defecto |
| `VMAGENT_STORAGE_DIR` / `VMAGENT_TEMPLATE_DIR` | `/var/lib/vmpanel/{disks,templates}` | Discos de las VMs e imágenes base |
| `VMAGENT_STORAGE` | `file` | Discos de las VMs nuevas: `file` (qcow2), `lvm` o `zfs` |
| `VMAGENT_LVM_VG` / `VMAGENT_LVM_THINPOOL` | — | Grupo de volúmenes y thin pool (sin thin pool = LVM normal, sin snapshots) |
| `VMAGENT_ZFS_DATASET` | — | Dataset de ZFS donde se crean los zvols (p. ej. `tank/vmpanel`) |
| `VMAGENT_BACKUP_DIR` | `/var/lib/vmpanel/backups` | Destino de los backups (mejor en otro disco o en un NFS) |
| `VMAGENT_TRAFFIC_FILE` | `/var/lib/vmpanel/traffic.json` | Totales de tráfico acumulados por VM |
| `VMAGENT_TRAFFIC_INTERVAL` | `60` | Segundos entre lecturas de los contadores de red |
| `VMAGENT_ROUTED_UPLINK` | (ruta por defecto) | Interfaz de salida para el modo enrutado (proxy ARP) |
| `VMAGENT_ROUTED_INTERVAL` | `10` | Segundos entre reconciliaciones de la red enrutada |

## Limitaciones actuales y siguientes pasos

Esto es un MVP funcional. Comparado con Virtualizor todavía falta:

- [x] Cola de tareas persistente y reanudable (en la base de datos, sin Redis ni Celery).
- [x] Snapshots y backups (manuales y automáticos con rotación).
- [x] Backups remotos (S3 / SFTP).
- [x] Avisos por email.
- [x] Backups incrementales (deduplicados por bloques) y descarga de backups por el cliente.
- [x] Almacenamiento LVM (thin o normal) y ZFS, además de qcow2.
- [x] Contador de tráfico mensual con limitación o suspensión automática.
- [x] Ciclo de facturación por VM (el tráfico se reinicia el día de facturación de cada servidor).
- [x] MAC virtual por IP (Hetzner, OVH…).
- [x] Modo de red enrutado sin bridge (IPv4 e IPv6).
- [x] Aplicar cambios de IP o MAC sin reinstalar la VM, y cambiar la contraseña de root (agente de QEMU).
- [x] IPv6, IPs adicionales por VM y DNS inverso (rDNS) con PowerDNS.
- [x] Cambiar de plan (subir/bajar) y migración en frío entre nodos.
- [x] Migración en caliente (TLS entre nodos con certificados de la CA del panel, copia del disco incluida).
- [x] ISOs propias (biblioteca, montaje y arranque) y modo rescate.
- [x] 2FA (TOTP) y claves de API.
- [x] Módulo de WHMCS (crear, suspender, terminar, cambiar plan y contraseña, acceso directo, consumo).
- [x] Registro de auditoría (encadenado, filtros, CSV, actividad por usuario).
- [x] Gráficas históricas de CPU, memoria, disco y red (de 1 hora a 1 año).
- [x] Contenedores LXC (Incus) además de KVM.
