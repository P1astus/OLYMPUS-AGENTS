"""Public Wizz Air link fallback."""

from datetime import date


HOME = "https://www.wizzair.com/en-gb"


def booking_url(origin: str, dest: str, depart: date, returning: date | None = None) -> str:
    end = returning.isoformat() if returning else "null"
    return f"{HOME}/booking/select-flight/{origin}/{dest}/{depart}/{end}/1/0/0/null"
