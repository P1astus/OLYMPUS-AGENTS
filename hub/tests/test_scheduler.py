import random
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.core.db import AgentSetting, ScheduledRun, select, session
from hub.core.plugin import Registry, ScheduledJob
from hub.core.scheduler import Scheduler, plan_day


async def noop():
    pass


def test_plan_day_spacing_window_and_determinism():
    job = ScheduledJob("sample", noop, sessions_per_day=(5, 5), skip_day_probability=0)
    day = date(2026, 11, 30)
    tz = ZoneInfo("Europe/Warsaw")
    first = plan_day(job, day, tz, 8, 12, random.Random(42))
    assert first == plan_day(job, day, tz, 8, 12, random.Random(42))
    assert len(first) == 5
    assert all(run_at.tzinfo is UTC for run_at in first)
    assert all(run_at.astimezone(tz).date() == day and 8 <= run_at.astimezone(tz).hour < 12 for run_at in first)
    assert all(later - earlier >= timedelta(minutes=40) for earlier, later in zip(first, first[1:]))


def test_plan_day_skip_and_weekend_weight():
    tz = ZoneInfo("Europe/Warsaw")
    sunday = date(2026, 11, 29)
    always_skip = ScheduledJob("skip", noop, skip_day_probability=1)
    assert plan_day(always_skip, sunday, tz, 8, 12, random.Random(42)) == []
    weighted = ScheduledJob(
        "weighted", noop, sessions_per_day=(5, 5), weekend_weight=0.4, skip_day_probability=0,
    )
    assert len(plan_day(weighted, sunday, tz, 8, 12, random.Random(42))) == 2


def test_ensure_planned_keeps_existing_rows_and_adds_future_local_times(plugin, settings):
    now = datetime(2026, 11, 30, 9, 30, tzinfo=UTC)
    registry = Registry()
    registry.register(plugin)
    plugin.jobs = [
        ScheduledJob("existing", noop, sessions_per_day=(2, 2), skip_day_probability=0),
        ScheduledJob("new", noop, sessions_per_day=(2, 2), skip_day_probability=0),
    ]
    with session() as db:
        db.add(ScheduledRun(agent=plugin.name, job="existing", run_at=now, status="done"))
        db.commit()

    scheduler = Scheduler(registry, settings, rng=random.Random(42), now=lambda: now)
    scheduler.ensure_planned()
    scheduler.ensure_planned()
    tz = ZoneInfo(settings.timezone)
    with session() as db:
        rows = db.exec(select(ScheduledRun)).all()
    today = [row for row in rows if row.run_at.replace(tzinfo=UTC).astimezone(tz).date() == now.date()]
    tomorrow = [row for row in rows if row not in today]
    assert [row.status for row in today if row.job == "existing"] == ["done"]
    assert any(row.job == "new" for row in today)
    assert len(tomorrow) == 4
    assert {row.job for row in tomorrow} == {"existing", "new"}
    upcoming = scheduler.upcoming(plugin.name)
    assert all(row.run_at.replace(tzinfo=UTC) > now for row in upcoming)
    assert [row.run_at for row in upcoming] == sorted(row.run_at for row in upcoming)
    assert len(scheduler.upcoming(plugin.name, limit=1)) == 1
    assert scheduler.upcoming("unknown") == []


async def test_tick_handles_missed_paused_failed_and_due_runs(plugin, settings, now, caplog):
    registry = Registry()
    registry.register(plugin)
    calls = []

    async def fail():
        raise ValueError("job failed")

    async def run():
        with session() as db:
            calls.append(db.exec(select(ScheduledRun).where(ScheduledRun.job == "due")).one().status)

    plugin.jobs = [ScheduledJob("failure", fail), ScheduledJob("due", run)]
    with session() as db:
        db.add(AgentSetting(agent="paused", paused=True))
        db.add_all([
            ScheduledRun(agent=plugin.name, job="missed", run_at=now - timedelta(hours=2, seconds=1)),
            ScheduledRun(agent="paused", job="paused", run_at=now),
            ScheduledRun(agent=plugin.name, job="failure", run_at=now - timedelta(hours=2)),
            ScheduledRun(agent=plugin.name, job="due", run_at=now),
            ScheduledRun(agent=plugin.name, job="future", run_at=now + timedelta(seconds=1)),
        ])
        db.commit()
    scheduler = Scheduler(registry, settings, now=lambda: now)
    await scheduler.tick()
    await scheduler.tick()

    assert calls == ["running"]
    assert "job failed" in caplog.text
    with session() as db:
        assert {row.job: row.status for row in db.exec(select(ScheduledRun))} == {
            "missed": "missed", "paused": "skipped", "failure": "failed", "due": "done", "future": "planned",
        }


async def test_run_forever_replans_at_local_midnight(plugin, settings, monkeypatch):
    registry = Registry()
    registry.register(plugin)
    plugin.jobs = [ScheduledJob("daily", noop, sessions_per_day=(1, 1), skip_day_probability=0)]
    now = datetime(2026, 11, 30, 22, 59, 55, tzinfo=UTC)
    sleeps = []

    class StopLoop(Exception):
        pass

    async def sleep(delay):
        nonlocal now
        sleeps.append(delay)
        now += timedelta(seconds=delay)
        if len(sleeps) == 2:
            raise StopLoop

    monkeypatch.setattr("hub.core.scheduler.asyncio.sleep", sleep)
    scheduler = Scheduler(registry, settings, rng=random.Random(42), now=lambda: now)
    with pytest.raises(StopLoop):
        await scheduler.run_forever()
    assert sleeps == [5, 60]
    tz = ZoneInfo(settings.timezone)
    assert [row.run_at.replace(tzinfo=UTC).astimezone(tz).day for row in scheduler.upcoming()] == [1, 2]


def test_fixed_times_use_amsterdam_weekdays_and_ignore_random_skip():
    local = ZoneInfo("Europe/Amsterdam")
    other_zone = ZoneInfo("America/New_York")
    monday = date(2026, 11, 30)
    job = ScheduledJob("fixed", noop, at_times=["08:00", "15:15"], days="weekdays",
                       skip_day_probability=1)
    for seed in range(10):
        runs = plan_day(job, monday, other_zone, 10, 11, random.Random(seed))
        expected = [datetime(2026, 11, 30, 8, tzinfo=local),
                    datetime(2026, 11, 30, 15, 15, tzinfo=local)]
        assert len(runs) == 2
        assert all(abs(run - target) <= timedelta(minutes=3) for run, target in zip(runs, expected))
    sunday = monday - timedelta(days=1)
    assert plan_day(job, sunday, other_zone, 10, 11, random.Random(42)) == []
    explicit = ScheduledJob("fixed", noop, at_times=["00:00"], days="sun,wed", skip_day_probability=1)
    assert len(plan_day(explicit, sunday, other_zone, 10, 11, random.Random(42))) == 1
    assert plan_day(explicit, monday, other_zone, 10, 11, random.Random(42)) == []


def test_fixed_runs_replan_when_times_change_and_are_visible_on_weekend(plugin, settings):
    saturday = datetime(2026, 11, 28, 10, tzinfo=UTC)
    registry = Registry()
    registry.register(plugin)
    scheduler = Scheduler(registry, settings, rng=random.Random(42), now=lambda: saturday)
    plugin.jobs = [ScheduledJob("brief", noop, at_times=["08:00", "15:15"], days="weekdays")]
    scheduler.ensure_planned()
    first = scheduler.upcoming()
    assert len(first) == 2 and all(run.run_at.weekday() == 0 for run in first)
    scheduler.ensure_planned()
    assert [run.run_at for run in scheduler.upcoming()] == [run.run_at for run in first]

    plugin.jobs = [ScheduledJob("brief", noop, at_times=["09:00"], days="weekdays")]
    scheduler.ensure_planned()
    assert len(scheduler.upcoming()) == 1
    expected = datetime(2026, 11, 30, 8, tzinfo=UTC)
    assert abs(scheduler.upcoming()[0].run_at.replace(tzinfo=UTC) - expected) <= timedelta(minutes=3)
