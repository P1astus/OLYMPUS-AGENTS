"""Collect radar candidates from fixed sources. Code gathers; the model only ranks."""

import asyncio
import html
import re
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from hub.core.public_http import resolve_global_ip

from .canvas import require_get

USER_AGENT = "Olympus/0.1"
Candidate = dict
Result = tuple[list[Candidate], str | None]

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_PLACES = (
    "netherlands", "nederland", "belgium", "belgie", "belgique", "germany", "deutschland", "amsterdam",
    "rotterdam", "utrecht", "eindhoven", "delft", "the hague", "den haag", "groningen",
    "leiden", "tilburg", "nijmegen", "enschede", "wageningen", "brussels", "antwerp", "ghent", "leuven",
    "liege", "liège", "berlin", "munich", "münchen", "hamburg", "cologne", "köln", "frankfurt",
    "stuttgart", "düsseldorf", "dusseldorf", "aachen", "dresden", "leipzig", "bonn", "heidelberg",
)
_PLACE_RE = re.compile(r"\b(?:" + "|".join(re.escape(p) for p in _PLACES) + r")\b", re.I)
_CODE_RE = re.compile(r"\b(?:NL|BE|DE)\b")


def make_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en"}, timeout=20, trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=0),
        event_hooks={"request": [require_get]}, transport=transport,
    )


async def get_public(client: httpx.AsyncClient, url: str, *, params=None) -> httpx.Response:
    try:
        target = client.build_request("GET", url, params=params).url
    except (ValueError, httpx.InvalidURL) as exc:
        raise httpx.RequestError("Invalid public source URL.") from exc
    for hop in range(6):
        if target.scheme not in {"http", "https"} or not target.host or target.userinfo:
            raise httpx.RequestError("Expected a public HTTP URL without credentials.")
        try:
            port = target.port or (443 if target.scheme == "https" else 80)
            ip = await asyncio.wait_for(resolve_global_ip(target.raw_host.decode("ascii"), port), timeout=20)
            request = client.build_request("GET", target)
            request.url = target.copy_with(host=ip)
        except (ValueError, OSError, TimeoutError, httpx.InvalidURL) as exc:
            raise httpx.RequestError("Could not resolve a public source address.") from exc
        # Pin the connection to the validated IP, preserving Host and TLS identity.
        request.extensions["sni_hostname"] = target.raw_host.decode("ascii")
        response = await client.send(request, follow_redirects=False)
        request.url = target
        if not response.has_redirect_location:
            return response
        if hop == 5:
            raise httpx.TooManyRedirects("Exceeded five public source redirects.", request=request)
        try:
            target = target.join(response.headers["location"])
        except (ValueError, httpx.InvalidURL) as exc:
            raise httpx.RequestError("Invalid public source redirect.", request=request) from exc


def location_ok(location: str, online: bool = False) -> bool:
    if online:
        return True
    text = location or ""
    lowered = text.casefold()
    if "online" in lowered or "digital" in lowered or "virtual" in lowered:
        return True
    return bool(_PLACE_RE.search(text) or _CODE_RE.search(text))


def _clean(text: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()[:limit]


def _candidate(**fields) -> Candidate:
    base = {
        "title": "", "url": "", "source": "", "category": "other", "start_date": None, "end_date": None,
        "deadline": None, "deadline_kind": "event_start", "location": "", "online": False, "summary": "",
    }
    base.update(fields)
    base["title"] = _clean(base["title"], 200)
    base["summary"] = _clean(base["summary"])
    return base


# Devpost

def parse_devpost_period(text: str) -> tuple[date, date] | None:
    """'Oct 30 - Dec 04, 2026', 'Dec 01, 2026 - Jan 15, 2027', 'Nov 28 - 30, 2026'."""
    parts = [part.strip() for part in re.split(r"\s+-\s+", text or "")]
    if len(parts) != 2:
        return None
    right = re.fullmatch(r"(?:([A-Za-z]{3})[a-z]*\.?\s+)?(\d{1,2}),\s*(\d{4})", parts[1])
    left = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:,\s*(\d{4}))?", parts[0])
    if not right or not left:
        return None
    left_month = _MONTHS.get(left[1].lower())
    right_month = _MONTHS.get(right[1].lower()) if right[1] else left_month
    if not left_month or not right_month:
        return None
    end_year = int(right[3])
    try:
        end = date(end_year, right_month, int(right[2]))
        start_year = int(left[3]) if left[3] else (end_year - 1 if left_month > right_month else end_year)
        return date(start_year, left_month, int(left[2])), end
    except ValueError:
        return None


def parse_devpost(payload: dict) -> list[Candidate]:
    found = []
    for row in payload.get("hackathons", []):
        period = parse_devpost_period(row.get("submission_period_dates", ""))
        place = row.get("displayed_location") or {}
        location = place.get("location") or ""
        online = location.strip().casefold() == "online"
        if not period or not row.get("url") or not row.get("title") or not location_ok(location, online):
            continue
        themes = ", ".join(theme.get("name", "") for theme in row.get("themes", []))
        summary = f"{row.get('organization_name') or ''} {themes} {row.get('submission_period_dates', '')}"
        found.append(_candidate(
            title=row["title"], url=row["url"], source="devpost.com", category="hackathon",
            start_date=period[0].isoformat(), end_date=period[1].isoformat(), deadline=period[1].isoformat(),
            deadline_kind="submission", location=location, online=online, summary=summary,
        ))
    return found


async def collect_devpost(client: httpx.AsyncClient, today: date) -> Result:
    try:
        found = []
        for page in range(1, 6):
            response = await get_public(
                client, "https://devpost.com/api/hackathons",
                params=[("status[]", "upcoming"), ("status[]", "open"), ("page", page)],
            )
            response.raise_for_status()
            rows = response.json().get("hackathons", [])
            if not rows:
                break
            found += parse_devpost(response.json())
        return found, None
    except (httpx.HTTPError, ValueError, PermissionError) as error:
        return [], f"Devpost unavailable ({type(error).__name__}: {str(error)[:80]})"


# MLH

def mlh_season(today: date) -> int:
    return today.year + 1 if today.month >= 8 else today.year


def parse_mlh(text: str) -> list[Candidate]:
    found = []
    for block in text.split('itemType="https://schema.org/Event"')[1:]:
        block = block[:4000]

        def meta(pattern: str) -> str:
            match = re.search(pattern, block)
            return html.unescape(match[1]) if match else ""

        title = _clean(meta(r"<h4[^>]*>([^<]*)"))
        start = meta(r'itemProp="startDate" content="(\d{4}-\d{2}-\d{2})')
        end = meta(r'itemProp="endDate" content="(\d{4}-\d{2}-\d{2})')
        url = meta(r'itemProp="url" content="([^"]+)')
        place = _clean(meta(r'itemProp="name">((?:[^<]|<!--.*?-->)*)</span>').replace("<!-- -->", ""))
        country = meta(r'addressCountry" content="([^"]*)')
        online = "OnlineEventAttendanceMode" in block or bool(re.search(r"digital|online", place, re.I))
        in_region = country in {"NL", "BE", "DE"}
        if not (title and start and url) or not (online or in_region or location_ok(place)):
            continue
        found.append(_candidate(
            title=title, url=url, source="mlh.com", category="hackathon", start_date=start, end_date=end or None,
            deadline=start, deadline_kind="event_start", location=place or country, online=online,
            summary=f"MLH hackathon {start} to {end or start} in {place or country}",
        ))
    return found


async def collect_mlh(client: httpx.AsyncClient, today: date) -> Result:
    try:
        response = await get_public(client, f"https://mlh.io/seasons/{mlh_season(today)}/events")
        response.raise_for_status()
        events = parse_mlh(response.text)
        if not events and "schema.org/Event" not in response.text:
            return [], "MLH page has no readable event data"
        return events, None
    except (httpx.HTTPError, PermissionError) as error:
        return [], f"MLH unavailable ({type(error).__name__}: {str(error)[:80]})"


# Extra pages

class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []
        self._open: dict | None = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self._skip += 1
        elif tag == "a":
            href = dict(attrs).get("href")
            self._open = {"href": href, "text": "", "after": ""} if href else None
            if self._open is not None:
                self.links.append(self._open)

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self._skip:
            self._skip -= 1
        elif tag == "a":
            self._open = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._open is not None:
            self._open["text"] += data
        elif self.links and len(self.links[-1]["after"]) < 300:
            self.links[-1]["after"] += " " + data


def parse_extra(text: str, page_url: str) -> list[Candidate]:
    parser = _Links()
    parser.feed(text)
    host = urlsplit(page_url).hostname or ""
    seen, found = set(), []
    for link in parser.links:
        url = urljoin(page_url, html.unescape(link["href"])).split("#")[0]
        parts = urlsplit(url)
        title = _clean(link["text"], 200)
        if parts.scheme not in {"http", "https"} or parts.hostname != host or len(title) < 4 or url in seen:
            continue
        seen.add(url)
        found.append(_candidate(title=title, url=url, source=host, summary=f"{title} {link['after']}"[:300]))
    return found[:80]


async def collect_extra(client: httpx.AsyncClient, url: str) -> Result:
    try:
        response = await get_public(client, url)
        response.raise_for_status()
        return parse_extra(response.text, str(response.url)), None
    except (httpx.HTTPError, PermissionError) as error:
        return [], f"{urlsplit(url).hostname} unavailable ({type(error).__name__}: {str(error)[:80]})"


async def collect_candidates(
    sources: list[str], extra_urls: list[str], today: date, *, transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[list[Candidate], list[str]]:
    collectors = {"devpost": collect_devpost, "mlh": collect_mlh}
    async with make_client(transport) as client:
        jobs = [collectors[name](client, today) for name in sources if name in collectors]
        jobs += [collect_extra(client, url) for url in extra_urls]
        results = await asyncio.gather(*jobs)
    candidates = [item for found, _ in results for item in found]
    return candidates, [warning for _, warning in results if warning]
