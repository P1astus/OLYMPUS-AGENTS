"""Measure nightly results and choose research arms from their recorded scores."""

import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import mean, median
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from hub.config import get_settings
from hub.core.briefs import verify_numbers
from hub.core.db import CodexRun, utcnow

from . import constitution
from .ranking import rank
from .store import OdysseusExperience, OdysseusFinding, OdysseusIdea, OdysseusMilestone, OdysseusMoney, question_key

STAGE_PROBABILITIES = {
    "proposed": 0.02, "researching": 0.05, "testing": 0.15, "promising": 0.35,
    "parked": 0.0, "killed": 0.0,
}
MONEY_WINDOW_DAYS = 28
DEFAULT_OWNER_HOURS_PER_MONTH = 20


@dataclass(frozen=True)
class Question:
    idea_id: int
    question: str
    question_category: str
    expected_profit_per_owner_hour: float = 0.0
    success_chance: float = 0.0
    value_if_yes_per_owner_hour_eur: float = 0.0

    @property
    def key(self) -> tuple[int, str]:
        return self.idea_id, question_key(self.question)


def domain(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
        return host[4:] if host.startswith("www.") else host
    except ValueError:
        return ""


def primary_source(host: str) -> bool:
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in constitution.PRIMARY_SOURCE_DOMAINS)


BANDIT_SCORE_FLOOR = -sum(constitution.SCORE_PENALTIES.values())


def pick_questions(
    questions: list[Question], history: list[OdysseusExperience], count: int,
    rng: random.Random | None = None,
) -> list[Question]:
    rng = rng or random.Random()
    scores: dict[tuple[int, str], list[float]] = {}
    floor = BANDIT_SCORE_FLOOR
    span = sum(constitution.SCORE_WEIGHTS.values()) - floor
    for row in history:
        key = row.context["idea_id"], question_key(row.action["question"])
        scores.setdefault(key, []).append(min(1, max(0, (row.score - floor) / span)))
    remaining = list(questions)
    chosen = []
    # Learn from past research while using the idea ranking as a bounded prior.
    def arm_key(arm: Question) -> tuple[float, float]:
        return arm.success_chance, arm.value_if_yes_per_owner_hour_eur

    ordered = rank(dict.fromkeys(map(arm_key, remaining)), lambda key: key)
    priors = {key: 1 - index / (len(ordered) - 1) for index, key in enumerate(ordered)} if len(ordered) > 1 else {}

    def posterior(arm: Question) -> tuple[float, float]:
        outcomes = scores.get(arm.key, [])
        successes = sum(outcomes)
        alpha, beta = 1.0, 1.0
        if priors:
            prior = priors[arm_key(arm)]
            alpha += 6 * prior
            beta += 6 * (1 - prior)
        return alpha + successes, beta + len(outcomes) - successes

    def average(arm: Question) -> float:
        alpha, beta = posterior(arm)
        return alpha / (alpha + beta)

    for _ in range(min(count, len(remaining))):
        if rng.random() < constitution.EXPLORE_RATE:
            best = max(map(average, remaining))
            alternatives = [arm for arm in remaining if average(arm) < best]
            arm = rng.choice(alternatives or remaining)
        else:
            arm = max(remaining, key=lambda option: rng.betavariate(*posterior(option)))
        chosen.append(arm)
        remaining.remove(arm)
    return chosen


def idea_economics(idea: OdysseusIdea) -> dict:
    probability = STAGE_PROBABILITIES.get(idea.stage, 0.0)
    revenue = idea.est_monthly_revenue_eur_range
    cost = idea.est_monthly_cost_eur
    if cost is None:
        cost = idea.est_cost_eur
    hours = idea.est_owner_hours_per_month or DEFAULT_OWNER_HOURS_PER_MONTH
    expected_profit = mean(revenue) * probability - cost if probability and revenue else 0.0
    return {
        "est_monthly_revenue_eur_range": revenue, "stage_probability": probability,
        "est_monthly_cost_eur": cost, "est_owner_hours_per_month": hours,
        "expected_profit_month_eur": expected_profit,
        "expected_profit_per_owner_hour": expected_profit / hours,
    }


def money_data(db: Session, ideas: list[OdysseusIdea], now: datetime | None = None) -> dict:
    end = now or utcnow()
    start = end - timedelta(days=MONEY_WINDOW_DAYS)
    amounts = defaultdict(lambda: {"income": Decimal(0), "cost": Decimal(0)})
    for row in db.exec(select(OdysseusMoney).where(OdysseusMoney.created_at >= start,
                                                  OdysseusMoney.created_at <= end)):
        amounts[row.idea_id][row.kind] += Decimal(str(row.amount_eur))
    income = sum((row["income"] for row in amounts.values()), Decimal(0))
    profit = income - sum((row["cost"] for row in amounts.values()), Decimal(0))
    milestones = list(db.exec(select(OdysseusMilestone).where(
        OdysseusMilestone.created_at >= start, OdysseusMilestone.created_at <= end,
    ).order_by(OdysseusMilestone.created_at, OdysseusMilestone.id)))
    target = constitution.MONEY["target_profit_eur_per_month"]
    values = constitution.MONEY["milestones"]
    components = {
        "realised": float(min(1, max(0, profit / target))),
        "pipeline": min(1.0, sum(max(0, idea_economics(idea)["expected_profit_month_eur"]) for idea in ideas) / target),
        "milestones": max((values[row.milestone] for row in milestones), default=0.0),
    }
    mix = constitution.MONEY["with_revenue" if income > 0 else "before_revenue"]
    titles = {idea.id: idea.title for idea in ideas}
    return {
        "window_days": MONEY_WINDOW_DAYS, "profit_28d_eur": float(profit),
        "income_28d_eur": float(income), "money_metric": sum(components[key] * weight for key, weight in mix.items()),
        "components": components,
        "per_idea": [
            {"idea_id": idea_id, "title": titles.get(idea_id), "profit_eur": float(row["income"] - row["cost"])}
            for idea_id, row in sorted(amounts.items(), key=lambda item: item[0] or 0)
        ],
        "milestones": [row.model_dump(mode="json") for row in milestones],
    }


def render_money_card(money: dict, score: float | None, *, score_label: str = "Night score") -> str:
    display = money | {
        "money_metric_display": round(money["money_metric"], 3),
        "score_display": None if score is None else round(score, 3),
        "idea_titles": [f'Idea {row["title"]}' for row in money["per_idea"] if row["title"]],
        "milestone_notes": [f'Note {row["note"]}' for row in money["milestones"] if row["note"]],
    }
    score_text = "—" if score is None else f'{display["score_display"]:.3f}'
    def euros(amount: float) -> str:
        return f"€{Decimal(str(amount)):.2f}"

    lines = [
        "## Money", "",
        f'Profit over the last {money["window_days"]} days · {euros(money["profit_28d_eur"])}',
        f'Money metric · {display["money_metric_display"]:.3f}',
        f"{score_label} · {score_text}",
        "", "### Profit by idea",
    ]
    for row in money["per_idea"]:
        label = "Unassigned" if row["idea_id"] is None else f'Idea {row["idea_id"]}'
        title = f' · {" ".join(row["title"].split())}' if row["title"] else ""
        lines.append(f'- {label}{title} · {euros(row["profit_eur"])}')
    if not money["per_idea"]:
        lines.append("No recorded income or costs.")
    lines.extend(["", "### Milestones reached"])
    for row in money["milestones"]:
        note = f' · {" ".join(row["note"].split())}' if row["note"] else ""
        lines.append(f'- Idea {row["idea_id"]} · {row["milestone"].replace("_", " ")}{note}')
    if not money["milestones"]:
        lines.append("No milestones recorded in this period.")
    card = "\n".join(lines)
    if verify_numbers(card, display):
        raise ValueError("Money card contains unsupported numbers")
    return card


def ratio(part: int, total: int) -> float:
    return part / total if total else 0.0


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def night_date(value: datetime) -> str:
    return as_utc(value).astimezone(ZoneInfo(get_settings().timezone)).date().isoformat()


def nights_between(db: Session, start: datetime, end: datetime) -> list[OdysseusExperience]:
    rows = db.exec(select(OdysseusExperience).where(
        OdysseusExperience.kind == "night", OdysseusExperience.created_at >= start,
        OdysseusExperience.created_at < end,
    ).order_by(OdysseusExperience.created_at, OdysseusExperience.id))
    # Keep the first completed report per scheduled date for comparisons.
    by_date = {}
    for row in rows:
        by_date.setdefault(row.context.get("night_date") or night_date(row.created_at), row)
    return list(by_date.values())


def average_scorecard(nights: list[OdysseusExperience]) -> dict:
    names = [*constitution.SCORE_WEIGHTS, *constitution.SCORE_PENALTIES]
    averages = {}
    for name in names:
        values = [row.outcome["metrics"][name] for row in nights if name in row.outcome["metrics"]]
        averages[name] = mean(values) if values else None
    return {
        "nights": len(nights),
        "score": mean(row.score for row in nights) if nights else None,
        "metrics": averages,
    }


def completed_research(night: OdysseusExperience) -> bool:
    return night.outcome.get("research_completed", True) and night.outcome.get("critic_completed", True)


def cost_data(db: Session, started: datetime, ended: datetime, kept: int) -> dict:
    runs = db.exec(select(CodexRun).where(
        CodexRun.label.startswith("odysseus:"), CodexRun.created_at >= started, CodexRun.created_at < ended,
    ))
    tokens = sum(run.input_tokens + run.output_tokens for run in runs)
    previous = nights_between(db, started - timedelta(weeks=4), started)
    samples = [sample for row in previous if (sample := row.outcome.get("tokens_per_finding")) is not None]
    baseline = median(samples) if samples else None
    cost = tokens / kept if kept else None
    # Normalize a nonnegative ratio to [0, 1], with median cost at 0.5.
    normalized = cost / (cost + baseline) if cost and baseline is not None else 0.0
    if tokens and not kept:
        normalized = 1.0
    return {"tokens": tokens, "tokens_per_finding": cost, "median_tokens_per_finding": baseline,
            "cost": normalized}


def compute_scorecard(
    sources: list[OdysseusExperience], questions: list[OdysseusExperience],
    kept: list[OdysseusFinding], past: list[OdysseusFinding], used_ids: set[int],
    contradictions: list[tuple[int, int]], advanced: int, researched_ideas: int, cost: dict,
    *, money: float = 0.0,
) -> dict:
    past_domains = {domain(row.source_url) for row in past}
    past_claims = {question_key(row.claim) for row in past}
    new_domains = {domain(row.source_url) for row in kept}
    new_claims = {question_key(row.claim) for row in kept}
    metrics = {
        "money": money,
        "yield": ratio(len(kept), len(sources)),
        "primary_share": ratio(sum(row.outcome["primary"] for row in sources if row.outcome["kept"]), len(kept)),
        "novelty": ratio(len(new_domains - past_domains) + len(new_claims - past_claims), 2 * len(kept)),
        "downstream_use": ratio(len(used_ids), len(past)),
        "resolution": ratio(sum(row.outcome["answered"] for row in questions), len(questions)),
        "idea_progress": ratio(advanced, researched_ideas),
        "dead_link_rate": ratio(sum(row.outcome["reason"] == "dead_link" for row in sources),
                                sum(row.outcome["link_alive"] is not None for row in sources)),
        "contradiction_rate": ratio(len({new for new, _ in contradictions}), len(kept)),
        "cost": cost["cost"],
    }
    score = sum(metrics[name] * weight for name, weight in constitution.SCORE_WEIGHTS.items())
    score -= sum(metrics[name] * weight for name, weight in constitution.SCORE_PENALTIES.items())
    return {"score": score, "metrics": metrics, **{key: value for key, value in cost.items() if key != "cost"},
            "contradictions": [list(pair) for pair in contradictions]}


def render_scorecard(current: dict, previous: dict | None = None) -> str:
    def number(value: float | None) -> str:
        return "—" if value is None else f"{value:.3f}"

    values = {"score": current["score"], **current["metrics"]}
    comparison = {} if previous is None else {"score": previous["score"], **previous["metrics"]}
    headers = ["Metric", "Night"] if previous is None else ["Metric", "This week", "Previous week"]
    rows = [headers, ["---"] * len(headers)]
    for name, value in values.items():
        row = [name.replace("_", " ").capitalize(), number(value)]
        if previous is not None:
            row.append(number(comparison[name]))
        rows.append(row)
    return "## Scorecard\n\n" + "\n".join("| " + " | ".join(row) + " |" for row in rows)
