"""Owner decisions, outcome history, and reporting for opportunity cards."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field, FiniteFloat, model_validator
from sqlmodel import Session, select

from hub.core.db import Approval, ApprovalStatus, utcnow

from .constitution import CALIBRATION_MIN_SENT, MONEY
from .memory import words
from .metrics import as_utc
from .ranking import card_key, rank, year_one_value
from .store import OdysseusExperience, OdysseusMilestone, OdysseusMoney, OdysseusOpportunity

Outcome = Literal["replied", "interested", "proposal_sent", "verbal_yes", "paid", "no_reply", "declined"]
ListStatus = Literal["sent", "pending", "all"]
MILESTONES = {
    "replied": "first_reply",
    "interested": "interested_business",
    "proposal_sent": "proposal_sent",
    "verbal_yes": "verbal_yes",
    "paid": "paying_customer",
}
POSITIVE_OUTCOMES = frozenset(MILESTONES)
YES_OUTCOMES = POSITIVE_OUTCOMES - {"replied"}
NEGATIVE_OUTCOMES = frozenset({"no_reply", "declined"})
OUTREACH_DIMENSIONS = ("sector", "country", "language", "hook")
MODEL_PRIOR_WEIGHT = 8
OUTCOME_WAIT = timedelta(days=30)


class OutcomeEntry(BaseModel):
    outcome: Outcome
    amount_eur: Annotated[FiniteFloat, Field(gt=0)] | None = None
    note: str | None = None

    @model_validator(mode="after")
    def amount_requires_payment(self) -> "OutcomeEntry":
        if self.amount_eur is not None and self.outcome != "paid":
            raise ValueError("amount_eur is only accepted for paid outcomes")
        return self


class OpportunityMissing(ValueError):
    pass


class OpportunityConflict(ValueError):
    pass


class InvalidDraft(ValueError):
    pass


def get_opportunity(db: Session, opportunity_id: int) -> OdysseusOpportunity:
    row = db.get(OdysseusOpportunity, opportunity_id) if 0 < opportunity_id < 2**63 else None
    if row is None:
        raise OpportunityMissing("opportunity not found")
    return row


def for_approval(db: Session, approval: Approval) -> OdysseusOpportunity:
    row = get_opportunity(db, approval.payload["opportunity_id"])
    if row.approval_id != approval.id:
        raise OpportunityConflict("approval does not belong to this opportunity")
    return row


def history(db: Session, opportunity_id: int, kind: str) -> list[OdysseusExperience]:
    return list(db.exec(select(OdysseusExperience).where(
        OdysseusExperience.kind == kind,
        OdysseusExperience.context["opportunity_id"].as_integer() == opportunity_id,
    ).order_by(OdysseusExperience.id)))


def context(db: Session, row: OdysseusOpportunity) -> dict:
    proposed = history(db, row.id, "opportunity_proposed")
    return proposed[0].context if proposed else {
        "opportunity_id": row.id, "idea_id": row.idea_id, "idea": row.payload["idea"]["title"],
        "sector": row.business["sector"], "country": row.business["country"],
        "city_size": None, "language": row.payload["draft"]["language"],
        "channel": row.payload["draft"]["channel"], "hook": row.payload["offer"]["name"],
    }


def record_decision(db: Session, approval: Approval, decision: Literal["sent", "rejected"],
                    reason: str | None = None) -> OdysseusOpportunity:
    row = for_approval(db, approval)
    if row.status == decision or (decision == "sent" and row.sent_at is not None):
        return row
    if row.status != "pending":
        raise OpportunityConflict(f"opportunity is already {row.status}")
    at = approval.decided_at or utcnow()
    row.status = decision
    if decision == "sent":
        row.sent_at = at
    details = {"outcome": decision, "source": "owner"}
    if decision == "sent":
        details["predicted_chance"] = approval.payload.get("earnings", {}).get("probability")
    if reason:
        details["reason"] = reason
    db.add(row)
    db.add(OdysseusExperience(
        kind="opportunity_decision", created_at=at, context=context(db, row), outcome=details,
    ))
    return row


def mark_sent(db: Session, opportunity_id: int) -> Approval:
    row = get_opportunity(db, opportunity_id)
    approval = db.get(Approval, row.approval_id)
    if approval is None:
        raise OpportunityMissing("opportunity approval not found")
    if row.sent_at is not None:
        return approval
    if approval.status not in {ApprovalStatus.pending, ApprovalStatus.approved}:
        raise OpportunityConflict(f"approval is already {approval.status}")
    row = record_decision(db, approval, "sent")
    approval.decided_at = approval.decided_at or row.sent_at
    approval.status = ApprovalStatus.executed
    approval.result = {"recorded": True, "owner_decision": "sent_by_owner"}
    db.add(approval)
    return approval


def record_outcome(db: Session, opportunity_id: int, entry: OutcomeEntry) -> dict:
    row = get_opportunity(db, opportunity_id)
    if row.sent_at is None:
        raise OpportunityConflict("mark the opportunity sent before recording an outcome")

    records = history(db, opportunity_id, "opportunity_outcome")
    outcome, amount = entry.outcome, entry.amount_eur
    note = (entry.note or "").strip()
    details = {"outcome": outcome, "amount_eur": amount, "note": note, "source": "owner"}
    milestone = MILESTONES.get(outcome)
    response = {"ok": True}
    if milestone:
        response["milestone"] = milestone

    # The same request may be retried. Distinct reported payments can be recorded.
    if any(previous.outcome == details for previous in records):
        if amount is not None:
            response["income_recorded"] = amount
        return response

    at = utcnow()
    if milestone and not any(previous.outcome["outcome"] == outcome for previous in records):
        db.add(OdysseusMilestone(idea_id=row.idea_id, milestone=milestone, note=note, created_at=at))
    if amount is not None:
        db.add(OdysseusMoney(idea_id=row.idea_id, kind="income", amount_eur=amount, note=note, created_at=at))
        response["income_recorded"] = amount
    if outcome == "declined":
        row.status = "declined"
        db.add(row)
    score = MONEY["milestones"][milestone] if milestone else 0
    db.add(OdysseusExperience(
        kind="opportunity_outcome", created_at=at, context=context(db, row), outcome=details, score=score,
    ))
    return response


def _outcome_history(db: Session) -> dict[int, list[dict]]:
    outcomes = defaultdict(list)
    for event in db.exec(select(OdysseusExperience).where(
        OdysseusExperience.kind == "opportunity_outcome",
    ).order_by(OdysseusExperience.id)):
        outcomes[event.context["opportunity_id"]].append({
            "outcome": event.outcome["outcome"], "at": as_utc(event.created_at).isoformat(),
        })
    return outcomes


def _cohort(business: dict) -> tuple[str, str]:
    sector = " ".join(words(business.get("sector", "")))
    return sector, business.get("country", "").strip().upper()


def calibration(
    db: Session, now: datetime | None = None, *, rows: list[OdysseusOpportunity] | None = None,
    outcomes: dict[int, list[dict]] | None = None,
) -> dict[tuple[str, str], tuple[int, int]]:
    now = as_utc(now or utcnow())
    cutoff = now - OUTCOME_WAIT
    if rows is None:
        rows = list(db.exec(select(OdysseusOpportunity).where(OdysseusOpportunity.sent_at.is_not(None))))
    if outcomes is None:
        outcomes = _outcome_history(db)
    counts = defaultdict(Counter)
    for row in rows:
        if row.sent_at is None or as_utc(row.sent_at) > now:
            continue
        results = {event["outcome"] for event in outcomes.get(row.id, [])
                   if datetime.fromisoformat(event["at"]) <= now}
        yes = bool(results & YES_OUTCOMES)
        if yes or results & NEGATIVE_OUTCOMES or as_utc(row.sent_at) <= cutoff:
            group = counts[_cohort(row.business)]
            group["n"] += 1
            group["yes"] += yes
    return {key: (group["n"], group["yes"]) for key, group in counts.items()}


def calibrated_earnings(earnings: dict, business: dict, cohorts: dict) -> dict:
    model = earnings.get("model_probability", earnings.get("probability"))
    if model is None:
        return earnings.copy()
    n, yes = cohorts.get(_cohort(business), (0, 0))
    calibrated = n >= CALIBRATION_MIN_SENT
    probability = (yes + MODEL_PRIOR_WEIGHT * model) / (n + MODEL_PRIOR_WEIGHT) if calibrated else model
    # Rankings also recompute calibration as new outcomes arrive.
    if (cap := earnings.get("critic_probability_cap")) is not None:
        probability = min(probability, cap)
    expected = probability * year_one_value(earnings)
    hours = earnings.get("owner_hours_total") or 0
    return earnings | {
        "model_probability": model, "probability": probability,
        "chance_source": "calibrated" if calibrated else "estimate", "calibration_n": n,
        "expected_value_eur_12m": expected,
        "expected_profit_per_owner_hour_eur": expected / hours if hours > 0 else 0,
    }


def _ranked_cards(rows: list[OdysseusOpportunity], cohorts: dict) -> list[tuple[OdysseusOpportunity, dict]]:
    return rank(
        ((row, calibrated_earnings(row.payload["earnings"], row.business, cohorts)) for row in rows),
        lambda entry: card_key(entry[1]),
    )


def idea_card_ranks(db: Session) -> dict[int, tuple[float, float]]:
    rows = list(db.exec(select(OdysseusOpportunity).where(OdysseusOpportunity.status != "rejected")
                        .order_by(OdysseusOpportunity.id)))
    cohorts = calibration(db, rows=rows)
    grouped = defaultdict(list)
    for row in rows:
        if row.payload.get("earnings", {}).get("probability") is not None:
            grouped[row.idea_id].append(row)
    return {idea_id: card_key(_ranked_cards(cards, cohorts)[0][1]) for idea_id, cards in grouped.items()}


def rank_approvals(db: Session, approvals: list[Approval]) -> list[Approval]:
    slots = [i for i, approval in enumerate(approvals)
             if approval.agent == "odysseus" and approval.kind == "opportunity"]
    if len(slots) < 2:
        return approvals
    cohorts = calibration(db)

    def key(approval: Approval) -> tuple[float, float]:
        return card_key(calibrated_earnings(approval.payload.get("earnings", {}),
                                            approval.payload.get("business", {}), cohorts))

    ordered = list(approvals)
    for index, approval in zip(slots, rank((approvals[i] for i in slots), key), strict=True):
        ordered[index] = approval
    return ordered


def list_opportunities(db: Session, status: ListStatus) -> list[dict]:
    query = select(OdysseusOpportunity).order_by(OdysseusOpportunity.id.desc())
    if status != "all":
        query = query.where(OdysseusOpportunity.status == status)
    outcomes = _outcome_history(db)
    cohorts = calibration(db, outcomes=outcomes)
    return [
        {
            "opportunity_id": row.id, "approval_id": row.approval_id, "status": row.status,
            "business": {key: row.business[key] for key in ("name", "city", "country")},
            "offer": {"name": row.payload["offer"]["name"]},
            # Owner: lists lead with what a "yes" is worth, then the chance.
            "earnings": {key: earnings.get(key) for key in (
                "expected_value_eur_12m", "setup_fee_eur", "monthly_eur", "probability", "chance_source",
                "calibration_n",
            )},
            "sent_at": as_utc(row.sent_at).isoformat() if row.sent_at else None,
            "outcomes": outcomes.get(row.id, []),
        }
        for row, earnings in _ranked_cards(list(db.exec(query)), cohorts)
    ]


def report_data(db: Session, start: datetime) -> dict:
    start = as_utc(start)
    outcomes = _outcome_history(db)
    statuses = Counter()
    recorded = Counter()
    conversion = {key: defaultdict(Counter) for key in ("sector", "country")}
    rows = list(db.exec(select(OdysseusOpportunity).order_by(OdysseusOpportunity.id)))
    for row in rows:
        statuses["pending"] += row.status == "pending"
        events = outcomes.get(row.id, [])
        recorded.update(event["outcome"] for event in events if datetime.fromisoformat(event["at"]) >= start)
        if row.sent_at is None or as_utc(row.sent_at) < start:
            continue
        statuses["sent"] += 1
        replies = {event["outcome"] for event in events} & POSITIVE_OUTCOMES
        for key, groups in conversion.items():
            group = groups[row.business[key]]
            group["sent"] += 1
            group["replied"] += bool(replies)
            group["paid"] += "paid" in replies
    ranked = _ranked_cards(
        [row for row in rows if row.status == "pending" or (row.sent_at and as_utc(row.sent_at) >= start)],
        calibration(db, rows=rows, outcomes=outcomes),
    )
    return {
        "ranked_cards": [
            {"opportunity_id": row.id, "business": row.business["name"], "status": row.status,
             "probability": card_key(earnings)[0], "value_if_yes_per_owner_hour_eur": card_key(earnings)[1]}
            for row, earnings in ranked
        ],
        "sent": statuses["sent"], "pending": statuses["pending"], "outcomes": dict(recorded),
        "conversion": {key: dict(groups) for key, groups in conversion.items()},
    }


def render_report(data: dict) -> str:
    outcomes = ", ".join(f"{name.replace('_', ' ')} {count}" for name, count in sorted(data["outcomes"].items()))
    lines = ["## Opportunities", "", f"Sent this period · {data['sent']} | Pending · {data['pending']}",
             f"Recorded outcomes · {outcomes or 'none'}"]
    for card in data.get("ranked_cards", [])[:3]:
        business = " ".join(card["business"].split())
        lines.append(f"- {business} · {card['probability']:.0%} chance · "
                     f"€{card['value_if_yes_per_owner_hour_eur']:,.0f} per owner hour if they say yes")
    for key, groups in data["conversion"].items():
        for name, counts in sorted(groups.items()):
            sent = counts["sent"]
            lines.append(f"- {key.title()} · {name} · {counts['replied']}/{sent} replied · {counts['paid']}/{sent} paid")
    return "\n".join(lines)
