"""LinkedIn's OFFICIAL API: OAuth (OpenID Connect) + publishing posts.

Products needed on the LinkedIn developer app: "Sign In with LinkedIn using
OpenID Connect" and "Share on LinkedIn". Scopes: openid profile w_member_social.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx

from hub.config import get_settings

LINKEDIN_VERSION = "202611"  # YYYYMM, bump when LinkedIn sunsets the version
AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
POSTS_URL = "https://api.linkedin.com/rest/posts"
SCOPES = "openid profile w_member_social"
CALLBACK_PATH = "/api/linkedin/oauth/callback"

_RESERVED = set("\\|{}@[]()<>#*_~")
_HASHTAG = re.compile(r"(?<![\w#\\])#([^\W_]+)")


class LinkedInError(Exception):
    pass


class LinkedInAuthError(LinkedInError):
    """Token missing/expired: the owner must reconnect LinkedIn in Settings."""


class LinkedInRateLimitError(LinkedInError):
    pass


def _escape(text: str) -> str:
    return "".join("\\" + c if c in _RESERVED else c for c in text)


def escape_little_text(text: str) -> str:
    """Escape LinkedIn 'little text' reserved chars; turn #tag into hashtag templates."""
    out: list[str] = []
    pos = 0
    for m in _HASHTAG.finditer(text):
        out.append(_escape(text[pos : m.start()]))
        out.append("{hashtag|\\#|%s}" % m.group(1))
        pos = m.end()
    out.append(_escape(text[pos:]))
    return "".join(out)


class LinkedInAPI:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        token_path: Path | None = None,
    ) -> None:
        self._client = client
        self._token_path = token_path

    # ---- helpers --------------------------------------------------------
    @property
    def token_path(self) -> Path:
        return self._token_path or (get_settings().data_dir / "linkedin_token.json")

    @property
    def redirect_uri(self) -> str:
        base_url = get_settings().public_base_url or "http://localhost:8000"
        return base_url.rstrip("/") + CALLBACK_PATH

    def _load(self) -> dict | None:
        try:
            return json.loads(self.token_path.read_text())
        except (OSError, ValueError):
            return None

    def _save(self, data: dict) -> None:
        path = self.token_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
        os.chmod(path, 0o600)

    async def _request(self, method: str, url: str, **kw) -> httpx.Response:
        if self._client is not None:
            return await self._client.request(method, url, **kw)
        async with httpx.AsyncClient(timeout=30) as c:
            return await c.request(method, url, **kw)

    # ---- OAuth ----------------------------------------------------------
    def authorize_url(self, state: str) -> str:
        s = get_settings()
        q = urlencode(
            {
                "response_type": "code",
                "client_id": s.linkedin_client_id,
                "redirect_uri": self.redirect_uri,
                "state": state,
                "scope": SCOPES,
            }
        )
        return f"{AUTH_URL}?{q}"

    async def exchange_code(self, code: str) -> None:
        s = get_settings()
        r = await self._request(
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": s.linkedin_client_id,
                "client_secret": s.linkedin_client_secret,
                "redirect_uri": self.redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if r.status_code != 200:
            raise LinkedInError(f"LinkedIn token exchange failed ({r.status_code}): {r.text[:300]}")
        tok = r.json()
        access = tok["access_token"]
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in", 0)))
        u = await self._request(
            "GET", USERINFO_URL, headers={"Authorization": f"Bearer {access}"}
        )
        if u.status_code != 200:
            raise LinkedInError(f"LinkedIn userinfo failed ({u.status_code}): {u.text[:300]}")
        info = u.json()
        self._save(
            {
                "access_token": access,
                "expires_at": expires_at.isoformat(),
                "sub": info["sub"],
                "name": info.get("name") or "",
            }
        )

    # ---- publishing -----------------------------------------------------
    async def publish(self, text: str) -> dict[str, str]:
        tok = self._load()
        if not tok or not tok.get("access_token"):
            raise LinkedInAuthError("LinkedIn is not connected. Connect it in Settings.")
        if self._expired(tok):
            raise LinkedInAuthError("LinkedIn token expired. Reconnect LinkedIn in Settings.")
        body = {
            "author": f"urn:li:person:{tok['sub']}",
            "commentary": escape_little_text(text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        r = await self._request(
            "POST",
            POSTS_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {tok['access_token']}",
                "LinkedIn-Version": LINKEDIN_VERSION,
                "X-Restli-Protocol-Version": "2.0.0",
            },
        )
        if r.status_code == 401:
            raise LinkedInAuthError("LinkedIn token expired or revoked. Reconnect LinkedIn in Settings.")
        if r.status_code == 429:
            raise LinkedInRateLimitError("LinkedIn rate limit hit (429). Try again later.")
        if r.status_code not in (200, 201):
            raise LinkedInError(f"LinkedIn publish failed ({r.status_code}): {r.text[:300]}")
        urn = r.headers.get("x-restli-id")
        if not urn:
            raise LinkedInError("LinkedIn publish response had no x-restli-id header")
        return {"post_urn": urn, "url": f"https://www.linkedin.com/feed/update/{urn}/"}

    # ---- status ---------------------------------------------------------
    @staticmethod
    def _expires(tok: dict) -> datetime | None:
        try:
            return datetime.fromisoformat(tok["expires_at"])
        except (KeyError, ValueError, TypeError):
            return None

    def _expired(self, tok: dict) -> bool:
        exp = self._expires(tok)
        return exp is not None and exp <= datetime.now(timezone.utc)

    def status(self) -> dict:
        tok = self._load()
        if not tok or not tok.get("access_token"):
            return {"connected": False, "expires_at": None, "days_left": None, "name": None}
        exp = self._expires(tok)
        days_left = None
        if exp is not None:
            days_left = max(0, (exp - datetime.now(timezone.utc)).days)
        return {
            "connected": exp is None or not self._expired(tok),
            "expires_at": exp.isoformat() if exp else None,
            "days_left": days_left,
            "name": tok.get("name") or None,
        }
