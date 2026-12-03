"""Rate limits, deduplication, and emergency stops for queued actions."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime, func
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session

from hub.config import get_settings
from hub.core.db import Action, ActionStatus, AgentSetting, DedupeKey, select, session, utcnow
from hub.core.plugin import Plugin, RateLimit

logger = logging.getLogger(__name__)


@dataclass
class Verdict:
    allowed: bool
    reason: str = ""
    wait_s: float = 0.0


def _utc_midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tz).astimezone(UTC)


class Guard:
    def __init__(self, now: Callable[[], datetime] = utcnow, rng: random.Random | None = None):
        self.now = now
        self._rng = rng if rng is not None else random.Random()
        self.kill_switch = False
        self._push_tasks: set[asyncio.Task[None]] = set()

    def check(self, plugin: Plugin, action: Action) -> Verdict:
        if self.kill_switch:
            return Verdict(False, "Global kill switch is tripped")
        with session() as db:
            setting = db.get(AgentSetting, plugin.name)
            if setting is not None and setting.paused:
                return Verdict(False, "Agent is paused")

            limits = plugin.rate_limits()
            if action.kind not in limits:
                return Verdict(False, f"No rate limit for action kind {action.kind!r}")
            counter = self._counters(db, plugin.name, {action.kind: limits[action.kind]})[action.kind]
            if counter["today"] >= counter["cap_today"]:
                return Verdict(False, "Daily cap reached")
            if counter["cap_week"] is not None and counter["week"] >= counter["cap_week"]:
                return Verdict(False, "Weekly cap reached")

            key = plugin.dedupe_key(action)
            if key is not None and db.get(DedupeKey, key) is not None:
                return Verdict(False, "Duplicate action")
        return Verdict(True)

    def next_gap_s(self, plugin: Plugin, kind: str) -> float:
        limit = plugin.rate_limits()[kind]
        return self._rng.uniform(limit.min_gap_s, limit.max_gap_s)

    def record_done(self, plugin: Plugin, action: Action) -> None:
        key = plugin.dedupe_key(action)
        if key is not None:
            with session() as db:
                db.execute(
                    insert(DedupeKey)
                    .values(key=key, created_at=self.now())
                    .on_conflict_do_nothing(index_elements=["key"])
                )
                db.commit()

    def trip(self, agent: str, reason: str) -> None:
        with session() as db:
            setting = db.get(AgentSetting, agent) or AgentSetting(agent=agent)
            setting.paused = True
            setting.updated_at = self.now()
            db.add(setting)
            db.commit()

        try:
            from hub.core.notify import notifier
        except (ImportError, AttributeError):
            return

        try:
            notifier.publish("alert", {"agent": agent, "reason": reason})
        except (ImportError, AttributeError):
            pass
        except Exception:
            logger.exception("Could not publish pause alert for %s", agent)

        async def push() -> None:
            try:
                await notifier.push(f"{agent} paused", reason, url="/")
            except (ImportError, AttributeError):
                pass
            except Exception:
                logger.exception("Could not push pause alert for %s", agent)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(push())
        else:
            task = loop.create_task(push())
            self._push_tasks.add(task)
            task.add_done_callback(self._push_tasks.discard)

    def counters(self, plugin: Plugin) -> dict[str, dict]:
        with session() as db:
            return self._counters(db, plugin.name, plugin.rate_limits())

    def _counters(self, db: Session, agent: str, limits: dict[str, RateLimit]) -> dict[str, dict]:
        tz = ZoneInfo(get_settings().timezone)
        today = self.now().astimezone(tz).date()
        monday = today - timedelta(days=today.weekday())
        today_start = _utc_midnight(today, tz)
        today_end = _utc_midnight(today + timedelta(days=1), tz)
        week_start = _utc_midnight(monday, tz)
        week_end = _utc_midnight(monday + timedelta(days=7), tz)

        done = (Action.agent == agent, Action.status == ActionStatus.done)
        completed = func.coalesce(Action.executed_at, Action.created_at, type_=DateTime())
        first = db.exec(select(func.min(completed, type_=completed.type)).where(*done)).one()
        day_index = 0
        if first is not None:
            first_local_day = first.replace(tzinfo=UTC).astimezone(tz).date()
            day_index = max(0, (today - first_local_day).days)

        counts = {}
        for kind, limit in limits.items():
            count = select(func.count()).select_from(Action).where(*done, Action.kind == kind)
            cap = limit.per_day
            if limit.ramp_days > 0 and limit.start_per_day is not None:
                start = min(limit.start_per_day, limit.per_day)
                step = min(day_index, limit.ramp_days)
                cap = start + (limit.per_day - start) * step // limit.ramp_days
            elif limit.ramp_days > 0:
                cap = max(1, cap * min(day_index + 1, limit.ramp_days) // limit.ramp_days)
            counts[kind] = {
                "today": db.exec(count.where(completed >= today_start, completed < today_end)).one(),
                "cap_today": cap,
                "week": db.exec(count.where(completed >= week_start, completed < week_end)).one(),
                "cap_week": limit.per_week,
            }
        return counts
