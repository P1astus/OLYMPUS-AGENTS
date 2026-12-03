"""Present past Odysseus work using the events and records already stored by the hub."""

import re
from collections.abc import Iterator
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlmodel import Session, select

from hub.core.db import Approval, ApprovalStatus, Brief

from .metrics import as_utc
from .night import is_source_url
from .store import OdysseusExperience, OdysseusExperiment, OdysseusIdea, OdysseusOpportunity

HistoryType = Literal["ideas", "cards", "outcomes", "learning", "all"]
_CATEGORY = {
    "idea_created": "ideas", "idea_stage_changed": "ideas", "idea_parked": "ideas",
    "idea_killed": "ideas", "idea_rejected": "ideas", "spend_proposed": "ideas",
    "spend_decision": "ideas", "test_proposed": "ideas", "test_decision": "ideas",
    "test_result": "outcomes", "card_proposed": "cards", "card_sent": "cards",
    "card_rejected": "cards", "card_outcome": "outcomes", "experiment_started": "learning",
    "experiment_kept": "learning", "experiment_reverted": "learning",
    "lesson_added": "learning", "lesson_retired": "learning", "night_research": "learning",
    "build_started": "learning", "build_failed": "learning", "build_waiting": "learning",
    "build_merged": "learning", "build_rejected": "learning",
}
_STAGE = {
    "proposed": "suggested", "researching": "in research", "testing": "ready to test",
    "promising": "looking promising", "parked": "on hold", "killed": "closed",
}
_OUTCOME = {
    "replied": "The business replied.", "interested": "The business showed interest.",
    "proposal_sent": "The owner sent a proposal.", "verbal_yes": "The business said yes.",
    "paid": "The business paid.", "no_reply": "The business has yet to reply.",
    "declined": "The business declined.",
}


class Link(BaseModel):
    title: str
    url: str


class HistoryEntry(BaseModel):
    at: datetime
    type: str
    title: str
    detail: str
    status: str | None = None
    idea_id: int | None = None
    opportunity_id: int | None = None
    build_id: str | None = None
    links: list[Link] = Field(default_factory=list)


def _links(records: list[dict]) -> list[Link]:
    links = {}
    for record in records:
        url = record.get("url")
        if isinstance(url, str) and is_source_url(url):
            links.setdefault(url, Link(title=record.get("title") or urlsplit(url).hostname, url=url))
    return list(links.values())


def _ideas(db: Session) -> Iterator[HistoryEntry]:
    ideas = {row.id: row for row in db.exec(select(OdysseusIdea).order_by(OdysseusIdea.id))}
    final_events = set()
    for event in db.exec(select(OdysseusExperience).where(
        OdysseusExperience.kind.in_(["idea_stage", "idea_rejected", "idea_test"]),
    ).order_by(OdysseusExperience.id)):
        idea_id = event.context.get("idea_id")
        idea = ideas.get(idea_id)
        name = idea.title if idea else "Idea"
        if event.kind == "idea_rejected":
            if event.outcome.get("reason") == "duplicate_idea":
                yield HistoryEntry(at=event.created_at, type="idea_rejected",
                                   title=f"Skipped idea · {event.action.get('title', 'New idea')}",
                                   detail=f"This was too close to an earlier idea, “{name}”.",
                                   status="duplicate_idea", idea_id=idea_id)
        elif event.kind == "idea_test":
            result = event.outcome.get("result")
            yield HistoryEntry(at=event.created_at, type="test_result", title=f"Test result · {name}",
                               detail=event.outcome.get("note") or "The owner recorded a test result.",
                               status=result, idea_id=idea_id)
        elif event.action.get("from") != "new":
            previous, stage = event.action.get("from"), event.action.get("to")
            final_events.add((idea_id, stage))
            kind = {"parked": "idea_parked", "killed": "idea_killed"}.get(stage, "idea_stage_changed")
            detail = f"The idea went from {_STAGE.get(previous, 'an earlier stage')} to {_STAGE.get(stage, 'a new stage')}."
            reason = event.outcome.get("reason") or ""
            source = re.search(r" \((https?://[^\s]+)\)$", reason)
            yield HistoryEntry(
                at=event.created_at, type=kind, title=f"Idea {_STAGE.get(stage, 'updated')} · {name}",
                detail=f"{detail} {reason[:source.start()] if source else reason}".strip(),
                status=stage, idea_id=idea_id,
                links=_links([{"title": "Source for this decision", "url": source[1]}]) if source else [],
            )
    for row in ideas.values():
        yield HistoryEntry(at=row.created_at, type="idea_created", title=f"New idea · {row.title}",
                           detail=row.description, status="created", idea_id=row.id)
        if row.stage in {"parked", "killed"} and (row.id, row.stage) not in final_events:
            yield HistoryEntry(at=row.updated_at, type=f"idea_{row.stage}",
                               title=f"Idea {_STAGE[row.stage]} · {row.title}",
                               detail=row.kill_reason or ("The idea was put on hold." if row.stage == "parked"
                                                          else "Work on the idea stopped."),
                               status=row.stage, idea_id=row.id)


def _cards(db: Session) -> Iterator[HistoryEntry]:
    decisions = {}
    outcomes = []
    for event in db.exec(select(OdysseusExperience).where(
        OdysseusExperience.kind.in_(["opportunity_decision", "opportunity_outcome"]),
    ).order_by(OdysseusExperience.id)):
        card_id = event.context.get("opportunity_id")
        if event.kind == "opportunity_outcome":
            outcomes.append((card_id, event))
        else:
            decisions[card_id, event.outcome.get("outcome")] = event

    def entry(
        row: OdysseusOpportunity, at: datetime, kind: str, title: str,
        detail: str | None, status: str | None,
    ) -> HistoryEntry:
        business = row.business
        offer = row.payload.get("offer", {})
        sources = [
            {"title": item.get("source_title"), "url": item.get("source_url")}
            for item in row.payload.get("evidence", [])
        ]
        return HistoryEntry(
            at=at, type=kind, title=f"{title} · {business.get('name', 'Business')}",
            detail=detail or offer.get("one_liner") or offer.get("name") or "Odysseus suggested an offer.",
            status=status, idea_id=row.idea_id, opportunity_id=row.id,
            links=_links([{"title": "Business website", "url": business.get("website")}, *sources]),
        )

    cards = {}
    for row, approval in db.exec(select(OdysseusOpportunity, Approval).outerjoin(
        Approval, OdysseusOpportunity.approval_id == Approval.id,
    ).order_by(OdysseusOpportunity.id)):
        cards[row.id] = row
        yield entry(row, row.created_at, "card_proposed", "Card suggested", None, "proposed")
        sent = decisions.get((row.id, "sent"))
        rejected = decisions.get((row.id, "rejected"))
        if sent or row.sent_at:
            yield entry(row, sent.created_at if sent else row.sent_at, "card_sent", "Card sent",
                        "The owner marked the message as sent.", "sent")
        if rejected or row.status == "rejected" or (approval and approval.status == ApprovalStatus.rejected):
            at = rejected.created_at if rejected else (approval.decided_at if approval else None)
            reason = rejected.outcome.get("reason") if rejected else None
            yield entry(row, at or row.created_at, "card_rejected", "Card rejected",
                        reason or "The owner rejected this card.", "rejected")
    for card_id, event in outcomes:
        if (row := cards.get(card_id)) is None:
            continue
        result = event.outcome.get("outcome")
        detail = _OUTCOME.get(result, "The owner recorded an outcome.")
        amount = event.outcome.get("amount_eur")
        if result == "paid" and amount is not None:
            detail = f"The business paid €{amount:g}."
        if note := event.outcome.get("note"):
            detail += f" {note}"
        yield entry(row, event.created_at, "card_outcome", "Business outcome", detail, result)


def _proposals(db: Session) -> Iterator[HistoryEntry]:
    for row in db.exec(select(Approval).where(
        Approval.agent == "odysseus", Approval.kind.in_(["spend_proposal", "test_plan"]),
    ).order_by(Approval.id)):
        payload = row.payload
        if row.kind == "spend_proposal":
            kind, title = "spend", "Spending proposal"
            amount = payload.get("est_cost_eur")
            cost = f"Estimated cost is €{amount:g}." if amount is not None else ""
            detail = " ".join(part for part in (cost, payload.get("why"), payload.get("expected_return")) if part)
        else:
            kind, title = "test", "Test plan"
            detail = payload.get("plan")
        idea_id = payload.get("idea_id")
        yield HistoryEntry(at=row.created_at, type=f"{kind}_proposed", title=f"{title} · {row.title}",
                           detail=detail or f"Odysseus suggested this {title.lower()}.",
                           status="proposed", idea_id=idea_id)
        if row.decided_at and row.status in {ApprovalStatus.approved, ApprovalStatus.executed, ApprovalStatus.rejected}:
            decision = "rejected" if row.status == ApprovalStatus.rejected else "approved"
            yield HistoryEntry(at=row.decided_at, type=f"{kind}_decision", title=f"{title} {decision} · {row.title}",
                               detail=f"The owner {decision} this {title.lower()}.", status=decision, idea_id=idea_id)

    # Desk tests and draft assets are proposed in the review without an approval.
    for brief in db.exec(select(Brief).where(Brief.agent == "odysseus", Brief.kind == "weekly").order_by(Brief.id)):
        for plan in brief.data.get("tests", []):
            if plan.get("approval_id") is None and plan.get("kind") in {"desk", "draft_asset"}:
                yield HistoryEntry(at=brief.created_at, type="test_proposed", title=f"Test plan · {plan['title']}",
                                   detail=plan["plan"], status="proposed", idea_id=plan.get("idea_id"))


def _learning(db: Session) -> Iterator[HistoryEntry]:
    weekly_notes = [
        (brief.created_at, note)
        for brief in db.exec(select(Brief).where(Brief.agent == "odysseus", Brief.kind == "weekly")
                             .order_by(Brief.created_at, Brief.id))
        for note in brief.data.get("experiment_notes", [])
        if note.startswith(("Kept ", "Reverted "))
    ]
    for row in db.exec(select(OdysseusExperiment).order_by(OdysseusExperiment.id)):
        yield HistoryEntry(at=row.started_at, type="experiment_started", title="Experiment started",
                           detail=f"{row.hypothesis} {row.expected_effect}", status="started")
        if row.status in {"kept", "reverted"}:
            detail = ("The new setting helped, so Odysseus kept it." if row.status == "kept"
                      else "The change did not meet the goals, so Odysseus went back to the old setting.")
            completed = row.data.get("completed_at")
            at = datetime.fromisoformat(completed) if completed else row.ends_at
            if not completed and row.result_score is not None:
                # Older rows stored a planned end date. Look for the review that announced the result.
                note_start = (f"{row.status.capitalize()} {row.knob} · "
                              f"mean score {row.baseline_score:.3f} → {row.result_score:.3f}.")
                at = next((date for date, note in weekly_notes
                           if as_utc(date) >= as_utc(row.started_at) and note.startswith(note_start)), at)
            yield HistoryEntry(at=at,
                               type=f"experiment_{row.status}", title=f"Experiment {row.status}",
                               detail=f"{detail} {row.hypothesis}", status=row.status)

    for brief in db.exec(select(Brief).where(Brief.agent == "odysseus", Brief.kind == "daily").order_by(Brief.id)):
        data = brief.data
        if "questions" in data:
            questions = data["questions"]
            findings = data.get("findings_count", len(data.get("findings", [])))
            offers = data.get("offer_ideas_count", 0)
            counts = (f"Odysseus looked at {len(questions)} questions, saved {findings} new findings, "
                      f"and suggested {offers} offers.")
            yield HistoryEntry(at=brief.created_at, type="night_research", title="Night research",
                               detail=" ".join([counts, *questions]), links=_links(brief.sources))
        for change in ("added", "retired"):
            for lesson in data.get("lessons", {}).get(change, []):
                yield HistoryEntry(at=brief.created_at, type=f"lesson_{change}", title=f"Lesson {change}",
                                   detail=lesson["text"], status=change)


def _builds(db: Session) -> Iterator[HistoryEntry]:
    kinds = tuple(kind for kind in _CATEGORY if kind.startswith("build_"))
    for row in db.exec(select(OdysseusExperience).where(OdysseusExperience.kind.in_(kinds))):
        yield HistoryEntry(
            at=row.created_at, type=row.kind, title=row.context["title"],
            detail=row.outcome["reason"] or {
                "build_started": "Started building the change.",
                "build_waiting": "Waiting for your approval.",
                "build_merged": "Merged into main.",
                "build_rejected": "You rejected the change.",
            }.get(row.kind, "The build failed."),
            status=row.outcome["status"], build_id=row.context["build_id"],
        )


def entries(db: Session, kind: HistoryType, limit: int, before: datetime | None) -> list[HistoryEntry]:
    cutoff = as_utc(before) if before else None
    rows = []
    sources = []
    if kind in {"all", "ideas", "outcomes"}:
        sources.append(_ideas(db))
    if kind in {"all", "cards", "outcomes"}:
        sources.append(_cards(db))
    if kind in {"all", "ideas"}:
        sources.append(_proposals(db))
    if kind in {"all", "learning"}:
        sources.extend((_learning(db), _builds(db)))
    for source in sources:
        for entry in source:
            entry.at = as_utc(entry.at)
            if (kind == "all" or _CATEGORY[entry.type] == kind) and (cutoff is None or entry.at < cutoff):
                rows.append(entry)
    return sorted(rows, key=lambda row: row.at, reverse=True)[:limit]
