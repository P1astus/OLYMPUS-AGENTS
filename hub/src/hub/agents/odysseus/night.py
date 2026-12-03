"""Source-backed nightly market research."""

import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Literal
from urllib.parse import urlsplit

from agents.strict_schema import ensure_strict_json_schema
from pydantic import BaseModel, Field
from sqlmodel import Session

from hub.config import get_settings
from hub.core.briefs import publish_brief, verify_numbers
from hub.core.codex_runner import CodexError, CodexUsageLimitError, run_codex
from hub.core.db import Brief, select, session, utcnow

from . import constitution, lessons, metrics, opportunities
from .experiments import running_experiment
from .ideas import measure_idea, open_arms, portfolio, portfolio_data, render_portfolio
from .sources import check_sources
from .runs import RunPaused, RunTracker
from .strategy import portfolio_product_prompt, prompt_data, prompt_prefix, strategy_values
from .settings import NonBlank, OdysseusSettings
from .store import (
    Confidence,
    FindingKind,
    OdysseusExperience,
    OdysseusFinding,
    OdysseusLesson,
    OdysseusIdea,
    load_playbook,
    merge_questions,
    question_key,
    save_version,
)

log = logging.getLogger(__name__)


class Finding(BaseModel):
    market: NonBlank
    topic: NonBlank
    kind: FindingKind
    claim: NonBlank = Field(max_length=300)
    source_title: NonBlank
    source_url: str
    confidence: Confidence
    idea_id: int | None = None
    question_category: FindingKind | None = None
    question: str | None = None
    hard_blocker: Literal["legal", "cost", "no_demand"] | None = None


class Offer(BaseModel):
    name: NonBlank
    market: NonBlank
    for_whom: NonBlank
    problem: NonBlank
    what_we_deliver: NonBlank
    price_eur_range: NonBlank
    why_now: NonBlank
    risks: NonBlank
    evidence_urls: list[str]


class IdeaQuestion(BaseModel):
    idea_id: int
    question: NonBlank
    question_category: FindingKind


class NightResult(BaseModel):
    findings: list[Finding]
    offers: list[Offer] = Field(max_length=3)
    answered_questions: list[IdeaQuestion]
    new_questions: list[IdeaQuestion]
    sources_read: int | None = Field(default=None, ge=0)


class CriticResult(BaseModel):
    contradictions: list[list[int]]


def is_source_url(url: str) -> bool:
    if re.search(r"[\s\\<>]", url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def finding_candidates(
    findings: list[Finding], past: list[OdysseusFinding], questions: list[metrics.Question], limit: int,
) -> list[tuple[Finding, metrics.Question | None, str | None]]:
    seen = {(row.source_url, question_key(row.claim)) for row in past}
    candidates = []
    eligible = 0
    for finding in findings:
        matching = [
            arm for arm in questions
            if (finding.idea_id is None or finding.idea_id == arm.idea_id)
            and (finding.question_category is None or finding.question_category == arm.question_category)
            and (finding.question is None or question_key(finding.question) == arm.key[1])
        ]
        arm = matching[0] if len(matching) == 1 else None
        key = finding.source_url, question_key(finding.claim)
        reason = None
        if not is_source_url(finding.source_url):
            reason = "no_source"
        elif arm is None:
            reason = "invalid_question"
        elif key in seen:
            reason = "duplicate"
        elif eligible >= limit:
            reason = "source_limit"
        else:
            seen.add(key)
            eligible += 1
        candidates.append((finding, arm, reason))
    return candidates


def finding_row(finding: Finding, arm: metrics.Question) -> OdysseusFinding:
    return OdysseusFinding(**(finding.model_dump(exclude={"question", "hard_blocker"}) | {
        "idea_id": arm.idea_id, "question_category": arm.question_category,
    }))


def valid_offers(offers: list[Offer], capabilities: list[str]) -> list[dict]:
    def keywords(text: str) -> set[str]:
        return set(re.findall(r"\w+", text.casefold())) - {"a", "an", "and", "assistant", "idea", "the"}

    capability_words = [
        keywords(part)
        for capability in capabilities
        for part in re.split(r"\s+and\s+|/", capability, flags=re.IGNORECASE)
    ]
    accepted = []
    for offer in offers:
        evidence = list(dict.fromkeys(url for url in offer.evidence_urls if is_source_url(url)))
        delivery = keywords(offer.what_we_deliver)
        if evidence and any(words and words <= delivery for words in capability_words):
            accepted.append(offer.model_dump() | {"evidence_urls": evidence})
    return accepted


def merge_offers(previous: list[dict], incoming: list[dict]) -> list[dict]:
    by_name = {offer["name"].casefold(): offer for offer in previous + incoming}
    return sorted(by_name.values(), key=lambda offer: -len(offer["evidence_urls"]))[:5]


def _line(text: str) -> str:
    return " ".join(text.split())


def source_link(title: str, url: str) -> str:
    label = _line(title).replace("[", "(").replace("]", ")")
    target = url.replace("(", "%28").replace(")", "%29")
    return f"[{label}]({target})"


def render_list(items: list[str], empty: str) -> str:
    return "\n".join(f"- {_line(item)}" for item in items) or empty


def render_offers(offers: list[dict]) -> str:
    lines = []
    for index, offer in enumerate(offers, 1):
        evidence = ", ".join(source_link(f"Source {i}", url) for i, url in enumerate(offer["evidence_urls"], 1))
        lines.append(
            f'{index}. **{_line(offer["name"])}** · {_line(offer["market"])} · {_line(offer["price_eur_range"])} EUR '
            f'· {_line(offer["for_whom"])}. {_line(offer["what_we_deliver"])}. {evidence}'
        )
    return "\n".join(lines) or "No sourced offers yet."


def render_night(questions: list[str], findings: list[dict], playbook: dict) -> str:
    by_market: dict[str, list[str]] = {}
    country_counts = {"NL": 0, "PL": 0, "other": 0}
    for finding in findings:
        market = finding["market"]
        if re.search(r"\b(netherlands|nl)\b", market, re.IGNORECASE):
            country_counts["NL"] += 1
        elif re.search(r"\bpoland\b", market, re.IGNORECASE):
            country_counts["PL"] += 1
        else:
            country_counts["other"] += 1
        link = source_link(finding["source_title"], finding["source_url"])
        by_market.setdefault(market, []).append(
            f'{_line(finding["claim"])} ({finding["confidence"]}) · {link}'
        )
    sections = [
        "## Questions researched\n\n" + render_list(questions, "No open questions."),
        "## Findings",
        "Sources by country: " + " · ".join(f"{country} {count}" for country, count in country_counts.items()),
        *(
            f"### {_line(market)}\n\n" + render_list(items, "")
            for market, items in by_market.items()
        ),
    ]
    if not by_market:
        sections.append("No new sourced findings.")
    sections.extend([
        "## Current offers\n\n" + render_offers(playbook["offers"]),
        "## Open questions\n\n" + render_list(playbook["open_questions"], "No open questions."),
    ])
    return "\n\n".join(sections)


async def flag_contradictions(
    prefix: str, findings: list[OdysseusFinding], past: list[OdysseusFinding],
) -> list[tuple[int, int]]:
    if not findings or not past:
        return []

    def words(row: OdysseusFinding) -> set[str]:
        return set(re.findall(r"\w+", f"{row.topic} {row.claim}".casefold()))

    tokens = [(row, words(row)) for row in findings]

    def similarity(past_row: OdysseusFinding) -> float:
        past_words = words(past_row)
        return max(
            len(past_words & text) / len(past_words | text)
            + (row.market == past_row.market) + (row.kind == past_row.kind)
            for row, text in tokens
        )

    closest = sorted(past, key=similarity, reverse=True)[:30]
    past_ids = {row.id for row in closest}
    # Negative IDs identify the unpersisted proposals during this read-only call.
    new = {-index: row for index, row in enumerate(findings, 1)}
    prompt = prefix + (
        "Flag only direct contradictions between a new and a past finding about the same subject. "
        "Return pairs [new ID, past ID] from the supplied IDs. Return an empty list if none.\n"
        + json.dumps({
            "new": [row.model_dump(mode="json") | {"id": id_} for id_, row in new.items()],
            "past": [row.model_dump(mode="json") for row in closest],
        }, ensure_ascii=False)
    )
    result = await run_codex(
        prompt, ensure_strict_json_schema(CriticResult.model_json_schema()),
        label="odysseus:critic", search=False, effort=get_settings().codex_light_effort, allow_shell=False, mcp_tools=[], tag_prompt=False,
    )
    return sorted({
        (-pair[0] - 1, pair[1]) for pair in CriticResult.model_validate(result.output).contradictions
        if len(pair) == 2 and pair[0] in new and pair[1] in past_ids
    })


def record_evidence_use(
    db: Session, past: list[OdysseusFinding], offers: list[dict], reviewed_ids: set[int] | None = None,
) -> set[int]:
    urls = {url for offer in offers for url in offer["evidence_urls"]}
    cited = reviewed_ids or set()
    existing = {row.action["finding_id"] for row in db.exec(
        select(OdysseusExperience).where(OdysseusExperience.kind == "finding_use")
    )}
    used = existing & {row.id for row in past}
    for row in past:
        in_offer = row.idea_id in {None, 1} and row.source_url in urls
        if row.id in existing or (not in_offer and row.id not in cited):
            continue
        used.add(row.id)
        db.add(OdysseusExperience(
            kind="finding_use", context={"idea_id": row.idea_id, "question_category": row.question_category},
            action={"finding_id": row.id}, outcome={"offer": in_offer, "review": row.id in cited},
        ))
    return used


def update_questions(
    ideas: list[OdysseusIdea], playbook: dict, research: NightResult,
    answered: set[tuple[int, str]], arms: list[metrics.Question],
) -> dict:
    researched = {arm.idea_id for arm in arms}
    additions = {}
    for item in research.new_questions:
        if item.idea_id in researched and (item.idea_id, question_key(item.question)) not in answered:
            additions.setdefault(item.idea_id, []).append(item.model_dump(exclude={"idea_id"}))
    for idea in ideas:
        if idea.id == 1 or idea.id not in researched:
            continue
        previous = [item for item in idea.evidence.get("open_questions", [])
                    if (idea.id, question_key(item["question"])) not in answered]
        items = {question_key(item["question"]): item for item in previous + additions.get(idea.id, [])}
        allowed = merge_questions([item["question"] for item in items.values()])
        idea.evidence = idea.evidence | {"open_questions": [items[question_key(q)] for q in allowed]}
    initial = [q for q in playbook["open_questions"] if (1, question_key(q)) not in answered]
    followups = additions.get(1, [])
    questions = merge_questions(initial, [item["question"] for item in followups])
    categories = {
        **{arm.key[1]: arm.question_category for arm in open_arms(ideas, playbook) if arm.idea_id == 1},
        **{question_key(item["question"]): item["question_category"] for item in followups},
    }
    return {"open_questions": questions, "question_categories": {
        question_key(q): categories[question_key(q)] for q in questions if question_key(q) in categories
    }}


# Long, search-heavy steps in deep mode get more time than the default Codex timeout.
DEEP_STEP_TIMEOUT_S = 45 * 60


async def run_night(
    settings: OdysseusSettings, *,
    scout_after_research: Callable[[OdysseusSettings, list[dict]], Awaitable[None]] | None = None,
    tracker: RunTracker | None = None,
) -> Brief | None:
    started = utcnow()
    normal = tracker is not None and tracker.mode == "normal"
    with session() as db:
        playbook = load_playbook(db)
        snapshot = playbook.data
        strategy = strategy_values(snapshot, source_limit=settings.max_sources_per_night, effort=get_settings().codex_effort)
        if tracker:
            strategy |= {
                "max_sources_per_night": constitution.RESEARCH_MODES[tracker.mode]["max_sources"],
                "research_effort": get_settings().codex_light_effort if normal else get_settings().codex_effort,
            }
        strategy_version = playbook.version
        experiment = running_experiment(db)
        experiment_id = experiment.id if experiment else None
        ideas = portfolio(db)
        history = list(db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "research_question")))
        arms = metrics.pick_questions(open_arms(ideas, snapshot, card_ranks=opportunities.idea_card_ranks(db)), history, strategy["questions_per_night"])
        subjects = [idea.model_dump(mode="json") for idea in ideas if any(arm.idea_id == idea.id for arm in arms)]
        rules = portfolio_product_prompt() if any(idea["kind"] == "website" for idea in subjects) else None
        prefix = prompt_prefix(db, strategy, rules=rules)
        markets_by_idea = {idea.id: idea.markets for idea in ideas}
        existing_lessons = [row.model_dump(mode="json") for row in db.exec(
            select(OdysseusLesson).where(OdysseusLesson.status.in_(["active", "pending"]))
        )]
    questions = [arm.question for arm in arms]
    source_limit = strategy["max_sources_per_night"]
    research_depth = (
        "Use the source budget to investigate each question in depth. Compare official data with "
        "direct evidence from businesses, check material claims against independent sources, "
        "and look for findings that challenge the case for each offer. "
        if tracker and tracker.mode == "deep" else ""
    )
    prompt = (
        prefix + "Research the supplied questions. Prioritise evidence that helps identify which ideas can "
        "earn soonest at the highest expected profit per owner hour. For every finding include idea_id, the question verbatim, "
        "question_category from its research arm, market, topic, kind, a direct URL, title, and confidence. "
        "Kinds include demand for buyer demand and channel for a reachable buying channel. "
        "Set hard_blocker to legal, cost or no_demand only for a directly reported and decisive barrier. "
        "Use null for ordinary risks, prices and other observations. "
        "Prefer official statistics, regulators and registries. Dutch and Polish sources are welcome. "
        + research_depth
        + f"Read at most {source_limit} distinct pages. Report the number actually read in sources_read. "
        "Keep claims within 300 characters. Suggest up to three offers "
        "for idea 1, quoting a listed capability in what_we_deliver and distinguishing proposed from "
        "published prices. Cite evidence for each offer. Copy the researched arms verbatim into answered_questions "
        "only when a finding answers them. Give the idea_id and category for each new question.\n"
        + json.dumps({
            "questions": [{"idea_id": arm.idea_id, "question": arm.question, "question_category": arm.question_category}
                          for arm in arms], "ideas": subjects,
            "playbook": prompt_data(snapshot, strategy), "markets": settings.markets,
            "our_capabilities": settings.our_capabilities,
        }, ensure_ascii=False)
    )
    if arms:
        if tracker:
            for index, question in enumerate(questions):
                tracker.step(f"Researching: {question}", passes=int(index == 0))
        result = await run_codex(
            prompt, ensure_strict_json_schema(NightResult.model_json_schema()),
            label="odysseus:night", search=True, effort=strategy["research_effort"], allow_shell=False, mcp_tools=[], tag_prompt=False,
            # Deep research reads up to 60 sources; the 02:00 run timed out at the default 15 minutes.
            timeout_s=None if normal else DEEP_STEP_TIMEOUT_S,
        )
        research = NightResult.model_validate(result.output)
    else:
        research = NightResult(findings=[], offers=[], answered_questions=[], new_questions=[])
    with session() as db:
        past = list(db.exec(select(OdysseusFinding)))
    candidates = finding_candidates(research.findings, past, arms, source_limit)
    urls = [finding.source_url for finding, _, reason in candidates if reason is None]
    health = await check_sources(urls) if urls else {}
    sources = []
    kept = []
    kept_arms = set()
    for finding, arm, reason in candidates:
        alive = health.get(finding.source_url) if reason is None else None
        if reason is None and not alive:
            reason = "dead_link"
        host = metrics.domain(finding.source_url)
        experience = OdysseusExperience(
            kind="source",
            context={"idea_id": arm.idea_id if arm else finding.idea_id, "market": finding.market,
                     "sector": finding.topic, "question_category": arm.question_category if arm else finding.question_category,
                     "domain": host, "search_tactic": strategy.get("search_tactics", []), "strategy_version": strategy_version},
            action={"url": finding.source_url, "claim": finding.claim, "question": arm.question if arm else finding.question},
            outcome={"kept": reason is None, "reason": reason, "link_alive": alive,
                     "primary": metrics.primary_source(host), "hard_blocker": finding.hard_blocker
                     if finding.confidence == "reported" else None},
        )
        sources.append(experience)
        if reason is None:
            kept.append((finding_row(finding, arm), experience))
            kept_arms.add(arm.key)
    findings = [row for row, _ in kept]
    if tracker:
        kept_urls = {row.source_url for row in findings}
        cited_urls = {row.source_url for row in research.findings if is_source_url(row.source_url)}
        read_count = max(len(cited_urls), research.sources_read or 0)
        if arms:
            tracker.step(
                f"Read {read_count} sources, kept {len(kept_urls)}", sources_read=read_count,
                sources_kept=len(kept_urls),
                primary_sources=sum(metrics.primary_source(metrics.domain(url)) for url in kept_urls),
            )
        else:
            tracker.step("There are no open market questions to research")
    pause: CodexUsageLimitError | RunPaused | None = None
    try:
        if tracker and not normal and findings and past:
            await tracker.check_usage(settings)
            tracker.step("Checking new findings against earlier evidence", passes=1)
        flags = None if normal else await flag_contradictions(prefix, findings, past)
    except (CodexError, RunPaused) as error:
        if isinstance(error, (CodexUsageLimitError, RunPaused)):
            pause = error
        log.warning("Odysseus critic unavailable", exc_info=True)
        flags = None
    claimed = {(item.idea_id, question_key(item.question), item.question_category) for item in research.answered_questions}
    answered = {arm.key for arm in arms if arm.key in kept_arms and (*arm.key, arm.question_category) in claimed}
    evidence_urls = {row.source_url for row in [*past, *findings] if row.idea_id in {None, 1}}
    offers = valid_offers([
        offer.model_copy(update={"evidence_urls": [url for url in offer.evidence_urls if url in evidence_urls]})
        for offer in research.offers
    ], settings.our_capabilities)
    questions_log = []
    for arm in arms:
        markets = markets_by_idea[arm.idea_id]
        targeted = [market for market in markets if market.casefold().split(" (", 1)[0] in arm.question.casefold()]
        active_markets = targeted or markets
        questions_log.append(OdysseusExperience(
            kind="research_question",
            context={"idea_id": arm.idea_id, "question_category": arm.question_category,
                     "markets": active_markets, "market": active_markets[0] if len(active_markets) == 1 else None,
                     "search_tactic": strategy.get("search_tactics", []), "strategy_version": strategy_version},
            action={"question": arm.question}, outcome={"answered": arm.key in answered},
        ))

    with session() as db:
        outreach_history = list(db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_outcome",
            OdysseusExperience.created_at >= started - timedelta(days=28),
        ).order_by(OdysseusExperience.id)))

    experience_refs = {-i: row for i, row in enumerate([*sources, *questions_log], 1)}
    lesson_result = lessons.LessonResult(changes=[])
    if not normal and pause is None and (experience_refs or outreach_history):
        try:
            if tracker:
                await tracker.check_usage(settings)
                tracker.step("Looking for lessons from sources and previous outreach", passes=1)
            lesson_result = await lessons.propose_lessons(
                prefix,
                [row.model_dump(mode="json") | {"id": ref} for ref, row in experience_refs.items()]
                + [row.model_dump(mode="json") for row in outreach_history],
                existing_lessons,
            )
        except (CodexError, RunPaused) as error:
            if isinstance(error, (CodexUsageLimitError, RunPaused)):
                pause = error
            log.warning("Odysseus lesson synthesis unavailable", exc_info=True)

    scout_error: Exception | None = None
    if not normal and pause is None and scout_after_research:
        try:
            await scout_after_research(settings, [row.model_dump(mode="json") for row in findings])
        except Exception as error:
            scout_error = error

    with session() as db:
        current = load_playbook(db)
        ideas = portfolio(db)
        by_id = {idea.id: idea for idea in ideas}
        previous = {idea.id: idea.score for idea in ideas}
        db.add_all([*findings, *sources, *questions_log])
        db.flush()
        for finding, experience in kept:
            experience.outcome = experience.outcome | {"finding_id": finding.id}
        contradictions = [(findings[index].id, prior_id) for index, prior_id in flags or []]
        used_ids = record_evidence_use(db, past, offers) if arms else set()
        merged_offers = merge_offers(current.data["offers"], offers)
        researched_ids = {arm.idea_id for arm in arms}
        blockers = {finding.id for finding, experience in kept if experience.outcome["hard_blocker"]}
        advanced = sum(measure_idea(db, by_id[idea_id], researched=True, blocker_ids=blockers)
                       for idea_id in researched_ids)
        updated = current.data | {
            **update_questions(ideas, current.data, research, answered, arms),
            "offers": merged_offers,
        }
        version = save_version(db, current, updated).version if arms else current.version
        rows = [row.model_dump(mode="json") for row in findings]
        if normal:
            db.commit()
            if scout_after_research:
                await scout_after_research(settings, rows)
            return None
        ids = [row.id for row in questions_log]
        completed = utcnow()
        cost = metrics.cost_data(db, started, completed, len(findings))
        money = metrics.money_data(db, ideas, completed)
        date = metrics.night_date(started)
        previous_dates = {row.get("night_date") for row in db.exec(
            select(OdysseusExperience.context).where(OdysseusExperience.kind == "night")
        )}
        ref_ids = {ref: row.id for ref, row in experience_refs.items()}
        changes = [change.model_copy(update={
            "support_ids": [ref_ids.get(id_, id_) for id_ in change.support_ids],
            "against_ids": [ref_ids.get(id_, id_) for id_ in change.against_ids],
        }) for change in lesson_result.changes]
        scorecard = metrics.compute_scorecard(
            sources, questions_log, findings, past, used_ids, contradictions, advanced, len(researched_ids), cost,
            money=money["money_metric"],
        ) | {"critic_completed": flags is not None, "research_completed": bool(arms)}
        lesson_events = lessons.apply_lessons(db, changes, len(previous_dates | {date}))
        idea_rows = portfolio_data(ideas, previous, card_ranks=opportunities.idea_card_ranks(db))
        for question in questions_log:
            question.score = scorecard["score"]
        db.add(OdysseusExperience(
            kind="night", context={"night_date": date, "strategy_version": strategy_version, "experiment_id": experiment_id},
            action={"question_ids": ids, "started_at": started.isoformat()},
            outcome=scorecard, score=scorecard["score"],
        ))
        outreach = opportunities.report_data(db, started - timedelta(days=1))
        data = {
            "opportunities": outreach, "questions": questions, "findings": rows, "offers": updated["offers"], "playbook_version": version,
            "findings_count": len(rows), "offer_ideas_count": len(offers),
            "scorecard": scorecard, "money": money, "portfolio": idea_rows, "lessons": lesson_events,
        }
        summary = f"Researched {len(questions)} questions. {len(rows)} new findings, {len(offers)} offer ideas."
        data["questions_count"] = len(questions)
        if verify_numbers(summary, data):
            raise ValueError("Night report summary contains unsupported numbers")
        links = {row["source_url"]: row["source_title"] for row in rows}
        for offer in updated["offers"]:
            for url in offer["evidence_urls"]:
                links.setdefault(url, offer["name"])
        body = "\n\n".join([
            metrics.render_money_card(money, scorecard["score"]),
            metrics.render_scorecard(scorecard), render_portfolio(idea_rows), lessons.render_lessons(lesson_events),
            opportunities.render_report(outreach), render_night(questions, rows, updated),
        ])
        brief = await publish_brief(
            db, agent="odysseus", kind="daily", title="Night report", summary=summary,
            body=body, data=data, sources=[{"title": title, "url": url} for url, title in links.items()],
        )
    if scout_error:
        raise scout_error
    if pause and tracker:
        raise pause
    return brief
