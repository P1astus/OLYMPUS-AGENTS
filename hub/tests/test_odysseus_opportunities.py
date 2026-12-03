import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from jsonschema import validate
from pydantic import ValidationError

from hub.agents.linkedin.plugin import LinkedInPlugin
from hub.agents.odysseus import builder, constitution, enrich, ideas, lessons, memory, night, opportunities, plugin, scout
from hub.agents.odysseus.plugin import OdysseusPlugin
from hub.agents.odysseus.settings import OdysseusSettings
from hub.agents.odysseus.store import (
    OdysseusExperience, OdysseusIdea, OdysseusMilestone, OdysseusMoney, OdysseusOpportunity, OdysseusRun, load_playbook,
)
from hub.api import create_app
from hub.config import Settings
from hub.core.codex_runner import CodexUsageLimitError
from hub.core.db import Approval, ApprovalStatus, Brief, select, session, utcnow
from hub.core.executor import Executor
from hub.core.guard import Guard
from hub.core.notify import notifier
from hub.core.plugin import Registry

AUTH = {"Authorization": "Bearer test"}
NL_BODY = (
    "Beste team, ik studeer in Utrecht en zag dat jullie veel afspraken telefonisch afhandelen.\n\n"
    "Mag ik laten zien hoe een assistent jullie kan helpen?\n"
    "Geen interesse? Laat het weten, dan stuur ik geen verdere berichten."
)
PL_BODY = (
    "Dzień dobry, studiuję w Utrecht. Czy mogę przesłać Państwu krótką informację "
    "o obsłudze zapytań w gabinecie?\nJeżeli nie, nie będę się ponownie kontaktować."
)
EN_BODY = (
    "Hello team, I study in Utrecht and saw that patients book appointments over the phone. "
    "Could I show you a way to handle these requests?\nPlease reply no and I will not contact you again."
)
EN_TRANSLATION = {"subject": "A question about phone bookings", "body": EN_BODY}
PL_TRANSLATION = {
    "subject": "A question",
    "body": "Hello, I study in Utrecht. May I send you a short note about handling questions at your clinic? "
            "If you say no, I will not contact you again.",
}


def candidate(host="tandarts.example.com", *, country="NL", business_name="Tandartspraktijk X",
              setup=400, hours=8, channel="email"):
    return {
        "idea_id": 1,
        "business": {
            "name": business_name, "website": f"https://www.{host}", "city": "Rotterdam", "country": country,
            "sector": "dental practice",
            "contact": {"type": channel, "value": f"info@{host}" if channel == "email" else f"https://{host}/contact"},
            "about": "This dental practice serves local patients from one clinic. Patients book by phone.",
            "about_sources": [{"title": "Contact and appointments", "url": f"https://{host}/contact"}],
            "profile": "This company is like a local doctor's office for teeth. It offers dental checkups. "
                       "It serves people who live nearby. It has one clinic. Patients call during the week to book visits.",
        },
        "why": "The practice lists phone booking. A website assistant gives patients another way to ask for a visit.",
        "evidence": [{
            "claim": "The website lists booking over the phone.", "source_title": "Contact",
            "source_url": f"https://www.{host}/contact",
        }],
        "pain": {
            "task": "Process and book appointment requests.",
            "hours_per_week_today": 9,
            "hours_per_week_with_us": 3,
            "lost_revenue_eur_per_month": None,
            "evidence": [{"claim": "Reception handles bookings by phone for three dentists.",
                          "source_title": "Appointments", "source_url": f"https://{host}/contact"}],
        },
        "offer": {
            "name": "Booking & enquiry agent", "what": "Set up an assistant that handles booking enquiries.",
            "capabilities": ["Inbox and booking assistant idea"],
            "one_liner": "We’d build them a website assistant that collects appointment requests.",
            "how_it_works": "A patient asks for a checkup through web chat after closing. "
                            "The assistant asks for their preferred time. Reception gets the request the next morning.",
            "what_we_build": ["Website chat widget", "Daily email with appointment requests"],
            "what_they_give": ["Opening hours", "Reception email address"],
            "setup_days": 5,
            "before_after": {
                "today": "Patients call the clinic. Staff take the calls during opening hours.",
                "with_us": "Patients leave a request on the website. Staff get an email with the details.",
            },
            "steps_detailed": [
                {"title": title, "what_happens": what, "owner_hours": time, "when": when}
                for title, what, time, when in [
                    ("First contact", "Send the clinic a short email.", 0.5, "Monday"),
                    ("Demo", "Show staff how a patient leaves a request.", 1, "Tuesday"),
                    ("Build", "Put together the website chat and staff email.", 4, "Wednesday"),
                    ("Test", "Ask staff to try two example requests.", 1, "Thursday"),
                    ("Go live", "Add the chat to the clinic's site.", 1, "Friday"),
                    ("Upkeep", "Check for failed emails and fix them.", 0.5, "Monthly"),
                ]
            ],
            "payment": {"what_they_get": "The setup fee covers the build and test. The monthly fee covers upkeep."},
            "terms": [{"term": "Website chat", "meaning": "A small box on the site where people send messages."}],
        },
        "plan": [{"step": "Owner configures and checks the workflow", "owner_hours": hours, "when": "this week"}],
        "earnings": {
            "setup_fee_eur": setup, "monthly_eur": 79, "probability": 0.15, "owner_hours_total": hours,
            "expected_value_eur_12m": 99999, "expected_profit_per_owner_hour_eur": 99999,
            "reasoning": "Estimate based on the work involved.",
        },
        "draft": {
            "language": {"NL": "nl", "PL": "pl"}.get(country, "en"),
            "subject": "Vraag over afspraken & telefoon?",
            "body": {"NL": NL_BODY, "PL": PL_BODY}.get(country, EN_BODY),
            "channel": channel,
            "translation_en": {"NL": EN_TRANSLATION, "PL": PL_TRANSLATION}.get(country),
        },
        "compliance_note": "Public practice contact only.",
        "risks": ["Whether the website supports a chat widget."],
        "region": None, "city_size": "medium", "hook": "reduce booking calls",
    }


@pytest.fixture
def services(monkeypatch):
    batch, calls, pushes, events = [], [], [], []

    async def codex(prompt, schema, **kwargs):
        calls.append((prompt, schema, kwargs))
        assert kwargs["allow_shell"] is False
        return SimpleNamespace(output={"opportunities": list(batch)})

    async def health(urls):
        return {url: "dead" not in url for url in urls}

    async def push(title, body):
        pushes.append((title, body))

    monkeypatch.setattr(scout, "run_codex", codex)
    monkeypatch.setattr(scout, "check_sources", health)
    monkeypatch.setattr(notifier, "push", push)
    monkeypatch.setattr(notifier, "publish", lambda name, data: events.append((name, data)))
    return SimpleNamespace(batch=batch, calls=calls, pushes=pushes, events=events)


def stored_cards():
    with session() as db:
        return list(db.exec(select(OdysseusOpportunity).order_by(OdysseusOpportunity.id)))


@pytest.mark.parametrize(("change", "reason"), [
    (lambda row: row["business"].update(website="https://dead.example.net", contact={"type": "email", "value": "info@dead.example.net"}),
     "dead_site"),
    (lambda row: row["business"]["contact"].update(value="info@generic-mail.example.org"), "free_mail"),
    (lambda row: row["business"]["contact"].update(value="kontakt@generic-mail.example.org"), "free_mail"),
    (lambda row: row["business"]["contact"].update(value="info@tandarts.example.com.other.example.net"), "contact_domain_mismatch"),
    (lambda row: row["business"]["contact"].update(value="private.person@tandarts.example.com"), "private_contact"),
    (lambda row: row["draft"].update(body=NL_BODY + " afspraak" * 180), "draft_too_long"),
    (lambda row: row["draft"].update(body=NL_BODY.rsplit("\n", 1)[0]), "missing_opt_out"),
    (lambda row: row["draft"].update(body=EN_BODY), "wrong_language"),
    (lambda row: row["draft"].update(language="en"), "wrong_language"),
    (lambda row: (row["business"].update(country="PL"), row["draft"].update(body=PL_BODY + "\nCena: 400 PLN.", language="pl")),
     "polish_draft_requires_consent"),
    (lambda row: (row["business"].update(country="PL"), row["draft"].update(
        body="Dzień dobry, oferuję usługę obsługi zapytań dla gabinetów.\nProszę dać znać, a nie będę pisać ponownie.",
        language="pl")), "polish_draft_requires_consent"),
    (lambda row: row["evidence"][0].update(source_url="file:///home/contact"), "invalid_evidence"),
    (lambda row: row["offer"].update(capabilities=["Something else"]), "unknown_capability"),
    (lambda row: row["earnings"].update(probability=0.7), "invalid_earnings"),
    (lambda row: row["earnings"].update(owner_hours_total=0), "invalid_earnings"),
    (lambda row: row["business"].pop("about"), "missing_company_profile"),
    (lambda row: row["business"].update(about="A one-sentence profile."), "missing_company_profile"),
    (lambda row: row["business"].update(about="One. Two. Three. Four."), "missing_company_profile"),
    (lambda row: row["business"].update(about="Long profile. " + "x" * 600), "missing_company_profile"),
    (lambda row: row["business"].update(about_sources=[]), "missing_company_profile"),
    (lambda row: row["business"]["about_sources"][0].update(url="ftp://tandarts.example.com"), "missing_company_profile"),
    (lambda row: row["business"].update(profile="One sentence."), "invalid_profile"),
    (lambda row: row["business"].update(profile="One. Two. Three. " + "x" * 890), "invalid_profile"),
    (lambda row: row["offer"]["before_after"].update(with_us="One sentence."), "invalid_before_after"),
    (lambda row: row["offer"].update(steps_detailed=[]), "invalid_detailed_steps"),
    (lambda row: row["offer"]["steps_detailed"][0].update(owner_hours=0), "invalid_detailed_steps"),
    (lambda row: row["offer"]["steps_detailed"][0].update(owner_hours=21), "invalid_detailed_steps"),
    (lambda row: row["offer"].update(terms=row["offer"]["terms"] * 5), "invalid_terms"),
    (lambda row: row["draft"].pop("translation_en"), "missing_translation"),
    (lambda row: row["draft"].update(translation_en={"subject": " ", "body": EN_BODY}), "missing_translation"),
    (lambda row: row["draft"].update(translation_en={"subject": "Hello", "body": "Too short."}), "missing_translation"),
    (lambda row: row["draft"].update(translation_en={"subject": "Hello", "body": EN_BODY * 3}), "missing_translation"),
    (lambda row: row["offer"].update(what_we_build=["PDF document", "Event kit", "Booking guide"]), "not_an_agent"),
    (lambda row: row["offer"].update(what_we_build=["Sjabloon", "Handleiding", "Consulting"]), "not_an_agent"),
    (lambda row: row["offer"].update(what_we_build=["Szablon", "Poradnik"]), "not_an_agent"),
])
async def test_scout_records_invalid_candidates(services, change, reason, monkeypatch):
    monkeypatch.setattr(scout, "_FREE_MAIL", scout._FREE_MAIL | {"example.org"})
    row = candidate()
    change(row)
    services.batch.append(row)
    await scout.run_scout(OdysseusSettings())
    assert stored_cards() == []
    assert services.pushes == []
    with session() as db:
        event = db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_validation",
        )).one()
        assert event.outcome == {"kept": False, "reason": reason}
    if reason in {"missing_company_profile", "not_an_agent", "invalid_risks"}:
        assert len(services.calls) == 1


@pytest.mark.parametrize("fields", [
    {"one_liner": ""},
    {"one_liner": "x" * 221},
    {"one_liner": "One. Two."},
    {"how_it_works": "One. Two."},
    {"how_it_works": "One. Two. Three. Four. Five. Six."},
    {"what_we_build": []},
    {"what_we_build": ["Agent"] * 6},
    {"what_we_build": [" "]},
    {"what_they_give": []},
    {"what_they_give": ["FAQ"] * 6},
    {"what_they_give": [" "]},
    {"setup_days": 0},
    {"setup_days": -1},
    {"setup_days": 31},
])
def test_vague_offer_fields(fields):
    assert scout._offer_error(scout.Offer.model_validate(candidate()["offer"] | fields)) == "vague_offer"


@pytest.mark.parametrize("component", [
    "Booking assistant", "Email agent", "Web chat", "Booking bot", "Automatic replies",
    "Automatische bevestiging", "Automatyczna odpowiedź", "Reply sender", "Scheduled summary",
    "Daily notification",
])
def test_offer_can_include_documents_alongside_automation(component):
    offer = candidate()["offer"] | {"what_we_build": [f"Template with {component}", "Guide"], "setup_days": 30}
    assert scout._offer_error(scout.Offer.model_validate(offer)) is None


@pytest.mark.parametrize("repair_works", [True, False])
async def test_vague_offer_gets_one_offer_only_repair(services, monkeypatch, repair_works):
    row = candidate()
    repaired_offer = row["offer"].copy()
    row["offer"].update(one_liner="", what="Set it up.")
    services.batch.append(row)
    original_codex = scout.run_codex
    repair_calls = []

    async def codex(prompt, schema, **kwargs):
        if kwargs["label"] == "odysseus:scout":
            return await original_codex(prompt, schema, **kwargs)
        repair_calls.append(kwargs["label"])
        assert kwargs["search"] is False and kwargs["allow_shell"] is False
        assert constitution.OUTREACH_RULES in prompt
        assert set(schema["properties"]) == {
            "what", "one_liner", "how_it_works", "what_we_build", "what_they_give", "setup_days",
        }
        rewritten = {key: repaired_offer[key] for key in schema["properties"]}
        if not repair_works:
            rewritten["setup_days"] = 31
        validate(rewritten, schema)
        return SimpleNamespace(output=rewritten)

    monkeypatch.setattr(scout, "run_codex", codex)
    await scout.run_scout(OdysseusSettings())
    assert repair_calls == ["odysseus:offer-repair"]
    if repair_works:
        card = stored_cards()[0].payload
        assert card["offer"] == repaired_offer | {
            "payment": repaired_offer["payment"] | {
                "setup_fee_eur": 400, "monthly_eur": 79, "share_of_value": pytest.approx(79 / (6 * 4.33 * 35)),
            },
        }
        for key in ("business", "why", "evidence", "plan", "draft", "risks"):
            assert card[key] == row[key]
    else:
        assert stored_cards() == []
        with session() as db:
            event = db.exec(select(OdysseusExperience).where(
                OdysseusExperience.kind == "opportunity_validation",
            )).one()
        assert event.outcome == {"kept": False, "reason": "vague_offer", "repaired": True}


async def test_reuses_registrable_domains_and_enforces_no_repitch(services, monkeypatch):
    row = candidate("example.co.uk", country="GB", channel="form")
    row["business"]["contact"]["value"] = "https://forms.example.co.uk/contact"
    services.batch.append(row)
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    await scout.run_scout(OdysseusSettings())
    assert stored_cards()[0].payload["mailto"] is None

    row["business"]["website"] = "https://other.example.co.uk"
    now += timedelta(days=1)
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == 1
    with session() as db:
        assert db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_validation",
        )).one().outcome["reason"] == "repitch"

    now += timedelta(days=constitution.NO_REPITCH_DAYS)
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == 2


async def test_daily_cap_order_economics_and_push(services, monkeypatch):
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    services.batch[:] = [candidate("eerste.nl", business_name="Eerste")]
    await scout.run_scout(OdysseusSettings())

    services.batch[:] = [
        candidate("langzaam.nl", hours=80, business_name="Langzaam"),
        candidate("snel.nl", hours=2, business_name="Snel"),
        candidate("midden.nl", hours=4, business_name="Midden"),
    ]
    services.batch[0]["offer"]["payment"].update(setup_fee_eur=42, monthly_eur=666)
    # At 23:59 Amsterdam it is still the same quota day.
    now = now.replace(hour=22, minute=59)
    await scout.run_scout(OdysseusSettings())
    cards = stored_cards()
    assert [c.business["name"] for c in cards] == ["Eerste", "Snel", "Midden"]
    earnings = cards[0].payload["earnings"]
    assert earnings["expected_value_eur_12m"] == pytest.approx(202.2)
    assert earnings["expected_profit_per_owner_hour_eur"] == pytest.approx(25.275)
    for card in cards:
        for key in ("setup_fee_eur", "monthly_eur"):
            assert card.payload["offer"]["payment"][key] == card.payload["earnings"][key]
    assert services.pushes == [
        ("Odysseus · New opportunity", f"{name} · €1,348 in year one if they say yes (15% chance)") for name in ["Eerste", "Snel", "Midden"]
    ]
    prompt, schema, kwargs = services.calls[0]
    for text in (constitution.MISSION, constitution.HARD_RULES, constitution.PURPOSE, constitution.OUTREACH_RULES):
        assert text in prompt
    assert f"{constitution.PURPOSE}\n{constitution.PRODUCT_RULES}" in prompt
    for text in ("plain language", "about_sources", "what_we_build", "what_they_give", "setup_days", "risks"):
        assert text in prompt
    validate({"opportunities": [scout.Candidate.model_validate(candidate()).model_dump()], "sources_read": 2}, schema)
    assert kwargs["label"] == "odysseus:scout" and kwargs["search"] is True and kwargs["effort"] == "low"  # daytime scouting is light (owner)

    now += timedelta(minutes=1)
    services.batch[:] = [candidate("volgende.nl")]
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == constitution.MAX_OPPORTUNITIES_PER_DAY + 1


async def test_scout_schedule_limit_and_yield(services, monkeypatch):
    default = OdysseusSettings()
    assert "07:00" not in OdysseusSettings(night_time="07:00").scout_times
    for invalid in (["wrong"], ["09:30"] * 2, ["02:00"], [f"1{i}:00" for i in range(6)]):
        with pytest.raises(ValidationError):
            OdysseusSettings(scout_times=invalid)
    monkeypatch.setattr("hub.core.codex_runner.should_yield", lambda *_: (True, "Near the limit"))
    await OdysseusPlugin().run_scout()
    assert services.calls == []
    assert services.events[-1][1]["status"] == "paused"
    monkeypatch.setattr("hub.core.codex_runner.should_yield", lambda *_: (False, None))

    async def exhausted(*args, **kwargs):
        raise CodexUsageLimitError("limit")

    async def market_research(settings, *, tracker, scout_after_research):
        assert tracker.mode == "normal"
        await scout_after_research(settings, [])

    monkeypatch.setattr(plugin, "run_night", market_research)
    fake = scout.run_codex
    monkeypatch.setattr(scout, "run_codex", exhausted)
    await OdysseusPlugin().run_scout()
    assert services.events[-1][1]["status"] == "paused"
    with session() as db:
        rows = db.exec(select(OdysseusRun).order_by(OdysseusRun.id)).all()
        assert [row.note for row in rows] == ["Near the limit", "Codex usage limit reached."]
    monkeypatch.setattr(scout, "run_codex", fake)
    for _ in range(7):
        await scout.run_scout(default)
    await scout.run_scout(default, night=True)
    await scout.run_scout(default, night=True)
    assert len(services.calls) == constitution.MAX_SCOUT_SESSIONS_PER_DAY - 1


def test_mailto_uses_rfc6068_encoding():
    address = scout.Contact(type="email", value="info+sales@büro.example.com")
    draft = scout.Draft(language="nl", channel="email", subject="Vragen & café + 50%?",
                        body="Één regel\nTwee regels\r\n?body=x&cc=y")
    url = scout.build_mailto(address, draft)
    assert url.startswith("mailto:info%2Bsales@xn--bro-hoa.example.com?")
    assert "%20" in url and "%0D%0A" in url and "%26cc%3Dy" in url
    assert parse_qs(urlsplit(url).query) == {
        "subject": [draft.subject], "body": ["Één regel\r\nTwee regels\r\n?body=x&cc=y"],
    }


def test_polish_consent_and_flemish_drafts():
    polish = scout.Business.model_validate(candidate("gabinet.pl", country="PL", channel="form")["business"])
    assert scout.draft_error(
        scout.Draft(language="pl", channel="form", subject="Pytanie", body=PL_BODY, translation_en=PL_TRANSLATION), polish,
    ) is None
    belgian = scout.Business.model_validate(candidate("kliniek.be", country="BE")["business"])
    draft = scout.Draft(language="nl", channel="email", subject="Vraag", body=NL_BODY, translation_en=EN_TRANSLATION)
    assert scout.draft_error(draft, belgian, dutch_belgium=True) is None
    assert scout.draft_error(draft, belgian) == "wrong_language"


@pytest.fixture
def app(tmp_path, monkeypatch):
    registry = Registry()
    registry.register(OdysseusPlugin())
    linkedin = LinkedInPlugin()
    registry.register(linkedin)

    async def blocked(approval):
        pytest.fail("LinkedIn approval must not run in DRY_RUN")

    monkeypatch.setattr(linkedin, "execute_approval", blocked)
    app = create_app(settings=Settings(_env_file=None, data_dir=tmp_path, app_passcode="test", dry_run=True),
                     registry=registry, start_background=False)
    app.state.executor = Executor(Guard(), notifier, dry_run=True)
    return app


async def test_approval_edit_reject_send_and_outcome_api(services, app, monkeypatch):
    services.batch.extend([candidate("send.nl"), candidate("reject.nl", channel="form")])
    await scout.run_scout(OdysseusSettings())
    send, reject = stored_cards()

    new_translation = EN_TRANSLATION | {"subject": "Question and proposal"}

    async def rewrite(prompt, schema, **kwargs):
        assert "shorter, more formal" in prompt
        assert constitution.OUTREACH_RULES in prompt
        assert kwargs["search"] is False
        result = {"subject": "Vraag & voorstel", "body": NL_BODY, "translation_en": new_translation}
        validate(result, schema)
        return SimpleNamespace(output=result)

    monkeypatch.setattr(scout, "run_codex", rewrite)
    send_url, reject_url = (f"/api/approvals/{row.approval_id}" for row in (send, reject))
    outcome_url = f"/api/odysseus/opportunities/{send.id}/outcome"
    listing = "/api/odysseus/opportunities"
    with TestClient(app) as client:
        assert client.get(listing).status_code == 401
        assert client.post(outcome_url, json={"outcome": "replied"}).status_code == 401
        assert client.get(listing + "?status=rejected", headers=AUTH).status_code == 422
        assert client.post(outcome_url, headers=AUTH, json={"outcome": "replied"}).status_code == 409
        assert client.post(send_url, headers=AUTH, json={"decision": "edit", "payload": {}}).status_code == 422

        edit = client.post(send_url, headers=AUTH, json={"decision": "edit", "instruction": "shorter, more formal"})
        assert edit.status_code == 200, edit.text
        edited = edit.json()["payload"]
        assert edit.json()["status"] == "pending"
        assert edited == send.payload | {
            "draft": send.payload["draft"] | {"subject": "Vraag & voorstel", "translation_en": new_translation},
            "mailto": edited["mailto"],
        }
        assert parse_qs(urlsplit(edited["mailto"]).query)["subject"] == ["Vraag & voorstel"]
        assert stored_cards()[0].payload == edited
        assert set(edited) == {"opportunity_id", "idea", "business", "why", "evidence", "pain", "offer",
                               "plan", "earnings", "draft", "compliance_note", "mailto", "risks", "depth"}
        assert edited["business"] == services.batch[0]["business"]
        assert edited["offer"] == send.payload["offer"]
        assert edited["risks"] == services.batch[0]["risks"]
        assert len(client.get(listing + "?status=pending", headers=AUTH).json()) == 2
        result = client.post(reject_url, headers=AUTH, json={"decision": "reject", "payload": {"reason": "too far"}})
        assert result.json()["status"] == "rejected"
        approved = client.post(send_url, headers=AUTH, json={"decision": "approve"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "executed"
        assert approved.json()["result"]["owner_decision"] == "sent_by_owner"
        assert client.post(send_url, headers=AUTH, json={"decision": "approve"}).status_code == 409
        for outcome, milestone in opportunities.MILESTONES.items():
            entry = {"outcome": outcome}
            expected = {"ok": True, "milestone": milestone}
            if outcome == "paid":
                entry["amount_eur"] = 400
                expected["income_recorded"] = 400
            response = client.post(outcome_url, headers=AUTH, json=entry)
            assert response.status_code == 200
            assert response.json() == expected
        assert client.post(outcome_url, headers=AUTH, json=entry).json() == expected
        sent = client.get(listing + "?status=sent", headers=AUTH).json()
        assert len(sent) == 1
        event_times = [event["at"] for event in sent[0]["outcomes"]]
        assert sent == [{
            "opportunity_id": send.id, "approval_id": send.approval_id, "status": "sent",
            "business": {"name": send.business["name"], "city": "Rotterdam", "country": "NL"},
            "offer": {"name": send.payload["offer"]["name"]},
            # Calibration fields can change after outcomes; money fields must match the card.
            "earnings": {key: send.payload["earnings"].get(key) for key in (
                "expected_value_eur_12m", "setup_fee_eur", "monthly_eur", "probability",
            )} | {key: sent[0]["earnings"][key] for key in ("chance_source", "calibration_n")},
            "sent_at": stored_cards()[0].sent_at.replace(tzinfo=UTC).isoformat(),
            "outcomes": [{"outcome": label, "at": at}
                         for label, at in zip(opportunities.MILESTONES, event_times, strict=True)],
        }]
        assert all(datetime.fromisoformat(at).tzinfo == UTC for at in event_times)
        assert client.post(outcome_url, headers=AUTH, json={"outcome": "declined"}).json() == {"ok": True}
        assert client.get(listing + "?status=sent", headers=AUTH).json() == []
        assert [row["status"] for row in client.get(listing, headers=AUTH).json()] == ["rejected", "declined"]
        assert client.get(listing + "?status=pending", headers=AUTH).json() == []

    with session() as db:
        milestones = db.exec(select(OdysseusMilestone)).all()
        assert {(m.milestone, m.idea_id, m.source) for m in milestones} == {
            (m, 1, "owner") for m in opportunities.MILESTONES.values()
        }
        income = db.exec(select(OdysseusMoney)).one()
        assert (income.kind, income.amount_eur, income.idea_id, income.source) == ("income", 400, 1, "owner")
        events = list(db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind.in_(["opportunity_decision", "opportunity_outcome"]),
        ).order_by(OdysseusExperience.id)))
        assert events[0].outcome == {"outcome": "rejected", "reason": "too far", "source": "owner"}
        assert events[1].outcome["outcome"] == "sent"
        assert events[1].context["opportunity_id"] == send.id
        assert events[1].context["city_size"] == "medium"
        assert events[-2].outcome["outcome"] == "paid"
        report = opportunities.report_data(db, utcnow() - timedelta(days=1))
        assert report["conversion"]["country"]["NL"] == {"sent": 1, "replied": 1, "paid": 1}
        assert "## Opportunities" in opportunities.render_report(report)


async def test_revising_legacy_card_needs_no_v2_fields(monkeypatch):
    row = candidate()
    business = {key: row["business"][key] for key in ("name", "website", "city", "country", "sector", "contact")}
    offer = {key: row["offer"][key] for key in ("name", "what", "capabilities")}
    legacy_draft = {key: value for key, value in row["draft"].items() if key != "translation_en"}
    payload = {"business": business, "offer": offer, "why": row["why"], "evidence": row["evidence"],
               "draft": legacy_draft}

    async def rewrite(*args, **kwargs):
        return SimpleNamespace(output={"subject": "Vraag over afspraken", "body": NL_BODY,
                                       "translation_en": EN_TRANSLATION})

    monkeypatch.setattr(scout, "run_codex", rewrite)
    edited = await scout.revise_draft(Approval(agent="odysseus", kind="opportunity", payload=payload),
                                     "Shorter subject", dutch_belgium=False)
    assert edited == payload | {
        "draft": row["draft"] | {"subject": "Vraag over afspraken"}, "mailto": edited["mailto"],
    }


def test_linkedin_approval_still_obeys_dry_run(app):
    with session() as db:
        approval = Approval(agent="linkedin", kind="post", payload={})
        db.add(approval)
        db.commit()
        id_ = approval.id
    with TestClient(app) as client:
        [reviewed] = client.get("/api/approvals", headers=AUTH).json()
        response = client.post(f"/api/approvals/{id_}", headers=AUTH,
                               json={"decision": "approve", "payload_hash": reviewed["payload_hash"]})
    assert response.status_code == 200
    assert response.json()["status"] == ApprovalStatus.approved
    assert response.json()["result"] == {"dry_run": True}


async def test_chat_records_owner_outcomes_and_lessons(services):
    services.batch.extend([candidate("een.nl"), candidate("twee.nl")])
    await scout.run_scout(OdysseusSettings())
    agent = OdysseusPlugin()
    first, second = stored_cards()

    async def chat(command):
        events = [event async for event in agent.chat(command)]
        return events[-1][1]["text"]

    for card in (first, second):
        assert "as sent" in await chat(f"sent {card.id}")
        assert "replied" in await chat(f"outcome {card.id} replied")
    assert "€400" in await chat(f"outcome {first.id} paid €400")

    with session() as db:
        rows = list(db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "opportunity_outcome")))
        assert scout._reach_arms(rows, 1) == {
            "sector": "dental practice", "country": "NL", "language": "nl", "hook": "reduce booking calls",
        }
        lesson = lessons.LessonChange(
            action="add", lesson_id=None,
            scope=lessons.LessonScope(kind="opportunity_outcome", market=None, domain=None,
                                     question_category=None, sector="dental practice"),
            direction="converted", support_ids=[rows[0].id, rows[1].id], against_ids=[], support=2, against=0,
        )
        changes = lessons.apply_lessons(db, [lesson], 1)
        assert "dental practice" in changes["added"][0]["text"]


async def test_scheduled_scout_researches_and_scouts_at_normal_depth(monkeypatch):
    labels = []

    async def codex(prompt, schema, *, label, effort, search, **kwargs):
        labels.append(label)
        assert effort == "low" and search
        assert "Read at most 15 distinct pages" in prompt
        if label == "odysseus:night":
            output = {"findings": [], "offers": [], "answered_questions": [], "new_questions": [], "sources_read": 9}
        else:
            assert label == "odysseus:scout" and "Find up to 5 opportunities" in prompt
            output = {
                "opportunities": [scout.Candidate.model_validate(candidate()).model_dump()],
                "sources_read": 11,
            }
        validate(output, schema)
        return SimpleNamespace(output=output)

    async def links(urls):
        return dict.fromkeys(urls, True)

    async def push(*args):
        pass

    monkeypatch.setattr(night, "run_codex", codex)
    monkeypatch.setattr(scout, "run_codex", codex)
    monkeypatch.setattr(scout, "check_sources", links)
    monkeypatch.setattr(scout.notifier, "push", push)
    jobs = OdysseusPlugin().scheduled_jobs()
    assert jobs[2].at_times == ["07:00", "12:00", "17:00", "22:00"]
    await jobs[2].run()
    assert labels == ["odysseus:night", "odysseus:scout"]

    with session() as db:
        row = db.exec(select(OdysseusRun)).one()
        assert (row.mode, row.trigger, row.status) == ("normal", "schedule", "done")
        assert row.stats["sources_read"] == 20
        assert row.stats["passes"] == 2
        assert row.stats["cards_created"] == 1
        depth = db.exec(select(OdysseusOpportunity)).one().payload["depth"]
        assert depth == {"mode": "normal", "sources_read_about_company": 2, "critic": None}


async def test_scheduled_deep_research_validates_dives_and_critic_before_report(monkeypatch, services):
    rows = [candidate(host, business_name=f"Clinic {i}")
            for i, host in enumerate(["example.com", "example.net", "example.org", "clinic-three.nl", "clinic-four.example.edu"])]
    rows[4]["business"]["contact"]["value"] = "private.person@clinic-four.example.edu"
    labels = []
    config = SimpleNamespace(codex_effort="high", codex_light_effort="low")
    monkeypatch.setattr(night, "get_settings", lambda: config)
    monkeypatch.setattr(scout, "get_settings", lambda: config)
    monkeypatch.setattr(plugin.codex_runner, "should_yield", lambda *_: (False, ""))
    market_url = "https://cbs.nl/report"

    async def link_check(urls):
        return dict.fromkeys(urls, True)

    async def codex(prompt, schema, *, label, effort, search, **kwargs):
        labels.append(label)
        if label == "odysseus:night":
            assert (search, effort) == (True, "high")
            assert "Read at most 60 distinct pages" in prompt
            arm = json.loads(prompt.splitlines()[-1])["questions"][0]
            output = {
                "findings": [arm | {"market": "Netherlands", "topic": "Booking", "kind": "demand",
                                    "claim": "Businesses reported problems with booking.",
                                    "source_title": "Market report", "source_url": market_url,
                                    "confidence": "reported", "hard_blocker": None}],
                "offers": [], "answered_questions": [arm], "new_questions": [], "sources_read": 18,
            }
        elif label == "odysseus:lessons":
            output = {"changes": []}
        elif label == "odysseus:scout":
            assert search and "Find up to 8 opportunities" in prompt and market_url in prompt
            output = {"opportunities": [scout.Candidate.model_validate(row).model_dump() for row in rows],
                      "sources_read": 20}
        elif label == "odysseus:deep-dive":
            assert (search, effort) == (True, "medium")
            company = json.loads(prompt.splitlines()[-1])["business"]
            index = int(company["name"].split()[-1])
            assert index != 4
            hiring_url = f"https://clinic{index}.nl/careers"
            output = {
                "about": company["about"], "profile": company["profile"].replace("one clinic", "two clinics"),
                "about_sources": company["about_sources"],
                "pain": rows[index]["pain"] | {
                    "hours_per_week_today": 3 if index == 3 else 11,
                    "evidence": [{"claim": "The job ad lists appointment scheduling.", "source_title": "Jobs",
                                  "source_url": hiring_url}],
                },
                "pages_read": 6,
            }
        elif label == "odysseus:build-plan":
            assert not search and "Critic reason for 2" in prompt
            output = {"title": "", "why": "", "change_description": "", "acceptance_checks": []}
        else:
            assert label == "odysseus:critic-card" and (search, effort) == (False, "high")
            card = json.loads(prompt.splitlines()[-1])
            index = int(card["business"]["name"].split()[-1])
            assert card["pain"]["hours_saved_per_week"] == 8
            assert "two clinics" in card["business"]["profile"]
            assert card["pain"]["evidence"][0]["source_url"].endswith("/careers")
            assert card["earnings"]["probability"] == 0.15
            output = {"verdict": "drop" if index == 2 else "keep", "reasons": [f"Critic reason for {index}"],
                      "adjusted_probability": 0.05 if index == 1 else 0.5}
        validate(output, schema)
        return SimpleNamespace(output=output)

    monkeypatch.setattr(night, "check_sources", link_check)
    for module in (night, lessons, scout, builder):
        monkeypatch.setattr(module, "run_codex", codex)
    jobs = OdysseusPlugin().scheduled_jobs()
    assert jobs[0].at_times == ["02:00"]
    await jobs[0].run()
    assert labels == ["odysseus:night", "odysseus:lessons", "odysseus:scout",
                      *["odysseus:deep-dive", "odysseus:critic-card"] * 3, "odysseus:deep-dive", "odysseus:build-plan"]
    cards = {card.business["name"]: card.payload for card in stored_cards()}
    assert set(cards) == {"Clinic 0", "Clinic 1"}
    for index, chance in enumerate([0.15, 0.05]):
        card = cards[f"Clinic {index}"]
        assert card["earnings"]["probability"] == chance
        assert card["earnings"]["model_probability"] == 0.15
        recalibrated = opportunities.calibrated_earnings(card["earnings"], card["business"], {("dental practice", "NL"): (20, 20)})
        assert recalibrated["probability"] == chance
        assert card["depth"] == {"mode": "deep", "sources_read_about_company": 6,
                                 "critic": {"verdict": "keep", "notes": [f"Critic reason for {index}"]}}
    with session() as db:
        row = db.exec(select(OdysseusRun)).one()
        assert (row.mode, row.trigger, row.status) == ("deep", "schedule", "done")
        assert row.stats | {"minutes": 0} == {
            "passes": 10, "sources_read": 62, "sources_kept": 17, "primary_sources": 1,
            "companies_deep_dived": 4, "ideas_challenged": 3, "ideas_dropped_by_critic": 1,
            "cards_created": 2, "minutes": 0,
        }
        assert "Critic dropped 1 of 3 ideas" in [step["text"] for step in row.steps]
        assert "Deep-dive: Clinic 0 (6 pages read)" in [step["text"] for step in row.steps]
        dropped = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "critic_drop")).one()
        assert dropped.outcome == {"kept": False, "reasons": ["Critic reason for 2"]}
        assert db.exec(select(Brief).where(Brief.title == "Night report")).one().data["opportunities"]["pending"] == 2
        assert db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "scout_session",
        )).one().context == {"night": True}


@pytest.mark.parametrize("rewrite_body", [EN_BODY, NL_BODY])
async def test_invalid_rewrite_preserves_pending_card_and_can_resume_approved_card(
    services, app, monkeypatch, rewrite_body,
):
    services.batch.append(candidate())
    await scout.run_scout(OdysseusSettings())
    card = stored_cards()[0]

    async def rewrite(*args, **kwargs):
        return SimpleNamespace(output={"subject": "Vraag", "body": rewrite_body})

    monkeypatch.setattr(scout, "run_codex", rewrite)
    url = f"/api/approvals/{card.approval_id}"
    with TestClient(app) as client:
        response = client.post(url, headers=AUTH, json={"decision": "edit", "instruction": "shorter"})
        assert response.status_code == 422
        assert ("missing_translation" if rewrite_body == NL_BODY else "wrong_language") in response.json()["detail"]
        assert stored_cards()[0].payload == card.payload
        with session() as db:
            approval = db.get(Approval, card.approval_id)
            assert approval.status == ApprovalStatus.pending
            assert approval.payload == card.payload
            approval.status = ApprovalStatus.approved
            approval.decided_at = utcnow()
            db.commit()
        response = client.post(url, headers=AUTH, json={"decision": "approve"})
        assert response.json()["status"] == "executed"
        assert stored_cards()[0].status == "sent"


def test_other_odysseus_approvals_record_in_dry_run(app):
    with session() as db:
        spend = Approval(agent="odysseus", kind="spend_proposal", payload={"idea_id": 1})
        plan = Approval(agent="odysseus", kind="test_plan", payload={"idea_id": 1})
        code = Approval(agent="odysseus", kind="code_proposal",
                        payload={"title": "Improve reports", "why": "Better reports", "change": "Group findings"})
        db.add_all([spend, plan, code])
        db.flush()
        idea = db.get(OdysseusIdea, 1)
        idea.evidence = idea.evidence | {"spend_approval_id": spend.id}
        idea.tests = [{"approval_id": plan.id}]
        ids = [spend.id, plan.id, code.id]
        db.commit()
    with TestClient(app) as client:
        for id_ in ids:
            response = client.post(f"/api/approvals/{id_}", headers=AUTH, json={"decision": "approve"})
            assert response.json()["status"] == "executed"
    with session() as db:
        idea = db.get(OdysseusIdea, 1)
        assert idea.owner_decision == "approved"
        assert idea.tests[0]["owner_decision"] == "approved"
        assert load_playbook(db).data["todo"][0]["approval_id"] == ids[2]


def test_owner_schedule_and_usage_limits():
    """Owner, 2026-11-30: a session every 5 hours, and Odysseus pauses at 50% / 70% usage."""
    from hub.agents.odysseus.settings import OdysseusSettings
    from hub.core import codex_runner

    settings = OdysseusSettings()
    assert [settings.night_time, *settings.scout_times] == ["02:00", "07:00", "12:00", "17:00", "22:00"]
    assert (settings.yield_5h_percent, settings.yield_weekly_percent) == (50, 70)

    limits = {"primary": {"used_percent": 55, "stale": False}, "secondary": {"used_percent": 20, "stale": False}}
    original = codex_runner.latest_limits
    codex_runner.latest_limits = lambda: limits
    try:
        assert codex_runner.should_yield({"5h": 50, "weekly": 70})[0] is True   # Odysseus pauses
        assert codex_runner.should_yield({"5h": 80, "weekly": 90})[0] is False  # other agents carry on
    finally:
        codex_runner.latest_limits = original


@pytest.mark.parametrize("problem", ["missing_opt_out", "missing_translation", "wrong_language"])
async def test_fixable_draft_gets_one_repair_and_drops_remember_details(services, monkeypatch, problem):
    """A missing opt-out is repaired once; a private contact is dropped with its details remembered."""
    row = candidate()
    if problem == "missing_opt_out":
        row["draft"]["body"] = NL_BODY.rsplit("\n", 1)[0]
    elif problem == "missing_translation":
        del row["draft"]["translation_en"]
    else:
        row["draft"].update(language="en", body=EN_BODY)
    private = candidate("private.example.org")
    private["business"]["contact"]["value"] = "person@private.example.org"
    services.batch.extend([row, private])
    calls = []
    real = scout.run_codex
    rewritten = {"subject": "Een korte demo", "body": NL_BODY,
                 "translation_en": EN_TRANSLATION | {"subject": "A short demo"}}

    async def fake(prompt, schema, **kwargs):
        calls.append(kwargs["label"])
        if kwargs["label"] == "odysseus:draft-repair":
            assert scout._FIXABLE[problem] in prompt
            assert f"{constitution.PURPOSE}\n{constitution.PRODUCT_RULES}" in prompt
            validate(rewritten, schema)
            return SimpleNamespace(output=rewritten)
        return await real(prompt, schema, **kwargs)

    monkeypatch.setattr(scout, "run_codex", fake)
    await scout.run_scout(OdysseusSettings())
    assert calls == ["odysseus:scout", "odysseus:draft-repair"]
    card, = stored_cards()
    assert card.payload["draft"] == rewritten | {"language": "nl", "channel": "email"}
    with session() as db:
        dropped = db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_validation",
        )).one()
        assert dropped.outcome["reason"] == "private_contact"
        assert dropped.context["draft_opening"]


def legacy_payload(payload):
    return {key: value for key, value in payload.items() if key != "pain"} | {
        "business": {key: value for key, value in payload["business"].items() if key != "profile"},
        "offer": {key: value for key, value in payload["offer"].items() if key not in scout.OfferDetails.model_fields},
        "draft": {key: value for key, value in payload["draft"].items() if key != "translation_en"},
    }


def enrichment_result(row):
    return {key: row["offer"][key] for key in scout.OfferDetails.model_fields} | {
        "profile": row["business"]["profile"],
        "translation_en": row["draft"]["translation_en"],
    }


async def test_enrich_pending_updates_legacy_in_place_with_limit(services, monkeypatch):
    services.batch[:] = [candidate("dutch.nl"), candidate("english.co.uk", country="GB"), candidate("current.nl")]
    await scout.run_scout(OdysseusSettings())
    dutch, english, current = stored_cards()
    with session() as db:
        for card in (dutch, english):
            legacy = legacy_payload(card.payload)
            db.get(Approval, card.approval_id).payload = legacy
            stored = db.get(OdysseusOpportunity, card.id)
            stored.payload = legacy
            stored.business = legacy["business"]
        db.add(Approval(agent="odysseus", kind="opportunity", status=ApprovalStatus.rejected,
                        payload=legacy_payload(current.payload)))
        db.add(Approval(agent="odysseus", kind="test_plan", payload=legacy_payload(current.payload)))
        db.commit()

    calls = []

    async def codex(prompt, schema, **kwargs):
        assert kwargs == {"label": "odysseus:enrich", "effort": "low", "search": True,
                          "allow_shell": False, "mcp_tools": [], "tag_prompt": False}
        assert "web search only for the company profile" in prompt
        assert f"{constitution.PURPOSE}\n{constitution.PRODUCT_RULES}" in prompt
        row = services.batch[len(calls)]
        calls.append(row)
        output = enrichment_result(row)
        validate(output, schema)
        # Unexpected model fields cannot change the stored identity, draft text or fees.
        return SimpleNamespace(output=output | {
            "business": {"name": "Other company"}, "subject": "Other subject",
            "payment": output["payment"] | {"setup_fee_eur": 999, "monthly_eur": 999},
        })

    monkeypatch.setattr(enrich, "run_codex", codex)
    assert await enrich.enrich_pending(limit=0) == 0
    assert await enrich.enrich_pending(limit=1) == 1
    with session() as db:
        assert db.get(Approval, english.approval_id).payload == legacy_payload(english.payload)
    assert await enrich.enrich_pending() == 1
    assert await enrich.enrich_pending() == 0
    assert len(calls) == 2
    with session() as db:
        for card in (dutch, english, current):
            approval = db.get(Approval, card.approval_id)
            assert approval.status == ApprovalStatus.pending
            expected = card.payload
            if card.id != current.id:
                expected = {key: value for key, value in card.payload.items() if key != "pain"}
                offer = card.payload["offer"]
                expected["offer"] = offer | {"payment": {key: value for key, value in offer["payment"].items()
                                                          if key != "share_of_value"}}
            assert approval.payload == expected
            stored = db.get(OdysseusOpportunity, card.id)
            assert stored.status == "pending"
            assert stored.payload == expected and stored.business == card.business


@pytest.mark.parametrize("case", ["profile", "translation", "owner_edit", "owner_reject"])
async def test_enrich_pending_leaves_failed_or_concurrently_updated_cards_alone(monkeypatch, case):
    row = candidate()
    legacy = legacy_payload(row)
    with session() as db:
        approval = Approval(agent="odysseus", kind="opportunity", payload=legacy)
        db.add(approval)
        db.commit()
        approval_id = approval.id

    calls = []

    async def codex(*args, **kwargs):
        calls.append(kwargs["label"])
        output = enrichment_result(row)
        if case == "profile":
            output["profile"] = "One sentence."
        elif case == "translation":
            output["translation_en"] = {"subject": "Question", "body": "Too short."}
        else:
            with session() as db:
                approval = db.get(Approval, approval_id)
                if case == "owner_edit":
                    approval.payload = legacy | {"draft": legacy["draft"] | {"subject": "Owner edit"}}
                else:
                    approval.status = ApprovalStatus.rejected
                db.commit()
        return SimpleNamespace(output=output)

    monkeypatch.setattr(enrich, "run_codex", codex)
    assert await enrich.enrich_pending() == 0
    assert calls == ["odysseus:enrich"]
    with session() as db:
        approval = db.get(Approval, approval_id)
        if case == "owner_edit":
            assert approval.payload == legacy | {"draft": legacy["draft"] | {"subject": "Owner edit"}}
        else:
            assert approval.payload == legacy
        assert approval.status == (ApprovalStatus.rejected if case == "owner_reject" else ApprovalStatus.pending)


@pytest.mark.parametrize("decision", ["owner_rejected", "declined"])
async def test_scout_permanently_excludes_rejected_or_declined_business(services, monkeypatch, decision):
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    services.batch[:] = [candidate("tandarts.example.com")]
    await scout.run_scout(OdysseusSettings())
    row, = stored_cards()
    with session() as db:
        approval = db.get(Approval, row.approval_id)
        approval.decided_at = now
        if decision == "owner_rejected":
            opportunities.record_decision(db, approval, "rejected", "The office has enough tools.")
        else:
            opportunities.mark_sent(db, row.id)
            opportunities.record_outcome(db, row.id, opportunities.OutcomeEntry(outcome="declined"))
        db.commit()
    now += timedelta(days=2 * constitution.NO_REPITCH_DAYS)
    services.batch[0]["business"]["website"] = "https://bookings.tandarts.example.com"
    await scout.run_scout(OdysseusSettings())
    prompt, _, _ = services.calls[-1]
    status = "rejected" if decision == "owner_rejected" else "declined"
    assert "Already done" in prompt and f"Business: Tandartspraktijk X, Rotterdam ({status})" in prompt
    if decision == "owner_rejected":
        assert "Owner rejected a card: The office has enough tools." in prompt
    assert len(stored_cards()) == 1
    with session() as db:
        drop = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "opportunity_validation")).one()
        assert drop.outcome["reason"] == "never_again"


@pytest.mark.parametrize("outcome", [None, "no_reply", "replied"])
async def test_scout_cooldown_starts_when_contact_was_sent(services, monkeypatch, outcome):
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    services.batch[:] = [candidate("tandarts.example.com")]
    await scout.run_scout(OdysseusSettings())
    row, = stored_cards()
    now += timedelta(days=constitution.NO_REPITCH_DAYS + 1)
    with session() as db:
        db.get(Approval, row.approval_id).decided_at = now
        opportunities.mark_sent(db, row.id)
        if outcome:
            opportunities.record_outcome(db, row.id, opportunities.OutcomeEntry(outcome=outcome))
        db.commit()
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == (2 if outcome == "replied" else 1)
    if outcome != "replied":
        with session() as db:
            drop = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "opportunity_validation")).one()
            assert drop.outcome["reason"] == "repitch"
        now += timedelta(days=constitution.NO_REPITCH_DAYS + 1)
        await scout.run_scout(OdysseusSettings())
        assert len(stored_cards()) == 2


@pytest.mark.parametrize(("days", "sector", "city", "offer", "excluded"), [
    (60, "DÉNTAL  practice", "ROTTERDAM", "Booking calendar inbox portal.", True),
    (61, "Dental practice", "Rotterdam", "Booking calendar inbox alerts.", False),
    (1, "Dental practice", "Utrecht", "Booking calendar inbox alerts.", False),
    (1, "Law firm", "Rotterdam", "Booking calendar inbox alerts.", False),
    (1, "Dental practice", "Rotterdam", "Booking calendar receipts invoicing.", False),
])
async def test_scout_avoids_recently_rejected_card_type(services, monkeypatch, days, sector, city, offer, excluded):
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    raw = candidate("old.nl")
    raw["offer"]["one_liner"] = "Booking calendar inbox alerts."
    services.batch[:] = [raw]
    await scout.run_scout(OdysseusSettings())
    row, = stored_cards()
    now += timedelta(days=100)
    with session() as db:
        approval = db.get(Approval, row.approval_id)
        approval.decided_at = now
        opportunities.record_decision(db, approval, "rejected", "Better to focus on other offers.")
        db.commit()

    raw = candidate("new.nl")
    raw["business"].update(sector=sector, city=city)
    raw["offer"]["one_liner"] = offer
    services.batch[:] = [raw]
    now += timedelta(days=days)
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == (1 if excluded else 2)
    if excluded:
        with session() as db:
            event = db.exec(select(OdysseusExperience).where(OdysseusExperience.kind == "opportunity_validation")).one()
            assert event.outcome["reason"] == "recently_declined_type"


async def test_history_endpoint_filters_pages_and_renders_stored_events(services, app, monkeypatch):
    start = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: start)
    services.batch[:] = [candidate("send.nl", business_name="Send"), candidate("reject.nl", business_name="Reject")]
    await scout.run_scout(OdysseusSettings())
    send, reject = stored_cards()
    with session() as db:
        approval = db.get(Approval, send.approval_id)
        approval.decided_at = start + timedelta(minutes=1)
        opportunities.mark_sent(db, send.id)
        other = db.get(Approval, reject.approval_id)
        other.decided_at = start + timedelta(minutes=2)
        opportunities.record_decision(db, other, "rejected", "They already have a booking tool.")
        db.add(OdysseusExperience(
            created_at=start + timedelta(minutes=3), kind="opportunity_outcome",
            context={"opportunity_id": send.id, "idea_id": send.idea_id},
            outcome={"outcome": "paid", "amount_eur": 400, "note": "First payment."},
        ))
        db.add(Brief(
            agent="odysseus", kind="daily", title="Night report", summary="", body="",
            created_at=start + timedelta(minutes=4), sources=[{"title": "Survey", "url": "https://cbs.nl/survey"}],
            data={"questions": ["Who takes bookings by phone?"], "findings_count": 3, "offer_ideas_count": 2,
                  "lessons": {"added": [{"text": "Check opening hours."}],
                              "retired": [{"text": "Search only in one city."}]}},
        ))
        db.add(Brief(
            agent="odysseus", kind="weekly", title="Weekly review", summary="", body="",
            created_at=start + timedelta(minutes=5),
            data={"tests": [{"title": "Read a price list", "plan": "Compare public prices.", "kind": "desk", "idea_id": 1}]},
        ))
        idea = OdysseusIdea(
            title="A booking portal", description="A page where customers can book.", kind="product", markets=["NL"],
            created_at=start - timedelta(days=1),
        )
        db.add(idea)
        db.flush()
        idea_id = idea.id
        monkeypatch.setattr(ideas, "utcnow", lambda: start + timedelta(minutes=6))
        ideas.move_stage(db, idea, "testing", "We had enough evidence to try it.")
        ideas.move_stage(db, idea, "parked", "We need more examples.")
        ideas.move_stage(db, idea, "killed", "Owners did not want it.")
        for event in db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "idea_stage",
        ).order_by(OdysseusExperience.id)):
            event.created_at = start + timedelta(minutes=6 + event.id)
        db.commit()

    with TestClient(app) as client:
        url = "/api/odysseus/history"
        assert client.get(url).status_code == 401
        response = client.get(url, headers=AUTH)
        assert response.status_code == 200, response.text
        records = response.json()
        dates = [datetime.fromisoformat(row["at"]) for row in records]
        assert dates == sorted(dates, reverse=True)
        for record in records:
            assert {"at", "type", "title", "detail", "links"} <= record.keys()
            assert record.keys() <= {"at", "type", "title", "detail", "links", "status", "idea_id", "opportunity_id"}
            assert isinstance(record["title"], str) and isinstance(record["detail"], str)
            assert all(link.keys() == {"title", "url"} for link in record["links"])
        for bad in ({"type": "other"}, {"before": "yesterday"}, {"limit": 0}):
            assert client.get(url, params=bad, headers=AUTH).status_code == 422

        def filtered(kind, **params):
            return client.get(url, params={"type": kind, **params}, headers=AUTH).json()

        cards = filtered("cards")
        assert [row["type"] for row in cards] == ["card_rejected", "card_sent", "card_proposed", "card_proposed"]
        assert cards[0]["detail"] == "They already have a booking tool."
        assert cards[0]["opportunity_id"] == reject.id and cards[0]["idea_id"] == reject.idea_id
        assert cards[0]["links"][0] == {"title": "Business website", "url": "https://www.reject.nl"}
        assert filtered("cards", before=cards[0]["at"], limit=1) == cards[1:2]
        outcome, = filtered("outcomes")
        assert outcome["status"] == "paid" and outcome["detail"] == "The business paid €400. First payment."
        learning = {row["type"]: row for row in filtered("learning")}
        assert set(learning) == {"night_research", "lesson_added", "lesson_retired"}
        assert "Who takes bookings by phone?" in learning["night_research"]["detail"]
        assert "saved 3 new findings" in learning["night_research"]["detail"]
        assert learning["night_research"]["links"] == [{"title": "Survey", "url": "https://cbs.nl/survey"}]
        portfolio = [row for row in filtered("ideas") if row.get("idea_id") == idea_id or row["type"] == "test_proposed"]
        assert [row["type"] for row in portfolio[:4]] == [
            "idea_killed", "idea_parked", "idea_stage_changed", "test_proposed",
        ]
        assert "Owners did not want it." in portfolio[0]["detail"]
        assert "We need more examples." in portfolio[1]["detail"]
        assert any(row["type"] == "idea_created" and row["title"].endswith("A booking portal") for row in portfolio)


def test_prompt_memory_keeps_recent_records_from_each_group_and_stays_short():
    now = utcnow()
    with session() as db:
        for offset in range(65):
            at = now - timedelta(minutes=offset)
            db.add(OdysseusIdea(
                title=f"Idea number {offset:02} " + "long title " * 25, kind="product", markets=["NL"],
                description="One idea", stage="parked", kill_reason="On hold", updated_at=at,
            ))
            db.add(OdysseusOpportunity(
                idea_id=1, business={"name": f"Company {offset:02} " + "long name " * 20, "city": "Rotterdam"},
                payload={}, created_at=at,
            ))
            db.add(OdysseusExperience(
                created_at=at, kind="opportunity_decision",
                outcome={"outcome": "rejected", "reason": f"Reason {offset:02} " + "long reason " * 20},
            ))
        db.flush()
        block = memory.already_done(db)
    assert len(block) <= 2500 and "(parked) — On hold" in block
    for first, second in (("Idea number 00", "Idea number 01"), ("Company 00", "Company 01"), ("Reason 00", "Reason 01")):
        assert block.index(first) < block.index(second)
    assert memory.tokens("THE cafés en Łódź oraz rynek") == {"cafes", "lodz", "rynek"}


async def test_scout_rechecks_owner_rejection_before_saving(services, monkeypatch):
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    services.batch[:] = [candidate("old.nl")]
    await scout.run_scout(OdysseusSettings())
    row, = stored_cards()
    now += timedelta(days=constitution.NO_REPITCH_DAYS + 1)

    async def health_after_rejection(urls):
        with session() as db:
            approval = db.get(Approval, row.approval_id)
            approval.decided_at = now
            opportunities.record_decision(db, approval, "rejected", "Skip this company.")
            db.commit()
        return dict.fromkeys(urls, True)

    monkeypatch.setattr(scout, "check_sources", health_after_rejection)
    await scout.run_scout(OdysseusSettings())
    assert len(stored_cards()) == 1
    with session() as db:
        event = db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_validation",
        )).one()
        assert event.outcome["reason"] == "never_again"


@pytest.mark.parametrize(("change", "reason"), [
    (lambda row: row.pop("pain"), "no_pain_evidence"),
    (lambda row: row["pain"].update(evidence=[]), "no_pain_evidence"),
    (lambda row: row["pain"]["evidence"][0].update(source_url="file:///contact"), "no_pain_evidence"),
    (lambda row: row["pain"]["evidence"][0].update(source_url=""), "no_pain_evidence"),
    (lambda row: row["pain"].update(hours_per_week_with_us=8.9), "small_pain"),
    (lambda row: row["earnings"].update(monthly_eur=500), "overpriced"),
])
async def test_scout_drops_unsupported_small_or_overpriced_pains(services, change, reason):
    row = candidate()
    change(row)
    services.batch.append(row)
    await scout.run_scout(OdysseusSettings())
    assert not stored_cards()
    with session() as db:
        event = db.exec(select(OdysseusExperience).where(
            OdysseusExperience.kind == "opportunity_validation",
        )).one()
        assert event.outcome["reason"] == reason


@pytest.mark.parametrize(("country", "rate"), [("BE", 35), ("DE", 35), ("NL", 35), ("PL", 15), ("GB", 35)])
async def test_pain_economics_are_computed_by_country_and_low_price_flags_risk(services, country, rate):
    row = candidate("clinic.example.com", country=country, channel="form")
    row["pain"].update(hours_per_week_today=8, hours_per_week_with_us=3, lost_revenue_eur_per_month=20,
                       hours_saved_per_week=999, value_eur_per_month=999, labour_cost_eur_per_hour=999)
    row["earnings"]["monthly_eur"] = 10
    row["offer"]["payment"]["share_of_value"] = 999
    services.batch.append(row)
    await scout.run_scout(OdysseusSettings())
    card, = stored_cards()
    payload = card.payload
    value = 5 * 4.33 * rate + 20
    assert payload["pain"]["hours_saved_per_week"] == 5
    assert payload["pain"]["labour_cost_eur_per_hour"] == rate
    assert payload["pain"]["value_eur_per_month"] == pytest.approx(value)
    assert payload["offer"]["payment"]["share_of_value"] == pytest.approx(10 / value)
    assert payload["risks"] == [*row["risks"], "price may be too low"]


async def test_value_and_price_thresholds_are_inclusive(services):
    row = candidate()
    row["pain"].update(hours_per_week_today=3, hours_per_week_with_us=3, lost_revenue_eur_per_month=600)
    row["earnings"]["monthly_eur"] = 300
    services.batch.append(row)
    await scout.run_scout(OdysseusSettings())
    card, = stored_cards()
    assert card.payload["pain"]["hours_saved_per_week"] == 0
    assert card.payload["offer"]["payment"]["share_of_value"] == 0.5
    assert card.payload["risks"] == row["risks"]


async def test_calibration_changes_scout_approval_and_report_ranking(services, app, monkeypatch):
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    monkeypatch.setattr(opportunities, "utcnow", lambda: now)
    raw = candidate()
    business = raw["business"]
    old_payload = scout._payload(scout.Candidate.model_validate(raw), {"id": 1, "title": "Booking"}, {})
    labels = ["interested", "proposal_sent", "verbal_yes", "paid", "no_reply", "declined", None, "replied"]
    with session() as db:
        rows = []
        for index, label in enumerate(labels + [None, "replied", "paid"]):
            age = 30 if index in (6, 7) else 2
            grouping = ({"sector": " LAW FIRM "} if index == 10 else
                        {"country": "BE"} if index == 9 else {})
            historic = OdysseusOpportunity(
                idea_id=1, business=business | {"sector": "  DÉNTAL-practice "} | grouping,
                payload=old_payload, sent_at=now - timedelta(days=age), created_at=now - timedelta(days=age),
                status="declined" if label == "declined" else "sent",
            )
            rows.append(historic)
            db.add(historic)
            db.flush()
            if label:
                db.add(OdysseusExperience(
                    kind="opportunity_outcome", created_at=now - timedelta(days=1),
                    context=opportunities.context(db, historic), outcome={"outcome": label},
                ))
        db.flush()
        below = opportunities.calibration(db, now, rows=rows[:7])
        estimate = opportunities.calibrated_earnings(raw["earnings"], business, below)
        assert (estimate["chance_source"], estimate["calibration_n"], estimate["probability"]) == ("estimate", 7, 0.15)
        assert opportunities.calibration(db, now) == {("dental practice", "NL"): (8, 4), ("law firm", "NL"): (1, 1)}
        db.commit()

    services.batch[:] = [
        candidate("short.nl", business_name="Short build", hours=1),
        candidate("calibrated.nl", business_name="Calibrated", hours=8),
        candidate("best.nl", business_name="Best chance", hours=60),
        candidate("last.nl", business_name="Lower chance", hours=2),
    ]
    for row, chance in zip(services.batch, (0.30, 0.20, 0.45, 0.15), strict=True):
        row["earnings"]["probability"] = chance
        if row["business"]["name"] != "Calibrated":
            row["business"]["sector"] = "Law firm"
    await scout.run_scout(OdysseusSettings())
    best, short, calibrated = [row for row in stored_cards() if row.status == "pending"]
    assert [row.business["name"] for row in (best, short, calibrated)] == ["Best chance", "Short build", "Calibrated"]
    earnings = calibrated.payload["earnings"]
    assert earnings["chance_source"] == "calibrated" and earnings["calibration_n"] == 8
    assert earnings["model_probability"] == 0.20
    assert earnings["probability"] == pytest.approx(0.35)
    assert earnings["expected_value_eur_12m"] == pytest.approx(0.35 * (400 + 12 * 79))

    with TestClient(app) as client:
        ordered = client.get("/api/approvals?agent=odysseus", headers=AUTH).json()
        assert [entry["id"] for entry in ordered] == [row.approval_id for row in (best, short, calibrated)]
    with session() as db:
        assert opportunities.idea_card_ranks(db)[1] == pytest.approx((0.45, (400 + 12 * 79) / 60))
        pending = opportunities.list_opportunities(db, "pending")
        assert [entry["opportunity_id"] for entry in pending] == [best.id, short.id, calibrated.id]
        report = opportunities.report_data(db, now - timedelta(days=1))
        assert [entry["opportunity_id"] for entry in report["ranked_cards"]] == [best.id, short.id, calibrated.id]
        approval = db.get(Approval, calibrated.approval_id)
        opportunities.record_decision(db, approval, "sent")
        opportunities.record_decision(db, approval, "sent")
        db.flush()
        decision, = opportunities.history(db, calibrated.id, "opportunity_decision")
        assert decision.outcome["predicted_chance"] == pytest.approx(0.35)



def test_messy_risks_are_tidied_not_dropped():
    """Owner: never drop a business over the format of its risks list."""
    from hub.agents.odysseus.scout import Candidate, tidy_risks

    base = candidate()
    for risks, expect_len in (([], 1), (["Unknown."] * 5, 4), ([" "], 1), (["word " * 60], 1)):
        tidied = tidy_risks(Candidate.model_validate(base | {"risks": risks}))
        assert len(tidied.risks) == expect_len
        assert all(0 < len(item) <= 160 for item in tidied.risks)
