"""Daily ECB rates, expressed as units of foreign currency per EUR."""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
CURRENCIES = {"PLN", "GBP", "USD", "CAD"}


@dataclass(frozen=True)
class Rates:
    date: str | None
    per_eur: dict[str, float]

    def euros(self, amount: float, currency: str) -> float:
        if currency == "EUR":
            return amount
        if currency not in self.per_eur:
            raise ValueError(f"No verified ECB exchange rate for {currency}.")
        return amount / self.per_eur[currency]

    def payload(self) -> dict:
        return {"source": ECB_URL, "date": self.date, "units_per_eur": self.per_eur}


class FxCache:
    def __init__(self):
        self._day: date | None = None
        self._rates = Rates(None, {"EUR": 1.0})

    async def get(self, client: httpx.AsyncClient) -> Rates:
        today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
        if self._day == today:
            return self._rates
        try:
            async with asyncio.timeout(15):
                response = await client.get(ECB_URL, follow_redirects=False)
                response.raise_for_status()
            root = ElementTree.fromstring(response.content)
            day = next(node for node in root.iter() if "time" in node.attrib)
            rates = {"EUR": 1.0}
            for node in day:
                if node.get("currency") in CURRENCIES:
                    rate = float(node.attrib["rate"])
                    if 0 < rate < float("inf"):
                        rates[node.attrib["currency"]] = rate
            self._rates = Rates(date.fromisoformat(day.attrib["time"]).isoformat(), rates)
            self._day = today
            return self._rates
        except (httpx.HTTPError, ElementTree.ParseError, ValueError, StopIteration, KeyError, TimeoutError):
            return Rates(None, {"EUR": 1.0})
