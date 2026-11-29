"""Utilidades de línea de comandos.

    python cli.py create-admin admin@ejemplo.com
"""
import getpass
import sys

from sqlalchemy import select

from app.db import Base, SessionLocal, engine
from app.models import User
from app.security import hash_password


def create_admin(email: str):
    Base.metadata.create_all(engine)
    pw = getpass.getpass("Contraseña: ")
    if len(pw) < 8 or pw != getpass.getpass("Repetir: "):
        sys.exit("Las contraseñas no coinciden o tienen menos de 8 caracteres")
    db = SessionLocal()
    u = db.scalar(select(User).where(User.email == email.lower()))
    if u:
        u.password_hash, u.is_admin = hash_password(pw), True
    else:
        db.add(User(email=email.lower(), password_hash=hash_password(pw), is_admin=True, max_vms=1000))
    db.commit()
    print(f"Administrador {email} listo")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "create-admin":
        create_admin(sys.argv[2])
    else:
        print(__doc__)
