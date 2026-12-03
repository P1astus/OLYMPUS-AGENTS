"""LinkedIn integration for the hub scheduler, executor, and approvals."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlmodel import select

from hub.config import get_settings
from hub.core import codex_runner
from hub.core.db import Action, Approval, ApprovalStatus, DedupeKey, session, utcnow
from hub.core.plugin import Plugin, RateLimit, ScheduledJob

from . import codex
from .agents import chat_agent, create_post_approval, is_paused, revise_post
from .mcp import LinkedInMCP
from .settings import LinkedInSettings, load_settings

logger = logging.getLogger(__name__)


class LinkedInPlugin(Plugin):
    name = "linkedin"
    title = "LinkedIn"
    settings_schema = LinkedInSettings

    def __init__(self, mcp: LinkedInMCP | None = None) -> None:
        self.mcp = mcp if mcp is not None else LinkedInMCP()
        self._last_token_reminder = None
        self._draft_lock = asyncio.Lock()
        self._chat_lock = asyncio.Lock()

    async def startup(self) -> None:
        from hub.core.llm import configure

        if get_settings().llm_provider != "codex":
            configure()
        try:
            await self.mcp.start()
        except Exception:
            logger.exception("LinkedIn MCP failed to start")

    async def shutdown(self) -> None:
        await self.mcp.stop()

    def rate_limits(self) -> dict[str, RateLimit]:
        return {}

    def chat_agent(self):
        return chat_agent(self)

    async def chat(self, message: str) -> AsyncIterator[tuple[str, dict]]:
        if get_settings().llm_provider != "codex":
            async with aclosing(super().chat(message)) as events:
                async for event in events:
                    yield event
            return
        async with self._chat_lock, aclosing(codex.chat(self, message)) as events:
            async for event in events:
                yield event

    def scheduled_jobs(self) -> list[ScheduledJob]:
        return [
            ScheduledJob(
                name="draft_post", run=self._draft_post, sessions_per_day=(0, 1), weekend_weight=0.3
            ),
        ]

    async def _token_reminder(self) -> None:
        """Push once a day when the posting token has 10 days or fewer left."""
        from hub.core.notify import notifier

        status = await self.status()
        days_left = status.get("days_left")
        today = utcnow().date()
        if (
            status.get("connected")
            and days_left is not None
            and days_left <= 10
            and self._last_token_reminder != today
        ):
            self._last_token_reminder = today
            await notifier.push(
                "Reconnect LinkedIn soon",
                f"Posting access expires in {days_left} days. Reconnect in Settings.",
                "/settings",
            )

    async def _draft_post(self) -> None:
        from hub.core.notify import notifier

        async with self._draft_lock:
            if is_paused():
                return
            try:
                await self._token_reminder()
            except Exception:
                logger.exception("LinkedIn token reminder failed")
            limit = load_settings().posts_per_week
            if not limit or self._drafts_this_week() >= limit:
                return
            if get_settings().llm_provider == "codex" and self._yield_for_codex("draft_post"):
                return
            try:
                approval_id = await create_post_approval(
                    "Choose a timely topic from my configured topics and draft a LinkedIn post."
                )
            except codex_runner.CodexUsageLimitError:
                await self._codex_limit_reached("draft_post")
                return
            notifier.publish("approval", {"id": approval_id, "agent": self.name, "kind": "post"})
            await notifier.push(
                "New post draft to approve", "Review the LinkedIn draft in the Approvals tab.", "/approvals"
            )

    def _yield_for_codex(self, job: str) -> bool:
        from hub.core.notify import notifier

        yielding, reason = codex_runner.should_yield()
        if yielding:
            logger.info("LinkedIn %s yielded: %s", job, reason)
            notifier.publish("run", {
                "agent": self.name, "job": job, "state": "yielded", "reason": reason,
            })
        return yielding

    async def _codex_limit_reached(self, job: str) -> None:
        from hub.core.notify import notifier

        message = "Codex usage limit reached — LinkedIn session skipped"
        logger.info("%s (%s)", message, job)
        notifier.publish("alert", {"agent": self.name, "job": job, "message": message})
        # Prefer the exhausted window's reset, with a five-hour cooldown when
        # the CLI does not report a reset.
        now = utcnow()
        limits = codex_runner.latest_limits() or {}
        windows = [limits.get(name, {}) for name in ("primary", "secondary")]
        exhausted = [
            window["resets_at"] for window in windows
            if window.get("resets_at") and not window["stale"]
            and (window["used_percent"] or 0) >= 100
        ]
        active_primary_reset = windows[0].get("resets_at")
        reset = max(exhausted, default=active_primary_reset or 0)
        key = f"{self.name}:codex-usage-alert"
        if reset > now.timestamp():
            key += f":{reset}"
        with session() as db:
            previous = db.get(DedupeKey, key)
            if previous and (
                reset > now.timestamp() or previous.created_at.replace(tzinfo=UTC) > now - timedelta(hours=5)
            ):
                return
            if previous:
                previous.created_at = now
            else:
                db.add(DedupeKey(key=key, created_at=now))
            db.commit()
        await notifier.push("Codex usage limit reached", message, "/")

    def _drafts_this_week(self) -> int:
        zone = ZoneInfo(get_settings().timezone)
        today = utcnow().astimezone(zone).date()
        monday = today - timedelta(days=today.weekday())
        start = datetime.combine(monday, time.min, zone).astimezone(UTC)
        end = datetime.combine(monday + timedelta(days=7), time.min, zone).astimezone(UTC)
        with session() as db:
            return db.exec(
                select(func.count()).select_from(Approval).where(
                    Approval.agent == self.name,
                    Approval.kind == "post",
                    Approval.created_at >= start,
                    Approval.created_at < end,
                )
            ).one()

    async def execute_action(self, action: Action) -> dict:
        raise ValueError(f"Unsupported LinkedIn action kind: {action.kind}")

    async def execute_approval(self, approval: Approval) -> dict:
        if approval.kind == "chat_action":
            action = codex.ChatAction.model_validate({"topic_hint": "", "settings_json": "", **approval.payload})
            return await codex.apply_chat_action(action)
        if approval.kind != "post":
            raise ValueError(f"Unsupported LinkedIn approval kind: {approval.kind}")
        if approval.status != ApprovalStatus.approved:
            raise ValueError("LinkedIn post must be approved before publishing.")
        from hub.agents.linkedin.linkedin_api import LinkedInAPI

        text = approval.payload["text"].strip()
        tags = [
            f"#{tag.strip().lstrip('#')}"
            for tag in approval.payload.get("hashtags", [])
            if tag.strip().lstrip("#")
        ]
        if tags:
            text += "\n\n" + " ".join(tags)
        return await LinkedInAPI().publish(text)

    async def revise_approval(self, approval: Approval, instruction: str) -> dict:
        if approval.kind != "post":
            raise ValueError(f"Unsupported LinkedIn approval kind: {approval.kind}")
        return await revise_post(approval, instruction)

    async def status(self) -> dict:
        try:
            from hub.agents.linkedin.linkedin_api import LinkedInAPI
        except ImportError:
            oauth = {"connected": False, "expires_at": None, "days_left": None}
        else:
            oauth = LinkedInAPI().status()
        status = {"mcp_available": self.mcp.available, **oauth}
        settings = get_settings()
        if settings.llm_provider == "codex":
            status["llm"] = {
                "provider": "codex", "model": settings.codex_model,
                "usage": codex_runner.usage_summary(self.name),
            }
        return status
