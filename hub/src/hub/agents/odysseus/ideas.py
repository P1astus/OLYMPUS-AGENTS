"""Idea portfolio, evidence gates, and database-only owner decisions."""

import re
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, StrictFloat
from sqlmodel import Session, select

from hub.core.db import Approval, ApprovalStatus, utcnow

from . import constitution, opportunities
from .memory import jaccard, tokens, words
from .metrics import Question, as_utc, domain, idea_economics, primary_source
from .ranking import rank
from .settings import NonBlank
from .settings import load_settings
from .store import WEBSITE_TITLE, FindingKind, IdeaKind, OdysseusExperience, OdysseusFinding, OdysseusIdea, question_key

QuestionCategory = FindingKind
# Bounds for this small-business portfolio's monthly estimates.
MAX_MONTHLY_ESTIMATE_EUR = 1_000_000


class IdeaProposal(BaseModel):
    title: NonBlank
    kind: IdeaKind
    markets: list[NonBlank] = Field(min_length=1)
    description: NonBlank
    question: NonBlank
    question_category: QuestionCategory
    needs_spend: bool
    est_cost_eur: float = Field(ge=0, allow_inf_nan=False)
    est_monthly_revenue_eur_range: list[StrictFloat] | None
    est_owner_hours_per_month: StrictFloat | None = None
    est_monthly_cost_eur: StrictFloat | None = None
    estimate_finding_ids: list[int] = Field(default_factory=list)
    expected_return: NonBlank
    why: NonBlank
    different_because: str | None = None
    model_probability: float | None = Field(default=None, gt=0, le=0.6)


class TestPlan(BaseModel):
    idea_id: int
    kind: Literal["desk", "draft_asset", "outward"]
    title: NonBlank
    plan: NonBlank
    est_cost_eur: float


class Blocker(BaseModel):
    idea_id: int
    finding_id: int
    kind: Literal["legal", "cost", "no_demand"]


class IdeaEstimate(BaseModel):
    idea_id: int
    est_monthly_revenue_eur_range: list[StrictFloat]
    est_owner_hours_per_month: StrictFloat
    est_monthly_cost_eur: StrictFloat
    estimate_finding_ids: list[int]


def estimate_data(estimate: IdeaEstimate | IdeaProposal, allowed_ids: set[int]) -> dict:
    revenue = estimate.est_monthly_revenue_eur_range
    hours = estimate.est_owner_hours_per_month
    cost = estimate.est_monthly_cost_eur
    cited = set(estimate.estimate_finding_ids)
    if (not cited or not cited <= allowed_ids or revenue is None or len(revenue) != 2
            or not 0 <= revenue[0] <= revenue[1] <= MAX_MONTHLY_ESTIMATE_EUR or revenue[1] <= 0
            or hours is None or not 1 <= hours <= 160
            or cost is None or not 0 <= cost <= MAX_MONTHLY_ESTIMATE_EUR):
        return {}
    return {"est_monthly_revenue_eur_range": revenue,
            "est_owner_hours_per_month": hours, "est_monthly_cost_eur": cost}


def apply_estimates(
    estimates: list[IdeaEstimate], ideas: list[OdysseusIdea], findings: dict[int, OdysseusFinding],
) -> None:
    by_id = {idea.id: idea for idea in ideas if is_active(idea)}
    for estimate in estimates:
        idea = by_id.get(estimate.idea_id)
        if idea is None:
            continue
        allowed = {id_ for id_, row in findings.items()
                   if row.idea_id == idea.id or (row.idea_id is None and idea.id == 1)}
        values = estimate_data(estimate, allowed)
        if values:
            for name, value in values.items():
                setattr(idea, name, value)
            idea.evidence = idea.evidence | {"estimate_finding_ids": sorted(set(estimate.estimate_finding_ids))}
            idea.updated_at = utcnow()


def portfolio(db: Session) -> list[OdysseusIdea]:
    return list(db.exec(select(OdysseusIdea).order_by(OdysseusIdea.id)))


def is_active(idea: OdysseusIdea) -> bool:
    return idea.stage in constitution.IDEA_STAGES and idea.stage not in {"parked", "killed"}


def add_owner_idea(db: Session, title: str, description: str) -> OdysseusIdea:
    existing = portfolio(db)
    if any(question_key(row.title) == question_key(title) for row in existing):
        raise ValueError("An idea with that title already exists.")
    if sum(map(is_active, existing)) >= constitution.MAX_ACTIVE_IDEAS:
        raise ValueError("The portfolio already has the maximum number of active ideas.")
    row = OdysseusIdea(
        title=title, description=description, kind="other", markets=load_settings(db).markets,
        evidence={"source": "owner", "open_questions": [{
            "question": f"What evidence is there of demand for {title}?", "question_category": "demand",
        }]},
    )
    db.add(row)
    db.flush()
    db.add(OdysseusExperience(
        kind="idea_stage", context={"idea_id": row.id, "idea_kind": row.kind},
        action={"from": "new", "to": row.stage}, outcome={"reason": "The owner proposed the idea.", "idea_score": 0},
    ))
    return row


def category(question: str) -> QuestionCategory:
    text = question.casefold()
    for kind, pattern in (
        ("regulation", r"rule|regulat|legal"), ("channel", r"channel|reach|distribution"),
        ("pricing", r"pric|cost|charg"), ("competitor", r"competit|alternative"),
        ("demand", r"demand|buy|willing"), ("sector", r"sector|industr"),
        ("pain_point", r"pain|problem|spend.*time"),
    ):
        if re.search(pattern, text):
            return kind
    return "other"


def ranking_data(idea: OdysseusIdea, card_ranks: dict | None = None) -> dict:
    data = idea_economics(idea)
    revenue = data["est_monthly_revenue_eur_range"]
    chance = idea.evidence.get("model_probability", data["stage_probability"]) if is_active(idea) else 0.0
    value = sum(revenue) / (2 * data["est_owner_hours_per_month"]) if revenue else 0.0
    if is_active(idea) and card_ranks and idea.id in card_ranks:
        chance, value = card_ranks[idea.id]
    return data | {"success_chance": chance, "value_if_yes_per_owner_hour_eur": value}


def ranking_key(row: dict) -> tuple[float, float]:
    return row["success_chance"], row["value_if_yes_per_owner_hour_eur"]


def question_arm(idea: OdysseusIdea, text: str, kind: str, data: dict) -> Question:
    return Question(idea.id, text, kind, data["expected_profit_per_owner_hour"], *ranking_key(data))


def open_arms(ideas: list[OdysseusIdea], playbook: dict, *, card_ranks: dict | None = None) -> list[Question]:
    arms = []
    for idea in ideas:
        if not is_active(idea):
            continue
        data = ranking_data(idea, card_ranks)
        if idea.id == 1:
            categories = playbook.get("question_categories", {})
            arms.extend(question_arm(idea, text, categories.get(question_key(text)) or category(text), data)
                        for text in playbook["open_questions"])
        else:
            arms.extend(question_arm(idea, item["question"], item["question_category"], data)
                        for item in idea.evidence.get("open_questions", []))
    return arms


def move_stage(db: Session, idea: OdysseusIdea, stage: str, reason: str) -> bool:
    if stage not in constitution.IDEA_STAGES or stage == idea.stage:
        return False
    previous = idea.stage
    idea.stage = stage
    idea.updated_at = utcnow()
    if stage in {"parked", "killed"}:
        idea.kill_reason = reason
    db.add(OdysseusExperience(
        kind="idea_stage", context={"idea_id": idea.id, "idea_kind": idea.kind},
        action={"from": previous, "to": stage},
        outcome={"reason": reason, "idea_score": idea.score},
    ))
    return True


def measure_idea(
    db: Session, idea: OdysseusIdea, *, researched: bool = False, blocker_ids: set[int] | None = None,
) -> bool:
    if not is_active(idea):
        return False
    rows = list(db.exec(select(OdysseusFinding).where(OdysseusFinding.idea_id == idea.id)))
    blockers = set(idea.evidence.get("blocker_finding_ids", []))
    if blocker_ids:
        blockers.update(row.id for row in rows if row.id in blocker_ids)
    counts = {
        "min_findings": len(rows),
        "min_demand_findings": sum(row.kind == "demand" and row.id not in blockers for row in rows),
        "min_channel_findings": sum(row.kind == "channel" and row.id not in blockers for row in rows),
        "min_primary": sum(primary_source(domain(row.source_url)) for row in rows),
    }
    gates = constitution.GATES["to_testing"]
    test_gate = constitution.GATES["to_promising"]["min_positive_tests"]
    positives = sum(test.get("result") == "positive" for test in idea.tests)
    idea.evidence = idea.evidence | {"counts": {key.removeprefix("min_"): value for key, value in counts.items()},
                                    "positive_tests": positives, "blocker_finding_ids": sorted(blockers)}
    score = (sum(min(counts[key] / threshold, 1) for key, threshold in gates.items())
             + min(positives / test_gate, 1)) / (len(gates) + 1)
    now = utcnow()
    if score > idea.score:
        idea.evidence = idea.evidence | {"last_score_gain_at": now.isoformat()}
    idea.score = score
    idea.updated_at = now
    if idea.stage == "proposed" and researched:
        move_stage(db, idea, "researching", "Desk research began.")
    if idea.stage == "researching" and all(counts[key] >= threshold for key, threshold in gates.items()):
        return move_stage(db, idea, "testing", "Sourced demand and channel evidence met the testing gate.")
    if idea.stage == "testing" and positives >= test_gate:
        return move_stage(db, idea, "promising", "The owner recorded positive zero-cost test results.")
    return False


def check_flat_progress(db: Session, ideas: list[OdysseusIdea]) -> None:
    now = utcnow()
    for idea in ideas:
        if not is_active(idea):
            continue
        last_gain = idea.evidence.get("last_score_gain_at")
        last_progress = as_utc(datetime.fromisoformat(last_gain) if last_gain else idea.created_at)
        flat = (now - last_progress).days // 7
        if flat >= constitution.GATES["park_after_weeks_flat"]:
            move_stage(db, idea, "parked", f"No score gain for {flat} weeks.")


def apply_blockers(
    db: Session, blockers: list[Blocker], ideas: list[OdysseusIdea], findings: dict[int, OdysseusFinding],
) -> None:
    by_id = {idea.id: idea for idea in ideas if is_active(idea)}
    kinds = {"legal": "regulation", "cost": "pricing", "no_demand": "demand"}
    corroboration = {row.outcome.get("finding_id"): row.outcome["hard_blocker"] for row in db.exec(
        select(OdysseusExperience).where(OdysseusExperience.kind == "source")
    ) if row.outcome.get("kept") and row.outcome.get("hard_blocker")}
    for blocker in blockers:
        idea, finding = by_id.get(blocker.idea_id), findings.get(blocker.finding_id)
        if (idea and is_active(idea) and finding and finding.idea_id == idea.id
                and finding.kind == kinds[blocker.kind] and finding.confidence == "reported"
                and corroboration.get(finding.id) == blocker.kind):
            move_stage(db, idea, "killed", f"{blocker.kind.replace('_', ' ').capitalize()} blocker. "
                       f"{finding.claim} ({finding.source_url})")


_MARKET_NAMES = {
    "nl": "netherlands", "nederland": "netherlands", "the netherlands": "netherlands",
    "pl": "poland", "polska": "poland", "be": "belgium", "belgie": "belgium",
}
_DIFFERENCE = re.compile(
    r"\b(customers?|market|product|targets?|serves?|sells?)\b[\s:=-]+(.+?)(?:\binstead of\b|\brather than\b|$)",
    re.I,
)
_GENERIC_DIFFERENCE = tokens(
    "different new another other better bigger smaller improved target group customer market product "
    "business businesses company companies people users region area tool solution service version focus niche "
    "targeting serving offered approach local specific example automation software audience"
)


def _market_key(market: str) -> str:
    name = " ".join(words(market.partition("(")[0]))
    return _MARKET_NAMES.get(name, name)


def _concrete_difference(
    explanation: str | None, proposal_tokens: set[str], past_tokens: set[str],
    markets: set[str], past_markets: set[str],
) -> bool:
    if not explanation or len(explanation) > 200:
        return False
    match = _DIFFERENCE.search(explanation)
    if match is None:
        return False
    target = tokens(match[2]) - _GENERIC_DIFFERENCE
    if match[1].casefold() == "market":
        return any(tokens(market) <= target for market in markets - past_markets if tokens(market))
    return bool((target & proposal_tokens) - past_tokens)


def _duplicate_idea(
    row: OdysseusIdea, proposal: IdeaProposal, existing: list[tuple[OdysseusIdea, set[str], set[str]]],
) -> tuple[OdysseusIdea, float] | None:
    _, markets, proposal_tokens = _idea_match_data(row)
    # Check the strongest match first. A difference must hold against every close match.
    matches = sorted(
        ((jaccard(proposal_tokens, text), past, past_markets, text) for past, past_markets, text in existing
         if past.kind == row.kind and markets & past_markets),
        key=lambda match: match[0], reverse=True,
    )
    for similarity, past, past_markets, past_tokens in matches:
        if similarity >= 0.75 or (
            similarity >= 0.5 and not _concrete_difference(
                proposal.different_because, proposal_tokens, past_tokens, markets, past_markets,
            )
        ):
            return past, similarity
    return None


def _idea_match_data(idea: OdysseusIdea) -> tuple[OdysseusIdea, set[str], set[str]]:
    return idea, {_market_key(market) for market in idea.markets}, tokens(f"{idea.title} {idea.description}")


def add_ideas(
    db: Session, proposals: list[IdeaProposal], ideas: list[OdysseusIdea], finding_ids: set[int],
) -> tuple[list[OdysseusIdea], int]:
    recent = sum(idea.id != 1 and (idea.kind, idea.title) != ("website", WEBSITE_TITLE)
                 and as_utc(idea.created_at) >= utcnow() - timedelta(days=7) for idea in ideas)
    capacity = min(constitution.MAX_ACTIVE_IDEAS - sum(map(is_active, ideas)),
                   constitution.MAX_NEW_IDEAS_PER_WEEK - recent)
    existing = [_idea_match_data(idea) for idea in ideas]
    new = []
    skipped = 0
    candidates = []
    for proposal in proposals:
        if proposal.needs_spend != (proposal.est_cost_eur > constitution.BUDGET_EUR):
            continue
        estimate = estimate_data(proposal, finding_ids)
        evidence = {"open_questions": [proposal.model_dump(include={"question", "question_category"})]}
        if proposal.model_probability is not None:
            evidence["model_probability"] = proposal.model_probability
        if estimate:
            evidence["estimate_finding_ids"] = sorted(set(proposal.estimate_finding_ids))
        row = OdysseusIdea(
            **proposal.model_dump(include={"title", "kind", "markets", "description", "est_cost_eur", "needs_spend"}),
            **estimate, evidence=evidence,
        )
        candidates.append((row, proposal))
    for row, proposal in rank(candidates, lambda item: ranking_key(ranking_data(item[0]))):
        if match := _duplicate_idea(row, proposal, existing):
            past, similarity = match
            db.add(OdysseusExperience(
                kind="idea_rejected", context={"idea_id": past.id, "idea_kind": row.kind},
                action={"title": row.title, "description": row.description, "markets": row.markets},
                outcome={"reason": "duplicate_idea", "similarity": similarity},
            ))
            skipped += 1
            continue
        if len(new) >= capacity:
            continue
        if proposal.different_because and len(proposal.different_because) <= 200:
            row.evidence = row.evidence | {"different_because": proposal.different_because}
        db.add(row)
        db.flush()
        db.add(OdysseusExperience(
            kind="idea_stage", context={"idea_id": row.id, "idea_kind": row.kind},
            action={"from": "new", "to": row.stage}, outcome={"reason": "Weekly review proposed the idea.", "idea_score": 0},
        ))
        new.append(row)
        existing.append(_idea_match_data(row))
        if proposal.needs_spend:
            approval = Approval(agent="odysseus", kind="spend_proposal", title=row.title, payload={
                "idea_id": row.id, "title": row.title, "est_cost_eur": row.est_cost_eur,
                "expected_return": proposal.expected_return, "why": proposal.why,
            })
            db.add(approval)
            db.flush()
            row.evidence = row.evidence | {"spend_approval_id": approval.id}
    return new, skipped


def add_test_plans(db: Session, plans: list[TestPlan], ideas: list[OdysseusIdea]) -> list[dict]:
    testing = {idea.id: idea for idea in ideas if idea.stage == "testing"}
    added = []
    card_ranks = opportunities.idea_card_ranks(db)
    ranked = rank((plan for plan in plans if plan.idea_id in testing),
                  lambda plan: ranking_key(ranking_data(testing[plan.idea_id], card_ranks)))
    for plan in ranked:
        idea = testing.get(plan.idea_id)
        if (plan.est_cost_eur != constitution.BUDGET_EUR
                or any(question_key(item["title"]) == question_key(plan.title) for item in idea.tests if "title" in item)):
            continue
        entry = plan.model_dump()
        if plan.kind == "outward":
            approval = Approval(agent="odysseus", kind="test_plan", title=plan.title, payload=entry)
            db.add(approval)
            db.flush()
            entry = entry | {"approval_id": approval.id}
        idea.tests = [*idea.tests, entry]
        added.append(entry)
    return added


def record_decision(db: Session, approval: Approval, decision: ApprovalStatus) -> None:
    idea_id = approval.payload.get("idea_id")
    if type(idea_id) is not int or (idea := db.get(OdysseusIdea, idea_id)) is None:
        raise ValueError("Unknown idea")
    if approval.kind == "spend_proposal" and idea.evidence.get("spend_approval_id") == approval.id:
        idea.owner_decision = decision.value
    elif approval.kind == "test_plan" and any(test.get("approval_id") == approval.id for test in idea.tests):
        idea.tests = [
            test | {"owner_decision": decision.value} if test.get("approval_id") == approval.id else test
            for test in idea.tests
        ]
    else:
        raise ValueError("Approval is not linked to this idea")
    idea.updated_at = utcnow()


def record_test(db: Session, idea: OdysseusIdea, outcome: str, note: str) -> None:
    test = {"result": outcome, "note": note, "recorded_at": utcnow().isoformat()}
    idea.tests = [*idea.tests, test]
    db.add(OdysseusExperience(
        kind="idea_test", context={"idea_id": idea.id, "idea_kind": idea.kind},
        action={"type": "owner_report", "est_cost_eur": constitution.BUDGET_EUR},
        outcome=test,
    ))
    measure_idea(db, idea)


def portfolio_data(
    ideas: list[OdysseusIdea], previous: dict[int, float] | None = None, *, card_ranks: dict | None = None,
) -> list[dict]:
    rows = [
        {"id": idea.id, "title": idea.title, "stage": idea.stage, "score": idea.score,
         "change": idea.score - previous[idea.id] if previous is not None and idea.id in previous else None,
         "reason": idea.kill_reason, "tests": idea.tests, "owner_decision": idea.owner_decision,
         "needs_spend": idea.needs_spend, "est_cost_eur": idea.est_cost_eur, **ranking_data(idea, card_ranks)}
        for idea in ideas
    ]
    return rank(rows, ranking_key)


def render_portfolio(rows: list[dict]) -> str:
    lines = ["## Portfolio", "",
             "| Idea | Stage | Success chance | Value per owner hour if yes | Expected profit per owner hour | Monthly revenue | Monthly cost | Owner hours/month | Evidence score | Change |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        change = "—" if row["change"] is None else f'{row["change"]:+.3f}'
        title = " ".join(row["title"].split()).replace("|", "\\|")
        revenue = row["est_monthly_revenue_eur_range"]
        revenue_text = "—" if revenue is None else f"€{revenue[0]:g}–€{revenue[1]:g}"
        lines.append(
            f'| {row["id"]}. {title} | {row["stage"]} | {row["success_chance"]:.0%} '
            f'| €{row["value_if_yes_per_owner_hour_eur"]:.2f} | €{row["expected_profit_per_owner_hour"]:.2f} '
            f'| {revenue_text} | €{row["est_monthly_cost_eur"]:g} '
            f'| {row["est_owner_hours_per_month"]:g} | {row["score"]:.3f} | {change} |'
        )
    for row in rows:
        if row["reason"]:
            lines.append(f'\n- **{row["title"]}** · {row["reason"]}')
        for test in row["tests"]:
            if "result" in test:
                lines.append(f'\n- **{row["title"]}** · {test["result"]} test · {test["note"]}')
    return "\n".join(lines)
