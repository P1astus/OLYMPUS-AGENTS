"""Read and expand the optional iCalendar timetable."""

from datetime import date, datetime, time, timedelta

import httpx
import recurring_ical_events
from icalendar import Calendar

from hub.core.scheduler import FIXED_JOB_TZ

from .canvas import as_utc
from .sources import get_public, make_client


def _local_time(value: date | datetime) -> datetime:
    if not isinstance(value, datetime):
        return datetime.combine(value, time.min, FIXED_JOB_TZ)
    return value.replace(tzinfo=value.tzinfo or FIXED_JOB_TZ)


async def timetable_events(
    url: str, today: date, *, transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict]:
    async with make_client(transport) as client:
        response = await get_public(client, url)
        response.raise_for_status()
    start = datetime.combine(today, time.min, FIXED_JOB_TZ)
    end = start + timedelta(days=8)
    events = []
    calendar = Calendar.from_ical(response.content)
    for item in recurring_ical_events.of(calendar).between(start, end):
        if str(item.get("STATUS", "")).upper() == "CANCELLED":
            continue
        begins = _local_time(item.decoded("DTSTART"))
        ends = _local_time(item.decoded("DTEND"))
        if begins < end and ends > start:
            events.append({
                "title": str(item.get("SUMMARY") or "Timetable event"),
                "start": as_utc(begins).isoformat(), "end": as_utc(ends).isoformat(),
                "location": str(item.get("LOCATION") or ""), "source": "timetable",
            })
    return sorted(events, key=lambda item: item["start"])
