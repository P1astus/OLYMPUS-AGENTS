"""Rate-limited access to public SEC EDGAR submissions."""

import logging
from datetime import date, timedelta
from threading import Lock
from time import monotonic, sleep

import httpx

log = logging.getLogger(__name__)
USER_AGENT = "Olympus personal hub (non-commercial)"


def user_agent() -> str:
    """SEC asks for a contact email; it is only added when SEC_CONTACT_EMAIL is set."""
    from hub.config import get_settings

    email = get_settings().sec_contact_email.strip()
    return f"{USER_AGENT} {email}" if email else USER_AGENT
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions"
_FORMS = {"8-K", "10-Q", "10-K", "4"}


class EdgarClient:
    def __init__(self) -> None:
        self._request_lock = Lock()
        self._cache_lock = Lock()
        self._next_request = 0.0
        self._map_expires = 0.0
        self._tickers: dict[str, int] = {}

    def _get(self, client: httpx.Client, url: str) -> dict:
        with self._request_lock:
            sleep(max(0.0, self._next_request - monotonic()))
            self._next_request = monotonic() + 0.21
            response = client.get(url, headers={"User-Agent": user_agent()}, timeout=5.0)
        response.raise_for_status()
        return response.json()

    def _ticker_map(self, client: httpx.Client) -> dict[str, int]:
        with self._cache_lock:
            if monotonic() >= self._map_expires:
                try:
                    payload = self._get(client, TICKERS_URL)
                    self._tickers = {
                        entry["ticker"].upper().replace(".", "-"): int(entry["cik_str"])
                        for entry in payload.values()
                    }
                except Exception:
                    log.warning("SEC ticker map unavailable", exc_info=True)
                else:
                    self._map_expires = monotonic() + 86400
            return self._tickers

    def recent_filings(self, tickers: list[str], today: date) -> list[dict[str, str]]:
        if not tickers:
            return []
        cutoff = today - timedelta(days=2)
        filings = []
        with httpx.Client() as client:
            ticker_map = self._ticker_map(client)
            submissions = {}
            for ticker in tickers:
                cik = ticker_map.get(ticker.replace(".", "-"))
                if cik is None:
                    continue
                try:
                    if cik not in submissions:
                        payload = self._get(client, f"{SUBMISSIONS_URL}/CIK{cik:010}.json")
                        submissions[cik] = payload["filings"]["recent"]
                    recent = submissions[cik]
                    fields = ("form", "filingDate", "accessionNumber", "primaryDocument")
                    for form, filed, accession, document in zip(*(recent[key] for key in fields)):
                        if form in _FORMS and cutoff <= date.fromisoformat(filed) <= today:
                            archive = f"https://www.sec.gov/Archives/edgar/data/{cik}"
                            filings.append({
                                "ticker": ticker,
                                "form": form,
                                "date": filed,
                                "url": f"{archive}/{accession.replace('-', '')}/{document}",
                            })
                except Exception:
                    log.warning("SEC filings unavailable for %s", ticker, exc_info=True)
        return sorted(filings, key=lambda filing: filing["date"], reverse=True)


edgar = EdgarClient()
