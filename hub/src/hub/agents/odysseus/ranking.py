"""Success-first ranking and opportunity economics."""

from collections.abc import Callable, Iterable
from math import isclose
from typing import TypeVar

from .constitution import RANK_TIE_BAND

T = TypeVar("T")


def rank(items: Iterable[T], key: Callable[[T], tuple[float, float]]) -> list[T]:
    """Use the highest remaining chance as the anchor for each tie band."""
    ordered = sorted(((key(item), item) for item in items), key=lambda entry: entry[0][0], reverse=True)
    result = []
    start = 0
    while start < len(ordered):
        highest = ordered[start][0][0]
        end = start + 1
        while end < len(ordered):
            gap = highest - ordered[end][0][0]
            if gap > RANK_TIE_BAND and not isclose(gap, RANK_TIE_BAND, abs_tol=1e-12):
                break
            end += 1
        band = sorted(ordered[start:end], key=lambda entry: entry[0][1], reverse=True)
        result.extend(item for _, item in band)
        start = end
    return result


def year_one_value(earnings: dict) -> float:
    return (earnings.get("setup_fee_eur", 0) + 12 * earnings.get("monthly_eur", 0)
            + 12 * earnings.get("addon_monthly_eur", 0))


def card_key(earnings: dict) -> tuple[float, float]:
    hours = earnings.get("owner_hours_total") or 0
    return earnings.get("probability", 0), year_one_value(earnings) / hours if hours > 0 else 0
