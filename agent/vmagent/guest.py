"""Cliente del agente de QEMU (qemu-guest-agent) que corre dentro de la VM.

Permite al nodo actuar dentro de la VM sin red ni SSH (por el canal virtio-serial
org.qemu.guest_agent.0 que ya tienen todas las VMs): comprobar si responde, cambiar la
contraseña de root y ejecutar scripts (p. ej. reconfigurar la red sin reinstalar).
"""
import base64
import json
import time

from .drivers.base import DriverError


def _cmd(dom, execute: str, arguments: dict | None = None, timeout: int = 10):
    import libvirt
    import libvirt_qemu  # python3-libvirt

    payload = {"execute": execute}
    if arguments:
        payload["arguments"] = arguments
    try:
        out = libvirt_qemu.qemuAgentCommand(dom, json.dumps(payload), timeout, 0)
    except libvirt.libvirtError as e:
        raise DriverError(f"agente de QEMU: {e.get_error_message() if hasattr(e, 'get_error_message') else e}")
    return json.loads(out).get("return")


def ping(dom) -> bool:
    if not dom.isActive():
        return False
    try:
        _cmd(dom, "guest-ping", timeout=3)
        return True
    except DriverError:
        return False


def info(dom) -> dict:
    """{"available": bool, "os": "Ubuntu 24.04.1 LTS", "hostname": ...}"""
    if not ping(dom):
        return {"available": False}
    out = {"available": True}
    try:
        osinfo = _cmd(dom, "guest-get-osinfo") or {}
        out["os"] = osinfo.get("pretty-name") or osinfo.get("name")
    except DriverError:
        pass
    try:
        out["hostname"] = (_cmd(dom, "guest-get-host-name") or {}).get("host-name")
    except DriverError:
        pass
    return out


def require(dom):
    if not dom.isActive():
        raise DriverError("la VM está apagada")
    if not ping(dom):
        raise DriverError("la VM no tiene el agente de QEMU activo (qemu-guest-agent). "
                          "Las VMs creadas con esta versión del panel lo traen; en las antiguas, "
                          "instálalo dentro de la VM o reinstálala.")


def set_password(dom, user: str, password: str):
    require(dom)
    _cmd(dom, "guest-set-user-password", {
        "username": user, "password": base64.b64encode(password.encode()).decode(), "crypted": False})


def run_script(dom, script: str, timeout: int = 120) -> tuple[int, str, str]:
    """Ejecuta un script con /bin/sh dentro de la VM. Devuelve (código, stdout, stderr)."""
    require(dom)
    r = _cmd(dom, "guest-exec", {
        "path": "/bin/sh", "arg": ["-s"], "capture-output": True,
        "input-data": base64.b64encode(script.encode()).decode()})
    pid = r["pid"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _cmd(dom, "guest-exec-status", {"pid": pid})
        if st.get("exited"):
            dec = lambda k: base64.b64decode(st.get(k, "")).decode(errors="replace")  # noqa: E731
            return st.get("exitcode", -1), dec("out-data"), dec("err-data")
        time.sleep(0.5)
    raise DriverError("el script dentro de la VM no terminó a tiempo")
