import random
import sys
from datetime import timedelta

from hub.core.db import Action, ActionStatus, AgentSetting, session
from hub.core.guard import Guard
from hub.core.plugin import RateLimit


def add_done(agent, kind, at, *, executed=True):
    with session() as db:
        db.add(Action(
            agent=agent,
            kind=kind,
            created_at=at - timedelta(days=2) if executed else at,
            executed_at=at if executed else None,
            status=ActionStatus.done,
        ))
        db.commit()


def test_daily_cap_uses_local_time_and_filters_rows(plugin, settings, now):
    plugin.limits["comment"] = RateLimit(per_day=1)
    action = Action(agent=plugin.name, kind="comment")
    guard = Guard(now=lambda: now)
    add_done(plugin.name, "comment", now - timedelta(minutes=21))
    add_done("other", "comment", now)
    add_done(plugin.name, "connect", now)
    with session() as db:
        db.add(Action(agent=plugin.name, kind="comment", created_at=now, status=ActionStatus.failed))
        db.commit()

    assert guard.check(plugin, action).allowed
    add_done(plugin.name, "comment", now - timedelta(minutes=20))
    assert guard.counters(plugin)["comment"] == {"today": 1, "cap_today": 1, "week": 1, "cap_week": None}
    assert "Daily cap" in guard.check(plugin, action).reason


def test_weekly_cap_and_iso_week_boundary(plugin, settings, now):
    now += timedelta(days=2)
    plugin.limits["comment"] = RateLimit(per_day=5, per_week=2)
    guard = Guard(now=lambda: now)
    action = Action(agent=plugin.name, kind="comment")
    add_done(plugin.name, "comment", now - timedelta(days=2, minutes=21))
    add_done(plugin.name, "comment", now - timedelta(days=2, minutes=20), executed=False)
    assert guard.check(plugin, action).allowed
    add_done(plugin.name, "comment", now - timedelta(days=1))
    assert guard.counters(plugin)["comment"]["today"] == 0
    assert "Weekly cap" in guard.check(plugin, action).reason


def test_ramp_uses_first_done_action_across_kinds(plugin, settings, now):
    plugin.limits["comment"] = RateLimit(per_day=8, ramp_days=3)
    plugin.limits["connect"] = RateLimit(per_day=2, ramp_days=10)
    guard = Guard(now=lambda: now)
    assert guard.counters(plugin)["comment"]["cap_today"] == 2
    assert guard.counters(plugin)["connect"]["cap_today"] == 1
    add_done(plugin.name, "connect", now - timedelta(minutes=21))
    assert guard.counters(plugin)["comment"]["cap_today"] == 5
    now += timedelta(days=1)
    assert guard.counters(plugin)["comment"]["cap_today"] == 8


def test_dedupe_paused_unknown_kind_and_kill_switch(plugin, settings, now, monkeypatch):
    monkeypatch.setitem(sys.modules, "hub.core.notify", None)
    guard = Guard(now=lambda: now, rng=random.Random(42))
    action = Action(agent=plugin.name, kind="comment", payload={"target": "post"})
    assert guard.check(plugin, action).allowed
    guard.record_done(plugin, action)
    guard.record_done(plugin, action)
    assert "Duplicate" in guard.check(plugin, action).reason
    assert "No rate limit" in guard.check(plugin, Action(agent=plugin.name, kind="unknown")).reason
    assert guard.next_gap_s(plugin, "comment") == random.Random(42).uniform(45, 300)

    guard.kill_switch = True
    assert "kill switch" in guard.check(plugin, action).reason
    guard.kill_switch = False
    guard.trip(plugin.name, "quota exceeded")
    assert "paused" in guard.check(plugin, action).reason
    with session() as db:
        assert db.get(AgentSetting, plugin.name).paused is True


def test_ramp_with_start_per_day(plugin, settings, now):
    plugin.limits["comment"] = RateLimit(per_day=8, ramp_days=14, start_per_day=4)
    guard = Guard(now=lambda: now)
    assert guard.counters(plugin)["comment"]["cap_today"] == 4
    add_done(plugin.name, "comment", now - timedelta(days=7))
    assert guard.counters(plugin)["comment"]["cap_today"] == 6
    add_done(plugin.name, "comment", now - timedelta(days=30))
    assert guard.counters(plugin)["comment"]["cap_today"] == 8
