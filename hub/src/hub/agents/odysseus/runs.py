"""Persist Odysseus run updates and publish them to SSE subscribers."""

from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from hub.core import codex_runner
from hub.core.db import select, session, utcnow
from hub.core.notify import notifier

from .settings import OdysseusSettings
from .store import OdysseusRun, ResearchMode, RunResult, RunTrigger


def _elapsed(start: datetime, end: datetime) -> float:
    return round(max(0, (end - start.replace(tzinfo=UTC)).total_seconds()) / 60, 3)


def recover_interrupted_runs() -> None:
    with session() as db:
        rows = db.exec(select(OdysseusRun).where(OdysseusRun.status == "running")).all()
        now = utcnow()
        for row in rows:
            row.status = "failed"
            row.finished_at = now
            row.note = "The hub restarted before this run finished."
            # The last progress update already recorded the known running time.
        db.commit()


class RunPaused(Exception):
    """The owner’s Codex usage threshold was reached."""


class RunTracker:
    def __init__(self, mode: ResearchMode, trigger: RunTrigger, *, bus=notifier) -> None:
        self.started = monotonic()
        self.bus = bus
        self.mode = mode
        self.trigger = trigger
        with session() as db:
            row = OdysseusRun(mode=mode, trigger=trigger)
            db.add(row)
            db.commit()
            db.refresh(row)
            self.id = row.id
            self._publish(row, "started")

    def _publish(self, row: OdysseusRun, state: Literal["started", "progress", "finished"]) -> None:
        data = {
            "agent": "odysseus", "run_id": row.id, "mode": row.mode, "state": state,
            "step": row.current_step, "stats": row.stats,
        }
        if state == "finished":
            data["status"] = row.status
        self.bus.publish("run", data)

    def step(self, text: str, **counts: int) -> None:
        with session() as db:
            row = db.get(OdysseusRun, self.id)
            row.current_step = " ".join(text.split())
            row.steps = [*row.steps, {"at": utcnow().isoformat(), "text": row.current_step}]
            row.stats = {**row.stats, **{key: row.stats[key] + value for key, value in counts.items()},
                         "minutes": round((monotonic() - self.started) / 60, 3)}
            db.commit()
            self._publish(row, "progress")

    def finish(self, status: RunResult, note: str | None = None) -> None:
        with session() as db:
            row = db.get(OdysseusRun, self.id)
            row.finished_at = utcnow()
            row.status = status
            row.note = note
            row.stats = row.stats | {"minutes": _elapsed(row.started_at, row.finished_at)}
            db.commit()
            self._publish(row, "finished")

    async def check_usage(self, settings: OdysseusSettings) -> None:
        # Owner: the scheduled night deep run may use up to 90%; daytime and manual runs keep 50/70.
        night = self.mode == "deep" and self.trigger == "schedule"
        yielding, reason = await codex_runner.should_yield_fresh({
            "5h": settings.night_yield_5h_percent if night else settings.yield_5h_percent,
            "weekly": settings.night_yield_weekly_percent if night else settings.yield_weekly_percent,
        })
        if yielding:
            raise RunPaused(reason or "Codex usage threshold reached.")
