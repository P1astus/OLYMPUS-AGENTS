import asyncio
import ipaddress
import json
import socket
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from hub.agents import load_plugins
from hub.agents.athena import AthenaPlugin, daily, plugin, radar, sources
from hub.agents.athena.canvas import CanvasClient, CanvasNotConfigured
from hub.agents.athena.settings import AthenaSettings
from hub.agents.athena.timetable import timetable_events
from hub.api import create_app
from hub.core.briefs import verify_numbers
from hub.core.db import Brief, ChatMessage, select, session
from hub.core.plugin import Registry


BASE = "https://canvas.example"
NOW = datetime(2026, 11, 30, 8, tzinfo=UTC)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def source_dns(monkeypatch):
    async def resolve(self, host, port, **kwargs):
        try:
            ip = str(ipaddress.ip_address(host))
        except ValueError:
            ip = "192.168.1.40" if host == "private.example" else "1.1.1.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)


def planner_item(identifier, *, due="2026-12-01T22:59:00Z", submitted=False, course=1):
    return {
        "plannable_id": identifier, "plannable_type": "assignment",
        "course_id": course, "plannable_date": due,
        "plannable": {"title": "Essay draft", "points_possible": 20},
        "html_url": f"/courses/{course}/assignments/{identifier}",
        "submissions": {"submitted": submitted},
    }


def deadline(identifier="assignment:1", *, submitted=False):
    return {
        "id": identifier, "title": "Essay draft", "course": "Finance 101",
        "due_at": "2026-12-01T22:59:00+00:00", "url": f"{BASE}/courses/1/assignments/1",
        "submitted": submitted, "points_possible": 20, "type": "assignment",
    }


async def test_canvas_get_only_and_pagination():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 2}])
        assert request.url.params["per_page"] == "100"
        assert request.url.params["enrollment_state"] == "active"
        return httpx.Response(
            200, json=[{"id": 1}],
            headers={"Link": f'<{BASE}/api/v1/items?page=2>; rel="next"'},
        )

    async with CanvasClient(BASE, "fake", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PermissionError):
            await client._client.post("/api/v1/items")
        with pytest.raises(ValueError):
            await client.get("https://foreign.example/api/v1/items")
        with pytest.raises(ValueError):
            await client.get("/outside-api")
        assert await client.get_all("/api/v1/items", {"enrollment_state": "active"}) == [{"id": 1}, {"id": 2}]
    assert [request.method for request in requests] == ["GET", "GET"]


@pytest.mark.parametrize("foreign", [True, False])
async def test_canvas_guards_pagination_origin_and_page_cap(foreign):
    requests = []

    def handler(request):
        requests.append(request)
        host = "https://foreign.example" if foreign else BASE
        return httpx.Response(200, json=[{}], headers={
            "Link": f'<{host}/api/v1/items?page={len(requests) + 1}>; rel="next"',
        })

    async with CanvasClient(BASE, "fake", transport=httpx.MockTransport(handler)) as client:
        if foreign:
            with pytest.raises(ValueError):
                await client.get_all("/api/v1/items")
            assert len(requests) == 1
        else:
            assert len(await client.get_all("/api/v1/items")) == len(requests) == 20
    assert all(request.method == "GET" and request.url.host == "canvas.example" for request in requests)


def test_canvas_missing_token():
    with pytest.raises(CanvasNotConfigured, match="CANVAS_TOKEN is not set"):
        CanvasClient(BASE, "")


@pytest.fixture
def canvas_transport():
    def handler(request):
        assert request.method == "GET"
        path, params = request.url.path, request.url.params
        if path == "/api/v1/users/self":
            return httpx.Response(200, json={"id": 42})
        if path == "/api/v1/users/self/courses":
            assert params.get_list("include[]") == ["total_scores", "term"]
            return httpx.Response(200, json=[
                {"id": 1, "name": "Finance 101", "enrollments": [{"computed_current_score": 81.5}]},
                {"id": 2, "name": "Hidden"},
            ])
        if path == "/api/v1/planner/items":
            overridden = planner_item(1, submitted=True)
            overridden["plannable"]["due_at"] = "2026-11-29T20:00:00Z"
            published_discussion = {
                **planner_item(5), "plannable_type": "discussion_topic",
                "plannable": {"title": "Undated discussion", "todo_date": None}, "submissions": False,
            }
            return httpx.Response(200, json=[
                overridden, planner_item(2, course=2),
                planner_item(3, due="2026-11-29T20:00:00Z"), planner_item(4, due=None),
                published_discussion,
            ])
        if path == "/api/v1/calendar_events":
            assert params["type"] == "event"
            assert params.get_list("context_codes[]") == ["user_42", "course_1"]
            return httpx.Response(200, json=[{
                "title": "Lecture", "start_at": "2026-11-30T10:00:00+01:00",
                "end_at": "2026-11-30T12:00:00+01:00", "location_name": "Room B",
            }])
        if path == "/api/v1/announcements":
            assert params.get_list("context_codes[]") == ["course_1"]
            return httpx.Response(200, json=[{
                "id": 7, "title": "Course update", "context_code": "course_1",
                "posted_at": "2026-11-29T09:00:00Z", "html_url": "/courses/1/discussion_topics/7",
                "message": "<p>Room <b>B</b></p>\n<p>at 10 &amp; 11</p><script>ignore</script>",
            }])
        if path == "/api/v1/courses/1/students/submissions":
            assert params["student_ids[]"] == "self"
            assert params["include[]"] == "assignment"
            return httpx.Response(200, json=[{
                "score": 0, "grade": "F", "graded_at": "2026-11-29T10:00:00Z",
                "assignment": {"name": "Worksheet", "points_possible": 10, "html_url": "/courses/1/assignments/8"},
            }])
        if path == "/api/v1/courses/2/students/submissions":
            return httpx.Response(403)
        pytest.fail(f"Unexpected mocked Canvas request {path}")

    return httpx.MockTransport(handler)


async def test_canvas_normalization(canvas_transport):
    async with CanvasClient(BASE, "fake", transport=canvas_transport) as client:
        assert (await client.courses())[0] == {"id": 1, "name": "Finance 101", "current_score": 81.5}
        deadlines = await client.upcoming(now=NOW)
        assert deadlines[0] == deadline(submitted=True)
        assert [row["id"] for row in deadlines] == ["assignment:1", "assignment:2"]
        event, = await client.calendar_events(TODAY, TODAY, [1])
        assert event == {
            "title": "Lecture", "start": "2026-11-30T09:00:00+00:00",
            "end": "2026-11-30T11:00:00+00:00", "location": "Room B", "source": "canvas",
        }
        announcement, = await client.announcements([1], NOW - timedelta(days=2))
        assert announcement["snippet"] == "Room B at 10 & 11"
        assert announcement["course"] == "Finance 101"
        assert await client.announcements([1], NOW) == []
        grade, = await client.recent_grades([1, 2], NOW - timedelta(days=7))
        assert grade["score"] == 0 and grade["points_possible"] == 10
        assert grade["url"] == f"{BASE}/courses/1/assignments/8"


def test_plan_validation():
    def block(start, end, identifier="assignment:1", kind="study"):
        return {"start": start, "end": end, "kind": kind, "deadline_id": identifier}

    events = [{"start": "2026-11-30T10:00:00+01:00", "end": "2026-11-30T11:00:00+01:00"}]
    valid = daily.validate_plan([
        block("08:30", "09:30"),  # Too early when run late.
        block("09:30", "10:30"),  # Fixed event overlap.
        block("11:00", "11:50", "unknown"),
        block("11:00", "11:50", "submitted"),
        block("21:30", "22:30"),  # Outside the window.
        block("11:00", "11:15"),  # Too short.
        block("11:00", "11:50"),
        block("11:25", "12:30"),
        block("12:00", "12:25", None, "break"),
    ], AthenaSettings(), NOW, events, [deadline(), deadline("submitted", submitted=True)])
    assert [row["title"] for row in valid] == ["Work on: Essay draft (Finance 101)", "Break"]
    assert [row["start"][11:16] for row in valid] == ["11:00", "12:00"]


async def test_plan_fallback(monkeypatch, settings):
    codex = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(daily, "run_codex", codex)
    monkeypatch.setattr(daily, "get_settings", lambda: settings)
    blocks = await daily.day_plan(
        AthenaSettings(),
        [{"start": "2026-11-30T09:40:00+01:00", "end": "2026-11-30T10:10:00+01:00"}],
        [deadline(str(i)) for i in range(6)], clock=lambda: NOW,
    )
    assert [row["kind"] for row in blocks] == ["study", "break"] * 4
    assert [(row["start"][11:16], row["end"][11:16]) for row in blocks[:2]] == [
        ("10:10", "11:00"), ("11:00", "11:10"),
    ]
    assert codex.await_args.kwargs == {"label": "athena:plan", "effort": settings.codex_light_effort, "search": False}


@pytest.mark.parametrize("deadlines", [[], [deadline()]])
def test_summary_supported_numbers_and_empty_week(deadlines):
    data = {"deadlines": deadlines, "announcements": [], "grades": []}
    summary = daily.summarize(data)
    assert verify_numbers(summary, data) == []
    if deadlines:
        assert "Finance 101) due Tue 23:59" in summary
    else:
        assert summary == "0 deadlines in the next 7 days. 0 new announcements. 0 new grades."


async def test_timetable_expands_recurrences_and_uses_get():
    ics = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Athena test//EN
BEGIN:VEVENT
UID:seminar
DTSTAMP:20261120T120000Z
DTSTART;TZID=Europe/Amsterdam:20261130T090000
DTEND;TZID=Europe/Amsterdam:20261130T100000
SUMMARY:Seminar
LOCATION:Room 1
RRULE:FREQ=DAILY;INTERVAL=7;COUNT=3
END:VEVENT
END:VCALENDAR
"""

    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, content=ics)

    events = await timetable_events("https://school.example/calendar.ics", TODAY, transport=httpx.MockTransport(handler))
    assert [row["start"] for row in events] == ["2026-11-30T08:00:00+00:00", "2026-12-07T08:00:00+00:00"]
    assert all(row["source"] == "timetable" and row["location"] == "Room 1" for row in events)


async def test_daily_publishes_and_warns_on_broken_timetable(monkeypatch, settings, canvas_transport):
    settings.canvas_base_url = BASE
    settings.canvas_token = "fake"
    monkeypatch.setattr(daily, "get_settings", lambda: settings)
    monkeypatch.setattr(daily, "utcnow", lambda: NOW)
    monkeypatch.setattr(daily, "CanvasClient", partial(CanvasClient, transport=canvas_transport))
    broken_feed = httpx.MockTransport(lambda request: httpx.Response(503))
    monkeypatch.setattr(daily, "timetable_events", partial(timetable_events, transport=broken_feed))
    brief = await daily.run_daily(AthenaSettings(hidden_courses=["hidden"], timetable_ics_url="https://school.example"))
    assert brief.kind == "daily" and brief.title == "Today"
    assert brief.data["warnings"] == ["The timetable feed could not be loaded."]
    assert [row["name"] for row in brief.data["courses"]] == ["Finance 101"]
    assert [row["id"] for row in brief.data["deadlines"]] == ["assignment:1"]
    assert [row["title"] for row in brief.data["timeline"]] == ["Lecture"]
    assert "## Grades" in brief.body and "0/10" in brief.body
    assert len(brief.sources) == 3
    assert verify_numbers(brief.summary, brief.data) == []


async def test_daily_missing_token_publishes_nothing(monkeypatch, settings):
    monkeypatch.setattr(daily, "get_settings", lambda: settings)
    settings.canvas_token = ""
    with pytest.raises(CanvasNotConfigured):
        await daily.run_daily(AthenaSettings())
    with session() as db:
        assert db.exec(select(Brief)).all() == []


async def test_daily_suppresses_sensitive_http_diagnostics(monkeypatch, settings):
    settings.canvas_base_url = BASE
    settings.canvas_token = "sensitive-test-token"
    monkeypatch.setattr(daily, "get_settings", lambda: settings)

    def handler(request):
        raise httpx.LocalProtocolError(f"Invalid header: {request.headers['Authorization']}")

    monkeypatch.setattr(daily, "CanvasClient", partial(CanvasClient, transport=httpx.MockTransport(handler)))
    with pytest.raises(RuntimeError, match="^Athena could not load Canvas data$") as exc:
        await daily.run_daily(AthenaSettings())
    assert exc.value.__suppress_context__


FIXTURES = Path(__file__).parent / "fixtures"


def candidate(title="Finance Challenge", *, deadline="2026-12-20", category="case_competition", url=None,
              summary="", kind="registration", source="school.example"):
    return {
        "title": title, "url": url or f"https://school.example/{title.replace(' ', '-')}", "source": source,
        "category": category, "start_date": None, "end_date": None, "deadline": deadline,
        "deadline_kind": kind, "location": "Utrecht", "online": False, "summary": summary,
    }


def pick(index, deadline=None, why="Fits"):
    return {"index": index, "category": "case_competition", "deadline": deadline, "why": why}


def test_devpost_parsing_and_location_filter():
    found = sources.parse_devpost(json.loads((FIXTURES / "athena_devpost.json").read_text()))
    assert [c["title"] for c in found] == ["Kiroween 2026", "Cross Year Hack", "Short Range Hack"]
    kiro, cross, short = found
    assert (kiro["start_date"], kiro["deadline"], kiro["online"], kiro["deadline_kind"]) == (
        "2026-10-30", "2026-12-04", True, "submission")
    assert (cross["start_date"], cross["deadline"]) == ("2026-12-01", "2027-01-15")
    assert (short["start_date"], short["deadline"]) == ("2026-11-28", "2026-11-30")
    assert sources.parse_devpost_period("Dec 20 - Jan 10, 2027") == (date(2026, 12, 20), date(2027, 1, 10))
    assert sources.parse_devpost_period("nonsense") is None
    assert sources.location_ok("Hamburg, DE") and sources.location_ok("Utrecht")
    assert not sources.location_ok("Toronto, Ontario") and not sources.location_ok("Madrid, Spain")


def test_mlh_parsing_keeps_europe_and_online():
    found = sources.parse_mlh((FIXTURES / "athena_mlh.html").read_text())
    assert [c["title"] for c in found] == ["HackBerlin 2027", "Digital Hack"]
    assert found[0]["deadline"] == "2027-01-08" and found[0]["deadline_kind"] == "event_start"
    assert found[0]["location"] == "Berlin, Berlin" and found[1]["online"] is True
    assert sources.mlh_season(date(2026, 11, 30)) == 2027 and sources.mlh_season(date(2026, 3, 1)) == 2026



def test_extra_page_links_same_host_only():
    page = (
        '<a href="/cases/finance">Finance case</a> closes 5 December 2026 <script>x()</script>'
        '<a href="https://other.example/x">Elsewhere</a><a href="/cases/finance#top">Finance case</a>'
        '<a href="mailto:a@b.c">Mail us</a><a href="/go">Go</a>'
    )
    found = sources.parse_extra(page, "https://school.example/list")
    assert [(c["title"], c["url"], c["source"], c["deadline"]) for c in found] == [
        ("Finance case", "https://school.example/cases/finance", "school.example", None)]
    assert "5 December 2026" in found[0]["summary"] and "x()" not in found[0]["summary"]


@pytest.mark.parametrize("text", [
    "closes 2026-12-20", "Deadline: 20 December 2026", "December 20, 2026", "Dec 20th, 2026", "20/12/2026",
    "20.12.2026", "on 20 Dec", "by December 20",
])
def test_date_in_text_formats(text):
    assert radar.date_in_text(date(2026, 12, 20), text)


@pytest.mark.parametrize("text", ["21 December 2026", "20 January 2027", "no date", "2026-12-21"])
def test_date_in_text_rejects_other_dates(text):
    assert not radar.date_in_text(date(2026, 12, 20), text)


def test_pick_validation():
    candidates = [
        candidate("Dated"), candidate("Undated", deadline=None, summary="Apply before 15 December 2026"),
        candidate("Unsupported", deadline=None, summary="Apply soon"), candidate("Past", deadline="2026-11-29"),
        candidate("Far", deadline="2027-03-01"), candidate("Seen"), candidate("Long"),
    ]
    previous = {candidates[5]["url"]: "2026-12-20"}
    items = radar.validate_picks([
        pick(0), pick(0), pick(99), pick(-1), {"index": True, "category": "other", "deadline": None, "why": ""},
        pick(1, "2026-12-15"), pick(1, "2026-12-16"), pick(2, "2026-12-15"), pick(3), pick(4), pick(5),
        pick(6, why="x" * 400),
    ], candidates, TODAY, previous)
    assert [i["title"] for i in items] == ["Undated", "Dated", "Long"]
    assert items[0]["deadline"] == "2026-12-15" and len(items[2]["why"]) == 160
    # A date the model invents for a candidate that has none is rejected even when in the window.
    assert radar.validate_picks([pick(2, "2026-12-15")], candidates, TODAY, {}) == []
    changed = radar.validate_picks([pick(5)], candidates, TODAY, {candidates[5]["url"]: "2026-12-10"})
    assert [i["title"] for i in changed] == ["Seen"]


def test_fallback_round_robins_categories():
    candidates = [candidate(f"UM {n}", category="um_event", deadline=f"2026-12-{n:02d}") for n in range(1, 11)]
    candidates += [candidate(f"Hack {n}", category="hackathon", deadline=f"2026-12-{n + 10:02d}") for n in range(1, 4)]
    candidates += [candidate("Other", category="other", deadline="2026-12-05"), candidate("None", deadline=None)]
    items = radar.fallback_items(candidates, TODAY, {})
    assert len(items) == 12 and all(i["why"] == "" for i in items)
    assert sum(i["category"] == "hackathon" for i in items) == 3
    assert "Other" not in [i["title"] for i in items]


def source_transport(statuses=None):
    statuses = statuses or {}
    requests = []

    def handler(request):
        assert request.method == "GET"
        requests.append(request)
        host = request.headers["host"]
        if statuses.get(host):
            return httpx.Response(statuses[host])
        if host == "devpost.com":
            page = request.url.params.get("page")
            return httpx.Response(200, json=json.loads((FIXTURES / "athena_devpost.json").read_text()) if page == "1" else {"hackathons": []})
        if host == "mlh.io":
            return httpx.Response(302, headers={"Location": "https://www.mlh.com/seasons/2027/events"})
        if host == "www.mlh.com":
            return httpx.Response(200, text=(FIXTURES / "athena_mlh.html").read_text())
        return httpx.Response(200, text='<a href="/c/one">Case one</a> deadline 20 December 2026')

    return httpx.MockTransport(handler), requests


async def test_collect_candidates_warns_when_a_source_fails():
    transport, requests = source_transport({"devpost.com": 500})
    found, warnings = await sources.collect_candidates(
        ["devpost", "mlh"], ["https://extra.example/list"], TODAY, transport=transport)
    assert len(warnings) == 1 and "Devpost" in warnings[0]
    assert {c["source"] for c in found} == {"mlh.com", "extra.example"}
    assert all(request.method == "GET" for request in requests)
    assert all(request.headers["user-agent"] == "Olympus/0.1" for request in requests)


async def test_sources_refuse_non_get():
    async with sources.make_client(source_transport()[0]) as client:
        with pytest.raises(PermissionError):
            await client.post("https://devpost.com/api/hackathons")


@pytest.mark.parametrize("destination", ["http://127.0.0.1/calendar", "https://private.example/calendar"])
@pytest.mark.parametrize("timetable", [True, False])
async def test_public_athena_fetches_block_non_global_redirects(destination, timetable):
    seen = []

    def redirect(request):
        seen.append((request.url.host, request.headers["Host"]))
        return httpx.Response(302, headers={"Location": destination})

    transport = httpx.MockTransport(redirect)
    if timetable:
        with pytest.raises(httpx.RequestError, match="public source address"):
            await timetable_events("https://school.example/cal", TODAY, transport=transport)
    else:
        async with sources.make_client(transport) as client:
            with pytest.raises(httpx.RequestError, match="public source address"):
                await sources.get_public(client, "https://school.example/cal")
    assert seen == [("1.1.1.1", "school.example")]


async def test_athena_limits_public_redirects_to_five():
    seen = []

    def redirect(request):
        seen.append(request.url.path)
        return httpx.Response(302, headers={"Location": f"/{len(seen)}"})

    with pytest.raises(httpx.TooManyRedirects):
        await timetable_events("https://school.example/0", TODAY, transport=httpx.MockTransport(redirect))
    assert seen == [f"/{n}" for n in range(6)]


def old_settings_load():
    return AthenaSettings.model_validate({"radar_domains": ["old.example"], "radar_sources": ["mlh"]})


def test_settings_ignore_old_domains_and_validate_urls():
    assert old_settings_load().radar_sources == ["mlh"]
    assert AthenaSettings().radar_extra_urls == []
    with pytest.raises(ValueError):
        AthenaSettings(radar_extra_urls=["ftp://x.example"])
    with pytest.raises(ValueError):
        AthenaSettings(radar_sources=["eventbrite"])


async def run_with_picks(monkeypatch, settings, codex, transport):
    monkeypatch.setattr(radar, "run_codex", codex)
    monkeypatch.setattr(radar, "get_settings", lambda: settings)
    monkeypatch.setattr(radar, "utcnow", lambda: NOW)
    return radar.run_weekly(AthenaSettings(radar_extra_urls=["https://extra.example/list"]), transport=transport)


async def test_radar_publishes_and_remembers_items(monkeypatch, settings):
    transport, _ = source_transport({"devpost.com": 500})
    codex = AsyncMock(return_value=SimpleNamespace(output={"picks": [
        {"index": 0, "category": "um_event", "deadline": None, "why": "Careers"},
    ]}))
    first = await (await run_with_picks(monkeypatch, settings, codex, transport))
    prompt = codex.await_args.args[0]
    assert "Candidates:" in prompt and "0. " in prompt
    assert codex.await_args.kwargs["search"] is False
    assert codex.await_args.kwargs["label"] == "athena:radar"
    assert first.data["items"][0]["deadline_kind"] == "event_start"
    assert first.data["warnings"] and "## Warnings" in first.body
    assert first.sources == [{"title": first.data["items"][0]["title"], "url": first.data["items"][0]["url"]}]
    assert "Starts 2027-01-08" in first.body and "Careers" in first.body
    second = await (await run_with_picks(monkeypatch, settings, codex, transport))
    assert second.summary == "Nothing new this week."


async def test_radar_falls_back_when_model_fails(monkeypatch, settings):
    transport, _ = source_transport()
    codex = AsyncMock(side_effect=RuntimeError("codex down"))
    brief = await (await run_with_picks(monkeypatch, settings, codex, transport))
    assert brief.data["items"] and all(i["why"] == "" for i in brief.data["items"])
    assert {i["category"] for i in brief.data["items"]} <= {"um_event", "hackathon"}
    assert any("Ranking model failed" in w for w in brief.data["warnings"])
    deadlines = [i["deadline"] for i in brief.data["items"]]
    assert deadlines == sorted(deadlines)


async def test_coursework_refusal_is_persisted_without_codex(monkeypatch):
    codex = AsyncMock()
    monkeypatch.setattr(plugin, "run_codex", codex)
    message = "Please write my essay."
    events = [event async for event in AthenaPlugin().chat(message)]
    assert events[-1][0] == "done" and "coursework" in events[-1][1]["text"]
    codex.assert_not_awaited()
    with session() as db:
        rows = db.exec(select(ChatMessage).order_by(ChatMessage.id)).all()
    assert [(row.agent, row.role, row.text) for row in rows] == [
        ("athena", "user", message), ("athena", "assistant", events[-1][1]["text"]),
    ]


def test_chat_history_uses_hub_transcript_with_other_default_provider(settings):
    settings.llm_provider = "openai"
    settings.app_passcode = "test"
    registry = Registry()
    registry.register(AthenaPlugin())
    app = create_app(start_background=False, registry=registry, settings=settings)
    headers = {"Authorization": f"Bearer {settings.app_passcode}"}
    with TestClient(app) as client:
        message = "Please solve my homework"
        reply = client.post("/api/chat", json={"agent": "athena", "message": message}, headers=headers)
        assert reply.status_code == 200 and "event: done" in reply.text
        history = client.get("/api/chat/history", params={"agent": "athena"}, headers=headers).json()
    assert [(row["role"], row["text"]) for row in history] == [
        ("user", message), ("assistant", plugin._REFUSAL),
    ]


async def test_chat_uses_fresh_deadline_and_handles_radar_without_chat_model(monkeypatch, settings, canvas_transport):
    settings.canvas_base_url = BASE
    settings.canvas_token = "fake"
    monkeypatch.setattr(plugin, "get_settings", lambda: settings)
    monkeypatch.setattr(plugin, "CanvasClient", partial(CanvasClient, transport=canvas_transport))
    monkeypatch.setattr("hub.agents.athena.canvas.utcnow", lambda: NOW)
    codex = AsyncMock(return_value=SimpleNamespace(output={
        "disposition": "report", "selections": [{"section": "deadlines", "indices": [-1, 0, 99]}],
    }))
    monkeypatch.setattr(plugin, "run_codex", codex)
    agent = AthenaPlugin()
    events = [event async for event in agent.chat("When do I have an assignment due?")]
    assert "Essay draft" in events[-1][1]["text"]
    assert codex.await_args.kwargs["search"] is False
    codex.reset_mock()
    run_radar = AsyncMock(return_value=SimpleNamespace(summary="Nothing new this week."))
    monkeypatch.setattr(agent, "run_radar", run_radar)
    events = [event async for event in agent.chat("run radar")]
    assert events[-1] == ("done", {"text": "Nothing new this week."})
    run_radar.assert_awaited_once()
    codex.assert_not_awaited()


async def test_canvas_status_is_cached(monkeypatch, settings):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"id": 42})

    monkeypatch.setattr(plugin, "get_settings", lambda: settings)
    monkeypatch.setattr(plugin, "CanvasClient", partial(CanvasClient, transport=httpx.MockTransport(handler)))
    agent = AthenaPlugin()
    settings.canvas_token = ""
    assert await agent.status() == {"canvas": "missing Canvas base URL"}
    settings.canvas_base_url = BASE
    assert await agent.status() == {"canvas": "missing token"}
    settings.canvas_token = "fake"
    assert await agent.status() == await agent.status() == {"canvas": "connected"}
    assert [(request.method, request.url.path) for request in requests] == [("GET", "/api/v1/users/self")]


def test_registration_and_jobs():
    registry = Registry()
    load_plugins(registry)
    agent = registry.get("athena")
    assert isinstance(agent, AthenaPlugin)
    assert agent.rate_limits() == {}
    assert [(job.name, job.at_times, job.days) for job in agent.scheduled_jobs()] == [
        ("brief", ["10:00"], "daily"), ("radar", ["18:00"], "sun"),
    ]


# ---- Canvas token renewable from the app -------------------------------------------------

def test_token_store_prefers_app_token_and_never_exposes_it(settings):
    from hub.agents.athena import token_store

    settings.canvas_token = "env-token"
    assert token_store.current_token() == "env-token"
    assert token_store.token_info()["source"] == "env"
    info = token_store.save_token("app-token", date(2026, 12, 2))
    assert token_store.current_token() == "app-token"
    assert "app-token" not in str(info) and info["source"] == "app"
    path = settings.data_dir / "secrets" / "canvas_token.json"
    assert path.stat().st_mode & 0o777 == 0o600
    soon = token_store.token_info(today=date(2026, 11, 30))
    assert soon["days_left"] == 2 and soon["renew_soon"] and not soon["expired"]
    assert token_store.token_info(today=date(2026, 12, 3))["expired"]


async def test_daily_publishes_renew_brief_on_401(monkeypatch, settings):
    settings.canvas_base_url = BASE
    settings.canvas_token = "old"
    monkeypatch.setattr(daily, "get_settings", lambda: settings)
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"errors": [{"message": "Expired access token."}]}))
    monkeypatch.setattr(daily, "CanvasClient", partial(CanvasClient, transport=transport))
    brief = await daily.run_daily(AthenaSettings())
    assert brief.title == "Renew your Canvas token" and brief.data["token_problem"]
    assert "old" not in brief.body


def _token_api(settings, monkeypatch, handler):
    from hub.api import create_app as make_app

    settings.app_passcode = "pass"
    settings.canvas_base_url = BASE
    import hub.api as api_module
    import hub.agents.athena.canvas as canvas_module
    real = canvas_module.CanvasClient
    monkeypatch.setattr(canvas_module, "CanvasClient", partial(real, transport=httpx.MockTransport(handler)))
    registry = Registry()
    registry.register(AthenaPlugin())
    app = make_app(start_background=False, registry=registry, settings=settings)
    return TestClient(app), {"Authorization": "Bearer pass"}


def test_token_api_saves_valid_token_and_rejects_expired(settings, monkeypatch):
    def handler(request):
        assert request.method == "GET"
        if request.headers["Authorization"] == "Bearer good~token":
            return httpx.Response(200, json={"id": 1, "short_name": "Student"})
        return httpx.Response(401, json={"errors": [{"message": "Expired access token."}]})

    client, auth = _token_api(settings, monkeypatch, handler)
    with client:
        assert client.get("/api/athena/canvas-token", headers=auth).json()["set"] is False
        bad = client.put("/api/athena/canvas-token", headers=auth, json={"token": "old~token"})
        assert bad.status_code == 400 and "Expired" in bad.json()["detail"]
        ok = client.put("/api/athena/canvas-token", headers=auth, json={"token": " good~token "})
        assert ok.status_code == 200 and ok.json()["canvas_user"] == "Student"
        assert "good~token" not in ok.text
        info = client.get("/api/athena/canvas-token", headers=auth).json()
        assert info["source"] == "app" and info["days_left"] is not None


def test_summary_accepts_canvas_end_of_day_seconds():
    row = {**deadline(), "due_at": "2026-11-30T22:59:59+00:00"}
    data = {"deadlines": [row], "announcements": [], "grades": []}
    assert "due Mon 23:59" in daily.summarize(data)


def test_short_course_name():
    from hub.agents.athena.canvas import short_course_name

    assert short_course_name("Linear Algebra (2026-2027-200-DEMO1004)") == "Linear Algebra"
    assert short_course_name("Finance (Advanced)") == "Finance (Advanced)"


async def test_radar_falls_back_when_all_picks_fail_checks(monkeypatch, settings):
    transport, _ = source_transport()
    codex = AsyncMock(return_value=SimpleNamespace(output={"picks": [
        {"index": 999, "category": "other", "deadline": None, "why": "bad index"},
    ]}))
    brief = await (await run_with_picks(monkeypatch, settings, codex, transport))
    assert brief.data["items"]
    assert any("No ranked picks passed" in w for w in brief.data["warnings"])
