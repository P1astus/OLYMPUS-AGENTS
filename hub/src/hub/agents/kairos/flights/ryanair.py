"""Ryanair's public one-way fare finder."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx

from ..models import Fare
from ..public import PUBLIC_USER_AGENT, public_get
from ..verify import money
from .common import FareResults, day_of, page_url, travel_time

AIRLINE = "Ryanair"
DOMAIN = "ryanair.com"
ENDPOINT = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"


def booking_url(origin: str, dest: str, depart: date, returning: date | None = None) -> str:
    return page_url(
        "https://www.ryanair.com/ie/en/trip/flights/select",
        originIata=origin, destinationIata=dest, dateOut=depart.isoformat(),
        dateIn=returning.isoformat() if returning else "", isReturn=str(returning is not None).lower(),
        adults=1, teens=0, children=0, infants=0, discount=0,
    )


def parse_fares(data: dict, origin: str, dest: str, read_at: datetime) -> list[Fare]:
    fares = {}
    for row in data["outbound"]["fares"]:
        try:
            if row.get("soldOut") or row.get("unavailable"):
                continue
            day = date.fromisoformat(row["day"])
            depart = travel_time(row["departureDate"])
            amount = money(row["price"]["value"])
            currency = row["price"]["currencyCode"].upper()
            if depart is None or day_of(depart) != day or amount is None or len(currency) != 3:
                continue
            if day in fares:
                continue
            fares[day] = Fare(
                AIRLINE, origin, dest, depart, travel_time(row.get("arrivalDate")), row.get("flightNumber"),
                amount if currency == "EUR" else None, currency, amount,
                booking_url(origin, dest, day), read_at, "api",
            )
        except (KeyError, AttributeError, TypeError, ValueError):
            continue
    return list(fares.values())


async def search(origin: str, dest: str, date_from: date, date_to: date) -> list[Fare]:
    url = f"{ENDPOINT}/{origin}/{dest}/cheapestPerDay"
    month = date_from.replace(day=1)
    last_month = date_to.replace(day=1)
    fares, failed = [], False
    async with httpx.AsyncClient(
        headers={"User-Agent": PUBLIC_USER_AGENT, "Cache-Control": "no-cache"}, timeout=15, trust_env=False,
    ) as client:
        while date_from <= date_to and month <= last_month:
            try:
                async with asyncio.timeout(15):
                    response = await public_get(
                        client, url, DOMAIN, params={"outboundMonthOfDate": month.isoformat(), "currency": "EUR"},
                    )
                response.raise_for_status()
                rows = parse_fares(response.json(), origin, dest, datetime.now(UTC))
                fares.extend(fare for fare in rows if date_from <= day_of(fare.depart_at) <= date_to
                             and day_of(fare.depart_at).replace(day=1) == month)
            except (httpx.HTTPError, KeyError, TypeError, ValueError, TimeoutError):
                failed = True
            if month == last_month:
                break
            month = (month + timedelta(days=32)).replace(day=1)
    if failed:
        return FareResults(fares, reason="Ryanair's public fare endpoint failed for at least one month.")
    return fares or FareResults(reason="Ryanair doesn't fly this route in these dates.", no_route=True)
