# Módulo de WHMCS para VMPanel

Vende VPS de VMPanel desde WHMCS de forma automática: al pagar se crea la VM, y la suspensión, la reactivación,
la terminación, el cambio de plan y el cambio de contraseña se aplican solos.

## Instalación

1. Copia la carpeta del módulo a tu WHMCS:

   ```bash
   cp -r whmcs/modules/servers/vmpanel /ruta/a/whmcs/modules/servers/
   ```

2. En el **panel**, entra con un **administrador** y crea una clave en **Mi cuenta → Claves de API**:
   - Nombre: `WHMCS`.
   - IPs permitidas: la IP de tu servidor de WHMCS (recomendado).

3. En **WHMCS → Configuración → Servidores → Añadir servidor**:
   - **Módulo:** VMPanel (KVM).
   - **Nombre de host:** el dominio del panel (por ejemplo `panel.tudominio.com`). Marca **Seguro (SSL)**.
   - **Hash de acceso:** la clave de API (`vmp_…`).
   - Pulsa **Probar conexión**. Si la clave no es de un administrador, lo dirá.

4. **Producto → Configuración del módulo:** elige el **plan**, el **sistema operativo por defecto**, el **nodo**
   (o «Automático») y si se asigna **IPv6**. Los desplegables se cargan desde el panel.

### Opcional

- **Que el cliente elija el sistema operativo:** crea una opción configurable llamada exactamente
  **`Sistema operativo`**, con valores `ID|Nombre`. El ID es el de la plantilla en el panel (columna de
  Plantillas de SO); por ejemplo `1|Ubuntu 24.04` y `2|Debian 12`.
- **Clave SSH del cliente al crear la VM:** campo personalizado del producto llamado **`SSH key`**.

## Qué hace cada acción

| WHMCS | En el panel |
|---|---|
| Crear | Crea el usuario del panel con el email del cliente (si no existe) y la VM con el plan, el SO y la contraseña del servicio. Guarda el ID de la VM (campo `VM ID`, que se crea solo), la IPv4 como IP dedicada y la IPv6 como IP asignada. |
| Suspender / Reactivar | Suspende (apaga) / reactiva y enciende la VM. |
| Terminar | Borra la VM con su disco y sus backups. |
| Cambiar paquete | Cambia al plan del nuevo producto (subir o bajar; el disco nunca se reduce). |
| Cambiar contraseña | Cambia la contraseña de root dentro de la VM (necesita el agente de QEMU). |
| Encender / Reiniciar / Apagar | Botones en el área de cliente y en la ficha del servicio. |
| Abrir en el panel | Inicia sesión en el panel como el cliente con un enlace de un solo uso (2 minutos): consola VNC, reinstalación, snapshots, backups, ISOs y modo rescate. |
| Actualización de uso (tarea diaria) | Copia a WHMCS el tráfico del periodo actual y los límites de tráfico y disco. |

**Detalles importantes:**
- **IPs adicionales:** crea una opción configurable llamada «IPs adicionales» (cantidad) y la VM se creará con esas
  IPv4 extra (sin ella, las del plan). Todas las IPs que no son la principal aparecen en «IPs asignadas».
- **Ciclo del tráfico = ciclo de facturación.** Al crear la VM, el módulo envía el día de la fecha de vencimiento
  del servicio: el contador de tráfico se reinicia ese día cada mes. Si cambias la fecha de vencimiento en WHMCS,
  cambia también el día en la página del servidor en el panel.
- **Crear dos veces no duplica la VM.** Cada VM lleva el identificador `whmcs-<id del servicio>`, así que si
  WHMCS reintenta la creación, el panel devuelve la VM existente.
- **Clientes que son administradores del panel:** su email no se usa para VMs de clientes (el módulo se niega).
  Y el acceso directo nunca se genera para administradores.
- **Log de módulos de WHMCS:** las contraseñas y la clave de API no aparecen nunca.
- **Si el servicio no tiene dominio**, el hostname de la VM será `vps<id del servicio>`.
