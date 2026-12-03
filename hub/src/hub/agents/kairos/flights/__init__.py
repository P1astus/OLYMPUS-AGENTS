"""Search Google Flights, confirm Ryanair prices and assemble itineraries."""

import asyncio
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta

from ..fx import Rates
from ..models import Fare, Request
from ..settings import Airport, KairosSettings
from . import google, ryanair, wizzair
from .common import day_of

_MAX_DAYS = 5


def sample_days(start: date, end: date, flexible_days: int, today: date) -> list[date]:
    first = max(start, today)
    days = [first + timedelta(days=i) for i in range(min(_MAX_DAYS, (end - first).days + 1))]
    for offset in range(1, flexible_days + 1):
        for day in (start - timedelta(days=offset), end + timedelta(days=offset)):
            if len(days) == _MAX_DAYS:
                return days
            if day >= today:
                days.append(day)
    return days


def flight_queries(request: Request, settings: KairosSettings, today: date) -> tuple[list[google.Query], list[google.Query]]:
    origins = tuple(dict.fromkeys([*(airport.iata for airport in settings.airports), *request.origin_airports]))
    dests = tuple(dict.fromkeys(request.destination))
    outbound = [(origins, dests, day) for day in sample_days(
        request.date_from, request.date_to, request.flexible_days, today,
    )]
    inbound = []
    if request.return_from is not None and outbound:
        first_return = min(query[2] for query in outbound)
        inbound = [(dests, origins, day) for day in sample_days(
            request.return_from, request.return_to, request.flexible_days, first_return,
        )]
    return outbound, inbound


def _departure_minute(fare: Fare) -> tuple[str, str, datetime] | None:
    if isinstance(fare.depart_at, datetime):
        return fare.origin, fare.dest, fare.depart_at.replace(second=0, microsecond=0, tzinfo=None)
    return None


def merge_ryanair(google_fares: list[Fare], api_fares: list[Fare]) -> list[Fare]:
    exact = {minute: fare for fare in api_fares if (minute := _departure_minute(fare)) is not None}
    matched, merged = set(), []
    for fare in google_fares:
        minute = _departure_minute(fare)
        confirmed = exact.get(minute) if fare.airline.casefold() == "ryanair" and fare.stops == 0 else None
        if confirmed is not None:
            matched.add(minute)
            fare = replace(
                fare, price_eur=confirmed.price_eur, currency=confirmed.currency, raw_price=confirmed.raw_price,
                booking_url=confirmed.booking_url, read_at=confirmed.read_at, source="api",
            )
        merged.append(fare)
    merged.extend(fare for fare in api_fares if _departure_minute(fare) not in matched)
    return merged


def _in_order(out: Fare, back: Fare) -> bool:
    end = out.arrive_at or out.depart_at
    start = back.depart_at
    if day_of(end) != day_of(start):
        return day_of(end) < day_of(start)
    if not isinstance(end, datetime) or not isinstance(start, datetime) or out.arrive_at is None:
        return False
    if (end.tzinfo is None) != (start.tzinfo is None):
        return end.replace(tzinfo=None) < start.replace(tzinfo=None)
    return end < start


def _bag_fee(fare: Fare, bags: str, settings: KairosSettings) -> tuple[float, str | None]:
    if bags == "none":
        return 0, None
    carriers = fare.carriers or (fare.airline,)
    fees_by_carrier = {name.casefold(): fees for name, fees in settings.bag_fees.items()}
    fees = [fees_by_carrier[carrier.casefold()] for carrier in carriers if carrier.casefold() in fees_by_carrier]
    if fees:
        return max(getattr(fee, bags) for fee in fees), None
    if bags == "checked":
        return settings.full_service_checked_bag_eur, None
    return 0, "cabin bag usually included"


def _booking_url(fare: Fare) -> str:
    if fare.airline == "Wizz Air" and fare.stops == 0:
        return wizzair.booking_url(fare.origin, fare.dest, day_of(fare.depart_at))
    return fare.booking_url or google.booking_url(fare.origin, fare.dest, day_of(fare.depart_at))


def _make_offer(fare: Fare, back: Fare | None, request: Request, settings: KairosSettings, fx: Rates,
                airports: dict[str, Airport]) -> dict:
    directions = (fare, back) if back else (fare,)
    read_at = min(leg.read_at for leg in directions)
    fare_eur = round(sum(fx.euros(leg.raw_price, leg.currency) for leg in directions), 2)
    fees = [_bag_fee(leg, request.bags, settings) for leg in directions]
    bag = round(sum(amount for amount, _ in fees), 2)
    airport = airports.get(fare.origin)
    source = "google" if any(leg.source == "google" for leg in directions) else "api"
    offer = {
        "kind": "flight", "airline": fare.airline, "route": f"{fare.origin} → {fare.dest}",
        "depart_at": fare.depart_at.isoformat(), "fare_eur": fare_eur,
        "bag_fee_eur_est": bag, "bag_note": fees[0][1] if all(note for _, note in fees) else None,
        "total_eur": round(fare_eur + bag, 2), "stops": fare.stops,
        "layovers": [asdict(stop) for stop in fare.layovers], "duration_min": fare.total_duration_min,
        "price_note": "via Google Flights" if source == "google" else None, "source": source,
        "airport": (airport.model_dump() if airport else
                    {"iata": fare.origin, "name": fare.origin, "minutes": None, "mode": None}),
        "airport_travel_estimate": airport is not None, "home_city": settings.home_city,
        "url": _booking_url(fare), "read_at": read_at.isoformat(), "verified": True,
    }
    if back:
        offer.update(return_at=back.depart_at.isoformat(), return_stops=back.stops,
                     return_layovers=[asdict(stop) for stop in back.layovers], return_duration_min=back.total_duration_min)
        if source == "api":
            offer["url"] = ryanair.booking_url(fare.origin, fare.dest, day_of(fare.depart_at), day_of(back.depart_at))
        else:
            offer.update(outbound_source=fare.source, return_source=back.source, return_url=_booking_url(back))
    return offer


async def check_flights(
    outbound: list[google.Query], inbound: list[google.Query], google_results: dict[google.Query, list[Fare]],
    request: Request, settings: KairosSettings, fx: Rates,
) -> tuple[list[dict], list[dict]]:
    problems = []
    airports = {airport.iata: airport for airport in settings.airports}
    limit = asyncio.Semaphore(6)

    async def check_direction(queries: list[google.Query], direction: str) -> list[Fare]:
        if not queries:
            return []
        days = {query[2] for query in queries}
        lower, upper = min(days), max(days)
        origins, dests, _ = queries[0]
        google_fares = []
        for query in queries:
            result = google_results[query]
            google_fares.extend(result)
            if reason := getattr(result, "reason", ""):
                problem = {"reason": reason}
                if problem not in problems:
                    problems.append(problem)

        async def search(origin: str, dest: str) -> list[Fare]:
            async with limit:
                fares = await ryanair.search(origin, dest, lower, upper)
            if (reason := getattr(fares, "reason", "")) and not getattr(fares, "no_route", False):
                problems.append({"airline": ryanair.AIRLINE, "route": f"{origin} → {dest}",
                                 "direction": direction, "reason": reason})
            return [fare for fare in fares if day_of(fare.depart_at) in days]

        results = await asyncio.gather(*(search(origin, dest) for origin in origins for dest in dests if origin != dest))
        return merge_ryanair(google_fares, [fare for group in results for fare in group])

    departing, returning = await asyncio.gather(
        check_direction(outbound, "outbound"), check_direction(inbound, "return"),
    )
    if request.nonstop_only:
        departing = [fare for fare in departing if fare.stops == 0]
        returning = [fare for fare in returning if fare.stops == 0]

    def carriers(fare: Fare) -> frozenset[str]:
        return frozenset(name.casefold() for name in (fare.carriers or (fare.airline,)))

    back_by_route = defaultdict(list)
    for back in returning:
        back_by_route[back.dest, back.origin, carriers(back)].append(back)

    offers = []
    for fare in departing:
        if request.return_from is None:
            returns = [None]
        else:
            returns = [back for back in back_by_route[fare.origin, fare.dest, carriers(fare)]
                       if _in_order(fare, back)]
        for back in returns:
            try:
                offers.append(_make_offer(fare, back, request, settings, fx, airports))
            except ValueError as exc:
                problem = {"airline": fare.airline, "route": f"{fare.origin} → {fare.dest}", "reason": str(exc)}
                if problem not in problems:
                    problems.append(problem)
    if not offers and not problems:
        problems.append({"reason": "No matching flights found for the searched dates."})
    return offers, problems
