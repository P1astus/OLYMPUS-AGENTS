"""Plan plug-in jobs in local time and dispatch due runs."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import update

from hub.config import Settings
from hub.core.db import AgentSetting, ScheduledRun, select, session, utcnow
from hub.core.plugin import Registry, ScheduledJob

logger = logging.getLogger(__name__)
_MIN_GAP = timedelta(minutes=40)
_TICK = timedelta(microseconds=1)
FIXED_JOB_TZ = ZoneInfo("Europe/Amsterdam")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_JITTER_S = 180


def _local_hour(day: date, hour: int, tz: ZoneInfo) -> datetime:
    return (datetime.combine(day, time.min) + timedelta(hours=hour)).replace(tzinfo=tz)


def _fixed_windows(job: ScheduledJob, day: date) -> list[tuple[datetime, datetime]]:
    weekday = day.weekday()
    days = {name.strip().lower() for name in job.days.split(",")}
    if not ("daily" in days or ("weekdays" in days and weekday < 5) or _WEEKDAYS[weekday] in days):
        return []
    times = sorted({time.fromisoformat(value) for value in job.at_times or []})
    start = _local_hour(day, 0, FIXED_JOB_TZ).astimezone(UTC)
    end = _local_hour(day + timedelta(days=1), 0, FIXED_JOB_TZ).astimezone(UTC)
    centers = sorted({datetime.combine(day, at, FIXED_JOB_TZ).astimezone(UTC) for at in times})
    jitter = timedelta(seconds=_JITTER_S)
    windows = []
    for index, center in enumerate(centers):
        lower = max(start, center - jitter)
        upper = min(end - timedelta(seconds=1), center + jitter)
        # Disjoint windows let persisted runs be matched to their original slot.
        if index:
            midpoint = centers[index - 1] + (center - centers[index - 1]) / 2
            lower = max(lower, midpoint + timedelta(seconds=1))
        if index + 1 < len(centers):
            midpoint = center + (centers[index + 1] - center) / 2
            upper = min(upper, midpoint)
        windows.append((lower, upper))
    return windows


def _jitter(lower: datetime, upper: datetime, rng: random.Random) -> datetime:
    return lower + timedelta(seconds=rng.randint(0, int((upper - lower).total_seconds())))


def plan_day(
    job: ScheduledJob, day: date, tz: ZoneInfo, start_hour: int, end_hour: int, rng: random.Random
) -> list[datetime]:
    if job.at_times is not None:
        return [_jitter(lower, upper, rng) for lower, upper in _fixed_windows(job, day)]
    if rng.random() < job.skip_day_probability:
        return []
    weight = job.weekday_weight if day.weekday() < 5 else job.weekend_weight
    count = max(1, round(rng.randint(*job.sessions_per_day) * weight))
    start = _local_hour(day, start_hour, tz).astimezone(UTC)
    end = _local_hour(day, end_hour, tz).astimezone(UTC)
    if end <= start:
        return []
    count = min(count, 1 + (end - start - _TICK) // _MIN_GAP)

    # Sampling in the compressed window gives the same distribution as
    # resampling full schedules until every pair meets the minimum gap.
    width = (end - start - (count - 1) * _MIN_GAP) // _TICK
    offsets = sorted(rng.sample(range(width + count - 1), count))
    return [
        start + (offset - index) * _TICK + index * _MIN_GAP
        for index, offset in enumerate(offsets)
    ]


class Scheduler:
    def __init__(
        self,
        registry: Registry,
        settings: Settings,
        rng: random.Random | None = None,
        now: Callable[[], datetime] = utcnow,
    ):
        self._registry = registry
        self._settings = settings
        self._tz = ZoneInfo(settings.timezone)
        self._rng = rng if rng is not None else random.Random()
        self._now = now
        self._empty_plans: set[tuple[str, str, date]] = set()

    def _ensure_fixed(self, agent: str, job: ScheduledJob, now: datetime) -> None:
        today = now.astimezone(FIXED_JOB_TZ).date()
        # Plan through the next eligible day so the next run is visible on weekends.
        days = [today + timedelta(days=offset) for offset in range(8)]
        windows = _fixed_windows(job, today)
        for day in days[1:]:
            if upcoming := _fixed_windows(job, day):
                windows.extend(upcoming)
                break
        start = _local_hour(today, 0, FIXED_JOB_TZ).astimezone(UTC)
        end = _local_hour(days[-1] + timedelta(days=1), 0, FIXED_JOB_TZ).astimezone(UTC)
        with session() as db:
            runs = db.exec(select(ScheduledRun).where(
                ScheduledRun.agent == agent, ScheduledRun.job == job.name,
                ScheduledRun.run_at >= start, ScheduledRun.run_at < end,
            )).all()
            existing = set()
            for run in runs:
                at = run.run_at.replace(tzinfo=UTC)
                slot = next((lower for lower, upper in windows if lower <= at <= upper), None)
                if slot is not None:
                    existing.add(slot)
                elif run.status == "planned":
                    db.delete(run)
            for lower, upper in windows:
                if lower not in existing and upper > now:
                    at = _jitter(lower, upper, self._rng)
                    if at > now:
                        db.add(ScheduledRun(agent=agent, job=job.name, run_at=at))
            if db.new or db.deleted:
                db.commit()

    def ensure_planned(self) -> None:
        now = self._now().astimezone(UTC)
        today = now.astimezone(self._tz).date()
        tomorrow = today + timedelta(days=1)
        self._empty_plans = {key for key in self._empty_plans if key[2] >= today}
        for plugin in self._registry.all():
            for job in plugin.scheduled_jobs():
                if job.at_times is not None:
                    self._ensure_fixed(plugin.name, job, now)
                    continue
                for day in (today, tomorrow):
                    key = (plugin.name, job.name, day)
                    if key in self._empty_plans:
                        continue
                    start = _local_hour(day, 0, self._tz).astimezone(UTC)
                    end = _local_hour(day + timedelta(days=1), 0, self._tz).astimezone(UTC)
                    with session() as db:
                        existing = db.exec(
                            select(ScheduledRun.id)
                            .where(
                                ScheduledRun.agent == plugin.name,
                                ScheduledRun.job == job.name,
                                ScheduledRun.run_at >= start,
                                ScheduledRun.run_at < end,
                            )
                            .limit(1)
                        ).first()
                        if existing is not None:
                            continue
                        times = plan_day(
                            job, day, self._tz, self._settings.active_start_hour,
                            self._settings.active_end_hour, self._rng,
                        )
                        runs = [
                            ScheduledRun(agent=plugin.name, job=job.name, run_at=run_at)
                            for run_at in times if run_at > now
                        ]
                        if runs:
                            db.add_all(runs)
                            db.commit()
                        else:
                            self._empty_plans.add(key)

    async def tick(self) -> None:
        with session() as db:
            due = db.exec(
                select(ScheduledRun)
                .where(ScheduledRun.status == "planned", ScheduledRun.run_at <= self._now())
                .order_by(ScheduledRun.run_at, ScheduledRun.id)
            ).all()

        for run in due:
            try:
                now = self._now().astimezone(UTC)
                with session() as db:
                    setting = db.get(AgentSetting, run.agent)
                    status = "running"
                    if setting is not None and setting.paused:
                        status = "skipped"
                    elif now - run.run_at.replace(tzinfo=UTC) > timedelta(hours=2):
                        status = "missed"
                    claimed = db.execute(
                        update(ScheduledRun)
                        .where(ScheduledRun.id == run.id, ScheduledRun.status == "planned")
                        .values(status=status)
                    ).rowcount
                    db.commit()
                if claimed and status == "running":
                    await self._run_job(run)
            except Exception:
                logger.exception("Could not process scheduled run %s for %s", run.id, run.agent)

    async def _run_job(self, run: ScheduledRun) -> None:
        try:
            plugin = self._registry.get(run.agent)
            job = next(job for job in plugin.scheduled_jobs() if job.name == run.job)
            await job.run()
        except asyncio.CancelledError:
            run.status = "failed"
            raise
        except Exception:
            run.status = "failed"
            logger.exception("Scheduled job %s failed for %s", run.job, run.agent)
        else:
            run.status = "done"
        finally:
            with session() as db:
                db.merge(run)
                db.commit()

    async def run_forever(self, interval_s: float = 60) -> None:
        while True:
            try:
                self.ensure_planned()
            except Exception:
                logger.exception("Could not plan scheduled runs")
            try:
                await self.tick()
            except Exception:
                logger.exception("Could not check for due runs")
            now = self._now().astimezone(UTC)
            tomorrow = now.astimezone(self._tz).date() + timedelta(days=1)
            midnight = _local_hour(tomorrow, 0, self._tz).astimezone(UTC)
            await asyncio.sleep(min(interval_s, (midnight - now).total_seconds()))

    def upcoming(self, agent: str | None = None, limit: int = 10) -> list[ScheduledRun]:
        with session() as db:
            query = select(ScheduledRun).where(
                ScheduledRun.status == "planned", ScheduledRun.run_at >= self._now()
            )
            if agent is not None:
                query = query.where(ScheduledRun.agent == agent)
            return list(db.exec(query.order_by(ScheduledRun.run_at, ScheduledRun.id).limit(max(0, limit))))
