"""app.auth — shared login for the web UI.

A small, dependency-free signed-cookie session layer. Login is enabled when
both ``APP_USERNAME`` and ``APP_PASSWORD`` are configured; when either is
empty the app keeps its original LAN-only, no-auth behavior.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

from app.config import settings

COOKIE_NAME = "igcookbook_session"


def auth_enabled() -> bool:
    """True when a username and password are configured."""
    return bool(settings.APP_USERNAME.strip()) and bool(settings.APP_PASSWORD)


def _signing_key() -> bytes:
    material = (
        f"igcookbook.session.v1\0{settings.APP_USERNAME}\0{settings.APP_PASSWORD}"
    )
    return hashlib.sha256(material.encode("utf-8")).digest()


def verify_credentials(username: str, password: str) -> bool:
    """Constant-time comparison against the configured shared login."""
    if not auth_enabled():
        return False
    user_ok = hmac.compare_digest(
        username.encode("utf-8"), settings.APP_USERNAME.encode("utf-8")
    )
    pass_ok = hmac.compare_digest(
        password.encode("utf-8"), settings.APP_PASSWORD.encode("utf-8")
    )
    return user_ok and pass_ok


def session_ttl_seconds() -> int:
    days = settings.APP_SESSION_DAYS if settings.APP_SESSION_DAYS > 0 else 30
    return days * 86400


def create_session_token(username: str, ttl_seconds: int) -> str:
    expires = int(time.time()) + int(ttl_seconds)
    payload = f"{username}\n{expires}".encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_signing_key(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_session_token(token: str | None) -> str | None:
    """Return the username for a valid, unexpired session token else None."""
    if not token or not auth_enabled() or "." not in token:
        return None
    encoded, sig = token.rsplit(".", 1)
    expected = hmac.new(_signing_key(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        payload = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        username, expires_raw = payload.split("\n", 1)
        expires = int(expires_raw)
    except Exception:
        return None
    if expires < int(time.time()):
        return None
    if not hmac.compare_digest(
        username.encode("utf-8"), settings.APP_USERNAME.encode("utf-8")
    ):
        return None
    return username
