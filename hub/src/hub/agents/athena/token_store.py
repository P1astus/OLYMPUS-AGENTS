"""The Canvas token, renewable from the app.

The owner can paste a replacement personal Canvas token in
Athena's settings each month. The token is kept in a private file in the data
folder (mode 600), is never returned by the API, and wins over CANVAS_TOKEN in
hub/.env. Expiry is the date the owner picked, or 30 days after saving.
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from pathlib import Path

from hub.config import get_settings
from hub.core.db import utcnow
from hub.core.scheduler import FIXED_JOB_TZ

MAX_DAYS = 30
REMIND_DAYS = 3


def _path() -> Path:
    return get_settings().data_dir / "secrets" / "canvas_token.json"


def _stored() -> dict | None:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def current_token() -> str:
    stored = _stored()
    if stored and stored.get("token"):
        return stored["token"]
    return get_settings().canvas_token


def save_token(token: str, expires_on: date | None = None) -> dict:
    now = utcnow()
    today = now.astimezone(FIXED_JOB_TZ).date()
    expires = expires_on or today + timedelta(days=MAX_DAYS)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"token": token, "saved_at": now.isoformat(), "expires_on": expires.isoformat()}, handle)
    os.replace(tmp, path)
    return token_info()


def token_info(today: date | None = None) -> dict:
    """What the app may know about the token. Never includes the token."""
    today = today or utcnow().astimezone(FIXED_JOB_TZ).date()
    stored = _stored()
    if stored and stored.get("token"):
        expires = date.fromisoformat(stored["expires_on"])
        days_left = (expires - today).days
        return {
            "set": True, "source": "app", "saved_at": stored["saved_at"],
            "expires_on": expires.isoformat(), "days_left": days_left,
            "renew_soon": days_left <= REMIND_DAYS, "expired": days_left < 0,
        }
    if get_settings().canvas_token.strip():
        return {"set": True, "source": "env", "saved_at": None, "expires_on": None,
                "days_left": None, "renew_soon": False, "expired": False}
    return {"set": False, "source": None, "saved_at": None, "expires_on": None,
            "days_left": None, "renew_soon": False, "expired": False}

