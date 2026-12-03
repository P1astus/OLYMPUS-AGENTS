import asyncio
import sys
from datetime import UTC, timedelta
from types import SimpleNamespace

from hub.core.db import Action, ActionStatus, AgentSetting, Approval, ApprovalStatus, DedupeKey, session
from hub.core.executor import Executor, ThrottledError
from hub.core.guard import Guard
from hub.core.plugin import RateLimit


def queue(plugin, now, *kinds):
    ids = []
    with session() as db:
        for offset, kind in enumerate(kinds):
            action = Action(
                agent=plugin.name, kind=kind, payload={"target": str(offset)},
                created_at=now + timedelta(seconds=offset),
            )
            db.add(action)
            db.flush()
            ids.append(action.id)
        db.commit()
    return ids


async def test_dry_run_does_not_execute_sleep_or_dedupe(plugin, settings, now):
    ids = queue(plugin, now, "comment", "comment")
    gaps = []

    async def sleep(delay):
        gaps.append(delay)

    guard = Guard(now=lambda: now)
    executor = Executor(guard, None, dry_run=True, sleep=sleep)
    assert await executor.run_queue(plugin) == {"done": 0, "skipped": 2, "failed": 0}
    assert plugin.actions == gaps == []
    with session() as db:
        for action_id in ids:
            action = db.get(Action, action_id)
            assert action.status == ActionStatus.skipped
            assert action.result == {"dry_run": True}
            assert action.executed_at.replace(tzinfo=UTC) == now
        assert db.get(DedupeKey, f"{plugin.name}:comment:0") is None
        assert guard.check(plugin, Action(agent=plugin.name, kind="comment", payload={"target": "0"})).allowed


async def test_throttle_pauses_alerts_and_stops_run(plugin, settings, now, monkeypatch):
    first, second = queue(plugin, now, "comment", "comment")
    events = []
    pushes = []
    calls = []

    async def execute(action):
        calls.append(action.id)
        raise ThrottledError("429")

    async def push(title, body, url="/"):
        pushes.append((title, body, url))

    monkeypatch.setattr(plugin, "execute_action", execute)
    notifier = SimpleNamespace(publish=lambda event, data: events.append((event, data)), push=push)
    monkeypatch.setitem(sys.modules, "hub.core.notify", SimpleNamespace(notifier=notifier))

    executor = Executor(Guard(now=lambda: now), None, dry_run=False)
    assert await executor.run_queue(plugin) == {"done": 0, "skipped": 0, "failed": 1}
    await asyncio.sleep(0)
    assert calls == [first]
    with session() as db:
        assert db.get(Action, first).status == ActionStatus.failed
        assert db.get(Action, first).error == "429"
        assert db.get(Action, second).status == ActionStatus.queued
        assert db.get(AgentSetting, plugin.name).paused
    assert [event for event, _ in events] == ["alert", "action"]
    assert events[1][1]["status"] == "failed"
    assert pushes == [("fake paused", "429", "/")]


async def test_gaps_only_between_attempts_and_execution_continues_after_errors(plugin, settings, now):
    plugin.limits["comment"] = RateLimit(per_day=10, min_gap_s=5, max_gap_s=5)
    skipped_first, first, skipped_middle, second, skipped_last = queue(
        plugin, now, "unknown", "comment", "unknown", "comment", "unknown"
    )
    timeline = []
    events = []

    async def execute(action):
        timeline.append(("execute", action.id))
        with session() as db:
            assert db.get(Action, action.id).status == ActionStatus.running
        if action.id == first:
            raise ValueError("something failed")
        return {"sent": True}

    async def sleep(delay):
        timeline.append(("sleep", delay))

    plugin.execute_action = execute
    notifier = SimpleNamespace(publish=lambda event, data: events.append((event, data["id"])))
    guard = Guard(now=lambda: now)
    executor = Executor(guard, notifier, dry_run=False, sleep=sleep)
    assert await executor.run_queue(plugin) == {"done": 1, "skipped": 3, "failed": 1}
    assert timeline == [("execute", first), ("sleep", 5), ("execute", second)]
    assert events == [("action", action_id) for action_id in (
        skipped_first, first, skipped_middle, second, skipped_last
    )]
    assert guard.counters(plugin)["comment"]["today"] == 1
    with session() as db:
        assert db.get(Action, first).error == "something failed"
        assert db.get(Action, second).result == {"sent": True}
        assert db.get(DedupeKey, f"{plugin.name}:comment:1") is None
        assert db.get(DedupeKey, f"{plugin.name}:comment:3") is not None


async def test_only_approved_items_execute(plugin, settings, now):
    guard = Guard(now=lambda: now)
    executor = Executor(guard, None, dry_run=False)
    dry_executor = Executor(guard, None, dry_run=True)
    pending = Approval(agent=plugin.name, kind="post")
    approved = Approval(agent=plugin.name, kind="post", status=ApprovalStatus.approved)
    with session() as db:
        db.add_all([pending, approved])
        db.commit()
        db.refresh(pending)
        db.refresh(approved)

    assert (await executor.run_approval(plugin, pending)).status == ApprovalStatus.pending
    dry = await dry_executor.run_approval(plugin, approved)
    assert dry.status == ApprovalStatus.approved
    assert dry.result == {"dry_run": True}
    assert plugin.approvals == []
    executed = await executor.run_approval(plugin, approved)
    assert executed.status == ApprovalStatus.executed
    assert executed.result == {"published": approved.id}
    assert (await executor.run_approval(plugin, approved)).status == ApprovalStatus.executed
    assert plugin.approvals == [approved.id]

    async def fail(approval):
        raise ValueError("publish failed")

    plugin.execute_approval = fail
    failed = await executor.run_approval(
        plugin, Approval(agent=plugin.name, kind="post", status=ApprovalStatus.approved)
    )
    assert failed.status == ApprovalStatus.failed
    assert failed.result == {"error": "publish failed"}
