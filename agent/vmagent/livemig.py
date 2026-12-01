"""Migración en caliente: certificados TLS de libvirt/QEMU entre nodos.

El panel hace de autoridad de certificación (CA) privada: cada nodo genera su clave (nunca sale del nodo),
manda una petición de firma (CSR) y el panel le devuelve el certificado firmado. Con él:
  - libvirtd escucha en TLS (puerto 16514) y solo acepta clientes con un certificado de esta CA (los nodos);
  - QEMU cifra la copia de la memoria y del disco entre nodos (VIR_MIGRATE_TLS).
Se usan las rutas estándar (/etc/pki/...), que AppArmor ya permite leer a libvirtd y a QEMU. Si ya hay
certificados de libvirt que no son de VMPanel, no se tocan (se informa del conflicto).
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile

from .drivers.base import DriverError

ROOT = os.environ.get("VMAGENT_PKI_ROOT", "")  # prefijo para pruebas
MARK = "# vmpanel"
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def p(path: str) -> str:
    return ROOT + path


KEY = "/etc/vmpanel/pki/node.key"
CA_BUNDLE = "/etc/pki/CA/cacert.pem"
LIBVIRT = {"/etc/pki/libvirt/servercert.pem": "cert", "/etc/pki/libvirt/clientcert.pem": "cert",
           "/etc/pki/libvirt/private/serverkey.pem": "key", "/etc/pki/libvirt/private/clientkey.pem": "key"}
QEMU = {"/etc/pki/qemu/ca-cert.pem": "ca", "/etc/pki/qemu/server-cert.pem": "cert", "/etc/pki/qemu/client-cert.pem": "cert",
        "/etc/pki/qemu/server-key.pem": "key", "/etc/pki/qemu/client-key.pem": "key"}
OWNED = p("/etc/vmpanel/pki/installed")  # lista de archivos que escribió VMPanel (para no pisar los ajenos)


def _openssl(*args, input_=None) -> str:
    r = subprocess.run(["openssl", *args], input=input_, capture_output=True, text=True)
    if r.returncode != 0:
        raise DriverError(f"openssl {args[0]}: {r.stderr.strip()[-300:]}")
    return r.stdout


def _write(path: str, data: str, mode: int, group: str | None = None):
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.chmod(tmp, mode)
    if group and not ROOT:
        try:
            shutil.chown(tmp, group=group)
        except (LookupError, PermissionError):
            pass
    os.replace(tmp, path)


def csr(cn: str) -> str:
    """Petición de firma con la clave del nodo (se crea la primera vez: RSA 3072, la que libvirt acepta
    sin avisos para «key encipherment»)."""
    if not NAME_RE.match(cn):
        raise DriverError("nombre de certificado inválido")
    key = p(KEY)
    if not os.path.exists(key):
        os.makedirs(os.path.dirname(key), mode=0o700, exist_ok=True)
        _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", key + ".tmp")
        os.chmod(key + ".tmp", 0o600)
        os.replace(key + ".tmp", key)
    return _openssl("req", "-new", "-key", key, "-subj", f"/O=VMPanel/CN={cn}")


def _pubkey(cert_or_key: str, is_key: bool) -> str:
    if is_key:
        return _openssl("pkey", "-in", cert_or_key, "-pubout")
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:
        f.write(cert_or_key)
        f.flush()
        return _openssl("x509", "-in", f.name, "-noout", "-pubkey")


def _owned() -> set[str]:
    try:
        with open(OWNED) as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def fingerprint(pem: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:
        f.write(pem)
        f.flush()
        out = _openssl("x509", "-in", f.name, "-noout", "-fingerprint", "-sha256")
    return out.strip().split("=", 1)[1]


def install(ca_pem: str, cert_pem: str, peers: list[str]) -> dict:
    """Instala el certificado firmado por el panel y activa libvirt TLS. Idempotente."""
    key_path = p(KEY)
    if not os.path.exists(key_path):
        raise DriverError("este nodo no tiene clave: pide antes la CSR")
    if _pubkey(cert_pem, False) != _pubkey(key_path, True):
        raise DriverError("el certificado no corresponde a la clave de este nodo")
    with tempfile.TemporaryDirectory() as d:  # que el certificado lo haya firmado esa CA
        open(f"{d}/ca", "w").write(ca_pem)
        open(f"{d}/c", "w").write(cert_pem)
        _openssl("verify", "-CAfile", f"{d}/ca", "-purpose", "sslserver", f"{d}/c")
        _openssl("verify", "-CAfile", f"{d}/ca", "-purpose", "sslclient", f"{d}/c")
    key_pem = open(key_path).read()
    owned = _owned()
    conflicts = [f for f in (*LIBVIRT, *QEMU) if os.path.exists(p(f)) and p(f) not in owned]
    if conflicts:
        raise DriverError("ya hay certificados de libvirt/QEMU que no son de VMPanel: " + ", ".join(conflicts)
                          + ". Bórralos o configura la migración TLS a mano.")
    content = {"cert": cert_pem, "key": key_pem, "ca": ca_pem}
    for path, kind in LIBVIRT.items():
        _write(p(path), content[kind], 0o600 if kind == "key" else 0o644)
    for path, kind in QEMU.items():  # QEMU corre como libvirt-qemu:kvm y tiene que leer su clave
        _write(p(path), content[kind], 0o640 if kind == "key" else 0o644, group="kvm" if kind == "key" else None)
    # la CA se AÑADE al almacén de libvirt (si ya había otra, se conserva)
    bundle = p(CA_BUNDLE)
    current = open(bundle).read() if os.path.exists(bundle) else ""
    if ca_pem.strip() not in current:
        _write(bundle, (current.rstrip() + "\n" if current.strip() else "") + ca_pem.strip() + "\n", 0o644)
    _write(OWNED, "\n".join(sorted({p(f) for f in (*LIBVIRT, *QEMU)})) + "\n", 0o600)
    out = {"tls_socket": _enable_tls_socket(), "firewall": _firewall(peers)}
    out.update(status())
    return out


def _systemctl(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)


def _enable_tls_socket() -> str:
    """libvirtd con activación por sockets (Ubuntu 22.04+): basta con activar libvirtd-tls.socket.
    libvirtd se reinicia para que lea los certificados (las VMs encendidas no se ven afectadas)."""
    if ROOT:
        return "omitido (pruebas)"
    if _systemctl("cat", "libvirtd-tls.socket").returncode != 0:
        raise DriverError("este libvirt no tiene libvirtd-tls.socket: activa listen_tls a mano en libvirtd.conf")
    if _systemctl("is-active", "libvirtd-tls.socket").stdout.strip() != "active":
        _systemctl("stop", "libvirtd.service")
        r = _systemctl("enable", "--now", "libvirtd-tls.socket")
        if r.returncode != 0:
            _systemctl("start", "libvirtd.service")
            raise DriverError(f"no se pudo activar libvirtd-tls.socket: {r.stderr.strip()[-200:]}")
        _systemctl("start", "libvirtd.service")
        return "activado"
    _systemctl("restart", "libvirtd.service")  # certificados nuevos
    return "ya activo (libvirtd reiniciado)"


def _firewall(peers: list[str]) -> str:
    """Si ufw está activo: abre 16514 (libvirt TLS) y 49152-49215 (datos de QEMU) solo a los otros nodos."""
    if ROOT or not shutil.which("ufw"):
        return "sin ufw"
    if "Status: active" not in subprocess.run(["ufw", "status"], capture_output=True, text=True).stdout:
        return "ufw inactivo"
    for peer in peers:
        for port in ("16514", "49152:49215"):
            subprocess.run(["ufw", "allow", "from", peer, "to", "any", "port", port, "proto", "tcp",
                            "comment", "vmpanel migracion"], capture_output=True)
    return f"ufw: abierto a {len(peers)} nodo(s)"


def configured() -> bool:
    cert = p("/etc/pki/libvirt/servercert.pem")
    return os.path.exists(cert) and cert in _owned()


def status() -> dict:
    cert = p("/etc/pki/libvirt/servercert.pem")
    ok = os.path.exists(cert) and cert in _owned() and all(os.path.exists(p(f)) for f in QEMU)
    out = {"configured": ok}
    if ok:
        pem = open(cert).read()
        out["cert_fingerprint"] = fingerprint(pem)
        out["ca_fingerprint"] = fingerprint(open(p("/etc/pki/qemu/ca-cert.pem")).read())
        out["expires"] = _openssl("x509", "-noout", "-enddate", input_=pem).strip().split("=", 1)[1]
        san = _openssl("x509", "-noout", "-ext", "subjectAltName", input_=pem)
        out["addresses"] = re.findall(r"(?:IP Address|DNS):([^,\s]+)", san)
    return out


def host_for_uri(addr: str) -> str:
    """IPv6 entre corchetes en las URIs."""
    return f"[{addr}]" if ":" in addr and not addr.startswith("[") else addr


def ca_hash(ca_pem: str) -> str:
    return hashlib.sha256(ca_pem.strip().encode()).hexdigest()[:16]
