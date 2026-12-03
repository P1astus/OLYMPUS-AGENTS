"""Turn verified sets of experience outcomes into reusable lessons."""

import json
from collections import defaultdict
from typing import Literal

from agents.strict_schema import ensure_strict_json_schema
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from hub.config import get_settings
from hub.core.codex_runner import run_codex
from hub.core.db import utcnow

from . import constitution
from .opportunities import NEGATIVE_OUTCOMES, OUTREACH_DIMENSIONS, POSITIVE_OUTCOMES
from .store import OdysseusExperience, OdysseusLesson
from .strategy import active_lessons


class LessonScope(BaseModel):
    kind: Literal["source", "research_question", "opportunity_outcome"]
    market: str | None
    domain: str | None
    question_category: str | None
    sector: str | None = None
    country: str | None = None
    language: str | None = None
    hook: str | None = None


class LessonChange(BaseModel):
    action: Literal["add", "update", "retire"]
    lesson_id: int | None
    scope: LessonScope
    direction: Literal["kept", "dropped", "answered", "unanswered", "converted", "unconverted"]
    support_ids: list[int]
    against_ids: list[int]
    support: int = Field(ge=0)
    against: int = Field(ge=0)


class LessonResult(BaseModel):
    changes: list[LessonChange]


async def propose_lessons(prefix: str, experiences: list[dict], existing: list[dict]) -> LessonResult:
    grouped = defaultdict(list)
    for experience in experiences:
        context = experience["context"]
        key = (experience["kind"], context.get("market"), context.get("domain"), context.get("question_category"))
        if experience["kind"] == "opportunity_outcome":
            for dimension in OUTREACH_DIMENSIONS:
                if context.get(dimension):
                    grouped[("opportunity_outcome", dimension, context[dimension])].append(experience)
        else:
            grouped[key].append(experience)
    prompt = (
        prefix + "Propose useful lesson additions, updates or retirements from these experience groups. "
        "Use kind and any shared market, domain and question_category to scope each lesson. Use a null "
        "field for an unrestricted dimension. Source directions are kept/dropped; question directions "
        "are answered/unanswered. Scope opportunity_outcome lessons by sector, country, language or hook. "
        "Their directions are converted (a reply or positive outcome) and unconverted (no reply or declined). "
        "Cite distinct opportunity IDs on each side. Cite experience IDs as given, including negative IDs. Each count "
        "must match the number of IDs for that side. Use lesson_id for update or retire. "
        "Code writes the lesson text from its verified scope and outcomes.\n"
        + json.dumps({"experience_groups": list(grouped.values()), "lessons": existing}, ensure_ascii=False)
    )
    result = await run_codex(
        prompt, ensure_strict_json_schema(LessonResult.model_json_schema()),
        label="odysseus:lessons", search=False, effort=get_settings().codex_light_effort, allow_shell=False, mcp_tools=[], tag_prompt=False,
    )
    return LessonResult.model_validate(result.output)


def _direction(row: OdysseusExperience, scope: dict) -> str | None:
    if row.kind != scope["kind"] or any(row.context.get(key) != value for key, value in scope.items() if key != "kind"):
        return None
    if row.kind == "source" and type(row.outcome.get("kept")) is bool:
        return "kept" if row.outcome["kept"] else "dropped"
    if row.kind == "research_question" and type(row.outcome.get("answered")) is bool:
        return "answered" if row.outcome["answered"] else "unanswered"
    if row.kind == "opportunity_outcome":
        outcome = row.outcome.get("outcome")
        if outcome in POSITIVE_OUTCOMES:
            return "converted"
        if outcome in NEGATIVE_OUTCOMES:
            return "unconverted"
    return None


def _text(scope: dict, direction: str) -> str:
    filters = ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in scope.items() if key != "kind")
    subject = {"source": "Sources", "research_question": "Research questions",
               "opportunity_outcome": "Sent opportunities"}[scope["kind"]]
    return f"{subject} with {filters} were more often {direction}." if filters else f"{subject} were more often {direction}."


_DIRECTIONS = {
    "source": {"kept": "dropped", "dropped": "kept"},
    "research_question": {"answered": "unanswered", "unanswered": "answered"},
    "opportunity_outcome": {"converted": "unconverted", "unconverted": "converted"},
}


def apply_lessons(db: Session, changes: list[LessonChange], night_number: int) -> dict[str, list[dict]]:
    lessons = list(db.exec(select(OdysseusLesson)))
    by_id = {row.id: row for row in lessons}
    events = {"added": [], "retired": []}

    def retire(row: OdysseusLesson) -> None:
        if row.status == "active":
            events["retired"].append({"id": row.id, "text": row.text})
        row.status = "retired"

    for change in changes:
        scope = change.scope.model_dump(exclude_none=True)
        support, against = set(change.support_ids), set(change.against_ids)
        cited = support | against
        if (not cited or len(support) != change.support or len(against) != change.against
                or len(cited) != len(change.support_ids) + len(change.against_ids)):
            continue
        rows = {row.id: row for row in db.exec(select(OdysseusExperience).where(
            OdysseusExperience.id.in_(cited)
        ))}
        if scope["kind"] == "opportunity_outcome":
            opportunity_ids = {row.context.get("opportunity_id") for row in rows.values()}
            if len(opportunity_ids) != len(cited) or not any(key in scope for key in OUTREACH_DIMENSIONS):
                continue
        opposite = _DIRECTIONS[scope["kind"]].get(change.direction)
        if (opposite is None or len(rows) != len(cited)
                or any(_direction(rows[id_], scope) != change.direction for id_ in support)
                or any(_direction(rows[id_], scope) != opposite for id_ in against)):
            continue
        if change.action == "add":
            if change.lesson_id is not None or not support:
                continue
            lesson = next((row for row in lessons if row.scope == scope and row.direction == change.direction), None)
            if lesson is None:
                lesson = OdysseusLesson(scope=scope, direction=change.direction, text=_text(scope, change.direction))
                db.add(lesson)
                db.flush()
                lessons.append(lesson)
                by_id[lesson.id] = lesson
        else:
            lesson = by_id.get(change.lesson_id)
            if lesson is None or lesson.scope != scope or lesson.direction != change.direction:
                continue

        known = set(lesson.evidence_ids)
        if scope["kind"] == "opportunity_outcome" and known:
            prior_opportunities = {
                row.context["opportunity_id"] for row in db.exec(
                    select(OdysseusExperience).where(OdysseusExperience.id.in_(known))
                )
            }
            distinct = {id_ for id_, row in rows.items() if row.context["opportunity_id"] not in prior_opportunities}
            support &= distinct
            against &= distinct
        new_support, new_against = support - known, against - known
        lesson.evidence_ids = sorted(known | new_support | new_against)
        lesson.support += len(new_support)
        lesson.against += len(new_against)
        lesson.confidence = lesson.support / (lesson.support + lesson.against)
        if new_support:
            lesson.last_seen = utcnow()
            lesson.last_supported_night = night_number
        if change.action == "retire" and against and lesson.against >= lesson.support:
            retire(lesson)
        elif (new_support and lesson.status != "active" and lesson.support >= constitution.LESSON_MIN_SUPPORT
              and lesson.support > lesson.against):
            lesson.status = "active"
            events["added"].append({"id": lesson.id, "text": lesson.text})

    for lesson in lessons:
        if (lesson.status in {"active", "pending"} and lesson.last_supported_night is not None
                and night_number - lesson.last_supported_night >= constitution.LESSON_RETIRE_AFTER_NIGHTS):
            retire(lesson)
    db.flush()
    for lesson in active_lessons(db)[constitution.MAX_ACTIVE_LESSONS:]:
        retire(lesson)
    return events


def render_lessons(events: dict[str, list[dict]]) -> str:
    lines = ["## Lessons"]
    for action, rows in events.items():
        lines.extend(f"- {action.capitalize()} · {row['text']}" for row in rows)
    return "\n\n".join(lines if len(lines) > 1 else [*lines, "No lesson changes."])
