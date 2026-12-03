"""Structured search input and independently read fares."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, UTC
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

IATA = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z]{3}$")]
Category = Literal["flight", "electronics", "designer"]
Condition = Literal["new", "refurbished", "used", "any"]
DutyClass = Literal["electronics", "clothing", "footwear", "textile_footwear", "bags", "watches", "jewellery"]
Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Request(BaseModel):
    category: Category
    query: str = Field(min_length=1, max_length=250)
    origin_airports: list[IATA] = Field(max_length=12)
    destination: list[IATA] | None = Field(max_length=12)
    date_from: date | None
    date_to: date | None
    return_from: date | None
    return_to: date | None
    flexible_days: int = Field(ge=0, le=30)
    bags: Literal["none", "cabin", "checked"]
    budget_eur: Money | None
    size: str | None = Field(max_length=40)
    condition: Condition
    missing: str | None = Field(max_length=250)
    colour: str | None = Field(default=None, max_length=40)
    brand: str | None = Field(default=None, max_length=80)
    nonstop_only: bool = False


def poland_only(offer: dict) -> bool:
    return not offer.get("to_nl") and bool(offer.get("to_pl"))


def product_offer_groups(offers: list[dict]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for index, offer in enumerate(offers):
        group = "pl_only" if poland_only(offer) else offer["condition"]
        groups.setdefault(group, []).append(index)
    return groups


@dataclass(frozen=True)
class Layover:
    airport: str
    minutes: int


@dataclass(frozen=True)
class Fare:
    airline: str
    origin: str
    dest: str
    depart_at: datetime | date
    arrive_at: datetime | date | None
    flight_no: str | None
    price_eur: float | None
    currency: str
    raw_price: float
    booking_url: str
    read_at: datetime
    source: Literal["api", "google"]
    stops: int = 0
    layovers: tuple[Layover, ...] = ()
    total_duration_min: int | None = None
    carriers: tuple[str, ...] = ()


def fresh(read_at: datetime) -> bool:
    return timedelta(0) <= datetime.now(UTC) - read_at <= timedelta(minutes=15)


_CONTACT = re.compile(
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|(?<!\w)(?:\+\d[\d .()-]{7,}\d)(?!\w)", re.I,
)


def safe_text(text: str) -> str:
    return _CONTACT.sub("", text).strip()
