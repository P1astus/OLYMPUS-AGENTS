"""Weekly synthesis, measured strategy experiments, and owner-reviewed proposals."""

import json
from datetime import timedelta

from agents.strict_schema import ensure_strict_json_schema
from pydantic import BaseModel, Field

from hub.config import get_settings
from hub.core.briefs import publish_brief, verify_numbers
from hub.core.codex_runner import run_codex
from hub.core.db import Approval, Brief, begin_immediate, select, session, utcnow
from hub.core.notify import notifier

from . import constitution, experiments, ideas, lessons, metrics, opportunities
from .memory import already_done
from .night import Offer, merge_offers, record_evidence_use, render_list, render_offers, source_link, valid_offers
from .settings import NonBlank, OdysseusSettings
from .ranking import rank
from .runs import RunTracker
from .store import OdysseusExperience, OdysseusFinding, load_playbook, merge_questions, question_key, save_version
from .strategy import prompt_data, prompt_prefix, strategy_values


class CodeProposal(BaseModel):
    title: NonBlank
    why: NonBlank
    change: NonBlank


class ReviewResult(BaseModel):
    hypotheses: list[str]
    learned: list[str]
    open_questions: list[str]
    offers: list[Offer] = Field(max_length=5)
    code_proposals: list[CodeProposal] = Field(max_length=2)
    experiment: experiments.ExperimentProposal | None = None
    new_ideas: list[ideas.IdeaProposal] = Field(default_factory=list)
    tests: list[ideas.TestPlan] = Field(default_factory=list)
    blockers: list[ideas.Blocker] = Field(default_factory=list)
    finding_ids: list[int] = Field(default_factory=list)
    idea_estimates: list[ideas.IdeaEstimate] = Field(default_factory=list)


async def run_review(settings: OdysseusSettings, *, tracker: RunTracker | None = None) -> Brief:
    now = utcnow()
    week = timedelta(days=7)
    with session() as db:
        playbook = load_playbook(db)
        snapshot = playbook.data
        strategy = strategy_values(snapshot, source_limit=settings.max_sources_per_night, effort=get_settings().codex_effort)
        current_nights = metrics.nights_between(db, now - week, now)
        current_card = metrics.average_scorecard(current_nights)
        baseline = metrics.average_scorecard([row for row in current_nights if metrics.completed_research(row)])
        previous_nights = metrics.nights_between(db, now - 2 * week, now - week)
        previous_card = metrics.average_scorecard(previous_nights)
        running = experiments.running_experiment(db)
        findings = [
            row.model_dump(mode="json") for row in db.exec(
                select(OdysseusFinding).where(OdysseusFinding.created_at >= now - week)
                .order_by(OdysseusFinding.id)
            )
        ]
        portfolio = ideas.portfolio(db)
        card_ranks = opportunities.idea_card_ranks(db)
        rows = rank((idea.model_dump(mode="json") | ideas.ranking_data(idea, card_ranks) for idea in portfolio),
                    ideas.ranking_key)
        stage_history = [row.model_dump(mode="json") for row in db.exec(
            select(OdysseusExperience).where(OdysseusExperience.kind == "idea_stage")
            .order_by(OdysseusExperience.id)
        )]
        prefix = prompt_prefix(db, strategy) + already_done(db)
        running_data = experiments.experiment_data(running) if running else None
    prompt = (
        prefix + "Review the playbook, portfolio, findings and scorecards. Rewrite hypotheses, learned, "
        "open_questions (idea 1), and offers (idea 1) based on results. Distinguish hypotheses from findings. "
        "Cite finding_ids used in your synthesis. Prioritise ideas and tests by predicted success chance. "
        "Break close ties by first-year value if they say yes per owner hour. Order questions by that priority. Keep up to five "
        "offers using supplied source links and quote a listed capability in what_we_deliver. "
        "Suggest up to two plain-language code proposals grounded in the evidence. "
        "Propose at most one experiment for the next available slot. Give its knob, new_value, hypothesis "
        "and expected_effect; use null when no experiment is warranted. Follow the knob schema. "
        f"Propose up to {constitution.MAX_NEW_IDEAS_PER_WEEK} new ideas, informed by the idea kinds in the "
        "stage history. Skip ideas already tried, including parked or killed ideas. For an idea close "
        "to a past idea, supply different_because in at most 200 characters. Name the difference as "
        "'Customer: dental clinics', 'Market: Poland', or 'Product: intake portal' and include it "
        "in the idea description. Use null when this does not apply. New ideas must reuse the owner's "
        "assets and be free to test. In each new idea's description state the recurring pain it removes and "
        "its size in staff hours per week or lost revenue per month. Cite evidence such as hiring ads for "
        "admin, customer service or planning, complaints about slow replies, or volume signals. Focus on the "
        "biggest pain the software can remove end to end inside the client's own systems. Price by monthly value. "
        "Give model_probability for the chance a business says yes, or null if unknown. If turning the idea into paid work would require money, give the "
        "upfront cost, expected return and reason as a spending proposal. "
        "Estimate monthly revenue as a low-to-high EUR range, monthly owner hours (1 to 160), and monthly "
        "EUR cost (zero if free to operate). Cite the supplied finding IDs supporting those estimates "
        "in estimate_finding_ids. For existing ideas put updates in idea_estimates using evidence from "
        "that idea. For new ideas cite relevant analogous evidence. Use null for unknown estimates on "
        "new ideas and omit updates without evidence. Draft zero-cost tests for ideas in testing only, "
        "starting with the highest success chance, using value per owner hour to break close ties. Include the validation "
        "method or draft asset. Use outward for anything public or involving contact, and describe the action "
        "and success measure for the owner. Flag a hard blocker only when a "
        "supplied reported finding for that idea directly documents a legal barrier, unavoidable cost, "
        "or lack of demand. Cite its finding ID.\n"
        + json.dumps({
            "playbook": prompt_data(snapshot, strategy), "findings": findings, "portfolio": rows,
            "idea_stage_history": stage_history, "scorecard": {"current": current_card, "previous": previous_card},
            "experiment": running_data, "knobs": constitution.STRATEGY_KNOBS,
            "our_capabilities": settings.our_capabilities,
        }, ensure_ascii=False)
    )
    if tracker:
        tracker.step("Reviewing the week's findings, outcomes, and strategy", passes=1)
    result = await run_codex(
        prompt, ensure_strict_json_schema(ReviewResult.model_json_schema()),
        label="odysseus:review", search=False, effort=get_settings().codex_effort, allow_shell=False, mcp_tools=[], tag_prompt=False,
    )
    review = ReviewResult.model_validate(result.output)
    source_titles = {row["source_url"]: row["source_title"] for row in findings}
    offer_sources = {row["source_url"] for row in findings if row["idea_id"] in {None, 1}}
    for offer in snapshot["offers"]:
        for url in offer["evidence_urls"]:
            source_titles.setdefault(url, offer["name"])
            offer_sources.add(url)
    offers = merge_offers([], valid_offers([
        offer.model_copy(update={"evidence_urls": [url for url in offer.evidence_urls if url in offer_sources]})
        for offer in review.offers
    ], settings.our_capabilities))

    with session() as db:
        begin_immediate(db)
        current = load_playbook(db)
        running = experiments.running_experiment(db)
        experiment_notes = []
        if running:
            strategy, note = experiments.finish_experiment(db, running, strategy, now)
            experiment_notes.append(note)
            if running.status == "reverted":
                current = save_version(db, current, current.data | {"strategy": strategy})
                db.flush()
                baseline = {"nights": constitution.EXPERIMENT_NIGHTS, "score": running.baseline_score,
                            "metrics": running.data["baseline_metrics"]}
        if running is None or running.status != "running":
            strategy, note = experiments.start_experiment(db, review.experiment, strategy, baseline, now)
            experiment_notes.append(note)

        original_questions = {question_key(q) for q in snapshot["open_questions"]}
        added_questions = [q for q in current.data["open_questions"] if question_key(q) not in original_questions]
        playbook = current.data | {
            "hypotheses": review.hypotheses, "learned": review.learned,
            "open_questions": merge_questions(added_questions, review.open_questions), "offers": offers,
        }
        if strategy != strategy_values(current.data, source_limit=settings.max_sources_per_night,
                                       effort=get_settings().codex_effort):
            playbook["strategy"] = strategy
        version = save_version(db, current, playbook).version
        portfolio = ideas.portfolio(db)
        previous = db.exec(select(Brief).where(Brief.agent == "odysseus", Brief.kind == "weekly")
                           .order_by(Brief.id.desc()).limit(1)).first()
        previous_scores = {item["id"]: item["score"] for item in previous.data.get("portfolio", [])} if previous else {}
        past = list(db.exec(select(OdysseusFinding)))
        recent_ids = {row["id"] for row in findings}
        record_evidence_use(db, past, offers, set(review.finding_ids) & recent_ids)
        recent_findings = {row.id: row for row in past if row.id in recent_ids}
        ideas.apply_blockers(db, review.blockers, portfolio, recent_findings)
        ideas.apply_estimates(review.idea_estimates, portfolio, recent_findings)
        ideas.check_flat_progress(db, portfolio)
        new_ideas, skipped_ideas = ideas.add_ideas(db, review.new_ideas, portfolio, recent_ids)
        test_plans = ideas.add_test_plans(db, review.tests, portfolio)
        code_approvals = [
            Approval(agent="odysseus", kind="code_proposal", title=proposal.title, payload=proposal.model_dump())
            for proposal in review.code_proposals
        ]
        db.add_all(code_approvals)
        db.flush()
        ids = [approval.id for approval in code_approvals]
        spend_ids = [idea.evidence["spend_approval_id"] for idea in new_ideas if idea.needs_spend]
        test_ids = [plan["approval_id"] for plan in test_plans if "approval_id" in plan]
        spending = [db.get(Approval, id_).payload for id_ in spend_ids]
        portfolio_rows = ideas.portfolio_data(portfolio + new_ideas, previous_scores,
                                              card_ranks=opportunities.idea_card_ranks(db))
        money = metrics.money_data(db, portfolio + new_ideas)
        current_card["money_metric"] = money["money_metric"]
        changes = [row.model_dump(mode="json") for row in db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "idea_stage", OdysseusExperience.created_at >= now - week,
        ).order_by(OdysseusExperience.id))]
        lesson_events = {"added": [], "retired": []}
        for brief in db.exec(select(Brief).where(
            Brief.agent == "odysseus", Brief.kind == "daily", Brief.created_at >= now - week,
        ).order_by(Brief.id)):
            for key in lesson_events:
                lesson_events[key].extend(brief.data.get("lessons", {}).get(key, []))
        active = experiments.running_experiment(db)
        outreach = opportunities.report_data(db, now - week)
        data = {
            "opportunities": outreach, "playbook_version": version, "findings_count": len(findings), "code_proposal_count": len(code_approvals),
            "hypotheses": playbook["hypotheses"], "learned": playbook["learned"],
            "open_questions": playbook["open_questions"], "offers": offers, "proposal_ids": ids,
            "scorecard": {"current": current_card, "previous": previous_card}, "money": money,
            "experiment_notes": experiment_notes, "experiment": experiments.experiment_data(active) if active else None,
            "portfolio": portfolio_rows, "stage_changes": changes, "new_ideas": [idea.id for idea in new_ideas],
            "skipped_duplicate_ideas": skipped_ideas, "spending_proposals": spending, "spend_proposal_ids": spend_ids,
            "tests": test_plans, "test_plan_ids": test_ids, "lessons": lesson_events,
        }
        summary = f"Reviewed {len(findings)} findings and saved playbook version {version}. {len(code_approvals)} code proposals for review."
        if verify_numbers(summary, data):
            raise ValueError("Weekly review summary contains unsupported numbers")
        body = "\n\n".join([
            metrics.render_money_card(money, current_card["score"], score_label="Average night score this week"),
            metrics.render_scorecard(current_card, previous_card),
            opportunities.render_report(outreach),
            "## What I changed and why\n\n" + render_list(experiment_notes, "No strategy changes."),
            ideas.render_portfolio(portfolio_rows),
            "## Stage changes\n\n" + render_list([
                f'Idea {row["context"]["idea_id"]} · {row["action"]["from"]} → {row["action"]["to"]} · {row["outcome"]["reason"]}'
                for row in changes
            ], "No stage changes."),
            f"## New ideas\n\nSkipped {skipped_ideas} ideas we already had.\n\n"
            + render_list([f"{idea.title} · {idea.description}" for idea in new_ideas], "No new ideas."),
            "## Spending proposals\n\n" + render_list([
                f'{item["title"]} · EUR {item["est_cost_eur"]:g} · {item["expected_return"]} · {item["why"]}'
                for item in spending
            ], "No spending proposals."),
            "## Test plans\n\n" + render_list([
                f'Idea {plan["idea_id"]} · {plan["title"]} · {plan["kind"]} · {plan["plan"]}' for plan in test_plans
            ], "No new test plans."),
            lessons.render_lessons(lesson_events),
            "## What we learned\n\n" + render_list(playbook["learned"], "No new conclusions."),
            "## Hypotheses\n\n" + render_list(playbook["hypotheses"], "No current hypotheses."),
            "## Current offers\n\n" + render_offers(offers),
            "## Open questions\n\n" + render_list(playbook["open_questions"], "No open questions."),
            "## Code proposals\n\n" + render_list([a.title for a in code_approvals], "No new proposals."),
            "## Sources\n\n" + render_list(
                [source_link(title, url) for url, title in source_titles.items()], "No sources this week."
            ),
        ])
        brief = await publish_brief(
            db, agent="odysseus", kind="weekly", title="Weekly review", summary=summary,
            body=body, data=data, sources=[{"title": title, "url": url} for url, title in source_titles.items()],
        )
    for kind, approval_ids in (("code_proposal", ids), ("spend_proposal", spend_ids), ("test_plan", test_ids)):
        for approval_id in approval_ids:
            notifier.publish("approval", {"id": approval_id, "agent": "odysseus", "kind": kind})
    return brief
