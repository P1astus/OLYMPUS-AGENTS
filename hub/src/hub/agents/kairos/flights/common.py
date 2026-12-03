"""Shared fare validation for the airline providers."""

from datetime import date, datetime
from urllib.parse import urlencode

from ..models import Fare


class FareResults(list[Fare]):
    """An empty result can carry a diagnostic without changing the search interface."""

    def __init__(self, fares=(), *, reason: str = "", url: str = "", no_route: bool = False):
        super().__init__(fares)
        self.reason = reason
        self.url = url  # airline's own search page, so the owner can check the price there
        self.no_route = no_route  # the airline doesn't fly this pair in the dates (not a failure)


def travel_time(value) -> datetime | date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError:
        return None


def day_of(value: datetime | date) -> date:
    return value.date() if isinstance(value, datetime) else value


def page_url(base: str, **params) -> str:
    return f"{base}?{urlencode(params)}"
