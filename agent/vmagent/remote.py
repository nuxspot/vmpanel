"""Destinos remotos de backups: S3 (y compatibles) y SFTP.

El agente no guarda credenciales: el panel las envía en cada petición (por TLS).
"""
import base64
import hashlib
import io
import os
import posixpath
import re
import stat
import threading
from typing import Optional

from pydantic import BaseModel, Field

from .drivers.base import DriverError

SAFE_PART = re.compile(r"^[A-Za-z0-9._/-]*$")


class StorageSpec(BaseModel):
    kind: str = Field(pattern=r"^(s3|sftp)$")
    # S3
    endpoint: Optional[str] = None        # vacío = AWS; p. ej. https://s3.eu-central-003.backblazeb2.com
    region: Optional[str] = None
    bucket: Optional[str] = None
    access_key: Optional[str] = None
    secret_key: Optional[str] = None
    path_style: bool = False              # MinIO y algunos compatibles lo necesitan
    # SFTP
    host: Optional[str] = None
    port: int = 22
    username: Optional[str] = None
    password: Optional[str] = None
    private_key: Optional[str] = None     # PEM / OpenSSH
    host_fingerprint: Optional[str] = None  # "SHA256:..." — si se indica, se exige
    # común
    prefix: str = ""                      # carpeta/prefijo dentro del bucket o ruta base en SFTP


def base_prefix(spec: StorageSpec) -> str:
    """Prefijo normalizado. En SFTP se respeta la ruta absoluta (/srv/backups); en S3 nunca hay '/' inicial."""
    raw = spec.prefix.strip()
    if not SAFE_PART.match(raw) or ".." in raw.split("/"):
        raise DriverError("prefijo/ruta remota inválida")
    base = raw.strip("/")
    if spec.kind == "sftp" and raw.startswith("/"):
        base = "/" + base
    return base


def remote_key(spec: StorageSpec, uuid: str, backup_id: int) -> str:
    return posixpath.join(base_prefix(spec), uuid, f"{int(backup_id)}.qcow2")


# ---------------- S3 ----------------
def _s3(spec: StorageSpec):
    import boto3
    from botocore.config import Config

    if not (spec.bucket and spec.access_key and spec.secret_key):
        raise DriverError("S3: faltan bucket o credenciales")
    cfg = Config(s3={"addressing_style": "path" if spec.path_style else "auto"},
                 retries={"max_attempts": 5, "mode": "standard"})
    return boto3.client("s3", endpoint_url=spec.endpoint or None, region_name=spec.region or "us-east-1",
                        aws_access_key_id=spec.access_key, aws_secret_access_key=spec.secret_key, config=cfg)


def _s3_call(fn, *a, **kw):
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return fn(*a, **kw)
    except (BotoCoreError, ClientError) as e:
        raise DriverError(f"S3: {e}") from e


# ---------------- SFTP ----------------
def _fingerprint(key) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


def _load_pkey(text: str):
    import paramiko

    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return cls.from_private_key(io.StringIO(text))
        except (paramiko.SSHException, ValueError):
            continue
    raise DriverError("SFTP: clave privada no válida (Ed25519, ECDSA o RSA sin contraseña)")


class _SFTP:
    def __init__(self, spec: StorageSpec):
        import paramiko

        if not (spec.host and spec.username and (spec.password or spec.private_key)):
            raise DriverError("SFTP: faltan host, usuario o credenciales")
        try:
            self.transport = paramiko.Transport((spec.host, spec.port))
            self.transport.start_client(timeout=20)
            self.fingerprint = _fingerprint(self.transport.get_remote_server_key())
            if spec.host_fingerprint and spec.host_fingerprint.strip() != self.fingerprint:
                raise DriverError(f"SFTP: la huella del servidor no coincide ({self.fingerprint}); "
                                  "posible suplantación")
            if spec.private_key:
                self.transport.auth_publickey(spec.username, _load_pkey(spec.private_key))
            else:
                self.transport.auth_password(spec.username, spec.password)
            self.sftp = paramiko.SFTPClient.from_transport(self.transport)
        except DriverError:
            self.close()
            raise
        except (paramiko.SSHException, OSError) as e:
            self.close()
            raise DriverError(f"SFTP: {e}") from e

    def makedirs(self, path):
        cur = "/" if path.startswith("/") else ""
        for part in [p for p in path.split("/") if p]:
            cur = posixpath.join(cur, part) if cur else part
            try:
                self.sftp.stat(cur)
            except OSError:
                self.sftp.mkdir(cur)

    def close(self):
        t = getattr(self, "transport", None)
        if t:
            t.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _sftp_op(spec, fn):
    with _SFTP(spec) as c:
        try:
            return fn(c)
        except OSError as e:
            raise DriverError(f"SFTP: {e}") from e


# ---------------- operaciones ----------------
def upload(spec: StorageSpec, local: str, key: str):
    if spec.kind == "s3":
        from boto3.s3.transfer import TransferConfig

        _s3_call(_s3(spec).upload_file, local, spec.bucket, key,
                 Config=TransferConfig(multipart_chunksize=64 * 1024**2, max_concurrency=4))
    else:
        def put(c):
            c.makedirs(posixpath.dirname(key))
            tmp = key + ".part"
            c.sftp.put(local, tmp, confirm=True)
            try:
                c.sftp.posix_rename(tmp, key)
            except OSError:
                c.sftp.rename(tmp, key)
        _sftp_op(spec, put)


def download(spec: StorageSpec, key: str, local: str):
    part = local + ".download"
    try:
        if spec.kind == "s3":
            _s3_call(_s3(spec).download_file, spec.bucket, key, part)
        else:
            _sftp_op(spec, lambda c: c.sftp.get(key, part))
        os.replace(part, local)
    finally:
        if os.path.exists(part):
            os.remove(part)


def delete(spec: StorageSpec, key: str):
    if spec.kind == "s3":
        _s3_call(_s3(spec).delete_object, Bucket=spec.bucket, Key=key)
    else:
        def rm(c):
            try:
                c.sftp.remove(key)
            except FileNotFoundError:
                pass
        _sftp_op(spec, rm)


class Session:
    """Una conexión reutilizable para muchas operaciones pequeñas (los bloques de los backups incrementales)."""

    def __init__(self, spec: StorageSpec):
        self.spec = spec
        self._lock = threading.Lock()
        self._dirs: set[str] = set()
        if spec.kind == "s3":
            self.s3, self.c, self.parallel = _s3(spec), None, 8
        else:
            self.s3, self.c, self.parallel = None, _SFTP(spec), 1  # paramiko: una operación cada vez

    def _sftp(self, fn):
        with self._lock:
            try:
                return fn(self.c.sftp)
            except OSError as e:
                raise DriverError(f"SFTP: {e}") from e

    def list_keys(self, prefix: str, recursive: bool = True) -> list[tuple[str, int]]:
        """[(clave, tamaño)] bajo prefix/. Si no existe, lista vacía."""
        prefix = prefix.rstrip("/") + "/"
        if self.s3:
            kw = {"Bucket": self.spec.bucket, "Prefix": prefix}
            if not recursive:
                kw["Delimiter"] = "/"
            out = []
            for page in _s3_call(lambda: list(self.s3.get_paginator("list_objects_v2").paginate(**kw))):
                out += [(o["Key"], o["Size"]) for o in page.get("Contents", [])]
            return out

        def walk(sftp):
            out, todo = [], [prefix.rstrip("/")]
            while todo:
                d = todo.pop()
                try:
                    entries = sftp.listdir_attr(d)
                except FileNotFoundError:
                    continue
                for e in entries:
                    p = posixpath.join(d, e.filename)
                    if stat.S_ISDIR(e.st_mode or 0):
                        if recursive:
                            todo.append(p)
                    elif not e.filename.endswith(".part"):
                        out.append((p, e.st_size or 0))
            return out
        return self._sftp(walk)

    def put_bytes(self, key: str, data: bytes):
        if self.s3:
            _s3_call(self.s3.put_object, Bucket=self.spec.bucket, Key=key, Body=data)
            return

        def put(sftp):
            d = posixpath.dirname(key)
            if d and d not in self._dirs:
                self.c.makedirs(d)
                self._dirs.add(d)
            tmp = key + ".part"
            with sftp.open(tmp, "wb") as f:
                f.set_pipelined(True)
                f.write(data)
            try:
                sftp.posix_rename(tmp, key)
            except OSError:
                sftp.rename(tmp, key)
        self._sftp(put)

    def get_bytes(self, key: str) -> bytes:
        if self.s3:
            return _s3_call(lambda: self.s3.get_object(Bucket=self.spec.bucket, Key=key)["Body"].read())

        def get(sftp):
            with sftp.open(key, "rb") as f:
                f.prefetch()
                return f.read()
        return self._sftp(get)

    def delete(self, key: str):
        self.delete_many([key])

    def delete_many(self, keys: list[str]):
        if self.s3:
            for i in range(0, len(keys), 1000):
                part = [{"Key": k} for k in keys[i:i + 1000]]
                r = _s3_call(self.s3.delete_objects, Bucket=self.spec.bucket, Delete={"Objects": part, "Quiet": True})
                if r.get("Errors"):
                    raise DriverError(f"S3: no se pudieron borrar {len(r['Errors'])} objetos")
            return

        def rm(sftp):
            for k in keys:
                try:
                    sftp.remove(k)
                except FileNotFoundError:
                    pass
        self._sftp(rm)

    def close(self):
        if self.c:
            self.c.close()


def test(spec: StorageSpec) -> dict:
    """Sube, comprueba y borra un objeto pequeño."""
    key = posixpath.join(base_prefix(spec), ".vmpanel-test")
    data = os.urandom(32)
    if spec.kind == "s3":
        s3 = _s3(spec)
        _s3_call(s3.put_object, Bucket=spec.bucket, Key=key, Body=data)
        got = _s3_call(s3.get_object, Bucket=spec.bucket, Key=key)["Body"].read()
        _s3_call(s3.delete_object, Bucket=spec.bucket, Key=key)
        if got != data:
            raise DriverError("S3: el contenido leído no coincide")
        return {"ok": True}

    def t(c):
        if posixpath.dirname(key):
            c.makedirs(posixpath.dirname(key))
        with c.sftp.open(key, "wb") as f:
            f.write(data)
        with c.sftp.open(key, "rb") as f:
            got = f.read()
        c.sftp.remove(key)
        if got != data:
            raise DriverError("SFTP: el contenido leído no coincide")
        return {"ok": True, "fingerprint": c.fingerprint}
    return _sftp_op(spec, t)
