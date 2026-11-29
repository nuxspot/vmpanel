import os
import secrets

DATABASE_URL = os.environ.get("VMPANEL_DATABASE_URL", "sqlite:///./vmpanel.db")
SECRET_KEY = os.environ.get("VMPANEL_SECRET_KEY") or secrets.token_hex(32)
SESSION_HOURS = int(os.environ.get("VMPANEL_SESSION_HOURS", "12"))
# Verificación TLS hacia los agentes: "true", "false" o ruta a un CA bundle
AGENT_TLS_VERIFY = os.environ.get("VMPANEL_AGENT_TLS_VERIFY", "true")
COOKIE_SECURE = os.environ.get("VMPANEL_COOKIE_SECURE", "true").lower() == "true"


def tls_verify():
    v = AGENT_TLS_VERIFY.lower()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no"):
        return False
    return AGENT_TLS_VERIFY
