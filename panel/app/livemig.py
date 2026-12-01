"""CA privada del panel para la migración en caliente (TLS entre los libvirt/QEMU de los nodos).

La clave de la CA se guarda cifrada con VMPANEL_SECRET_KEY. Cada nodo genera su propia clave y manda una CSR;
el panel la firma con el nombre y las direcciones que ÉL decide (no las que pida el nodo).
"""
import ipaddress
import os
import secrets
import subprocess
import tempfile
from urllib.parse import urlparse

from sqlalchemy import select

from . import agent_client
from .models import Node, Setting

CA_CERT, CA_KEY = "mig_ca_cert", "mig_ca_key"


class PkiError(Exception):
    pass


def _openssl(*args, cwd=None) -> str:
    r = subprocess.run(["openssl", *args], capture_output=True, text=True, cwd=cwd)
    if r.returncode != 0:
        raise PkiError(f"openssl {args[0]}: {r.stderr.strip()[-300:]}")
    return r.stdout


def _get(db, key):
    row = db.get(Setting, key)
    return row.value if row else ""


def _set(db, key, value):
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def ensure_ca(db) -> tuple[str, str]:
    """(cert_pem, key_pem) de la CA; se crea la primera vez (10 años)."""
    from .tasks import seal, unseal
    cert, sealed = _get(db, CA_CERT), _get(db, CA_KEY)
    if cert and sealed:
        return cert, unseal(sealed)["key"]
    with tempfile.TemporaryDirectory() as d:
        _openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "3650", "-sha256",
                 "-subj", "/O=VMPanel/CN=VMPanel migracion CA", "-keyout", f"{d}/ca.key", "-out", f"{d}/ca.pem",
                 "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        cert, key = open(f"{d}/ca.pem").read(), open(f"{d}/ca.key").read()
    _set(db, CA_CERT, cert)
    _set(db, CA_KEY, seal({"key": key}))
    db.commit()
    return cert, key


def node_cn(node: Node) -> str:
    return f"vmpanel-node-{node.id}"


def node_address(node: Node) -> str:
    """Dirección por la que los demás nodos llegan a este para migrar (la de migración o la de su API)."""
    return node.migration_address or urlparse(node.api_url).hostname or ""


def sign(db, csr_pem: str, cn: str, addresses: list[str]) -> str:
    ca_cert, ca_key = ensure_ca(db)
    sans = []
    for a in dict.fromkeys(x for x in addresses if x):
        try:
            sans.append(f"IP:{ipaddress.ip_address(a)}")
        except ValueError:
            sans.append(f"DNS:{a}")
    if not sans:
        raise PkiError("el nodo no tiene dirección para el certificado")
    with tempfile.TemporaryDirectory() as d:
        os.chmod(d, 0o700)
        for name, data in (("ca.pem", ca_cert), ("ca.key", ca_key), ("req.csr", csr_pem)):
            with open(f"{d}/{name}", "w") as f:
                f.write(data)
        _openssl("req", "-in", f"{d}/req.csr", "-noout", "-verify")
        subject = _openssl("req", "-in", f"{d}/req.csr", "-noout", "-subject", "-nameopt", "RFC2253").strip()
        if subject.split("=", 1)[1] != f"CN={cn},O=VMPanel":
            raise PkiError(f"la CSR del nodo no es la esperada ({subject})")
        with open(f"{d}/ext.cnf", "w") as f:
            f.write("[v3]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                    f"extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName={','.join(sans)}\n")
        _openssl("x509", "-req", "-in", "req.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-days", "1825", "-sha256",
                 "-set_serial", "0x" + secrets.token_hex(16), "-extfile", "ext.cnf", "-extensions", "v3",
                 "-out", "node.pem", cwd=d)
        return open(f"{d}/node.pem").read()


def provision(db, node: Node) -> dict:
    """Pide la CSR al nodo, la firma y le instala el certificado (abre el firewall a los demás nodos)."""
    ca_cert, _ = ensure_ca(db)
    cn = node_cn(node)
    csr = agent_client.call(node, "POST", "/migration/csr", {"cn": cn}, timeout=60)["csr"]
    cert = sign(db, csr, cn, [node_address(node), urlparse(node.api_url).hostname])
    peers = [node_address(n) for n in db.scalars(select(Node).where(Node.id != node.id)) if node_address(n)]
    return agent_client.call(node, "POST", "/migration/install", {"ca": ca_cert, "cert": cert, "peers": peers},
                             timeout=120)


def ready(db, node: Node) -> bool:
    """¿Tiene el nodo un certificado de la CA actual?"""
    ca_cert = _get(db, CA_CERT)
    if not ca_cert:
        return False
    try:
        st = agent_client.call(node, "GET", "/migration/status", timeout=15)
    except agent_client.AgentError:
        return False
    return (bool(st.get("configured")) and st.get("ca_fingerprint") == _fingerprint(ca_cert)
            and node_address(node) in (st.get("addresses") or []))  # si cambió su dirección, certificado nuevo


def _fingerprint(pem: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:
        f.write(pem)
        f.flush()
        return _openssl("x509", "-in", f.name, "-noout", "-fingerprint", "-sha256").strip().split("=", 1)[1]
