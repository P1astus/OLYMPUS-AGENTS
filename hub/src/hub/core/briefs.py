"""Persist and announce agent briefs, and check numbers in generated copy."""

from __future__ import annotations

import logging
import re
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session

from hub.core.db import Brief, BriefKind
from hub.core.notify import notifier
from hub.core.plugin import registry

log = logging.getLogger(__name__)

_NUMBER = re.compile(
    r"(?<![\w./:])(?:"
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?!\d)|"
    r"\d{1,2}/\d{1,2}/\d{4}(?!\d)|"
    r"\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?!\d)|"
    r"[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)%?(?!\w))"
)
_ISO_TIME = re.compile(r"(?<=\d)T(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?:Z|[+-]\d{2}:\d{2})?")


async def publish_brief(
    session_or_engine: Session | Engine,
    *,
    agent: str,
    kind: BriefKind,
    title: str,
    summary: str,
    body: str,
    data: dict[str, Any],
    sources: list[dict[str, str]],
    announcement: str | None = None,
) -> Brief:
    summary = " ".join(summary.split())
    brief = Brief.model_validate(
        dict(agent=agent, kind=kind, title=title, summary=summary, body=body,
             data=data, sources=sources)
    )

    def save(db: Session) -> None:
        db.add(brief)
        db.commit()
        db.refresh(brief)

    if isinstance(session_or_engine, Session):
        save(session_or_engine)
    else:
        with Session(session_or_engine) as db:
            save(db)

    notification = announcement if announcement is not None else summary
    notifier.publish("brief", {"id": brief.id, "agent": agent, "title": title, "summary": notification})
    try:
        plugin = registry.plugins.get(agent)
        name = plugin.title if plugin else agent.replace("_", " ").replace("-", " ").title()
        await notifier.push(f"{name} · {title}", notification)
    except Exception:
        log.exception("Could not push brief %s for %s", brief.id, agent)
    return brief


def _normalize(token: str) -> str | Decimal:
    if ":" in token:
        hour, minute, *second = token.split(":")
        seconds = second[0] if second else "00"
        if "." in seconds:
            seconds = seconds.rstrip("0").rstrip(".")
        suffix = f":{seconds}" if seconds != "00" else ""
        return f"{int(hour):02}:{minute}{suffix}"
    if "/" in token or re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", token):
        first, middle, last = re.split(r"[-/]", token)
        if len(first) == 4:
            year, month, day = first, middle, last
        elif int(first) > 12:
            year, month, day = last, middle, first
        else:
            year, month, day = last, first, middle
        try:
            return date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            return token
    return Decimal(token.replace("−", "-").replace(",", "").rstrip("%"))


def _tokens(text: str) -> list[str]:
    return _NUMBER.findall(_ISO_TIME.sub(r" \1", text))


def _data_numbers(data: object):
    if isinstance(data, dict):
        for value in data.values():
            yield from _data_numbers(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            yield from _data_numbers(value)
    elif isinstance(data, (int, float, Decimal)) and not isinstance(data, bool):
        yield Decimal(str(data))
    elif isinstance(data, (str, date)) and not str(data).startswith(("https://", "http://")):
        yield from map(_normalize, _tokens(str(data)))


def verify_numbers(text: str, data: object) -> list[str]:
    """Return unsupported numeric tokens in their original spelling and order."""
    allowed = set(_data_numbers(data))
    return [token for token in _tokens(text) if _normalize(token) not in allowed]
