"""Avisos por email: ajustes SMTP (en la base de datos), cola con anti-duplicados y envío en segundo plano."""
import logging
import smtplib
import ssl
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from html import escape

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .db import SessionLocal
from .models import EmailOutbox, Setting, User

log = logging.getLogger("vmpanel.notify")

DEFAULTS = {
    "smtp_host": "", "smtp_port": "587", "smtp_security": "starttls",  # starttls | ssl | none
    "smtp_user": "", "smtp_password": "", "mail_from": "", "mail_from_name": "VMPanel",
    "panel_url": "",          # https://panel.ejemplo.com (para los enlaces de los emails)
    "admin_emails": "",       # separados por coma; vacío = todos los administradores
    "notify_traffic_80": "true", "notify_traffic_100": "true",
    "notify_backup_failed": "true", "notify_node_offline": "true",
    # modo rescate: plantilla (id) y alternativa para VMs creadas con esa misma plantilla
    "rescue_template": "", "rescue_template_alt": "",
    "audit_days": "365",
    # backups: incremental (bloques deduplicados) | full (un qcow2 comprimido por backup)
    "backup_format": "incremental", "backup_download": "true",
    # ciclo del tráfico de las VMs nuevas: calendar (mes natural, día 1) | creation (desde el día de alta)
    "billing_cycle": "calendar",
    # DNS inverso: PowerDNS (API) o ninguno (se guarda y se exporta en CSV)
    "rdns_provider": "", "pdns_url": "", "pdns_api_key": "", "pdns_server": "localhost",
    "rdns_default": "hostname",          # PTR de las IPs nuevas = nombre de la VM ("" = ninguno)
    "rdns_client_edit": "true", "rdns_require_forward": "false",  # días que se conserva el registro de auditoría (0 = siempre)
}
SECRET_KEYS = {"smtp_password", "pdns_api_key"}
EVENTS = {
    "traffic_80": "Tráfico al 80 %",
    "traffic_100": "Tráfico superado",
    "backup_failed": "Backup fallido",
    "node_offline": "Nodo caído / recuperado",
}
MAX_ATTEMPTS = 3


# ---------------- ajustes ----------------
def get_settings(db) -> dict:
    out = dict(DEFAULTS)
    out.update({s.key: s.value for s in db.scalars(select(Setting))})
    return out


def save_settings(db, values: dict):
    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        if k in SECRET_KEYS and not v:
            continue  # vacío = conservar el secreto guardado
        row = db.get(Setting, k)
        if row is None:
            db.add(Setting(key=k, value=str(v)))
        else:
            row.value = str(v)
    db.commit()


def public_settings(db) -> dict:
    s = get_settings(db)
    for k in SECRET_KEYS:
        s["has_" + k] = bool(s[k])
        s[k] = ""
    return s


def enabled(settings: dict, event: str) -> bool:
    return bool(settings["smtp_host"]) and settings.get("notify_" + event, "true") == "true"


# ---------------- cola ----------------
def _wrap_html(settings, title: str, text: str, link: str | None) -> str:
    paras = "".join(f"<p style='margin:0 0 12px'>{escape(p).replace(chr(10), '<br>')}</p>"
                    for p in text.strip().split("\n\n"))
    button = ""
    if link:
        button = (f"<p style='margin:20px 0'><a href='{escape(link)}' style='background:#2f6fed;color:#fff;"
                  f"padding:10px 16px;border-radius:7px;text-decoration:none;display:inline-block'>Abrir en el panel</a></p>")
    name = escape(settings.get("mail_from_name") or "VMPanel")
    return (f"<div style='font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f4f6fa;padding:24px'>"
            f"<div style='max-width:560px;margin:auto;background:#fff;border:1px solid #e1e5ee;border-radius:10px;padding:24px;color:#1d2433'>"
            f"<div style='font-weight:700;font-size:15px;margin-bottom:16px'>{name}</div>"
            f"<h2 style='font-size:18px;margin:0 0 14px'>{escape(title)}</h2>{paras}{button}"
            f"<p style='color:#6b7489;font-size:12px;margin-top:24px'>Aviso automático. Puedes desactivar los avisos en «Mi cuenta».</p>"
            f"</div></div>")


def queue(db, to: str, subject: str, text: str, event: str = "", dedup_key: str | None = None,
          path: str | None = None) -> bool:
    """Encola un email. Devuelve False si ya se había encolado (dedup_key repetida)."""
    settings = get_settings(db)
    if dedup_key and db.scalar(select(EmailOutbox.id).where(EmailOutbox.dedup_key == dedup_key)):
        return False
    link = settings["panel_url"].rstrip("/") + path if (path and settings["panel_url"]) else None
    body = text + (f"\n\n{link}" if link else "")
    db.add(EmailOutbox(to_addr=to, subject=subject, body_text=body, body_html=_wrap_html(settings, subject, text, link),
                       event=event, dedup_key=dedup_key))
    try:
        db.commit()
    except IntegrityError:  # carrera con otro hilo: ya estaba
        db.rollback()
        return False
    _wake.set()
    return True


def notify_user(db, user: User, event: str, subject: str, text: str, dedup: str | None = None,
                path: str | None = None, cc_admins: bool = False):
    settings = get_settings(db)
    if not enabled(settings, event):
        return
    if user.notify_email:
        queue(db, user.email, subject, text, event, f"{event}:{dedup}:u{user.id}" if dedup else None, path)
    if cc_admins:
        notify_admins(db, event, subject, text, dedup, path)


def admin_recipients(db, settings) -> list[str]:
    configured = [e.strip() for e in settings["admin_emails"].split(",") if e.strip()]
    return configured or [u.email for u in db.scalars(select(User).where(User.is_admin))]


def notify_admins(db, event: str, subject: str, text: str, dedup: str | None = None, path: str | None = None):
    settings = get_settings(db)
    if not enabled(settings, event):
        return
    for to in admin_recipients(db, settings):
        queue(db, to, subject, text, event, f"{event}:{dedup}:{to}" if dedup else None, path)


# ---------------- envío ----------------
def _send(settings: dict, to: str, subject: str, text: str, html: str = ""):
    if not settings["smtp_host"]:
        raise RuntimeError("SMTP no configurado")
    sender = settings["mail_from"] or settings["smtp_user"]
    if not sender:
        raise RuntimeError("falta el remitente (mail_from)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((settings["mail_from_name"] or "VMPanel", sender))
    msg["To"] = to
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    host, port, sec = settings["smtp_host"], int(settings["smtp_port"] or 0), settings["smtp_security"]
    ctx = ssl.create_default_context()
    if sec == "ssl":
        server = smtplib.SMTP_SSL(host, port or 465, context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(host, port or 587, timeout=30)
    with server:
        if sec == "starttls":
            server.starttls(context=ctx)
        if settings["smtp_user"]:
            server.login(settings["smtp_user"], settings["smtp_password"])
        server.send_message(msg)


def send_test(db, to: str):
    settings = get_settings(db)
    text = "Si recibes este mensaje, la configuración SMTP de VMPanel funciona correctamente."
    _send(settings, to, "Prueba de email de VMPanel", text, _wrap_html(settings, "Prueba de email", text, None))


def process_outbox():
    db = SessionLocal()
    try:
        settings = get_settings(db)
        if not settings["smtp_host"]:
            return
        pending = list(db.scalars(select(EmailOutbox).where(EmailOutbox.status == "pending")
                                  .order_by(EmailOutbox.id).limit(50)))
        for m in pending:
            m.attempts += 1
            try:
                _send(settings, m.to_addr, m.subject, m.body_text, m.body_html)
                m.status, m.error, m.sent_at = "sent", "", datetime.now(timezone.utc)
            except Exception as e:  # noqa: BLE001 - cualquier fallo SMTP se reintenta
                m.error = str(e)[:500]
                if m.attempts >= MAX_ATTEMPTS:
                    m.status = "failed"
                log.warning("email %s a %s: %s", m.id, m.to_addr, e)
            db.commit()
    finally:
        db.close()


_wake = threading.Event()


def loop(interval: int = 30):
    while True:
        try:
            process_outbox()
        except Exception:  # noqa: BLE001
            log.exception("error enviando emails")
        _wake.wait(interval)
        _wake.clear()
        time.sleep(1)  # agrupa ráfagas de avisos


def start():
    threading.Thread(target=loop, daemon=True, name="emails").start()
