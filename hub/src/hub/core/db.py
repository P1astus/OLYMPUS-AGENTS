"""SQLite storage shared by every agent plug-in.

Tables
- Action: every write an agent wants to make (queued -> done/failed/skipped).
- Approval: things that need the owner's yes (e.g. a LinkedIn post draft).
- Brief: published agent briefings with structured data and sources.
- AgentSetting: per-agent JSON settings blob (validated by plug-in's schema).
- DedupeKey: "never do this twice" keys (e.g. linkedin:comment:<post_url>).
- PushSubscription: Web Push endpoints of the owner's devices.
- ScheduledRun: the random session times picked for upcoming days.
- CodexRun: per-invocation token and subscription usage.
- ChatMessage: the hub transcript for Codex chat.
- CodexChatThread: the resumable Codex thread for each agent.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy import Column, String
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import JSON
from sqlmodel import Field, Session, SQLModel, create_engine, select

from hub.config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ActionStatus(StrEnum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"
    skipped = "skipped"  # guard refused (cap, dedupe, quality) or dry run


class ApprovalStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    executed = "executed"
    failed = "failed"


class Action(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)  # plug-in name, e.g. "linkedin"
    kind: str = Field(index=True)  # e.g. "comment", "connect", "post"
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    reason: str = ""  # why the agent chose this (shown in Activity)
    status: ActionStatus = Field(default=ActionStatus.queued, index=True)
    result: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    error: str = ""
    created_at: datetime = Field(default_factory=utcnow, index=True)
    executed_at: datetime | None = None


class Approval(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)
    kind: str  # e.g. "post"
    title: str = ""
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: ApprovalStatus = Field(default=ApprovalStatus.pending, index=True)
    result: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    decided_at: datetime | None = None


BriefKind = Literal["daily", "weekly", "on_demand", "alert"]


class Brief(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)
    kind: BriefKind = Field(sa_type=String)
    title: str
    summary: str
    body: str
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    sources: list[dict[str, str]] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)
    read_at: datetime | None = None


class AgentSetting(SQLModel, table=True):
    agent: str = Field(primary_key=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    paused: bool = False
    updated_at: datetime = Field(default_factory=utcnow)


class DedupeKey(SQLModel, table=True):
    key: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)


class PushSubscription(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    endpoint: str = Field(unique=True)
    keys_json: str  # json of {"p256dh":..., "auth":...}
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def keys(self) -> dict[str, str]:
        return json.loads(self.keys_json)


class ScheduledRun(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)
    job: str  # job name from Plugin.scheduled_jobs()
    run_at: datetime = Field(index=True)  # UTC
    status: str = "planned"  # planned | running | done | failed | missed
    created_at: datetime = Field(default_factory=utcnow)


class CodexRun(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)
    label: str
    thread_id: str | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    primary_used_percent: float | None = None
    secondary_used_percent: float | None = None
    primary_resets_at: int | None = None
    secondary_resets_at: int | None = None
    plan_type: str | None = None
    ok: bool
    error: str = ""
    duration_s: float
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ChatMessage(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True)
    role: str
    text: str
    created_at: datetime = Field(default_factory=utcnow)


class CodexChatThread(SQLModel, table=True):
    agent: str = Field(primary_key=True)
    thread_id: str


_engine = None


def get_engine(url: str | None = None):
    # Register agent-owned tables before creating the SQLite schema.
    from hub.agents.odysseus.store import current_playbook, migrate_findings, migrate_ideas, seed_portfolio

    global _engine
    if url is not None:  # tests: pass "sqlite://" for in-memory
        # StaticPool: one shared connection, so an in-memory DB is visible
        # from every thread (TestClient, asyncio.to_thread).
        engine = create_engine(
            url, connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    elif _engine is None:
        path = get_settings().db_path
        engine = create_engine(
            f"sqlite:///{path}", connect_args={"check_same_thread": False}
        )
    else:
        return _engine
    with engine.begin() as connection:
        SQLModel.metadata.create_all(connection)
        migrate_findings(connection)
        migrate_ideas(connection)
        with Session(connection) as db:
            playbook = current_playbook(db)
            seed_portfolio(db, playbook.data.get("offers", []) if playbook else [])
            db.flush()
    _engine = engine
    return engine


def begin_immediate(db: Session) -> None:
    """Serialize a SQLite read-modify-write transaction before reading."""
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def session() -> Session:
    return Session(get_engine())


__all__ = [
    "Action",
    "ActionStatus",
    "AgentSetting",
    "Approval",
    "ApprovalStatus",
    "Brief",
    "BriefKind",
    "ChatMessage",
    "CodexChatThread",
    "CodexRun",
    "DedupeKey",
    "PushSubscription",
    "ScheduledRun",
    "begin_immediate",
    "get_engine",
    "select",
    "session",
    "utcnow",
]
