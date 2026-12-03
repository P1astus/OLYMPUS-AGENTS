"""Athena settings stored in the hub's per-agent settings table."""

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, field_validator, model_validator

from hub.core.db import AgentSetting, session

CLOCK_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"


class AthenaSettings(BaseModel):
    brief_time: str = "10:00"
    radar_time: str = "18:00"
    day_start: str = "08:30"
    day_end: str = "22:00"
    timetable_ics_url: str = ""
    hidden_courses: list[str] = []
    radar_topics: list[str] = ["university events", "case competitions", "hackathons"]
    radar_sources: list[Literal["devpost", "mlh"]] = ["devpost", "mlh"]
    radar_extra_urls: list[str] = []

    @field_validator("brief_time", "radar_time", "day_start", "day_end")
    @classmethod
    def validate_time(cls, value: str) -> str:
        if not re.fullmatch(CLOCK_TIME, value):
            raise ValueError("Use HH:MM.")
        return value

    @field_validator("radar_sources", mode="before")
    @classmethod
    def remove_retired_source(cls, value):
        if isinstance(value, list):
            return [source for source in value if source != "um_events"]
        return value

    @field_validator("radar_extra_urls")
    @classmethod
    def validate_urls(cls, values: list[str]) -> list[str]:
        urls = [value.strip() for value in values]
        for url in urls:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
                raise ValueError("Enter an http(s) URL.")
        return list(dict.fromkeys(urls))

    @model_validator(mode="after")
    def validate_window(self):
        if self.day_end <= self.day_start:
            raise ValueError("Day end must be after day start.")
        return self


def load_settings() -> AthenaSettings:
    with session() as db:
        row = db.get(AgentSetting, "athena")
        return AthenaSettings.model_validate(row.data) if row else AthenaSettings()
