from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from jsonschema import validate

from hub.agents import load_plugins
from hub.agents.odysseus import ideas, lessons, metrics, night, plugin, review
from hub.agents.odysseus.settings import OdysseusSettings
from hub.agents.odysseus.store import (
    SEED_QUESTIONS,
    OdysseusFinding,
    OdysseusIdea,
    OdysseusPlaybook,
    load_playbook,
    save_version,
)
from hub.api import create_app
from hub.config import Settings
from hub.core.briefs import verify_numbers
from hub.core.codex_runner import CodexUsageLimitError
from hub.core.db import AgentSetting, Approval, ApprovalStatus, Brief, ChatMessage, select, session, utcnow
from hub.core.executor import Executor
from hub.core.plugin import Registry

SOURCE = "https://example.test/netherlands"
SECOND = "https://example.test/poland"


def finding(**overrides):
    return {
        "market": "Netherlands",
        "topic": "Booking",
        "kind": "pain_point",
        "claim": "Small firms reported time spent on booking enquiries.",
        "source_title": "Small business survey",
        "source_url": SOURCE,
        "confidence": "reported",
    } | overrides


def offer(**overrides):
    return {
        "name": "Booking desk",
        "market": "Netherlands",
        "for_whom": "Local salons",
        "problem": "Missed enquiries",
        "what_we_deliver": "An Inbox and booking assistant idea tailored to salons",
        "price_eur_range": "100–200 per month",
        "why_now": "Repeat enquiries",
        "risks": "Calendar integration",
        "evidence_urls": [SOURCE],
    } | overrides


@pytest.fixture(autouse=True)
def mock_services(monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("This test must provide a mocked run_codex response")

    async def no_push(*args, **kwargs):
        pass

    for module in (night, review, plugin, lessons):
        monkeypatch.setattr(module, "run_codex", blocked)
    monkeypatch.setattr(plugin.codex_runner, "should_yield", lambda *_: (False, ""))
    monkeypatch.setattr(plugin.notifier, "push", no_push)


def mock_codex(monkeypatch, module, output, **expected_kwargs):
    calls = []

    async def fake(prompt, schema, **kwargs):
        validate(output, schema)
        for name, expected in expected_kwargs.items():
            assert kwargs[name] == expected
        assert kwargs["allow_shell"] is False
        calls.append(prompt)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(module, "run_codex", fake)
    return calls


def test_seed_playbook_and_portfolio():
    with session() as db:
        playbook = load_playbook(db)
        assert playbook.version == 1
        assert playbook.data == {
            "hypotheses": [], "learned": [], "open_questions": list(SEED_QUESTIONS),
            "chosen_offer": None, "offers": [], "notes": "", "strategy": {},
        }
        assert load_playbook(db).id == playbook.id
        seed = db.get(OdysseusIdea, 1)
        assert seed.stage == "researching"
        assert [arm.question for arm in ideas.open_arms([seed], playbook.data)] == list(SEED_QUESTIONS)


def test_findings_drop_invalid_sources_and_duplicates_before_cap():
    with session() as db:
        db.add(OdysseusFinding(**finding()))
        db.commit()
        rows = [
            finding(source_url=""),
            finding(source_url="ftp://example.test"),
            finding(source_url="https:///no-host"),
            finding(),
            finding(claim="A distinct claim from the same source."),
            finding(claim="A distinct claim from the same source."),
            finding(source_url=SECOND),
            finding(source_url="https://example.test/over-limit"),
        ]
        candidates = night.finding_candidates(
            [night.Finding(**row) for row in rows], list(db.exec(select(OdysseusFinding))),
            [metrics.Question(1, SEED_QUESTIONS[0], "sector")], 2,
        )
        assert [reason for _, _, reason in candidates] == [
            "no_source", "no_source", "no_source", "duplicate", None, "duplicate", None, "source_limit",
        ]
        assert [(row.source_url, row.claim) for row, _, reason in candidates if reason is None] == [
            (SOURCE, rows[4]["claim"]), (SECOND, rows[6]["claim"]),
        ]


def test_offer_validation_and_merge():
    incoming = [
        offer(evidence_urls=[]),
        offer(evidence_urls=["javascript:alert(1)"]),
        offer(what_we_deliver="An assistant for writing books"),
        offer(name="Booking only", what_we_deliver="A booking assistant"),
        offer(what_we_deliver="A deal finder", evidence_urls=[SOURCE, SOURCE, "bad url"]),
    ]
    accepted = night.valid_offers([night.Offer(**row) for row in incoming], OdysseusSettings().our_capabilities)
    assert accepted == [
        offer(name="Booking only", what_we_deliver="A booking assistant"),
        offer(what_we_deliver="A deal finder"),
    ]
    previous = [offer(name=f"Offer {n}") for n in range(6)] + [offer(name="BOOKING DESK", evidence_urls=[SOURCE, SECOND])]
    newer = offer(evidence_urls=[SOURCE, SECOND], risks="Updated risk")
    merged = night.merge_offers(previous, [newer])
    assert len(merged) == 5
    assert merged[0] == newer


@pytest.mark.parametrize(("markets", "counts"), [
    (["Netherlands", "NL", "Poland", "Germany"], "NL 2 · PL 1 · other 1"),
    ([], "NL 0 · PL 0 · other 0"),
])
def test_night_renders_sources_by_country(markets, counts):
    findings = [finding(market=market) for market in markets]
    body = night.render_night([], findings, {"offers": [], "open_questions": []})
    assert f"## Findings\n\nSources by country: {counts}\n\n" in body


async def test_night_saves_findings_versions_and_verified_report(monkeypatch):
    first = "Which sectors with 10 employees need this most?"
    second = "Which small-business sectors in Poland need booking help?"
    with session() as db:
        seed = load_playbook(db)
        save_version(db, seed, seed.data | {"open_questions": [first, second, *SEED_QUESTIONS[2:]]})
        db.commit()
    async def checked(urls):
        return dict.fromkeys(urls, True)

    monkeypatch.setattr(night, "check_sources", checked)
    monkeypatch.setattr(metrics, "pick_questions", lambda arms, history, count: arms[:count])
    mock_codex(monkeypatch, lessons, {"changes": []}, label="odysseus:lessons", search=False, effort="low")
    first_finding = night.Finding(**finding(idea_id=1, question=first, question_category="sector")).model_dump()
    second_finding = first_finding | {"source_url": SECOND, "market": "Poland", "question": second}
    calls = mock_codex(monkeypatch, night, {
        "findings": [first_finding, first_finding, second_finding],
        "offers": [offer(), offer(name="No evidence", evidence_urls=[])],
        "answered_questions": [
            {"idea_id": 1, "question": first.upper(), "question_category": "sector"},
            {"idea_id": 1, "question": SEED_QUESTIONS[2], "question_category": "pricing"},
        ],
        "new_questions": [
            {"idea_id": 1, "question": q, "question_category": "sector" if q == first else "pricing"}
            for q in ["What does onboarding cost?", "  what does onboarding cost? ", first]
        ],
        "sources_read": 2,
    }, label="odysseus:night", search=True, effort="medium")
    brief = await night.run_night(OdysseusSettings())
    assert len(calls) == 1 and first in calls[0] and second in calls[0]
    assert brief.kind == "daily" and brief.title == "Night report"
    assert brief.data["questions"] == [first, second]
    assert brief.summary.endswith("2 new findings, 1 offer ideas.")
    assert verify_numbers(brief.summary, brief.data) == []
    assert "## Findings\n\nSources by country: NL 1 · PL 1 · other 0\n\n" in brief.body
    assert f"[Small business survey]({SOURCE})" in brief.body
    assert "### Poland" in brief.body and "1. **Booking desk**" in brief.body
    assert "100–200 per month" in brief.body
    assert {source["url"] for source in brief.sources} == {SOURCE, SECOND}
    with session() as db:
        versions = db.exec(select(OdysseusPlaybook).order_by(OdysseusPlaybook.version)).all()
        assert [row.version for row in versions] == [1, 2, 3]
        assert versions[1].data["open_questions"][0] == first
        assert versions[2].data["open_questions"] == [second, *SEED_QUESTIONS[2:], "What does onboarding cost?"]
        assert db.get(OdysseusIdea, 1).evidence["sub_offers"] == [offer()]
        assert len(db.exec(select(OdysseusFinding)).all()) == 2


@pytest.mark.parametrize("threshold", [True, False])
async def test_job_yields_without_publishing(monkeypatch, threshold):
    async def exhausted(*args, **kwargs):
        raise CodexUsageLimitError("limit reached")

    monkeypatch.setattr("hub.agents.odysseus.builder.run_codex", exhausted)
    if threshold:
        monkeypatch.setattr(plugin.codex_runner, "should_yield", lambda *_: (True, "Near the limit"))
    else:
        monkeypatch.setattr(night, "run_codex", exhausted)
    events = []
    monkeypatch.setattr(plugin.notifier, "publish", lambda name, data: events.append((name, data)))
    await plugin.OdysseusPlugin().scheduled_jobs()[0].run()
    with session() as db:
        assert db.exec(select(Brief)).first() is None
        assert db.exec(select(OdysseusFinding)).first() is None
    assert events[-1][0] == "run"
    assert events[-1][1]["state"] == "finished"
    assert events[-1][1]["status"] == "paused"


async def test_review_and_approval_are_database_only(monkeypatch):
    proposal = {"title": "Group booking findings", "why": "Repeated themes", "change": "Group findings by sector."}
    with session() as db:
        db.add_all([
            OdysseusFinding(**finding()),
            OdysseusFinding(**finding(claim="An old finding."), created_at=utcnow() - timedelta(days=8)),
        ])
        seed = load_playbook(db)
        save_version(db, seed, seed.data | {"chosen_offer": offer(), "notes": "Owner notes"})
        db.commit()
    calls = mock_codex(monkeypatch, review, {
        "hypotheses": ["Salons need a booking assistant."],
        "learned": ["Enquiry handling takes staff time."],
        "open_questions": ["What tools do local salons use?"],
        "offers": [offer(), offer(name="Invented evidence", evidence_urls=[SECOND])],
        "code_proposals": [proposal],
        "experiment": None, "new_ideas": [], "tests": [], "blockers": [], "finding_ids": [], "idea_estimates": [],
    }, label="odysseus:review", search=False)
    brief = await review.run_review(OdysseusSettings())
    assert "An old finding." not in calls[0] and finding()["claim"] in calls[0]
    assert brief.kind == "weekly" and brief.title == "Weekly review"
    assert brief.data["findings_count"] == 1
    assert brief.data["offers"] == [offer()]
    assert verify_numbers(brief.summary, brief.data) == []
    with session() as db:
        approval = db.exec(select(Approval)).one()
        assert (approval.agent, approval.kind, approval.status, approval.payload) == (
            "odysseus", "code_proposal", ApprovalStatus.pending, proposal,
        )
        approval.status = ApprovalStatus.approved
        db.commit()
        db.refresh(approval)

    def file_write(*args, **kwargs):
        pytest.fail("Accepting a proposal attempted a filesystem write")

    import builtins
    import io
    import os

    def guard_open(original):
        def guarded(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in "wax+"):
                file_write()
            return original(file, mode, *args, **kwargs)
        return guarded

    agent = plugin.OdysseusPlugin()
    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", guard_open(builtins.open))
        guard.setattr(io, "open", guard_open(io.open))
        for name in ("open", "write", "mkdir", "unlink", "rename", "replace", "system"):
            guard.setattr(os, name, file_write)
        executor = Executor(guard=None, notifier=None, dry_run=False)
        decided = await executor.run_approval(agent, approval)
        assert decided.status == ApprovalStatus.executed and decided.result == {"accepted": True}
        assert await agent.execute_approval(approval) == {"accepted": True}

    with session() as db:
        versions = db.exec(select(OdysseusPlaybook).order_by(OdysseusPlaybook.version)).all()
        assert [row.version for row in versions] == [1, 2, 3, 4]
        assert "todo" not in versions[2].data
        assert versions[3].data["todo"] == [proposal | {"approval_id": approval.id}]
        assert versions[3].data["chosen_offer"] == offer()
        assert versions[3].data["notes"] == "Owner notes"


async def test_chat_commands_and_history_without_codex(tmp_path):
    agent = plugin.OdysseusPlugin()
    with session() as db:
        seed = load_playbook(db)
        save_version(db, seed, seed.data | {"offers": [offer()]})
        db.commit()

    async def chat(message):
        events = [event async for event in agent.chat(message)]
        assert events[0][0] == "status"
        return events[-1][1]["text"]

    assert agent._command("pick offer 1") is None
    assert await chat("add question: Who buys this?") == "Added to the playbook."
    assert await chat("add question:   WHO buys this?") == "That question is already open."
    assert "- Who buys this?" in await chat("questions")
    assert await agent.status() == {
        "phase": "research", "playbook_version": 3, "findings": 0,
        "ideas_active": 2, "night_score": None, "experiment": None,
        "profit_28d_eur": 0.0, "money_metric": 0.0, "running": None,
    }
    with session() as db:
        versions = db.exec(select(OdysseusPlaybook).order_by(OdysseusPlaybook.version)).all()
        assert versions[1].data["chosen_offer"] is None
        assert versions[2].data["chosen_offer"] is None
        assert versions[2].data["open_questions"][-1] == "Who buys this?"
        assert len(db.exec(select(ChatMessage)).all()) == 6

    registry = Registry()
    registry.register(agent)
    app = create_app(
        settings=Settings(_env_file=None, llm_provider="openai", app_passcode="test", data_dir=tmp_path),
        registry=registry, start_background=False,
    )
    with TestClient(app) as client:
        response = client.get("/api/chat/history?agent=odysseus", headers={"Authorization": "Bearer test"})
    assert response.status_code == 200
    assert response.json()[0] == {"role": "user", "text": "add question: Who buys this?"}
    assert response.json()[-1]["role"] == "assistant"


async def test_chat_cites_stored_finding_urls(monkeypatch):
    with session() as db:
        row = OdysseusFinding(**finding())
        db.add(row)
        db.commit()
        finding_id = row.id
    calls = mock_codex(monkeypatch, plugin, {
        "text": "Local businesses reported spending time on booking.",
        "finding_ids": [finding_id, finding_id, 9999],
    }, label="odysseus:chat", search=False, effort="low")
    agent = plugin.OdysseusPlugin()
    events = [event async for event in agent.chat("What do we know about booking?")]
    assert finding()["claim"] in calls[0]
    assert events[-1][1]["text"].count(f"[Small business survey]({SOURCE})") == 1


def test_plugin_jobs_registered_with_settings():
    registry = Registry()
    load_plugins(registry)
    agent = registry.get("odysseus")
    assert agent.rate_limits() == {}
    assert [(job.name, job.at_times, job.days) for job in agent.scheduled_jobs()] == [
        ("night", ["02:00"], "daily"), ("review", ["03:00"], "sun"),
        ("scout", ["07:00", "12:00", "17:00", "22:00"], "daily"),
    ]
    with session() as db:
        db.add(AgentSetting(agent="odysseus", data={"night_time": "23:25", "review_day": "wed"}))
        db.commit()
    assert [(job.name, job.at_times, job.days) for job in agent.scheduled_jobs()] == [
        ("night", ["23:25"], "daily"), ("review", ["00:25"], "thu"),
        ("scout", ["07:00", "12:00", "17:00", "22:00"], "daily"),
    ]
