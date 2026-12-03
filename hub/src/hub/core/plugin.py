"""The interface every agent plug-in implements, plus the registry.

A plug-in owns its domain logic (LLM agents, external APIs). The hub core owns
storage, approvals, guard rails, scheduling, notifications and the app.

Lifecycle
- startup(): open long-lived resources (e.g. the LinkedIn MCP server).
- shutdown(): close them.
- chat(message): stream response and progress events to the Chat tab.
- scheduled_jobs(): jobs the random scheduler runs a few times a day.
- execute_action(action): run one queued write (called by the core executor
  AFTER the guard allowed it). Return a result dict; raise on failure.
- execute_approval(approval): run an approved item (e.g. publish a post).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel
from sqlmodel import Session

from hub.config import get_settings
from hub.core.db import Action, Approval


chat_data_dir: ContextVar[Path | None] = ContextVar("chat_data_dir", default=None)


def sdk_chat_session(agent: str, data_dir: Path | None = None):
    from agents import SQLiteSession

    directory = data_dir or chat_data_dir.get() or get_settings().data_dir
    return SQLiteSession(f"chat-{agent}", str(directory / "chat.db"))


@dataclass(frozen=True)
class RateLimit:
    """Caps for one action kind. Enforced by hub.core.guard in code."""

    per_day: int
    per_week: int | None = None
    min_gap_s: int = 45  # random gap between two actions of any kind
    max_gap_s: int = 300
    # warm-up: day N after first activity gets per_day * min(1, (N+1)/ramp_days)
    ramp_days: int = 0
    # with start_per_day set, the ramp climbs linearly from start_per_day on
    # day 0 to per_day on day ramp_days (instead of starting near zero)
    start_per_day: int | None = None


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    run: Callable[[], Awaitable[None]]
    sessions_per_day: tuple[int, int] = (2, 4)  # random inclusive range
    weekday_weight: float = 1.0  # multiply sessions on weekdays
    weekend_weight: float = 0.6
    skip_day_probability: float = 1 / 7
    at_times: list[str] | None = None  # HH:MM in Europe/Amsterdam
    days: str = "daily"


class Plugin(ABC):
    name: ClassVar[str]
    title: ClassVar[str]
    job: ClassVar[str] = ""
    tagline: ClassVar[str] = ""
    settings_schema: ClassVar[type[BaseModel]]
    record_only_approvals: ClassVar[frozenset[str]] = frozenset()

    async def validate_settings(self, settings: BaseModel) -> None:
        """Validate settings that need external data before saving."""
        pass

    async def startup(self) -> None:  # noqa: B027
        pass

    async def shutdown(self) -> None:  # noqa: B027
        pass

    @abstractmethod
    def rate_limits(self) -> dict[str, RateLimit]:
        """kind -> RateLimit. Kinds with no entry are refused by the guard."""

    def chat_agent(self) -> Any:
        """Return an Agents SDK agent when using the default chat implementation."""
        raise NotImplementedError

    async def chat(self, message: str) -> AsyncIterator[tuple[str, dict]]:
        from agents import Runner
        from openai.types.responses import ResponseTextDeltaEvent

        chat_session = sdk_chat_session(self.name)
        try:
            result = Runner.run_streamed(self.chat_agent(), message, session=chat_session)
            parts = []
            async for event in result.stream_events():
                if getattr(event, "type", "") == "raw_response_event" and isinstance(
                    event.data, ResponseTextDeltaEvent
                ):
                    parts.append(event.data.delta)
                    yield "delta", {"text": event.data.delta}
            text = "".join(parts)
            if not text and result.final_output is not None:
                text = str(result.final_output)
            yield "done", {"text": text}
        finally:
            with suppress(Exception):
                chat_session.close()

    @abstractmethod
    def scheduled_jobs(self) -> list[ScheduledJob]: ...

    @abstractmethod
    async def execute_action(self, action: Action) -> dict[str, Any]: ...

    @abstractmethod
    async def execute_approval(self, approval: Approval) -> dict[str, Any]: ...

    def record_approval_rejection(self, db: Session, approval: Approval, reason: str | None = None) -> None:
        """Record plug-in data in the same transaction as an owner rejection."""

    async def revise_approval(self, approval: Approval, instruction: str) -> dict[str, Any]:
        """Return a new payload for a pending approval, rewritten per instruction."""
        raise NotImplementedError

    def dedupe_key(self, action: Action) -> str | None:
        """Key that must never repeat (e.g. one comment per post)."""
        return None

    async def status(self) -> dict[str, Any]:
        """Extra plug-in status for the app (e.g. LinkedIn token expiry)."""
        return {}


@dataclass
class Registry:
    plugins: dict[str, Plugin] = field(default_factory=dict)

    def register(self, plugin: Plugin) -> None:
        self.plugins[plugin.name] = plugin

    def get(self, name: str) -> Plugin:
        return self.plugins[name]

    def all(self) -> list[Plugin]:
        return list(self.plugins.values())


registry = Registry()
