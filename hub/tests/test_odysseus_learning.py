import asyncio
import random
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import validate

from hub.agents.odysseus import constitution, experiments, history, ideas, lessons, metrics, night, plugin, review, sources
from hub.agents.odysseus.settings import OdysseusSettings
from hub.agents.odysseus.store import (
    OdysseusExperience,
    OdysseusExperiment,
    OdysseusFinding,
    OdysseusIdea,
    OdysseusLesson,
    OdysseusMilestone,
    OdysseusMoney,
    OdysseusPlaybook,
    load_playbook,
    save_version,
)
from hub.agents.odysseus.strategy import valid_knob
from hub.api import create_app
from hub.config import Settings
from hub.core import codex_runner
from hub.core import db as storage
from hub.core.briefs import verify_numbers
from hub.core.db import Action, Brief, CodexRun, select, session, utcnow
from hub.core.executor import Executor
from hub.core.plugin import Registry


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("This test must supply an offline fake")

    async def no_push(*args, **kwargs):
        pass

    for module in (night, lessons, review, plugin):
        monkeypatch.setattr(module, "run_codex", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setattr(plugin.notifier, "push", no_push)


def check_prompt(prompt, kwargs, *, search=False, effort=None):
    assert prompt.startswith(f"{constitution.MISSION}\n\n{constitution.HARD_RULES}\n\n{constitution.PURPOSE}")
    assert f"{constitution.PURPOSE}\n{constitution.PRODUCT_RULES}" in prompt
    assert prompt.index("## Strategy") < prompt.index("## What has worked / what hasn't")
    assert "serpapi" in prompt and kwargs["allow_shell"] is False and kwargs["tag_prompt"] is False
    assert kwargs["search"] is search and kwargs["mcp_tools"] == []
    if effort:
        assert kwargs["effort"] == effort


def finding(url="https://cbs.nl/survey", **fields):
    return {
        "market": "Netherlands", "topic": "Bookings", "kind": "demand",
        "claim": "Small businesses look for booking automation.", "source_title": "Business survey",
        "source_url": url, "confidence": "reported", "idea_id": 1, "question_category": "demand",
    } | fields


def experience(kind="source", **outcome):
    return OdysseusExperience(
        kind=kind, context={"domain": "cbs.nl", "market": "Netherlands", "question_category": "demand"},
        outcome=outcome,
    )


def lesson_change(support_ids, against_ids=None, **fields):
    against_ids = against_ids or []
    return lessons.LessonChange.model_validate({
        "action": "add", "lesson_id": None, "direction": "kept",
        "scope": {"kind": "source", "domain": "cbs.nl", "market": None, "question_category": "demand"},
        "support_ids": support_ids, "against_ids": against_ids, "support": len(support_ids), "against": len(against_ids),
    } | fields)


def card_metrics(**fields):
    return dict.fromkeys([*constitution.SCORE_WEIGHTS, *constitution.SCORE_PENALTIES], 0.0) | fields


def night_row(date, score, *, experiment_id=None, tokens=None, **fields):
    return OdysseusExperience(
        created_at=date, kind="night", context={"night_date": metrics.night_date(date), "experiment_id": experiment_id},
        outcome={"metrics": card_metrics(**fields), "tokens_per_finding": tokens}, score=score,
    )


def empty_review(**fields):
    return {
        "hypotheses": [], "learned": [], "open_questions": [], "offers": [], "code_proposals": [],
        "experiment": None, "new_ideas": [], "tests": [], "blockers": [], "finding_ids": [], "idea_estimates": [],
    } | fields


@pytest.mark.asyncio
async def test_night_records_score_experiences_and_valid_critic_pairs(monkeypatch):
    source_path = Path(constitution.__file__)
    original = source_path.read_bytes()
    now = utcnow()
    question = "Is there demand for booking automation?"
    arm = {"idea_id": 1, "question": question, "question_category": "demand"}
    with session() as db:
        playbook = load_playbook(db)
        save_version(db, playbook, playbook.data | {
            "open_questions": [question, "What do businesses pay?"],
            "strategy": {"questions_per_night": 1, "research_effort": "low", "hard_rules": "DO NOT INJECT"},
        })
        prior = OdysseusFinding(**finding("https://example.org/past", claim="Demand for bookings is flat."))
        db.add(prior)
        db.add_all([night_row(now - timedelta(days=days), 0.3, tokens=tokens)
                    for days, tokens in [(2, 100), (4, 300), (29, 1000)]])
        db.commit()
        prior_id = prior.id

    first = night.Finding(**finding(question=question)).model_dump()
    second = first | {"claim": "Booking automation demand rose."}
    dead = first | {"source_url": "https://example.com/gone"}
    no_source = first | {"source_url": ""}
    labels = []

    async def fake_run(prompt, schema, **kwargs):
        label = kwargs["label"]
        labels.append(label)
        check_prompt(prompt, kwargs, search=label == "odysseus:night", effort="low")
        assert "DO NOT INJECT" not in prompt
        if label == "odysseus:night":
            output = {"findings": [first, second, dead, first, no_source], "offers": [],
                      "answered_questions": [arm], "new_questions": [], "sources_read": 2}
        elif label == "odysseus:critic":
            output = {"contradictions": [[-1, prior_id], [-1, prior_id], [-2, 999], [-9, prior_id], [prior_id, -1]]}
        else:
            output = {"changes": [lesson_change([-1, -2]).model_dump()]}
        validate(output, schema)
        with session() as db:
            db.add(CodexRun(agent="odysseus", label=label, input_tokens=90, output_tokens=10, ok=True, duration_s=0))
            db.commit()
        return SimpleNamespace(output=output)

    async def link_check(urls):
        assert set(urls) == {first["source_url"], dead["source_url"]}
        return {first["source_url"]: True, dead["source_url"]: False}

    monkeypatch.setattr(night, "run_codex", fake_run)
    monkeypatch.setattr(lessons, "run_codex", fake_run)
    monkeypatch.setattr(night, "check_sources", link_check)
    monkeypatch.setattr(metrics, "pick_questions", lambda arms, history, count: arms[:count])
    brief = await night.run_night(OdysseusSettings())
    assert labels == ["odysseus:night", "odysseus:critic", "odysseus:lessons"]
    assert verify_numbers(brief.summary, brief.data) == []
    assert "## Scorecard" in brief.body and "## Portfolio" in brief.body
    assert brief.body.startswith("## Money\n\nProfit over the last 28 days · €0.00")
    assert len(brief.data["lessons"]["added"]) == 1
    assert source_path.read_bytes() == original

    with session() as db:
        rows = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "source")
                       .order_by(OdysseusExperience.id)).all()
        assert [row.outcome["reason"] for row in rows] == [None, None, "dead_link", "duplicate", "no_source"]
        assert [row.outcome["link_alive"] for row in rows] == [True, True, False, None, None]
        assert rows[0].context == {
            "idea_id": 1, "market": "Netherlands", "sector": "Bookings", "question_category": "demand",
            "domain": "cbs.nl", "strategy_version": 2, "search_tactic": [],
        }
        assert rows[0].outcome["primary"] is True
        row = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "research_question")).one()
        stored = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "night")
                         .order_by(OdysseusExperience.id.desc()).limit(1)).one()
        assert row.outcome["answered"] is True and row.score == stored.score
        assert stored.outcome == brief.data["scorecard"]
        assert stored.outcome["contradictions"] == [[rows[0].outcome["finding_id"], prior_id]]
        assert stored.outcome["metrics"] == pytest.approx({
            "money": 0,
            "yield": 2 / 5, "primary_share": 1, "novelty": 3 / 4, "downstream_use": 0,
            "resolution": 1, "idea_progress": 0, "dead_link_rate": 1 / 3,
            "contradiction_rate": 1 / 2, "cost": 150 / 350,
        })
        assert stored.outcome["tokens"] == 300 and stored.outcome["median_tokens_per_finding"] == 200
        saved = db.exec(select(OdysseusLesson)).one()
        assert saved.evidence_ids == [rows[0].id, rows[1].id]
        assert db.exec(select(OdysseusMoney)).first() is None
        assert db.exec(select(OdysseusMilestone)).first() is None


def test_score_is_computed_from_constitution(monkeypatch):
    kept = OdysseusFinding(**finding())
    source = experience(kept=True, primary=True, reason=None, link_alive=True)
    question = experience(kind="research_question", answered=True)
    args = ([source], [question], [kept], [], set(), [], 0, 1, {"cost": 0.5})
    before = metrics.compute_scorecard(*args)
    assert metrics.compute_scorecard(*args, money=0.8)["score"] == pytest.approx(before["score"] + 0.8 * 0.75)
    assert before["score"] == pytest.approx(
        sum(constitution.SCORE_WEIGHTS[name] for name in ("yield", "primary_share", "novelty", "resolution"))
        - 0.5 * constitution.SCORE_PENALTIES["cost"]
    )
    monkeypatch.setitem(constitution.SCORE_WEIGHTS, "yield", constitution.SCORE_WEIGHTS["yield"] + 0.11)
    assert metrics.compute_scorecard(*args)["score"] == pytest.approx(before["score"] + 0.11)


def test_lessons_verify_citations_and_counts_then_activate_and_expire():
    with session() as db:
        a, b, c, wrong_domain = experience(kept=True), experience(kept=True), experience(kept=False), experience(kept=True)
        wrong_domain.context = wrong_domain.context | {"domain": "example.org"}
        db.add_all([a, b, c, wrong_domain])
        db.flush()
        assert lessons.apply_lessons(db, [
            lesson_change([999]),
            lesson_change([a.id, c.id]),
            lesson_change([a.id, wrong_domain.id]),
            lesson_change([a.id], support=2),
            lesson_change([a.id, a.id]),
            lesson_change([a.id], [b.id]),
        ], 1) == {"added": [], "retired": []}
        assert db.exec(select(OdysseusLesson)).first() is None
        lessons.apply_lessons(db, [lesson_change([a.id], [c.id])], 1)
        row = db.exec(select(OdysseusLesson)).one()
        assert (row.status, row.support, row.against) == ("pending", 1, 1)
        activated = lessons.apply_lessons(db, [
            lesson_change([a.id, b.id], [c.id], action="update", lesson_id=row.id)
        ], 2)
        assert [item["id"] for item in activated["added"]] == [row.id]
        assert row.confidence == pytest.approx(2 / 3)
        lessons.apply_lessons(db, [lesson_change([a.id, b.id])], 3)
        assert row.support == 2 and row.last_supported_night == 2
        retired = lessons.apply_lessons(db, [], 2 + constitution.LESSON_RETIRE_AFTER_NIGHTS)
        assert [item["id"] for item in retired["retired"]] == [row.id]
        assert row.status == "retired"


def test_thompson_prefers_high_scoring_arm_but_explores():
    better = metrics.Question(1, "Same question", "demand")
    worse = metrics.Question(2, "Same question", "demand")
    history = [
        OdysseusExperience(context={"idea_id": idea}, action={"question": "same QUESTION"}, score=score,
                           kind="research_question")
        for _ in range(60) for idea, score in [(1, 0.85), (2, 0.1)]
    ]
    rng = random.Random(43)
    picks = [metrics.pick_questions([better, worse], history, 1, rng)[0] for _ in range(400)]
    assert picks.count(better) > picks.count(worse) > 0
    assert picks.count(worse) == pytest.approx(len(picks) * constitution.EXPLORE_RATE, abs=20)


@pytest.mark.parametrize("score,guard,status", [(0.55, 0.02, "kept"), (0.40, 0.02, "reverted"), (0.55, 0.10, "reverted")])
async def test_weekly_experiment_completion_persists_keep_or_rollback(monkeypatch, score, guard, status):
    now = utcnow()
    start = now - timedelta(days=7, minutes=10)
    with session() as db:
        playbook = load_playbook(db)
        changed = save_version(db, playbook, playbook.data | {"strategy": {"questions_per_night": 3}})
        strategy, _ = experiments.start_experiment(
            db, experiments.ExperimentProposal(knob="questions_per_night", new_value=3,
                                               hypothesis="More coverage", expected_effect="Higher yield"),
            {"questions_per_night": 2}, {"nights": 7, "score": 0.5, "metrics": card_metrics()}, start,
        )
        assert strategy["questions_per_night"] == 3
        exp = experiments.running_experiment(db)
        for day in range(1, constitution.EXPERIMENT_NIGHTS + 1):
            db.add(night_row(start + timedelta(days=day), score, experiment_id=exp.id, dead_link_rate=guard))
        db.add(night_row(start - timedelta(days=1), 0.5))
        db.commit()
        changed_version = changed.version

    async def fake(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs)
        output = empty_review()
        validate(output, schema)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(review, "run_codex", fake)
    brief = await review.run_review(OdysseusSettings())
    assert brief.data["scorecard"]["current"]["score"] == pytest.approx(score)
    assert brief.data["scorecard"]["previous"]["score"] == pytest.approx(0.5)
    assert status.capitalize() in brief.body and "What I changed and why" in brief.body
    assert verify_numbers(brief.summary, brief.data) == []
    with session() as db:
        exp = db.exec(select(OdysseusExperiment)).one()
        assert exp.status == status and exp.result_score == pytest.approx(score)
        completion, start = history.entries(db, "learning", 100, None)
        assert completion.type == f"experiment_{status}" and completion.at.isoformat() == exp.data["completed_at"]
        assert start.type == "experiment_started"
        if guard > constitution.EXPERIMENT_GUARDS["dead_link_rate"]:
            assert set(exp.data["guard_breaches"]) == {"dead_link_rate"}
        assert load_playbook(db).data["strategy"]["questions_per_night"] == (3 if status == "kept" else 2)
        assert load_playbook(db).version == changed_version + (1 if status == "kept" else 2)


@pytest.mark.parametrize(("knob", "value"), [
    ("hard_rules", "override"), ("questions_per_night", 0), ("questions_per_night", 4),
    ("questions_per_night", True), ("questions_per_night", 2.0),
    ("research_effort", "high"), ("preferred_domains", ["https://cbs.nl/path"]),
    ("search_tactics", ["x" * 201]), ("strategy_notes", ["x"] * 9),
])
def test_experiment_knobs_reject_invalid_inputs(knob, value):
    assert not valid_knob(knob, value)
    with session() as db:
        initial = {"questions_per_night": 2}
        changed, note = experiments.start_experiment(
            db, experiments.ExperimentProposal(knob=knob, new_value=value, hypothesis="H", expected_effect="E"),
            initial, {"nights": 7, "score": 0.5, "metrics": card_metrics()}, utcnow(),
        )
        assert changed == initial and "invalid" in note
        assert experiments.running_experiment(db) is None


async def test_portfolio_gates_and_chat():
    with session() as db:
        seed = db.get(OdysseusIdea, 1)
        gate = constitution.GATES["to_testing"]
        demand_count = gate["min_demand_findings"]
        kinds = ["demand"] * demand_count + ["channel"] * gate["min_channel_findings"]
        kinds += ["pricing"] * (gate["min_findings"] - len(kinds))
        for index, kind in enumerate(kinds):
            db.add(OdysseusFinding(**finding(kind=kind, claim=f"Distinct source claim {index}")))
        db.flush()
        assert ideas.measure_idea(db, seed) and seed.stage == "testing"
        stalled = OdysseusIdea(title="Old idea", kind="other", markets=["Poland"], description="Old",
                               created_at=utcnow() - timedelta(weeks=constitution.GATES["park_after_weeks_flat"] + 1))
        db.add(stalled)
        db.flush()
        ideas.check_flat_progress(db, [seed, stalled])
        assert stalled.stage == "parked" and stalled.kill_reason
        db.commit()

    agent = plugin.OdysseusPlugin()

    async def chat(text):
        return [value async for event, value in agent.chat(text) if event == "done"][0]["text"]

    assert "Old idea" in await chat("ideas")
    assert "No active lessons" in await chat("lessons")
    assert "No strategy experiment" in await chat("experiment")
    assert "testing" in await chat("test #1 negative: No interest in a desk survey.")
    assert "promising" in await chat("test #1 positive: A zero-cost pilot confirmed demand.")
    with session() as db:
        stages = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "idea_stage")
                         .order_by(OdysseusExperience.id)).all()
        assert [row.action["to"] for row in stages] == ["testing", "parked", "promising"]
        results = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "idea_test")).all()
        assert {row.outcome["result"] for row in results} == {"positive", "negative"}


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_spend_and_outward_test_approvals_only_record_decisions(monkeypatch, tmp_path, decision):
    with session() as db:
        seed = db.get(OdysseusIdea, 1)
        seed.stage = "testing"
        db.commit()
    proposal = {
        "title": "Booking toolkit", "kind": "product", "markets": ["Poland"],
        "description": "Reusable booking workflow.", "question": "Would firms pay?", "question_category": "demand",
        "needs_spend": True, "est_cost_eur": 10, "est_monthly_revenue_eur_range": [0, 30],
        "est_owner_hours_per_month": None, "est_monthly_cost_eur": None, "estimate_finding_ids": [],
        "expected_return": "Potential sales are uncertain.", "why": "A later paid listing would cost money.",
        "different_because": None, "model_probability": None,
    }
    test_plan = {"idea_id": 1, "title": "Post a draft pilot", "kind": "outward",
                 "plan": "Ask businesses about their demand in a community post.", "est_cost_eur": 0}

    async def fake_review(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs)
        output = empty_review(new_ideas=[proposal], tests=[test_plan])
        validate(output, schema)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(review, "run_codex", fake_review)
    brief = await review.run_review(OdysseusSettings())
    spend_id, = brief.data["spend_proposal_ids"]
    test_id, = brief.data["test_plan_ids"]
    assert brief.data["spending_proposals"][0] == {
        "idea_id": 3, "title": proposal["title"], "est_cost_eur": 10,
        "expected_return": proposal["expected_return"], "why": proposal["why"],
    }
    registry = Registry()
    registry.register(plugin.OdysseusPlugin())
    app = create_app(settings=Settings(_env_file=None, app_passcode="test", data_dir=tmp_path),
                     registry=registry, start_background=False)
    with TestClient(app) as client:
        app.state.executor = Executor(guard=None, notifier=None, dry_run=False)
        for approval_id in (spend_id, test_id):
            result = client.post(f"/api/approvals/{approval_id}", json={"decision": decision},
                                 headers={"Authorization": "Bearer test"})
            assert result.status_code == 200, result.text
            assert result.json()["status"] == ("executed" if decision == "approve" else "rejected")
        records = client.get("/api/odysseus/history", params={"type": "ideas"},
                             headers={"Authorization": "Bearer test"}).json()
    recorded = "approved" if decision == "approve" else "rejected"
    by_type = {row["type"]: row for row in records}
    assert by_type["spend_proposed"]["idea_id"] == 3
    assert "€10" in by_type["spend_proposed"]["detail"]
    assert by_type["test_proposed"]["detail"] == test_plan["plan"]
    assert by_type["spend_decision"]["status"] == by_type["test_decision"]["status"] == recorded
    with session() as db:
        assert db.get(OdysseusIdea, 3).owner_decision == recorded
        assert db.get(OdysseusIdea, 1).tests[0]["owner_decision"] == recorded
        assert db.get(OdysseusIdea, 1).stage == "testing"
        assert db.exec(select(Action)).first() is None


def test_startup_migrates_existing_findings_ideas_and_v1_offers(tmp_path):
    filename = tmp_path / "old.sqlite"
    with sqlite3.connect(filename) as conn:
        conn.execute("""
            CREATE TABLE odysseusfinding (
                id INTEGER PRIMARY KEY, created_at DATETIME NOT NULL, market VARCHAR NOT NULL,
                topic VARCHAR NOT NULL, kind VARCHAR NOT NULL, claim VARCHAR NOT NULL, source_title VARCHAR NOT NULL,
                source_url VARCHAR NOT NULL, confidence VARCHAR NOT NULL, UNIQUE (source_url, claim)
            )
        """)
        conn.execute("""
            INSERT INTO odysseusfinding VALUES
            (1, '2026-11-28', 'NL', 'Booking', 'other', 'Legacy claim', 'Survey', 'https://cbs.nl', 'reported')
        """)
        conn.execute("""
            CREATE TABLE odysseusplaybook (
                id INTEGER PRIMARY KEY, version INTEGER UNIQUE, created_at DATETIME NOT NULL, data JSON NOT NULL
            )
        """)
        conn.execute("INSERT INTO odysseusplaybook VALUES (1, 1, '2026-11-28', ?)",
                     ('{"offers": [{"name": "Legacy offer"}]}',))
    url = f"sqlite:///{filename}"
    engine = storage.get_engine(url)
    engine.dispose()
    with sqlite3.connect(filename) as conn:
        conn.execute("ALTER TABLE odysseusidea DROP COLUMN est_owner_hours_per_month")
        conn.execute("ALTER TABLE odysseusidea DROP COLUMN est_monthly_cost_eur")
        conn.execute("UPDATE odysseusidea SET est_cost_eur = 25, est_monthly_revenue_eur_range = '[800, 1200]'")
    for _ in range(2):
        engine = storage.get_engine(url)
        with session() as db:
            row = db.get(OdysseusFinding, 1)
            assert row.claim == "Legacy claim" and row.idea_id is None and row.question_category is None
            idea = db.get(OdysseusIdea, 1)
            assert idea.evidence["sub_offers"] == [{"name": "Legacy offer"}]
            assert idea.est_owner_hours_per_month is None and idea.est_monthly_cost_eur is None
            assert metrics.idea_economics(idea)["expected_profit_per_owner_hour"] == 1.25
            assert db.exec(select(OdysseusPlaybook)).one().version == 1
        engine.dispose()


async def test_link_check_get_redirect_and_dead_link_without_network(monkeypatch):
    seen = []

    async def resolve(self, hostname, port, **kwargs):
        ip = "127.0.0.1" if hostname == "private.example.com" else "93.184.216.34"
        return [(None, None, None, None, (ip, port))]

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", resolve)
    async_client = httpx.AsyncClient

    def handler(request):
        assert request.method == "GET"
        assert request.headers["user-agent"] == sources.PUBLIC_USER_AGENT
        assert request.url.host == "93.184.216.34"
        host = request.headers["host"]
        assert request.extensions["sni_hostname"] == host
        seen.append((host, request.url.path))
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://example.org/ok"})
        return httpx.Response(200 if request.url.path == "/ok" else 404)

    monkeypatch.setattr(sources.httpx, "AsyncClient",
                        lambda **kwargs: async_client(**kwargs, transport=httpx.MockTransport(handler)))
    urls = ["https://example.com/redirect", "https://example.com/404", "https://private.example.com/ok"]
    assert await sources.check_sources(urls) == dict(zip(urls, [True, False, False], strict=True))
    assert set(seen) == {("example.com", "/redirect"), ("example.org", "/ok"), ("example.com", "/404")}


async def test_chat_codex_prompt_has_valid_strategy_and_active_lesson(monkeypatch):
    with session() as db:
        playbook = load_playbook(db)
        save_version(db, playbook, playbook.data | {"strategy": {"preferred_domains": ["cbs.nl"], "mission": "bad field"}})
        db.add(OdysseusLesson(text="CBS findings were kept.", scope={"kind": "source"},
                              direction="kept", support=2, status="active"))
        db.commit()

    async def fake(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs, effort="low")
        assert "CBS findings were kept." in prompt
        assert '"preferred_domains": ["cbs.nl"]' in prompt
        assert "bad field" not in prompt
        return SimpleNamespace(output={"text": "Stored research only.", "finding_ids": []})

    monkeypatch.setattr(plugin, "run_codex", fake)
    assert await plugin.OdysseusPlugin()._answer("What did you learn?") == "Stored research only."


@pytest.mark.parametrize("knob,value", [("questions_per_night", 3), ("questions_per_night", 999)])
async def test_weekly_review_starts_only_valid_experiment(monkeypatch, knob, value):
    now = utcnow()
    with session() as db:
        db.add_all([night_row(now + timedelta(minutes=5) - timedelta(days=day), 0.5) for day in range(1, 8)])
        db.commit()

    async def fake(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs)
        output = empty_review(experiment={
            "knob": knob, "new_value": value, "hypothesis": "Expand coverage", "expected_effect": "Better yield",
        })
        validate(output, schema)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(review, "run_codex", fake)
    brief = await review.run_review(OdysseusSettings())
    with session() as db:
        active = experiments.running_experiment(db)
        if value == 3:
            assert active.old == 2 and active.new == 3 and active.baseline_score == 0.5
            assert load_playbook(db).data["strategy"]["questions_per_night"] == 3
            assert brief.data["experiment"]["id"] == active.id
            assert (await plugin.OdysseusPlugin().status())["experiment"]["knob"] == "questions_per_night"
        else:
            assert active is None and load_playbook(db).data["strategy"] == {}
            assert "Rejected an invalid strategy experiment" in brief.body


def test_kill_gate_needs_a_matching_reported_blocker():
    with session() as db:
        idea = db.get(OdysseusIdea, 1)
        source = OdysseusFinding(**finding(kind="regulation", claim="A regulator documented a direct ban."))
        db.add(source)
        db.flush()
        blockers = [ideas.Blocker(idea_id=1, finding_id=source.id, kind="legal")]
        ideas.apply_blockers(db, blockers, [idea], {source.id: source})
        assert idea.stage == "researching"
        db.add(experience(kept=True, hard_blocker="legal", finding_id=source.id))
        db.flush()
        ideas.apply_blockers(db, blockers, [idea], {source.id: source})
        assert idea.stage == "killed" and source.source_url in idea.kill_reason
        stage = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "idea_stage")).one()
        assert stage.action["to"] == "killed" and stage.context["idea_kind"] == "service"


def test_codex_cli_clears_mcp_servers_for_odysseus(tmp_path):
    args = codex_runner._command(
        Settings(_env_file=None), tmp_path / "schema.json", tmp_path / "output.json",
        constitution.MISSION, effort="low", mcp_tools=[], resume_thread=None,
        search=True, allow_shell=False,
    )
    assert args[-1] == constitution.MISSION
    assert "--ignore-user-config" in args
    assert "mcp_servers={}" in args
    assert "features.shell_tool=false" in args
    assert not any("mcp_servers." in arg for arg in args)


async def test_owner_money_commands_and_aliases():
    agent = plugin.OdysseusPlugin()

    async def chat(text):
        return [value["text"] async for event, value in agent.chat(text) if event == "done"][0]

    assert "€150.00 in income for idea 1" in await chat("earned €150 from idea 1 July pilot")
    assert "€150.00 in income for idea 2" in await chat("earned 150 eur idea 2")
    assert "€150.50 in income for idea 2" in await chat("earned 150.50 idea 2")
    assert "€20.50 in cost for idea 1" in await chat("spent €20,50 on idea 1 Hosting")
    assert "€20.00 in cost for idea 1" in await chat("spent €20 on idea 1")
    assert "couldn't find" in await chat("earned 10 idea 999")
    assert "couldn't find" in await chat("milestone idea 999 verbal yes")
    assert "positive euro amount" in await chat("earned 0 idea 1")
    assert "optional note" in await chat("spent -20 on idea 1")
    assert "Unknown milestone" in await chat("milestone idea 1 signed")
    for alias in ("interested_business", "INTERESTED  BUSINESS", "paying customer",
                  "first reply", "proposal sent", "verbal yes"):
        assert "Recorded the" in await chat(f"milestone idea 1 {alias} Owner confirmed")

    card = await chat("money")
    assert card.startswith("## Money\n\nProfit over the last 28 days · €410.00")
    assert "€109.50" in card and "Idea 2 · Websites for local businesses without one · €300.50" in card
    assert "paying customer · Owner confirmed" in card
    assert "Money metric · 0.287" in card
    status = await agent.status()
    assert status["profit_28d_eur"] == 410
    assert status["money_metric"] == pytest.approx(0.287)
    with session() as db:
        ledger = list(db.exec(select(OdysseusMoney).order_by(OdysseusMoney.id)))
        assert [(row.kind, row.amount_eur, row.note) for row in ledger] == [
            ("income", 150, "July pilot"), ("income", 150, ""), ("income", 150.50, ""),
            ("cost", 20.50, "Hosting"), ("cost", 20, ""),
        ]
        milestones = list(db.exec(select(OdysseusMilestone)))
        assert {row.milestone for row in milestones} == set(constitution.MONEY["milestones"])
        assert len(milestones) == 6
        assert all(row.source == "owner" for row in [*ledger, *milestones])


def test_money_metric_window_stage_pipeline_and_revenue_mix():
    now = utcnow()
    with session() as db:
        seed = db.get(OdysseusIdea, 1)
        seed.est_monthly_revenue_eur_range = [1000, 3000]
        seed.est_monthly_cost_eur = 30
        for stage, cost in [
            ("proposed", 10), ("testing", 20), ("promising", 50), ("parked", 0), ("killed", 0), ("testing", 500),
        ]:
            db.add(OdysseusIdea(
                title=stage, kind="service", markets=["Poland"], description=stage, stage=stage,
                est_monthly_revenue_eur_range=[900, 1100], est_monthly_cost_eur=cost,
            ))
        db.add_all([
            OdysseusMoney(idea_id=1, kind="cost", amount_eur=20.10, created_at=now - timedelta(days=28)),
            OdysseusMoney(idea_id=1, kind="cost", amount_eur=0.20, created_at=now),
            OdysseusMoney(idea_id=1, kind="income", amount_eur=1000, created_at=now - timedelta(days=29)),
            OdysseusMoney(idea_id=1, kind="income", amount_eur=900, created_at=now + timedelta(seconds=1)),
            OdysseusMilestone(idea_id=1, milestone="first_reply", created_at=now - timedelta(days=28)),
            OdysseusMilestone(idea_id=1, milestone="proposal_sent", created_at=now),
            OdysseusMilestone(idea_id=1, milestone="paying_customer", created_at=now - timedelta(days=29)),
        ])
        db.flush()
        portfolio = ideas.portfolio(db)
        before = metrics.money_data(db, portfolio, now)
        assert before["profit_28d_eur"] == -20.30
        assert before["components"] == pytest.approx({"pipeline": 0.51, "realised": 0, "milestones": 0.4})
        assert before["money_metric"] == pytest.approx(0.6 * 0.51 + 0.4 * 0.4)
        db.add(OdysseusMoney(kind="income", amount_eur=120.60, created_at=now))
        db.flush()
        after = metrics.money_data(db, portfolio, now)
        assert after["profit_28d_eur"] == 100.30
        assert after["money_metric"] == pytest.approx(0.3 * 0.51 + 0.7 * 0.1003)
        assert "Unassigned · €120.60" in metrics.render_money_card(after, -0.12345)


def test_profit_per_hour_prior_prefers_higher_rank_but_explores():
    low_hours = OdysseusIdea(
        id=2, title="Low hours", kind="service", markets=["Poland"], description="Low hours", stage="researching",
        est_monthly_revenue_eur_range=[2000, 2000], est_owner_hours_per_month=2,
        evidence={"open_questions": [{"question": "Demand?", "question_category": "demand"}]},
    )
    high_hours = OdysseusIdea(
        id=3, title="High hours", kind="service", markets=["Poland"], description="High hours", stage="researching",
        est_monthly_revenue_eur_range=[3000, 3000], est_owner_hours_per_month=None,
        evidence=low_hours.evidence,
    )
    arms = ideas.open_arms([high_hours, low_hours], {})
    assert [arm.expected_profit_per_owner_hour for arm in arms] == [7.5, 50]
    assert [row["id"] for row in ideas.portfolio_data([high_hours, low_hours])] == [2, 3]
    rng = random.Random(43)
    picked = [metrics.pick_questions(arms, [], 1, rng)[0].idea_id for _ in range(400)]
    assert picked.count(2) > picked.count(3) > 0
    assert picked.count(3) == pytest.approx(400 * constitution.EXPLORE_RATE, abs=25)


async def test_weekly_estimates_are_evidence_gated_and_money_card_is_current(monkeypatch):
    with session() as db:
        db.add(OdysseusFinding(**finding()))
        db.flush()
        finding_id = db.exec(select(OdysseusFinding.id)).one()
        db.add(OdysseusExperience(kind="night", score=0.45, outcome={
            "metrics": {key: val for key, val in card_metrics().items() if key != "money"},
        }))
        db.commit()

    valid = {
        "idea_id": 1, "est_monthly_revenue_eur_range": [3200, 4800], "est_owner_hours_per_month": 10,
        "est_monthly_cost_eur": 50, "estimate_finding_ids": [finding_id],
    }

    async def fake(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs)
        assert "highest success chance" in prompt
        assert "state the recurring pain it removes" in prompt
        output = empty_review(idea_estimates=[
            valid, valid | {"est_owner_hours_per_month": 0}, valid | {"est_owner_hours_per_month": 161},
            valid | {"est_monthly_revenue_eur_range": [5000, 1000]},
            valid | {"est_monthly_cost_eur": -1}, valid | {"estimate_finding_ids": [9999]},
            valid | {"est_monthly_revenue_eur_range": [1000, 1_000_001]},
        ])
        validate(output, schema)
        # Even unsolicited ledger commands in the model output never enter the write path.
        return SimpleNamespace(output=output | {"money": [{"kind": "income", "amount_eur": 500}],
                                                "milestones": [{"idea_id": 1, "milestone": "paying_customer"}]})

    monkeypatch.setattr(review, "run_codex", fake)
    brief = await review.run_review(OdysseusSettings())
    assert brief.body.startswith("## Money")
    assert "Money metric · 0.090" in brief.body and "Average night score this week · 0.450" in brief.body
    assert "€15.00" in brief.body and "€3200–€4800" in brief.body
    assert brief.data["scorecard"]["current"]["money_metric"] == pytest.approx(0.09)
    assert brief.data["scorecard"]["current"]["metrics"]["money"] is None
    assert verify_numbers(brief.summary, brief.data) == []
    with session() as db:
        row = db.get(OdysseusIdea, 1)
        assert row.est_owner_hours_per_month == 10 and row.est_monthly_cost_eur == 50
        assert row.evidence["estimate_finding_ids"] == [finding_id]
        assert db.exec(select(OdysseusMoney)).first() is None
        assert db.exec(select(OdysseusMilestone)).first() is None


async def test_night_with_no_arms_scores_owner_money_without_codex():
    with session() as db:
        playbook = load_playbook(db)
        save_version(db, playbook, playbook.data | {"open_questions": []})
        db.get(OdysseusIdea, 2).stage = "parked"
        db.commit()
    agent = plugin.OdysseusPlugin()
    messages = [data["text"] async for event, data in agent.chat("earned 1000 idea 1") if event == "done"]
    assert "Recorded" in messages[0]
    brief = await night.run_night(OdysseusSettings())
    assert brief.data["scorecard"]["metrics"]["money"] == 0.7
    assert brief.data["scorecard"]["score"] == pytest.approx(0.75 * 0.7)
    assert brief.body.startswith("## Money\n\nProfit over the last 28 days · €1000.00")
    assert "Night score · 0.525" in brief.body
    assert verify_numbers(brief.summary, brief.data) == []


@pytest.mark.parametrize(("stage", "kind", "market", "description", "difference", "skipped"), [
    ("killed", "service", "NL", "voor salons i routing", "Product: routing", 1),  # .80
    ("killed", "service", "NL", "voor", None, 1),  # .75
    ("parked", "service", "Nederland", "clinics", None, 1),  # .60
    ("parked", "service", "NL", "clinics", "Customer: another business", 1),
    ("parked", "service", "NL", "clinics", "Customer: bakeries", 1),
    ("parked", "service", "NL", "clinics", "Customer: clinics " + "x" * 184, 1),
    ("parked", "service", "NL", "clinics", "Customer: clinics".ljust(200), 0),
    ("parked", "service", "NL", "intake portal", "Product: intake portal", 0),
    ("parked", "service", "NL+Poland", "clinics", "Market: Poland", 0),
    ("parked", "service", "NL", "clinics", "Market: Poland", 1),
    ("parked", "service", "NL", "clinics intake", None, 1),  # .50
    ("parked", "service", "NL", "clinics intake portal", None, 0),  # below .50
    ("parked", "product", "NL", "salons", None, 0),
    ("parked", "service", "Poland", "salons", None, 0),
])
async def test_review_skips_repeat_ideas(monkeypatch, stage, kind, market, description, difference, skipped):
    with session() as db:
        past = OdysseusIdea(title="Booking alerts calendar", description="salons", kind="service",
                            markets=["Netherlands"], stage=stage, kill_reason="Owners said no.",
                            created_at=utcnow() - timedelta(days=500))
        db.add(past)
        db.commit()
        past_id = past.id

    proposal = {
        "title": "The BOOKING alerts en calendar", "kind": kind, "markets": market.split("+"),
        "description": description, "question": "Would firms pay?", "question_category": "demand",
        "needs_spend": False, "est_cost_eur": 0.0, "est_monthly_revenue_eur_range": None,
        "est_owner_hours_per_month": None, "est_monthly_cost_eur": None, "estimate_finding_ids": [],
        "expected_return": "Sales.", "why": "It could save time.", "different_because": difference, "model_probability": 0.22,
    }

    async def fake_review(prompt, schema, **kwargs):
        check_prompt(prompt, kwargs)
        assert "Already done" in prompt
        assert f"Idea: Booking alerts calendar ({stage}) — Owners said no." in prompt
        output = empty_review(new_ideas=[proposal])
        validate(output, schema)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(review, "run_codex", fake_review)
    brief = await review.run_review(OdysseusSettings())
    assert brief.data["skipped_duplicate_ideas"] == skipped
    assert len(brief.data["new_ideas"]) == 1 - skipped
    assert f"Skipped {skipped} ideas we already had" in brief.body
    with session() as db:
        rejections = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "idea_rejected")).all()
        assert len(rejections) == skipped
        if skipped:
            assert rejections[0].context["idea_id"] == past_id
            assert rejections[0].outcome["reason"] == "duplicate_idea"
            assert rejections[0].outcome["similarity"] >= 0.5


def test_history_uses_review_date_for_older_experiment_result():
    now = utcnow()
    with session() as db:
        db.add(OdysseusExperiment(
            knob="questions_per_night", old=2, new=3, hypothesis="More questions help.",
            expected_effect="We find more useful sources.", started_at=now - timedelta(days=15),
            ends_at=now - timedelta(days=8), baseline_score=0.5, result_score=0.6, status="kept",
        ))
        db.add(Brief(
            agent="odysseus", kind="weekly", title="Weekly review", summary="", body="", created_at=now,
            data={"experiment_notes": ["Kept questions_per_night · mean score 0.500 → 0.600."]},
        ))
        db.flush()
        completed, started = history.entries(db, "learning", 100, None)
        assert completed.type == "experiment_kept"
        assert completed.at == now and started.at == now - timedelta(days=15)


def test_portfolio_and_bandit_prefer_chance_outside_ties_and_value_inside_ties():
    from hub.agents.odysseus.ranking import rank

    entries = [(1, 0.40, 1), (2, 0.35, 10), (3, 0.31, 100)]
    assert rank(entries, lambda row: row[1:]) == [entries[1], entries[0], entries[2]]
    portfolio = [
        OdysseusIdea(id=index + 2, title=f"Idea {index}", kind="service", markets=["NL"],
                     description="Automate order handling", stage="researching",
                     evidence={"open_questions": [{"question": "Demand?", "question_category": "demand"}]})
        for index in range(3)
    ]
    card_ranks = {2: (0.4, 1), 3: (0.35, 10), 4: (0.31, 100)}
    assert [row["id"] for row in ideas.portfolio_data(portfolio, card_ranks=card_ranks)] == [3, 2, 4]
    arms = ideas.open_arms(portfolio, {}, card_ranks=card_ranks)
    rng = random.Random(43)
    picks = [metrics.pick_questions(arms, [], 1, rng)[0].idea_id for _ in range(800)]
    assert picks.count(3) > picks.count(2) > picks.count(4) > 0
