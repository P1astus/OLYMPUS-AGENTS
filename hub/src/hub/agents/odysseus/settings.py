"""Odysseus settings stored in the hub's per-agent settings table."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from sqlmodel import Session

from hub.core.db import AgentSetting, session

from .constitution import MAX_SCOUT_SESSIONS_PER_DAY

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ClockTime = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class OdysseusSettings(BaseModel):
    night_time: ClockTime = "02:00"
    scout_times: list[ClockTime] = Field(
        # Owner: one session every 5 hours (night run at 02:00, then these).
        default_factory=lambda: ["07:00", "12:00", "17:00", "22:00"],
        max_length=MAX_SCOUT_SESSIONS_PER_DAY - 1,
    )
    review_day: Weekday = "sun"
    # Owner: Odysseus must leave the ChatGPT plan for the owner; it pauses well before other agents.
    yield_5h_percent: int = Field(default=50, ge=10, le=90)
    yield_weekly_percent: int = Field(default=70, ge=10, le=95)
    # Owner: the scheduled 02:00 deep run may go further while the owner sleeps.
    night_yield_5h_percent: int = Field(default=90, ge=10, le=95)
    night_yield_weekly_percent: int = Field(default=90, ge=10, le=95)
    owner_profile: NonBlank = Field(
        default="a student who builds AI agents",
        description="Background Odysseus can use when researching ideas and writing outreach drafts.",
    )
    markets: list[NonBlank] = Field(default=["Netherlands", "Poland"], min_length=1)
    our_capabilities: list[NonBlank] = Field(default=[
        "Market briefing",
        "School and deadline assistant",
        "Deal finder",
        "LinkedIn post drafting",
        "Inbox and booking assistant idea",
    ], min_length=1)
    max_sources_per_night: int = Field(default=40, ge=1)

    @model_validator(mode="after")
    def distinct_sessions(self) -> "OdysseusSettings":
        if self.night_time in self.scout_times and "scout_times" not in self.model_fields_set:
            self.scout_times = [time for time in self.scout_times if time != self.night_time]
        if self.night_time in self.scout_times or len(set(self.scout_times)) != len(self.scout_times):
            raise ValueError("night_time and scout_times must be distinct")
        return self


def load_settings(db: Session | None = None) -> OdysseusSettings:
    if db is None:
        with session() as db:
            return load_settings(db)
    row = db.get(AgentSetting, "odysseus")
    return OdysseusSettings.model_validate(row.data) if row else OdysseusSettings()
