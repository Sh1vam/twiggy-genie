"""Forgot password: a one-time code emailed to the account owner. Stored hashed, 15 minutes, 5 tries, one a minute."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ServiceError
from ..models import ApiToken, PasswordReset, User, utcnow
from ..security import hash_password

log = logging.getLogger("twiggy.reset")
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _hash(user_id: str, code: str) -> str:
    return hashlib.sha256(f"{user_id}:{code.strip().upper()}".encode()).hexdigest()


def _send(to: str, code: str) -> None:
    if not settings.smtp_host:   # local development only; see request_code
        log.warning("SMTP_HOST is not set. Password reset code for %s: %s", to, code)
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = "Your Twiggy Genie reset code", settings.smtp_from, to
    msg.set_content(f"Your password reset code is {code}. It expires in 15 minutes.\nIf you did not ask for it, ignore this email.")
    ctx = ssl.create_default_context()
    if settings.smtp_port == 465:
        server = smtplib.SMTP_SSL(settings.smtp_host, 465, timeout=10, context=ctx)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
    with server as s:
        if settings.smtp_port != 465:
            s.starttls(context=ctx)
        if settings.smtp_user:
            s.login(settings.smtp_user, settings.smtp_password)
        s.send_message(msg)


def request_code(db: Session, email: str) -> None:
    """Silent for unknown emails, so the endpoint does not say who has an account."""
    if settings.on_vercel and not settings.smtp_host:
        raise ServiceError("RESET_UNAVAILABLE", "Password reset email is not set up on this deployment yet.", status=503)
    u = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not u or not u.password_hash or u.email.endswith("@demo.twiggy.app"):   # public demo logins stay as listed
        return
    row, now = db.get(PasswordReset, u.id), utcnow()
    if row and now - row.sent_at < timedelta(seconds=60):
        return
    if row is None:
        row = PasswordReset(user_id=u.id)
        db.add(row)
    code = "".join(secrets.choice(ALPHABET) for _ in range(8))
    row.code_hash, row.attempts, row.sent_at, row.expires_at = _hash(u.id, code), 0, now, now + timedelta(minutes=15)
    db.commit()
    try:
        _send(u.email, code)
    except Exception:
        log.exception("could not send the password reset email")


def reset(db: Session, email: str, code: str, password: str) -> User:
    bad = ServiceError("RESET_INVALID", "That code is wrong or has expired. Request a new one.")
    u = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not u:
        raise bad
    # count the try atomically first, so parallel guesses cannot get past the limit
    counted = db.execute(update(PasswordReset).where(PasswordReset.user_id == u.id, PasswordReset.attempts < 5,
                                                     PasswordReset.expires_at > utcnow()).values(attempts=PasswordReset.attempts + 1))
    db.commit()
    row = db.get(PasswordReset, u.id, populate_existing=True) if counted.rowcount == 1 else None
    if row is None or not hmac.compare_digest(row.code_hash, _hash(u.id, code)):
        raise bad
    u.password_hash = hash_password(password)
    db.execute(update(ApiToken).where(ApiToken.user_id == u.id, ApiToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    db.delete(row)
    db.commit()
    return u
