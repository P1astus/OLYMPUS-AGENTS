"""URL and redirect rules for public HTTP reads."""

import ipaddress
import re
from urllib.parse import unquote, urljoin, urlsplit

import httpx

_FORBIDDEN = re.compile(r"checkout|cart|basket|payment|login|signin|account", re.I)
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
PUBLIC_USER_AGENT = "Olympus/0.1"


def guard_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or not _DOMAIN.fullmatch(host) or not host.split(".")[-1].isalpha()
            or host.endswith((".local", ".localhost", ".internal", ".test", ".invalid"))
            or parts.netloc.lower() != host or "\\" in url or any(ord(char) < 32 for char in url)):
        raise ValueError("Expected a public HTTPS URL without credentials or a port.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("Expected a public domain.")
    path = parts.path
    while (decoded := unquote(path)) != path:
        path = decoded
    if _FORBIDDEN.search(path):
        raise ValueError("Navigation to a purchase or account path is blocked.")
    return host


def domain_matches(url: str, domain: str) -> bool:
    try:
        host = guard_url(url)
    except ValueError:
        return False
    return host == domain or host.endswith("." + domain)


async def public_get(
    client: httpx.AsyncClient, url: str, domain: str, *, params: dict | None = None,
) -> httpx.Response:
    for _ in range(6):
        if not domain_matches(url, domain):
            raise ValueError("Redirect or page is outside the permitted public shop or airline domain.")
        response = await client.get(url, params=params, follow_redirects=False)
        if not response.is_redirect or "location" not in response.headers:
            return response
        url = urljoin(str(response.url), response.headers["location"])
        params = None
    raise ValueError("Too many redirects.")
