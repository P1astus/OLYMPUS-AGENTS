"""Run queued agent actions through the guard and execute approved items."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from hub.core.db import Action, ActionStatus, Approval, ApprovalStatus, select, session
from hub.core.guard import Guard
from hub.core.plugin import Plugin

if TYPE_CHECKING:
    from hub.core.notify import Notifier

logger = logging.getLogger(__name__)


class ThrottledError(Exception):
    """A plug-in raises this when the platform refuses or restricts (429/999)."""


class ApprovalExecutionError(Exception):
    """A decision could not be applied and the approval can be retried."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code


class Executor:
    def __init__(self, guard: Guard, notifier: Notifier, dry_run: bool, sleep=asyncio.sleep):
        self.guard = guard
        self.notifier = notifier
        self.dry_run = dry_run
        self._sleep = sleep
        self._queue_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._approval_lock = asyncio.Lock()

    async def run_queue(self, plugin: Plugin, max_actions: int | None = None) -> dict:
        async with self._queue_locks[plugin.name]:
            summary = {"done": 0, "skipped": 0, "failed": 0}
            with session() as db:
                query = (
                    select(Action)
                    .where(Action.agent == plugin.name, Action.status == ActionStatus.queued)
                    .order_by(Action.created_at, Action.id)
                )
                if max_actions is not None:
                    query = query.limit(max(0, max_actions))
                actions = db.exec(query).all()

            attempted = False
            for action in actions:
                verdict = self.guard.check(plugin, action)
                if verdict.allowed and not self.dry_run and attempted:
                    await self._sleep(self.guard.next_gap_s(plugin, action.kind))
                    verdict = self.guard.check(plugin, action)

                throttled = False
                if not verdict.allowed:
                    action.status = ActionStatus.skipped
                    action.error = verdict.reason
                elif self.dry_run:
                    action.status = ActionStatus.skipped
                    action.result = {"dry_run": True}
                else:
                    action.status = ActionStatus.running
                    self._save_action(action)
                    attempted = True
                    try:
                        action.result = await plugin.execute_action(action)
                    except ThrottledError as exc:
                        action.status = ActionStatus.failed
                        action.error = str(exc)
                        throttled = True
                    except Exception as exc:
                        action.status = ActionStatus.failed
                        action.error = str(exc)
                    else:
                        action.status = ActionStatus.done

                action.executed_at = self.guard.now()
                self._save_action(action)
                if action.status == ActionStatus.done:
                    self.guard.record_done(plugin, action)
                if throttled:
                    self.guard.trip(plugin.name, action.error)
                summary[action.status.value] += 1
                self._publish_action(action)
                if throttled:
                    break
            return summary

    async def run_approval(self, plugin: Plugin, approval: Approval) -> Approval:
        if approval.status != ApprovalStatus.approved:
            return approval
        async with self._approval_lock:
            with session() as db:
                if approval.id is not None:
                    stored = db.get(Approval, approval.id)
                    if stored is not None:
                        approval = stored
                if approval.status != ApprovalStatus.approved:
                    return approval
                if self.dry_run and approval.kind not in plugin.record_only_approvals:
                    approval.result = {"dry_run": True}
                else:
                    try:
                        approval.result = await plugin.execute_approval(approval)
                    except ApprovalExecutionError as exc:
                        approval.status = ApprovalStatus.pending
                        approval.decided_at = None
                        approval.result = {"error": str(exc), "status_code": exc.status_code}
                    except Exception as exc:
                        approval.status = ApprovalStatus.failed
                        approval.result = {"error": str(exc)}
                    else:
                        approval.status = ApprovalStatus.executed
                db.add(approval)
                db.commit()
                db.refresh(approval)
                return approval

    @staticmethod
    def _save_action(action: Action) -> None:
        with session() as db:
            db.merge(action)
            db.commit()

    def _publish_action(self, action: Action) -> None:
        try:
            notifier = self.notifier
            if notifier is None:
                from hub.core.notify import notifier
            notifier.publish("action", action.model_dump(mode="json"))
        except (ImportError, AttributeError):
            pass
        except Exception:
            logger.exception("Could not publish action %s", action.id)
