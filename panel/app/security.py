import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from . import config
from .db import get_db
from sqlalchemy import select

from .models import ApiKey, User

COOKIE = "vmpanel_session"


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, h_b64 = stored.split("$")
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(h_b64)
    except ValueError:
        return False
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(h, expected)


def make_session(user: User) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=config.SESSION_HOURS)
    # pwd: fragmento del hash -> cambiar la contraseña invalida las sesiones existentes
    return jwt.encode({"sub": str(user.id), "exp": exp, "pwd": user.password_hash[-12:]},
                      config.SECRET_KEY, algorithm="HS256")


def user_from_token(token: str | None, db: Session) -> User | None:
    if not token:
        return None
    try:
        data = jwt.decode(token, config.SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    user = db.get(User, int(data["sub"]))
    if not user or user.password_hash[-12:] != data.get("pwd"):
        return None
    return user


# ---------------- claves de API ----------------
API_PREFIX = "vmp_"


def new_api_key() -> tuple[str, str, str]:
    """(clave completa, prefijo, hash). La clave completa solo se muestra una vez."""
    prefix = secrets.token_hex(6)
    key = f"{API_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return key, prefix, hashlib.sha256(key.encode()).hexdigest()


def _ip_allowed(ip: str, allowed: str) -> bool:
    if not allowed.strip():
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in allowed.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if addr in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


def user_from_api_key(request: Request, db: Session) -> User | None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    key = auth[7:].strip()
    parts = key.split("_")
    if not key.startswith(API_PREFIX) or len(parts) < 3:
        raise HTTPException(401, "clave de API inválida")
    k = db.scalar(select(ApiKey).where(ApiKey.prefix == parts[1]))
    if not k or not hmac.compare_digest(k.key_hash, hashlib.sha256(key.encode()).hexdigest()):
        raise HTTPException(401, "clave de API inválida")
    ip = request.client.host if request.client else ""
    if not _ip_allowed(ip, k.allowed_ips):
        raise HTTPException(403, f"clave de API no permitida desde {ip}")
    if k.read_only and request.method not in ("GET", "HEAD", "OPTIONS"):
        raise HTTPException(403, "clave de API de solo lectura")
    now = datetime.now(timezone.utc)
    last = k.last_used_at.replace(tzinfo=timezone.utc) if k.last_used_at and not k.last_used_at.tzinfo else k.last_used_at
    if not last or (now - last).total_seconds() > 60 or k.last_used_ip != ip:
        k.last_used_at, k.last_used_ip = now, ip
        db.commit()
    request.state.api_key_id = k.id
    request.state.api_key_name = k.name
    return k.user


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = user_from_token(request.cookies.get(COOKIE), db) or user_from_api_key(request, db)
    if not user:
        raise HTTPException(401, "no autenticado")
    request.state.user = user  # para el registro de auditoría
    return user


# ---------------- límite de intentos de inicio de sesión ----------------
class LoginLimiter:
    """Máximo de fallos por IP y por cuenta en una ventana de tiempo (memoria del proceso)."""

    def __init__(self, max_failures: int = 10, window: int = 900):
        self.max, self.window = max_failures, window
        self.failures: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def _recent(self, key: str) -> list[float]:
        cutoff = time.monotonic() - self.window
        lst = [t for t in self.failures.get(key, []) if t > cutoff]
        self.failures[key] = lst
        return lst

    def check(self, *keys: str):
        with self.lock:
            if any(len(self._recent(k)) >= self.max for k in keys):
                raise HTTPException(429, "demasiados intentos fallidos; espera unos minutos")

    def fail(self, *keys: str):
        with self.lock:
            for k in keys:
                self._recent(k).append(time.monotonic())

    def reset(self, *keys: str):
        with self.lock:
            for k in keys:
                self.failures.pop(k, None)


login_limiter = LoginLimiter()


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "solo administradores")
    return user
