"""Web Push + in-process event fan-out (for the app's SSE stream)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

from hub.config import get_settings
from hub.core.db import PushSubscription, select, session

log = logging.getLogger(__name__)

QUEUE_SIZE = 100


class Notifier:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict]]] = set()

    # ---- Web Push -------------------------------------------------------
    async def push(self, title: str, body: str, url: str = "/") -> None:
        settings = get_settings()
        if not settings.vapid_public_key or not settings.vapid_private_key:
            return
        with session() as s:
            subs = [
                (sub.id, sub.endpoint, sub.keys) for sub in s.exec(select(PushSubscription)).all()
            ]
        if not subs:
            return
        payload = json.dumps({"title": title, "body": body, "url": url})
        results = await asyncio.gather(
            *(self._send_one(sid, ep, keys, payload) for sid, ep, keys in subs),
            return_exceptions=True,
        )
        dead = [sid for sid, gone in zip((x[0] for x in subs), results, strict=True) if gone is True]
        if dead:
            with session() as s:
                for sid in dead:
                    row = s.get(PushSubscription, sid)
                    if row:
                        s.delete(row)
                s.commit()

    async def _send_one(self, sub_id: int, endpoint: str, keys: dict, payload: str) -> bool:
        """Return True when the subscription is gone (404/410) and should be deleted."""
        settings = get_settings()
        try:
            await asyncio.to_thread(
                self._webpush_blocking,
                {"endpoint": endpoint, "keys": keys},
                payload,
                settings.vapid_private_key,
                settings.vapid_subject,
            )
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                return True
            log.warning("web push to sub %s failed: %s", sub_id, exc)
        return False

    @staticmethod
    def _webpush_blocking(sub_info: dict, payload: str, private_key: str, subject: str) -> None:
        from pywebpush import webpush

        webpush(
            subscription_info=sub_info,
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": subject},
            ttl=3600,
        )

    # ---- SSE fan-out ----------------------------------------------------
    def publish(self, event: str, data: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            item = (event, data)
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()  # drop oldest
                with suppress(asyncio.QueueFull):
                    q.put_nowait(item)

    async def subscribe(self) -> AsyncIterator[tuple[str, dict]]:
        q: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)


notifier = Notifier()


def generate_vapid_keys() -> dict[str, str]:
    """Print (and return) a fresh VAPID key pair for hub/.env."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid02

    def b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    v = Vapid02()
    v.generate_keys()
    pub = v.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    priv_int = v.private_key.private_numbers().private_value
    keys = {
        "VAPID_PUBLIC_KEY": b64u(pub),
        "VAPID_PRIVATE_KEY": b64u(priv_int.to_bytes(32, "big")),
    }
    for k, val in keys.items():
        print(f"{k}={val}")
    return keys
