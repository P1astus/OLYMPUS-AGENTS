"""Athena's weekly radar: code collects candidates, the model only ranks them."""

import json
import re
from datetime import date, timedelta
from typing import Literal

import httpx
from agents.strict_schema import ensure_strict_json_schema
from pydantic import BaseModel

from hub.config import get_settings
from hub.core.briefs import publish_brief
from hub.core.codex_runner import run_codex
from hub.core.db import Brief, get_engine, select, session, utcnow

from .daily import link, local, markdown_text
from .settings import AthenaSettings
from .sources import collect_candidates


class Pick(BaseModel):
    index: int
    category: Literal["um_event", "case_competition", "hackathon", "other"]
    deadline: str | None
    why: str


class Picks(BaseModel):
    picks: list[Pick]


_MONTH_NAMES = [
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
    "november", "december",
]
_KIND_WORDS = {"registration": "registration closes", "submission": "submissions close", "event_start": "starts"}


def _date(value: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Expected YYYY-MM-DD")
    return date.fromisoformat(value)


def date_in_text(day: date, text: str) -> bool:
    """True when the text contains this calendar date in a common written format."""
    month, short = _MONTH_NAMES[day.month - 1], _MONTH_NAMES[day.month - 1][:3]
    d = str(day.day)
    names = rf"(?:{month}|{short}\.?)"
    ordinal = r"(?:st|nd|rd|th)?"
    patterns = [
        rf"\b{day.isoformat()}\b",
        rf"\b0?{d}{ordinal}\s+(?:of\s+)?{names}\b,?\s+{day.year}\b",
        rf"\b{names}\s+0?{d}{ordinal}\b,?\s+{day.year}\b",
        rf"\b0?{d}\s*[/.\-]\s*0?{day.month}\s*[/.\-]\s*{day.year}\b",
        rf"\b0?{day.month}\s*/\s*0?{d}\s*/\s*{day.year}\b",
        rf"\b0?{d}{ordinal}\s+(?:of\s+)?{names}\b",
        rf"\b{names}\s+0?{d}{ordinal}\b",
    ]
    return any(re.search(pattern, text, re.I) for pattern in patterns)


def _in_window(value: str | None, today: date) -> bool:
    try:
        return value is not None and today <= _date(value) <= today + timedelta(days=60)
    except ValueError:
        return False


def validate_picks(
    picks: list[dict], candidates: list[dict], today: date, previous: dict[str, str],
) -> list[dict]:
    items, seen = [], set()
    for pick in picks:
        index = pick.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(candidates):
            continue
        candidate = candidates[index]
        deadline = candidate.get("deadline")
        if deadline is None:
            claimed = pick.get("deadline")
            try:
                found = _date(claimed) if isinstance(claimed, str) else None
            except ValueError:
                found = None
            if found and date_in_text(found, f"{candidate['title']} {candidate['summary']}"):
                deadline = claimed
        if not _in_window(deadline, today):
            continue
        url = str(httpx.URL(candidate["url"]).copy_with(fragment=None))
        if url in seen or previous.get(url) == deadline:
            continue
        seen.add(url)
        category = pick.get("category")
        items.append(_item(candidate, url, deadline, category, str(pick.get("why") or "")))
    return sorted(items, key=lambda item: item["deadline"])[:12]


def _item(candidate: dict, url: str, deadline: str, category: str | None, why: str) -> dict:
    return {
        "title": candidate["title"], "url": url, "source": candidate["source"],
        "category": category if category in {"um_event", "case_competition", "hackathon", "other"} else candidate["category"],
        "deadline": deadline, "deadline_kind": candidate["deadline_kind"], "start_date": candidate["start_date"],
        "location": candidate["location"], "online": candidate["online"], "why": " ".join(why.split())[:160],
    }


def fallback_items(candidates: list[dict], today: date, previous: dict[str, str]) -> list[dict]:
    queues: dict[str, list[dict]] = {"um_event": [], "hackathon": []}
    seen = set()
    for candidate in sorted(candidates, key=lambda c: c.get("deadline") or ""):
        deadline = candidate.get("deadline")
        if candidate["category"] not in queues or not _in_window(deadline, today):
            continue
        url = str(httpx.URL(candidate["url"]).copy_with(fragment=None))
        if url in seen or previous.get(url) == deadline:
            continue
        seen.add(url)
        queues[candidate["category"]].append(_item(candidate, url, deadline, None, ""))
    items = []
    while len(items) < 12 and any(queues.values()):
        for queue in queues.values():
            if queue and len(items) < 12:
                items.append(queue.pop(0))
    return sorted(items, key=lambda item: item["deadline"])


def _listing(candidates: list[dict]) -> str:
    return "\n".join(
        f"{i}. {c['title']} | source: {c['source']} | category: {c['category']} | "
        f"start: {c['start_date']} | end: {c['end_date']} | deadline: {c['deadline']} ({c['deadline_kind']}) | "
        f"location: {c['location']} | online: {c['online']} | {c['summary']}"
        for i, c in enumerate(candidates)
    )


def _previous_deadlines() -> dict[str, str]:
    previous = {}
    with session() as db:
        briefs = db.exec(
            select(Brief).where(Brief.agent == "athena", Brief.kind == "weekly")
            .order_by(Brief.created_at.desc(), Brief.id.desc())
        )
        for brief in briefs:
            for item in brief.data.get("items", []):
                previous.setdefault(item["url"], item["deadline"])
    return previous


def summarize(items: list[dict]) -> str:
    if not items:
        return "Nothing new this week."
    noun = "opportunity" if len(items) == 1 else "opportunities"
    return f"{len(items)} {noun} this week; soonest deadline: {items[0]['title']} on {items[0]['deadline']}."


def _course_names() -> list[str]:
    from .daily import latest_daily

    brief = latest_daily()
    return [row["name"] for row in (brief.data.get("courses", []) if brief else [])]


async def run_weekly(settings: AthenaSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> Brief:
    today = local(utcnow()).date()
    found, warnings = await collect_candidates(
        settings.radar_sources, settings.radar_extra_urls, today, transport=transport,
    )
    candidates = [c for c in found if c["deadline"] is None or _in_window(c["deadline"], today)]
    previous = _previous_deadlines()
    items = []
    if candidates:
        prompt = (
            "Pick up to 12 opportunities from the numbered list that suit a university "
            "student, given the student's courses and topics. Only events for university students (not "
            "school pupils or youth-only events), held in the Netherlands, Belgium "
            "or Germany, or online and open to students in the EU. Prefer variety across categories. "
            "Set deadline only for candidates whose own deadline is null, and only if that exact date "
            "literally appears in that candidate's text; otherwise use null. why is one short sentence "
            "(max 160 characters) about why it fits. Return index, category, deadline and why only, no other text.\n"
            + json.dumps({
                "today": today.isoformat(), "courses": _course_names(), "topics": settings.radar_topics,
            }, ensure_ascii=False)
            + "\nCandidates:\n" + _listing(candidates)
        )
        try:
            result = await run_codex(
                prompt, ensure_strict_json_schema(Picks.model_json_schema()),
                label="athena:radar", search=False, effort=get_settings().codex_light_effort,
            )
            picks = Picks.model_validate(result.output).model_dump()["picks"]
            items = validate_picks(picks, candidates, today, previous)
            # Fall back only when the picks failed the checks, not when they were all shown before.
            picks_invalid = not items and not validate_picks(picks, candidates, today, {})
        except Exception as error:  # noqa: BLE001 - the model is optional; fall back to code ordering
            warnings.append(f"Ranking model failed ({type(error).__name__}); showing unranked items")
            items = fallback_items(candidates, today, previous)
            picks_invalid = False
        if picks_invalid and (fallback := fallback_items(candidates, today, previous)):
            warnings.append("No ranked picks passed the checks; showing unranked items")
            items = fallback

    summary = summarize(items)
    lines = []
    for item in items:
        where = "Online" if item["online"] else markdown_text(item["location"])
        when = f"{_KIND_WORDS.get(item['deadline_kind'], 'deadline')} {item['deadline']}"
        details = [when.capitalize(), markdown_text(item["source"]), where]
        line = f"- {link(item['title'], item['url'])} · " + " · ".join(filter(None, details))
        lines.append(line + (f" — {markdown_text(item['why'])}" if item["why"] else ""))
    body = "\n".join(lines) or summary
    if warnings:
        body += "\n\n## Warnings\n" + "\n".join(f"- {markdown_text(w)}" for w in warnings)
    return await publish_brief(
        get_engine(), agent="athena", kind="weekly", title="Weekly radar", summary=summary,
        body=body, data={"items": items, "warnings": warnings},
        sources=[{"title": item["title"], "url": item["url"]} for item in items],
    )
