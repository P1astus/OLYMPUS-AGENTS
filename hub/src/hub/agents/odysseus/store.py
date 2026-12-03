"""Versioned playbooks and sourced research in the hub database."""

from datetime import datetime
from typing import Any, Literal

from pydantic import FiniteFloat
from sqlalchemy import CheckConstraint, Column, String, UniqueConstraint, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.types import JSON
from sqlmodel import Field, Session, SQLModel, select

from hub.core.db import utcnow

from . import constitution
from .settings import load_settings

FindingKind = Literal["pain_point", "competitor", "pricing", "regulation", "sector", "demand", "channel", "other"]
Confidence = Literal["reported", "likely"]
ResearchMode = Literal["normal", "deep"]
RunTrigger = Literal["manual", "schedule"]
RunResult = Literal["done", "paused", "failed"]

SEED_QUESTIONS = (
    "Which small-business sectors in the target markets lose the most time to enquiries, booking, or admin?",
    "Which AI-agent or chatbot offers exist in those markets, and what prices do competitors publish?",
    "What rules govern B2B cold outreach by email or LinkedIn in the target markets?",
    "Which channels do small businesses in the target markets use to buy AI tools and related services?",
)
MAX_OPEN_QUESTIONS = 15
WEBSITE_TITLE = "Websites for local businesses without one"
WEBSITE_QUESTIONS = (
    ("demand", "Which sectors in the target markets most often lack a website despite local demand?"),
    ("pricing", "What do local web designers in the target markets charge?"),
    ("other", "How can we verify that a local business has no working website?"),
    ("pricing", "Which free website hosting options are available to clients?"),
    ("channel", "What should a short demo-first email say to a local business?"),
)


def run_stats() -> dict[str, int | float]:
    return dict.fromkeys((
        "passes", "sources_read", "sources_kept", "primary_sources", "companies_deep_dived",
        "ideas_challenged", "ideas_dropped_by_critic", "cards_created", "minutes",
    ), 0)


class OdysseusRun(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("mode IN ('normal', 'deep')"),
        CheckConstraint("trigger IN ('manual', 'schedule')"),
        CheckConstraint("status IN ('running', 'done', 'paused', 'failed')"),
    )

    id: int | None = Field(default=None, primary_key=True)
    mode: ResearchMode = Field(sa_type=String)
    trigger: RunTrigger = Field(sa_type=String)
    status: str = Field(default="running", index=True)
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    current_step: str | None = None
    steps: list[dict[str, str]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    stats: dict[str, int | float] = Field(default_factory=run_stats, sa_column=Column(JSON, nullable=False))
    note: str | None = None


class OdysseusBuild(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("status IN ('building', 'waiting_for_you', 'merged', 'rejected', 'failed')"),
    )

    build_id: str = Field(primary_key=True)
    title: str
    status: str = Field(default="building", index=True)
    night: str = Field(index=True)
    branch: str
    base_commit: str | None = None
    candidate_commit: str | None = None
    reason: str | None = None
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    approval_id: int | None = Field(default=None, unique=True)
    commit: str | None = None


class OdysseusFinding(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("source_url", "claim"),)

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    market: str
    topic: str
    kind: FindingKind = Field(sa_type=String)
    claim: str
    source_title: str
    source_url: str = Field(index=True)
    confidence: Confidence = Field(sa_type=String)
    idea_id: int | None = None
    question_category: str | None = None


class OdysseusPlaybook(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    version: int = Field(unique=True)
    created_at: datetime = Field(default_factory=utcnow)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


IdeaKind = Literal["service", "product", "resale", "content", "other", "website"]


class OdysseusIdea(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    kind: IdeaKind = Field(sa_type=String)
    markets: list[str] = Field(sa_column=Column(JSON, nullable=False))
    description: str
    stage: str = Field(default="proposed", index=True)
    score: float = 0
    evidence: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    tests: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    est_cost_eur: float = 0
    est_monthly_revenue_eur_range: list[float] | None = Field(default=None, sa_column=Column(JSON))
    est_owner_hours_per_month: float | None = None
    est_monthly_cost_eur: float | None = None
    needs_spend: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    kill_reason: str | None = None
    owner_decision: str | None = None


class OdysseusOpportunity(SQLModel, table=True):
    __table_args__ = (CheckConstraint("status IN ('pending', 'sent', 'declined', 'rejected')"),)

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    idea_id: int = Field(foreign_key="odysseusidea.id")
    business: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    payload: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    status: str = Field(default="pending", index=True)
    sent_at: datetime | None = None
    approval_id: int | None = Field(default=None, foreign_key="approval.id", unique=True)


class OdysseusMoney(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("kind IN ('income', 'cost')"),
        CheckConstraint("amount_eur > 0 AND amount_eur <= 1.7976931348623157e308"),
        CheckConstraint("source = 'owner'"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    idea_id: int | None = Field(default=None, foreign_key="odysseusidea.id")
    kind: Literal["income", "cost"] = Field(sa_type=String)
    amount_eur: FiniteFloat = Field(gt=0)
    note: str = ""
    source: Literal["owner"] = Field(default="owner", sa_type=String)


class OdysseusMilestone(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("milestone IN (" + ", ".join(repr(key) for key in constitution.MONEY["milestones"]) + ")"),
        CheckConstraint("source = 'owner'"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    idea_id: int = Field(foreign_key="odysseusidea.id")
    milestone: str
    note: str = ""
    source: Literal["owner"] = Field(default="owner", sa_type=String)


class OdysseusExperience(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    kind: str = Field(index=True)
    context: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    action: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    outcome: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    score: float = 0


class OdysseusLesson(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    text: str
    scope: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    direction: str
    support: int = 0
    against: int = 0
    confidence: float = 0
    status: str = Field(default="pending", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    last_seen: datetime | None = None
    evidence_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    last_supported_night: int | None = None


class OdysseusExperiment(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    knob: str
    old: Any = Field(sa_column=Column(JSON))
    new: Any = Field(sa_column=Column(JSON, nullable=False))
    hypothesis: str
    expected_effect: str
    started_at: datetime = Field(default_factory=utcnow)
    ends_at: datetime
    baseline_score: float
    result_score: float | None = None
    status: str = Field(default="running", index=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


def migrate_findings(connection: Connection) -> None:
    """Add nullable learning metadata to databases created before the portfolio."""
    table = OdysseusFinding.__tablename__
    columns = {column["name"] for column in inspect(connection).get_columns(table)}
    if "idea_id" not in columns:
        connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN idea_id INTEGER")
    if "question_category" not in columns:
        connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN question_category VARCHAR")


def migrate_ideas(connection: Connection) -> None:
    table = OdysseusIdea.__tablename__
    columns = {column["name"] for column in inspect(connection).get_columns(table)}
    for name in ("est_owner_hours_per_month", "est_monthly_cost_eur"):
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} FLOAT")


def seed_portfolio(db: Session, offers: list[dict]) -> OdysseusIdea:
    markets = load_settings(db).markets
    seed = db.get(OdysseusIdea, 1)
    if seed is None:
        seed = OdysseusIdea(
            id=1, title="AI agents for small businesses",
            kind="service", markets=markets,
            description="Sell AI-agent services to small businesses.",
            stage="researching", evidence={"sub_offers": offers},
        )
        db.add(seed)
    elif seed.markets != markets:
        seed.markets = markets

    website = db.exec(select(OdysseusIdea).where(
        OdysseusIdea.kind == "website", OdysseusIdea.title == WEBSITE_TITLE,
    )).first()
    if website is None:
        db.add(OdysseusIdea(
            id=2 if db.get(OdysseusIdea, 2) is None else None,
            title=WEBSITE_TITLE, kind="website", markets=markets, stage="researching",
            description="Build simple websites for small local businesses with demand and no working site.",
            evidence={"source": "owner", "open_questions": [
                {"question": question, "question_category": category} for category, question in WEBSITE_QUESTIONS
            ]},
        ))
    elif website.markets != markets:
        website.markets = markets
    return seed


def current_playbook(db: Session) -> OdysseusPlaybook | None:
    return db.exec(select(OdysseusPlaybook).order_by(OdysseusPlaybook.version.desc()).limit(1)).first()


def save_version(db: Session, current: OdysseusPlaybook | None, data: dict) -> OdysseusPlaybook:
    row = OdysseusPlaybook(version=current.version + 1 if current else 1, data=data)
    db.add(row)
    seed = seed_portfolio(db, data.get("offers", []))
    if seed.evidence.get("sub_offers") != data.get("offers", []):
        seed.evidence = seed.evidence | {"sub_offers": data.get("offers", [])}
    return row


def load_playbook(db: Session) -> OdysseusPlaybook:
    current = current_playbook(db)
    if current is not None:
        seed_idea = db.get(OdysseusIdea, 1)
        if seed_idea is None or seed_idea.markets != load_settings(db).markets:
            seed_portfolio(db, current.data.get("offers", []))
            db.commit()
        return current
    seed = save_version(db, None, {
        "hypotheses": [],
        "learned": [],
        "open_questions": list(SEED_QUESTIONS),
        "chosen_offer": None,
        "offers": [],
        "notes": "",
        "strategy": {},
    })
    db.commit()
    return seed


def question_key(question: str) -> str:
    return " ".join(question.split()).casefold()


def merge_questions(*groups: list[str]) -> list[str]:
    questions: dict[str, str] = {}
    for group in groups:
        for question in group:
            question = " ".join(question.split())
            if question:
                questions.setdefault(question_key(question), question)
    return list(questions.values())[:MAX_OPEN_QUESTIONS]
