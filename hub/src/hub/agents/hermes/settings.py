"""Hermes settings stored in the hub's per-agent settings table."""

import re

from pydantic import BaseModel, Field, field_validator

from hub.core.db import AgentSetting, session

TICKER = r"\^?[A-Z0-9][A-Z0-9.=-]*"


class HermesSettings(BaseModel):
    watchlist: list[str] = Field(default_factory=list, max_length=60)
    big_move_threshold_pct: float = Field(default=5.0, ge=0, allow_inf_nan=False)
    brief_times: list[str] = Field(default_factory=lambda: ["08:00", "15:15"])
    include_eu: bool = True

    @field_validator("watchlist")
    @classmethod
    def normalize_tickers(cls, values: list[str]) -> list[str]:
        tickers = []
        for value in values:
            ticker = value.strip().upper()
            if not re.fullmatch(TICKER, ticker):
                raise ValueError(f"Invalid ticker {value!r}")
            tickers.append(ticker)
        return list(dict.fromkeys(tickers))

    @field_validator("brief_times")
    @classmethod
    def validate_times(cls, values: list[str]) -> list[str]:
        for value in values:
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
                raise ValueError(f"Invalid brief time {value!r}. Use HH:MM.")
        return sorted(set(values))


def load_settings() -> HermesSettings:
    with session() as db:
        row = db.get(AgentSetting, "hermes")
        return HermesSettings.model_validate(row.data) if row else HermesSettings()
