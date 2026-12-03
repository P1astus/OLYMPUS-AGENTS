"""Bounded public HTTP checks with validation at each redirect."""

import asyncio
import socket

import httpx

from hub.agents.kairos.public import PUBLIC_USER_AGENT, guard_url
from hub.core.public_http import resolve_global_ip


async def _reachable(client: httpx.AsyncClient, url: str, semaphore: asyncio.Semaphore) -> bool | None:
    async with semaphore:
        try:
            async with asyncio.timeout(10):
                for _ in range(6):
                    target = httpx.URL(url)
                    # Apply Kairos's public host and path checks to both HTTP and HTTPS.
                    host = guard_url(str(target.copy_with(scheme="https")))
                    if target.scheme not in {"http", "https"} or target.port is not None:
                        return None
                    ip = await resolve_global_ip(host, 443 if target.scheme == "https" else 80)
                    # Connect to the checked IP with the original virtual host and TLS identity.
                    async with client.stream(
                        "GET", target.copy_with(host=ip), headers={"Host": host},
                        extensions={"sni_hostname": host}, follow_redirects=False,
                    ) as response:
                        if not response.is_redirect or "location" not in response.headers:
                            return 200 <= response.status_code < 300
                        url = str(target.join(response.headers["location"]))
        except socket.gaierror as exc:
            if exc.errno in {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}:
                return False
        except (ValueError, OSError, TimeoutError, httpx.HTTPError, httpx.InvalidURL):
            pass
        return None


async def probe_sources(urls: list[str]) -> dict[str, bool | None]:
    """Distinguish a dead URL from an inconclusive or disallowed check."""
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}
    semaphore = asyncio.Semaphore(8)
    # Keep TLS connections from being shared across different hosts on the same IP.
    async with httpx.AsyncClient(
        timeout=10, headers={"User-Agent": PUBLIC_USER_AGENT}, trust_env=False,
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=0),
    ) as client:
        outcomes = await asyncio.gather(*(_reachable(client, url, semaphore) for url in unique))
    return dict(zip(unique, outcomes, strict=True))


async def check_sources(urls: list[str]) -> dict[str, bool]:
    return {url: alive is True for url, alive in (await probe_sources(urls)).items()}
