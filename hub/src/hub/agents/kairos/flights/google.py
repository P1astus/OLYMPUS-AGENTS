"""Google Flights itineraries and the shared SerpApi search budget."""

import asyncio
import logging
import re
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from time import monotonic
from urllib.parse import quote

import httpx

from hub.config import Settings

from ..models import Fare, Layover
from .common import FareResults, travel_time

API = "https://serpapi.com"
ACCOUNT_TTL = 10 * 60
SEARCH_TTL = 30 * 60
RESERVE = 15
AIRPORT = re.compile(r"[A-Z]{3}")
Query = tuple[tuple[str, ...], tuple[str, ...], date]

_lock = asyncio.Lock()
_quota: dict[bytes, tuple[float, int]] = {}
_cache: dict[tuple[bytes, Query], tuple[float, tuple[Fare, ...]]] = {}
_private_request = ContextVar("serpapi_private_request", default=False)


def _safe_http_log(record: logging.LogRecord) -> bool:
    return not _private_request.get()


# The credential is a query parameter. Suppress request and wire logs only within
# these calls, leaving concurrent tasks and all other HTTP traffic unaffected.
for _logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_logger).addFilter(_safe_http_log)


def booking_url(origin: str, dest: str, day: date) -> str:
    query = quote(f"Flights to {dest} from {origin} on {day} one way")
    return f"https://www.google.com/travel/flights?q={query}"


def parse_fares(data: dict, read_at: datetime) -> list[Fare]:
    fares = {}
    for group in ("best_flights", "other_flights"):
        rows = data.get(group)
        for row in rows if isinstance(rows, list) else ():
            try:
                price, duration, legs = row["price"], row["total_duration"], row["flights"]
                if type(price) is not int or price <= 0 or type(duration) is not int or duration <= 0:
                    continue
                departure, arrival = legs[0]["departure_airport"], legs[-1]["arrival_airport"]
                origin, dest = departure["id"], arrival["id"]
                depart, arrive = travel_time(departure["time"]), travel_time(arrival["time"])
                if not (AIRPORT.fullmatch(origin) and AIRPORT.fullmatch(dest)
                        and isinstance(depart, datetime) and isinstance(arrive, datetime)):
                    continue
                carriers = tuple(dict.fromkeys(leg["airline"].strip() for leg in legs))
                if not all(carriers):
                    continue
                numbers = " / ".join(leg["flight_number"] for leg in legs if leg.get("flight_number"))
                layovers = tuple(
                    Layover(stop["id"], stop["duration"]) for stop in row.get("layovers", [])
                    if AIRPORT.fullmatch(stop["id"]) and type(stop["duration"]) is int and stop["duration"] >= 0
                )
            except (AttributeError, IndexError, KeyError, TypeError):
                continue
            flight = (origin, dest, depart, arrive, numbers, carriers)
            fare = Fare(
                " + ".join(carriers), origin, dest, depart, arrive, numbers or None, price, "EUR", price,
                booking_url(origin, dest, depart.date()), read_at, "google", len(legs) - 1, layovers, duration,
                carriers,
            )
            if flight not in fares or price < fares[flight].raw_price:
                fares[flight] = fare
    return list(fares.values())


def _account_id(settings: Settings) -> bytes:
    return sha256(settings.serpapi_key.encode()).digest()


def searches_left(settings: Settings) -> int | None:
    quota = _quota.get(_account_id(settings))
    return quota[1] if quota and quota[0] > monotonic() else None


async def _get(client: httpx.AsyncClient, path: str, params: dict) -> dict | FareResults:
    token = _private_request.set(True)
    try:
        async with asyncio.timeout(30):
            response = await client.get(f"{API}/{path}", params=params, follow_redirects=False)
        if not response.is_success:
            return FareResults(reason=f"Google Flights service returned HTTP {response.status_code}.")
        data = response.json()
        if not isinstance(data, dict) or "error" in data:
            return FareResults(reason="Google Flights service returned an error.")
        return data
    except (TimeoutError, httpx.TimeoutException):
        return FareResults(reason="Google Flights service timed out.")
    except (httpx.HTTPError, ValueError):
        return FareResults(reason="Google Flights service could not be reached or returned an invalid response.")
    finally:
        _private_request.reset(token)


async def _search(client: httpx.AsyncClient, query: Query, key: str) -> list[Fare] | FareResults:
    origins, dests, day = query
    data = await _get(client, "search.json", {
        "engine": "google_flights", "departure_id": ",".join(origins), "arrival_id": ",".join(dests),
        "outbound_date": day.isoformat(), "type": 2, "currency": "EUR", "hl": "en", "gl": "nl", "api_key": key,
    })
    if isinstance(data, FareResults):
        return data
    return [
        fare for fare in parse_fares(data, datetime.now(UTC))
        if fare.origin in origins and fare.dest in dests and fare.depart_at.date() == day
    ]


async def search_days(queries: list[Query], settings: Settings) -> dict[Query, list[Fare] | FareResults]:
    """Check the whole batch against the budget before spending any searches."""
    key = settings.serpapi_key
    if not key:
        return dict.fromkeys(queries, FareResults(reason="Google Flights is not configured."))
    account = _account_id(settings)
    async with _lock:
        now = monotonic()
        for entry in [entry for entry, (expires, _) in _cache.items() if expires <= now]:
            del _cache[entry]
        pending = [query for query in dict.fromkeys(queries) if (account, query) not in _cache]
        results = {
            query: [replace(fare, read_at=datetime.now(UTC)) for fare in _cache[account, query][1]]
            for query in queries if (account, query) in _cache
        }
        if not pending:
            return results

        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            remaining = searches_left(settings)
            if remaining is None:
                data = await _get(client, "account.json", {"api_key": key})
                remaining = data.get("plan_searches_left") if isinstance(data, dict) else None
                if type(remaining) is not int or remaining < 0:
                    return dict.fromkeys(queries, FareResults(reason="Google Flights monthly quota could not be checked."))
                _quota[account] = (monotonic() + ACCOUNT_TTL, remaining)
            if remaining - len(pending) < RESERVE:
                reason = f"Google Flights monthly quota almost used ({remaining} left)"
                return dict.fromkeys(queries, FareResults(reason=reason))

            # Count submitted searches conservatively, including failed or cancelled attempts.
            _quota[account] = (_quota[account][0], remaining - len(pending))
            answers = await asyncio.gather(*(_search(client, query, key) for query in pending))
            for query, answer in zip(pending, answers, strict=True):
                if not isinstance(answer, FareResults):
                    _cache[account, query] = (monotonic() + SEARCH_TTL, tuple(answer))
                results[query] = answer
        return results


async def search_google(origins: list[str], dests: list[str], day: date, settings: Settings) -> list[Fare] | FareResults:
    query = (tuple(origins), tuple(dests), day)
    return (await search_days([query], settings))[query]
