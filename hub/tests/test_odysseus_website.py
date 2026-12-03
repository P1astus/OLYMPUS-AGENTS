import asyncio
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import validate

from hub.agents.odysseus import constitution, demos, ideas, opportunities, scout, sources
from hub.agents.odysseus.plugin import OdysseusPlugin
from hub.agents.odysseus.settings import OdysseusSettings
from hub.agents.odysseus.store import OdysseusExperience, OdysseusIdea, OdysseusOpportunity, seed_portfolio
from hub.api import create_app
from hub.core.db import select, session
from hub.core.plugin import Registry

from test_odysseus_opportunities import AUTH, candidate

SETTINGS = OdysseusSettings()
SUBJECTS = {2: {"id": 2, "title": "Local websites", "kind": "website"}}
LISTING = "https://directory.example.com/rotterdam/clinic"
FORM = LISTING + "/contact"


def website_candidate(status="none"):
    row = candidate(channel="form")
    checked_url = None if status == "none" else "https://www.tandarts.nl"
    row.update(
        kind="website", idea_id=2, pain=None,
        website_gap={
            "status": status, "checked_url": checked_url,
            "evidence": [{"claim": "No current site is listed.", "source_title": "Directory", "source_url": LISTING}],
        },
        demand={"reviews": 21, "review_source": LISTING, "social": []},
    )
    row["business"].update(website=checked_url, contact={"type": "form", "value": FORM},
                           about_sources=[{"title": "Directory", "url": LISTING}])
    row["evidence"] = [{"claim": "The clinic has a public form.", "source_title": "Contact", "source_url": FORM}]
    row["offer"].update(capabilities=[], addon=None, what_we_build=["Home, services and contact pages"])
    row["earnings"].update(setup_fee_eur=500, monthly_eur=20)
    return row


def test_seed_on_startup_and_preserve_existing_id():
    with session() as db:
        seed = db.get(OdysseusIdea, 2)
        assert seed.title == "Websites for local businesses without one"
        assert (seed.kind, seed.stage, seed.markets) == ("website", "researching", ["Netherlands", "Poland"])
        questions = ideas.open_arms([seed], {})
        assert len(questions) == 5 and all(arm.idea_id == 2 for arm in questions)
        seed.stage = "testing"
        seed_portfolio(db, [])
        db.commit()
        assert db.get(OdysseusIdea, 2).stage == "testing" and len(ideas.portfolio(db)) == 2
    with session() as db:
        db.delete(db.get(OdysseusIdea, 2))
        db.commit()
        db.add(OdysseusIdea(id=2, title="Existing idea", kind="other", markets=["Poland"], description="Keep me"))
        db.commit()
        seed_portfolio(db, [])
        db.commit()
        assert db.get(OdysseusIdea, 2).title == "Existing idea"
        assert db.get(OdysseusIdea, 3).kind == "website"


async def test_chat_add_idea():
    agent = OdysseusPlugin()
    events = [event async for event in agent.chat("Add idea: Clinic directories — Compare nearby services")]
    assert events[-1][1]["text"] == "Added idea 3 · Clinic directories."
    assert "already exists" in agent._command("add idea: clinic directories — Different wording")
    assert "Use" in agent._command("add idea: missing description")
    with session() as db:
        row = db.get(OdysseusIdea, 3)
        assert (row.stage, row.description, row.evidence["source"]) == ("proposed", "Compare nearby services", "owner")
        assert len(ideas.open_arms([row], {})) == 1


def test_website_demand_gap_prices_and_contact(monkeypatch):
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(scout, "utcnow", lambda: now)
    raw = website_candidate()

    def error():
        card = scout.WebsiteCandidate.model_validate(raw)
        return scout._candidate_error(card, SETTINGS, SUBJECTS, scout.web_domain(card.business.website))

    assert error() is None
    raw["demand"].update(reviews=19)
    assert error() == "no_website_demand"
    posts = raw["demand"]["social"]
    posts.append({"platform": "Social", "url": LISTING, "last_post_at": (now - timedelta(days=61)).isoformat()})
    assert error() == "no_website_demand"
    posts[0]["last_post_at"] = (now + timedelta(days=1)).isoformat()
    assert error() == "no_website_demand"
    posts[0]["last_post_at"] = (now - timedelta(days=60)).isoformat()
    posts[0]["url"] = "file:///tmp/post"
    assert error() == "no_website_demand"
    posts[0]["url"] = LISTING
    assert error() is None
    raw["earnings"]["setup_fee_eur"] = 299
    assert error() == "website_price_out_of_range"
    raw["earnings"].update(setup_fee_eur=1500, monthly_eur=61)
    assert error() == "website_price_out_of_range"
    raw["earnings"].update(monthly_eur=0)
    assert error() is None
    gap = raw["website_gap"]
    evidence = gap.pop("evidence")
    gap["evidence"] = []
    assert error() == "no_website_gap_evidence"
    gap["evidence"] = evidence
    raw["business"]["website"] = "https://live.example.com"
    assert error() == "invalid_website_gap"
    raw["business"]["website"] = None
    raw["business"]["contact"]["value"] = "https://elsewhere.example.org/contact"
    assert error() == "contact_domain_mismatch"


async def test_dead_website_requires_http_or_dns_confirmation(monkeypatch):
    async def resolve(self, host, port, **kwargs):
        if host == "www.tandarts.nl":
            raise socket.gaierror(socket.EAI_NONAME, "No such host")
        if host == "wait.example.com":
            raise socket.gaierror(socket.EAI_AGAIN, "DNS failed temporarily")
        return [(None, None, None, None, ("93.184.216.34", port))]

    client = httpx.AsyncClient
    def respond(request):
        dead = request.headers["host"] == "dead.example.com" or request.url.path == "/dead"
        return httpx.Response(404 if dead else 200)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", resolve)
    monkeypatch.setattr(sources.httpx, "AsyncClient", lambda **kwargs: client(**kwargs, transport=transport))

    raw = website_candidate("dead")
    card = scout.WebsiteCandidate.model_validate(raw)
    assert scout._website_health_error(card, await scout._check_websites([card])) is None
    for url, reason in [
        ("https://dead.example.com", None),
        ("https://live.example.com", "live_website"),
        ("https://live.example.com/dead", "live_website"),  # A broken subpage cannot hide a live homepage.
        ("https://wait.example.com", "unverified_dead_site"),
    ]:
        raw["business"]["website"] = raw["website_gap"]["checked_url"] = url
        card = scout.WebsiteCandidate.model_validate(raw)
        assert scout._website_health_error(card, await scout._check_websites([card])) == reason


def test_sanitizer_removes_active_and_remote_content():
    html = demos.sanitize_html("""
      <meta http-equiv="refresh" content="0;url=https://remote.example">
      <link rel="stylesheet" href="https://remote.example/style.css">
      <style>@import "https://remote.example/track.css";</style><style>main { color: #333; }</style>
      <script>alert('trap')</script><iframe src="https://remote.example">hidden</iframe>
      <main id="home" onclick="alert(1)" style="background:url(https://remote.example/pixel)">
        <h1>Clinic &amp; Co</h1><img src="https://remote.example/image">
        <a href="#home">Home</a><a href="javascript:alert(1)" ping="https://remote.example">Bad link</a>
        <form action="https://remote.example/post"><input name="email"><button>Submit</button></form>
        <svg><script>alert(2)</script></svg>
      </main>
    """)
    for forbidden in ("<script", "alert(", "<iframe", "hidden", "<link", "onclick", "<img",
                      "remote.example", "javascript:", "<form", "<input", "<button", "<svg", "http-equiv"):
        assert forbidden not in html
    assert 'href="#home"' in html and "Clinic &amp; Co" in html and ">Demo</div>" in html
    assert "main { color: #333; }" in html


async def test_screenshot_is_headless_offline_and_1280_by_800(monkeypatch):
    page = SimpleNamespace(set_content=AsyncMock(), screenshot=AsyncMock(return_value=b"png"))
    context = SimpleNamespace(route=AsyncMock(), new_page=AsyncMock(return_value=page), close=AsyncMock())
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
    launch = AsyncMock(return_value=browser)

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=launch))

    monkeypatch.setattr(demos, "async_playwright", playwright)
    assert await demos.screenshot_html("<main>Demo</main>") == b"png"
    launch.assert_awaited_once_with(headless=True, channel="chromium")
    options = browser.new_context.await_args.kwargs
    assert options["viewport"] == {"width": 1280, "height": 800}
    assert options["java_script_enabled"] is False
    pattern, intercept = context.route.await_args.args
    route = SimpleNamespace(abort=AsyncMock())
    await intercept(route)
    assert pattern == "**/*"
    route.abort.assert_awaited_once()
    context.close.assert_awaited_once()
    browser.close.assert_awaited_once()


@pytest.mark.parametrize("mode", ["normal", "deep"])
async def test_website_card_demo_pipeline_and_routes(mode, settings, monkeypatch):
    with session() as db:
        db.get(OdysseusIdea, 1).stage = "parked"
        db.commit()
    good = website_candidate()
    bad = website_candidate()
    bad["business"]["name"] = "No demand"
    bad["demand"]["reviews"] = 0
    labels = []

    async def codex(prompt, schema, *, label, **kwargs):
        labels.append(label)
        assert constitution.WEBSITE_RULES in prompt
        assert constitution.PRODUCT_RULES not in prompt
        if label == "odysseus:scout":
            assert constitution.OUTREACH_RULES in prompt
            assert all(text in prompt for text in (constitution.MISSION, constitution.HARD_RULES, constitution.PURPOSE))
            output = {"opportunities": [
                scout.WebsiteCandidate.model_validate(row).model_dump() for row in (bad, good)
            ], "sources_read": 2}
        elif label == "odysseus:deep-dive":
            output = {key: good["business"][key] for key in ("profile", "about", "about_sources")} | {"pages_read": 2}
        elif label == "odysseus:critic-card":
            output = {"verdict": "keep", "reasons": ["Clear demand."], "adjusted_probability": 0.1}
        else:
            assert label == "odysseus:demo" and kwargs["search"] is False and kwargs["effort"] == "low"
            assert "No demand" not in prompt and '"offer":' not in prompt
            output = {"html": '<main><section id="home">Clinic</section><section id="services">Services</section>'
                              '<section id="contact">Contact</section><script>alert(1)</script></main>'}
        validate(output, schema)
        return SimpleNamespace(output=output)

    async def check_links(urls):
        return dict.fromkeys(urls, True)

    async def snap(html):
        assert "<script" not in html and ">Demo</div>" in html
        return b"mock screenshot"

    async def noop(*args):
        pass

    monkeypatch.setattr(scout, "run_codex", codex)
    monkeypatch.setattr(demos, "run_codex", codex)
    monkeypatch.setattr(demos, "screenshot_html", snap)
    monkeypatch.setattr(scout, "probe_sources", check_links)
    monkeypatch.setattr(scout, "check_sources", check_links)
    monkeypatch.setattr(scout, "get_settings", lambda: settings)
    monkeypatch.setattr(scout.notifier, "push", noop)
    tracker = SimpleNamespace(mode=mode, id=1, check_usage=noop, step=lambda *args, **kwargs: None)
    await scout.run_scout(SETTINGS, tracker=tracker)
    await scout.run_scout(SETTINGS, tracker=tracker)
    expected_deep = ["odysseus:deep-dive", "odysseus:critic-card"] if mode == "deep" else []
    assert labels == ["odysseus:scout", *expected_deep, "odysseus:demo", "odysseus:scout"]
    with session() as db:
        card = db.exec(select(OdysseusOpportunity)).one()
        assert card.payload["kind"] == "website" and card.payload["pain"] is None
        demo_id = card.id
        meta = card.payload["demo"]
        reasons = {row.outcome["reason"] for row in db.exec(
            select(OdysseusExperience).where(OdysseusExperience.kind == "opportunity_validation")
        )}
        assert reasons == {"no_website_demand", "repitch"}
    assert meta["pages"] == ["Home", "Services", "Contact"]
    assert meta["preview_url"] == f"/api/odysseus/demos/{demo_id}/"
    assert meta["screenshot_url"] == f"/api/odysseus/demos/{demo_id}/screenshot.png"
    base = settings.data_dir / demos.DEMO_DIR / str(demo_id)
    assert (base / "index.html").is_file() and (base / "screenshot.png").is_file()
    settings.app_passcode = "test"
    with TestClient(create_app(start_background=False, registry=Registry(), settings=settings)) as client:
        for url in (meta["preview_url"], meta["screenshot_url"]):
            assert client.get(url).status_code == 401
        page = client.get(meta["preview_url"], headers=AUTH)
        assert page.status_code == 200 and ">Demo</div>" in page.text
        assert "sandbox" in page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in page.headers.get_list("content-security-policy")
        assert page.headers["x-frame-options"] == "DENY"
        screenshot = client.get(meta["screenshot_url"], headers=AUTH)
        assert screenshot.status_code == 200 and screenshot.content == b"mock screenshot"
        for traversal in ("%2e%2e", "%2e%2e%2f", "%252e%252e", "-1", "999", "9" * 19):
            assert client.get(f"/api/odysseus/demos/{traversal}/", headers=AUTH).status_code == 404
        (base / "screenshot.png").unlink()
        target = settings.data_dir / "private.png"
        target.write_bytes(b"private")
        (base / "screenshot.png").symlink_to(target)
        assert client.get(meta["screenshot_url"], headers=AUTH).status_code == 404


def test_website_ranking_uses_chance_then_total_value_with_separate_addon():
    raw = website_candidate()
    raw["offer"]["addon"] = {"name": "Bookings", "monthly_eur": 70, "one_liner": "Help customers book."}
    card = scout.WebsiteCandidate.model_validate(raw)
    payload = scout._payload(card, SUBJECTS[2], {})
    assert payload["offer"]["payment"]["monthly_eur"] == 20
    assert payload["offer"]["addon"]["monthly_eur"] == 70
    assert payload["earnings"]["addon_value_eur_12m"] == 840
    assert payload["earnings"]["value_if_yes_eur_12m"] == 1580
    assert payload["earnings"]["expected_value_eur_12m"] == pytest.approx(237)
    with session() as db:
        for idea_id, chance in [(1, 0.35), (2, 0.15)]:
            if idea_id == 1:
                body = scout._payload(scout.Candidate.model_validate(candidate(hours=10)), {"id": 1, "title": "Agent"}, {})
                body["earnings"]["model_probability"] = chance
            else:
                body = payload
            db.add(OdysseusOpportunity(idea_id=idea_id, business=body["business"], payload=body))
        db.commit()
        ranks = opportunities.idea_card_ranks(db)
        assert ranks[2] == pytest.approx((0.15, 1580 / 8))
        assert [row["id"] for row in ideas.portfolio_data(ideas.portfolio(db), card_ranks=ranks)] == [1, 2]
        ranks[1] = (0.18, ranks[1][1])
        assert [row["id"] for row in ideas.portfolio_data(ideas.portfolio(db), card_ranks=ranks)] == [2, 1]
