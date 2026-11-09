"""Health of the large-file relay login (USER_SESSION).

Telegram can revoke the relay session at any time (AUTH_KEY_UNREGISTERED). That must not take the
whole bot down: ``bot/main.py`` records the failed login here and keeps running, the ingest handler
rejects files over 20 MB, the dashboard shows a warning, and the owner gets a Telegram message.
"""
from __future__ import annotations

from typing import Optional

from bot.config import settings
from bot.fmt import esc

_login_error: Optional[str] = None


def mark_failed(reason: str) -> None:
    global _login_error
    _login_error = reason


def mark_ok() -> None:
    global _login_error
    _login_error = None


def login_error() -> Optional[str]:
    """Why the relay login failed at startup, or None if it worked (or no relay is configured)."""
    return _login_error


def available() -> bool:
    return bool(settings.user_session) and _login_error is None


def owner_alert_text(reason: str) -> str:
    return (
        "⚠️ <b>Relay session login failed</b>\n\n"
        f"Telegram rejected the relay account's session (USER_SESSION): <code>{esc(reason)}</code>\n\n"
        "The bot and the panel keep running, but <b>videos over 20 MB are rejected</b> until the session "
        "is regenerated. On the server run <code>sudo tgyt relay</code> and let it restart the service."
    )
