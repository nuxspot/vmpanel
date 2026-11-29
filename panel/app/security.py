import base64
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from . import config
from .db import get_db
from .models import User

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


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = user_from_token(request.cookies.get(COOKIE), db)
    if not user:
        raise HTTPException(401, "no autenticado")
    return user


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "solo administradores")
    return user
