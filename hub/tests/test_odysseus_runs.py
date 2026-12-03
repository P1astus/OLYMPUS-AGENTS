import asyncio
from datetime import datetime

from httpx import ASGITransport, AsyncClient

from hub.agents.odysseus.plugin import OdysseusPlugin
from hub.agents.odysseus.runs import RunTracker
from hub.agents.odysseus.store import OdysseusRun
from hub.api import create_app
from hub.core.db import session
from hub.core.notify import Notifier
from hub.core.plugin import Registry

async def test_tracker_persists_steps_stats_finish_and_publishes_sse():
    bus = Notifier()
    subscription = bus.subscribe()
    first_event = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)  # Let the SSE subscriber register.
    tracker = RunTracker("deep", "manual", bus=bus)
    tracker.step("Researching: Who pays for booking software?", passes=1)
    tracker.step("Read 18 sources, kept 9", sources_read=18, sources_kept=9, primary_sources=3)
    tracker.finish("paused", "Near the limit")

    events = [await first_event, *[await anext(subscription) for _ in range(3)]]
    await subscription.aclose()
    assert [event for event, _ in events] == ["run"] * 4
    assert [data["state"] for _, data in events] == ["started", "progress", "progress", "finished"]
    assert events[0][1]["stats"]["passes"] == 0
    assert all(data["agent"] == "odysseus" and data["run_id"] == tracker.id and data["mode"] == "deep"
               for _, data in events)
    assert events[-1][1]["status"] == "paused"

    with session() as db:
        row = db.get(OdysseusRun, tracker.id)
        assert row.finished_at >= row.started_at
        assert row.status == "paused" and row.note == "Near the limit"
        assert row.current_step == events[-1][1]["step"] == "Read 18 sources, kept 9"
        assert [step["text"] for step in row.steps] == [
            "Researching: Who pays for booking software?", "Read 18 sources, kept 9",
        ]
        assert all(datetime.fromisoformat(step["at"]).utcoffset() is not None for step in row.steps)
        assert row.stats == events[-1][1]["stats"]
        assert (row.stats["passes"], row.stats["sources_read"], row.stats["sources_kept"],
                row.stats["primary_sources"]) == (1, 18, 9, 3)


async def test_api_start_busy_running_and_run_now_normal(settings, monkeypatch):
    settings.app_passcode = "test"
    registry = Registry()
    agent = OdysseusPlugin()
    registry.register(agent)
    app = create_app(settings=settings, registry=registry, start_background=False)
    started = asyncio.Event()
    resume = asyncio.Event()
    modes = []

    async def research(settings, *, tracker):
        modes.append(tracker.mode)
        tracker.step("Researching: How do businesses handle bookings?", passes=1)
        started.set()
        await resume.wait()

    monkeypatch.setattr(agent, "_research", research)
    headers = {"Authorization": "Bearer test"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        assert (await client.post("/api/odysseus/run", json={"mode": "other"})).status_code == 422
        deep = await client.post("/api/odysseus/run", json={"mode": "deep"})
        assert deep.status_code == 202, deep.text
        deep_id = deep.json()["run_id"]
        await asyncio.wait_for(started.wait(), timeout=2)

        active = (await client.get("/api/odysseus/runs")).json()[0]
        running = (await client.get("/api/agents")).json()[0]["status"]["running"]
        assert running == {
            "run_id": deep_id, "mode": "deep", "started_at": active["started_at"],
            "current_step": "Researching: How do businesses handle bookings?",
        }
        assert active["status"] == "running" and active["finished_at"] is None and active["trigger"] == "manual"
        conflict = await client.post("/api/odysseus/run", json={"mode": "normal"})
        assert conflict.status_code == 409
        assert conflict.json() == {"detail": "Odysseus is already running"}
        assert (await client.post("/api/agents/odysseus/run-now")).status_code == 409
        resume.set()
        await asyncio.gather(*app.state.bg_tasks)
        assert (await client.get("/api/agents")).json()[0]["status"]["running"] is None

        normal = await client.post("/api/agents/odysseus/run-now")
        assert normal.status_code == 200
        assert normal.json()["ok"] is True
        await asyncio.gather(*app.state.bg_tasks)
        rows = (await client.get("/api/odysseus/runs")).json()
        assert [(row["id"], row["mode"], row["status"]) for row in rows] == [
            (normal.json()["run_id"], "normal", "done"), (deep_id, "deep", "done"),
        ]
        assert (await client.get("/api/odysseus/runs?limit=1")).json() == rows[:1]
        assert modes == ["deep", "normal"]


async def test_startup_marks_interrupted_run_failed():
    run = RunTracker("normal", "manual")
    run.step("Looking for businesses", passes=1)
    agent = OdysseusPlugin()
    await agent.startup()
    assert (await agent.status())["running"] is None
    with session() as db:
        row = db.get(OdysseusRun, run.id)
        assert row.status == "failed" and row.finished_at is not None
        assert row.note == "The hub restarted before this run finished."
        assert row.stats["passes"] == 1


async def test_night_deep_run_uses_90_percent_limits(monkeypatch):
    """Owner, 2026-11-30: the scheduled night deep run may use up to 90%; manual runs keep 50/70."""
    from hub.agents.odysseus import runs
    from hub.agents.odysseus.settings import OdysseusSettings
    from hub.core import codex_runner

    seen = []

    async def fake(thresholds=None):
        seen.append(thresholds)
        return False, ""

    monkeypatch.setattr(codex_runner, "should_yield_fresh", fake)
    settings = OdysseusSettings()
    night = runs.RunTracker("deep", "schedule", bus=type("B", (), {"publish": lambda *a, **k: None})())
    manual = runs.RunTracker("deep", "manual", bus=type("B", (), {"publish": lambda *a, **k: None})())
    await night.check_usage(settings)
    await manual.check_usage(settings)
    assert seen == [{"5h": 90, "weekly": 90}, {"5h": 50, "weekly": 70}]
