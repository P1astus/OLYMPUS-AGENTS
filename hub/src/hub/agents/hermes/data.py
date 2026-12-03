"""Gather Hermes market data without a language model."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import TypedDict, TypeVar
from zoneinfo import ZoneInfo

import yfinance as yf

from .sec import edgar
from .settings import HermesSettings
from .universe import AI_BASKET, US_LARGE_CAPS

log = logging.getLogger(__name__)
_YAHOO_TIMEOUT = 5
_MARKET_TZ = ZoneInfo("America/New_York")
_FUTURES = {
    "NQ=F": "Nasdaq-100 futures",
    "ES=F": "S&P 500 futures",
    "YM=F": "Dow futures",
}
_EU = {"^STOXX50E": "EURO STOXX 50"}
T = TypeVar("T")


class QuoteSnapshot(TypedDict):
    as_of: str
    futures: list[dict]
    watchlist: list[dict]


class MarketSnapshot(QuoteSnapshot):
    big_movers: list[dict]
    ai_basket: list[dict]
    earnings: list[dict[str, str]]
    filings: list[dict[str, str]]


def _attempt(fetch: Callable[[], T], fallback: T) -> T:
    try:
        return fetch()
    except Exception:
        log.debug("Yahoo Finance data unavailable", exc_info=True)
        return fallback


def _number(value: object) -> float | None:
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _change(last: float | None, previous: float | None) -> float | None:
    if last is None or not previous:
        return None
    result = 100 * (last - previous) / previous
    return result if math.isfinite(result) else None


def _history(ticker):
    return ticker.history(period="5d", auto_adjust=False, timeout=_YAHOO_TIMEOUT)


def ticker_resolves(symbol: str) -> bool:
    ticker = _attempt(lambda: yf.Ticker(symbol), None)
    if ticker is None:
        return False
    if _attempt(lambda: _number(ticker.fast_info["lastPrice"]), None) is not None:
        return True
    return _attempt(lambda: not _history(ticker).empty, False)


def _history_closes(ticker) -> list[float]:
    return [float(value) for value in _history(ticker)["Close"].dropna() if math.isfinite(value)]


def _quote(symbol: str, ticker, name: str | None = None) -> dict:
    # Quote and calendar methods use yfinance's built-in HTTP timeouts.
    info = _attempt(lambda: ticker.get_info() or {}, {})
    last = _number(info.get("regularMarketPrice"))
    previous = _number(info.get("regularMarketPreviousClose", info.get("previousClose")))
    if last is None or previous is None:
        closes = _attempt(lambda: _history_closes(ticker), [])
        if last is None and closes:
            last = closes[-1]
            previous = closes[-2] if len(closes) >= 2 else None
        elif previous is None and len(closes) >= 2 and math.isclose(last, closes[-1], rel_tol=1e-7):
            previous = closes[-2]

    name = name or info.get("longName") or info.get("shortName")
    currency = info.get("currency")
    if last is not None and (name is None or currency is None):
        metadata = _attempt(lambda: ticker.get_history_metadata() or {}, {})
        name = name or metadata.get("longName") or metadata.get("shortName")
        currency = currency or metadata.get("currency")

    pre_market = _number(info.get("preMarketPrice"))
    pre_change = _number(info.get("preMarketChangePercent"))
    if pre_market is not None:
        reported_change = _number(info.get("preMarketChange"))
        if reported_change is not None:
            pre_change = _change(pre_market, pre_market - reported_change)
        elif pre_change is None and info.get("marketState") == "PRE":
            pre_change = _change(pre_market, last)
    row = {
        "ticker": symbol,
        "name": name,
        "last": last,
        "previous_close": previous,
        "change_pct": _change(last, previous),
        "currency": currency,
        "pre_market": pre_market,
        "post_market": _number(info.get("postMarketPrice")),
        "pre_market_change_pct": pre_change,
    }
    if last is None:
        row["error"] = "price unavailable"
    return row


def _earnings(symbol: str, ticker, today: date) -> list[dict[str, str]]:
    calendar = _attempt(lambda: ticker.get_calendar() or {}, {})
    dates = set()
    for value in calendar.get("Earnings Date") or []:
        day = value.date() if isinstance(value, datetime) else value
        if isinstance(day, date) and today <= day <= today + timedelta(days=7):
            dates.add(day.isoformat())
    return [{"ticker": symbol, "date": day} for day in sorted(dates)]


def _collect(settings: HermesSettings, full: bool, now: datetime) -> MarketSnapshot:
    futures = _FUTURES | (_EU if settings.include_eu else {})
    watchlist = set(settings.watchlist)
    universe = US_LARGE_CAPS if full else ()
    ai = AI_BASKET if full else ()
    symbols = list(dict.fromkeys([*futures, *settings.watchlist, *universe, *ai]))
    today = now.astimezone(_MARKET_TZ).date()

    def collect_one(symbol: str) -> tuple[dict, list[dict[str, str]]]:
        ticker = _attempt(lambda: yf.Ticker(symbol), None)
        row = _quote(symbol, ticker, futures.get(symbol))
        earnings = _earnings(symbol, ticker, today) if full and symbol in watchlist else []
        return row, earnings

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = dict(zip(symbols, workers.map(collect_one, symbols), strict=True))

    def magnitude(row: dict) -> float:
        changes = (row["change_pct"], row["pre_market_change_pct"])
        return max((abs(change) for change in changes if change is not None), default=-1.0)

    movers = [
        results[symbol][0]
        for symbol in universe
        if magnitude(results[symbol][0]) >= settings.big_move_threshold_pct
    ]
    movers.sort(key=magnitude, reverse=True)
    for row, _ in results.values():
        for field in ("change_pct", "pre_market_change_pct"):
            if row[field] is not None:
                row[field] = round(row[field], 2)
    return {
        "as_of": now.astimezone(UTC).isoformat(),
        "futures": [results[symbol][0] for symbol in futures],
        "watchlist": [results[symbol][0] for symbol in settings.watchlist],
        "big_movers": movers,
        "ai_basket": sorted((results[symbol][0] for symbol in ai), key=magnitude, reverse=True),
        "earnings": sorted(
            (item for symbol in settings.watchlist for item in results[symbol][1]),
            key=lambda item: item["date"],
        ),
        "filings": edgar.recent_filings(settings.watchlist, today) if full else [],
    }


def build_snapshot(settings: HermesSettings) -> MarketSnapshot:
    return _collect(settings, True, datetime.now(UTC))


def build_quotes(settings: HermesSettings) -> QuoteSnapshot:
    snapshot = _collect(settings, False, datetime.now(UTC))
    return {
        "as_of": snapshot["as_of"],
        "futures": snapshot["futures"],
        "watchlist": snapshot["watchlist"],
    }
