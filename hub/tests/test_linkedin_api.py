import json
import os
import stat
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import hub.agents.linkedin.linkedin_api as li
from hub.agents.linkedin.linkedin_api import (
    LinkedInAPI,
    LinkedInAuthError,
    LinkedInRateLimitError,
    escape_little_text,
)


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch):
    monkeypatch.setattr(
        li,
        "get_settings",
        lambda: SimpleNamespace(
            linkedin_client_id="cid",
            linkedin_client_secret="sec",
            public_base_url="https://hub.example.com/",
        ),
    )


def make_api(tmp_path, handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LinkedInAPI(client=client, token_path=tmp_path / "linkedin_token.json")


def write_token(api, **over):
    tok = {
        "access_token": "AT",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "sub": "abc123",
        "name": "Ann Owner",
    }
    tok.update(over)
    api.token_path.write_text(json.dumps(tok))


def test_authorize_url(tmp_path):
    api = LinkedInAPI(token_path=tmp_path / "t.json")
    u = urlparse(api.authorize_url("st4te"))
    q = parse_qs(u.query)
    assert f"{u.scheme}://{u.netloc}{u.path}" == "https://www.linkedin.com/oauth/v2/authorization"
    assert q["state"] == ["st4te"] and q["client_id"] == ["cid"]
    assert q["redirect_uri"] == ["https://hub.example.com/api/linkedin/oauth/callback"]
    assert q["scope"] == ["openid profile w_member_social"]
    assert q["response_type"] == ["code"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("plain text", "plain text"),
        ("a*b_c~d", r"a\*b\_c\~d"),
        ("(x) [y] {z} <w> | @me \\", r"\(x\) \[y\] \{z\} \<w\> \| \@me \\"),
        ("Hello #AI world", r"Hello {hashtag|\#|AI} world"),
        ("#one #two.", r"{hashtag|\#|one} {hashtag|\#|two}."),
        ("price #1 (est)", r"price {hashtag|\#|1} \(est\)"),
        ("a#b", r"a#b".replace("#", "\\#")),  # not a hashtag: mid-word '#'
    ],
)
def test_escape_little_text(text, expected):
    assert escape_little_text(text) == expected


async def test_exchange_code_stores_token(tmp_path):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/v2/accessToken":
            seen["form"] = parse_qs(req.content.decode())
            seen["ctype"] = req.headers["content-type"]
            return httpx.Response(200, json={"access_token": "AT1", "expires_in": 5184000})
        assert req.url.path == "/v2/userinfo"
        assert req.headers["authorization"] == "Bearer AT1"
        return httpx.Response(200, json={"sub": "sub-9", "name": "Ann Owner"})

    api = make_api(tmp_path, handler)
    await api.exchange_code("CODE")
    assert seen["ctype"].startswith("application/x-www-form-urlencoded")
    assert seen["form"]["grant_type"] == ["authorization_code"]
    assert seen["form"]["code"] == ["CODE"]
    assert seen["form"]["client_secret"] == ["sec"]
    assert seen["form"]["redirect_uri"] == ["https://hub.example.com/api/linkedin/oauth/callback"]
    tok = json.loads(api.token_path.read_text())
    assert tok["access_token"] == "AT1" and tok["sub"] == "sub-9" and tok["name"] == "Ann Owner"
    assert stat.S_IMODE(os.stat(api.token_path).st_mode) == 0o600
    st = api.status()
    assert st["connected"] and st["name"] == "Ann Owner" and st["days_left"] in (59, 60)


async def test_publish_parses_urn_and_sends_expected_request(tmp_path):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["req"] = req
        return httpx.Response(201, headers={"x-restli-id": "urn:li:share:7000"})

    api = make_api(tmp_path, handler)
    write_token(api)
    res = await api.publish("Hi #AI *bold*")
    assert res == {
        "post_urn": "urn:li:share:7000",
        "url": "https://www.linkedin.com/feed/update/urn:li:share:7000/",
    }
    req = seen["req"]
    assert str(req.url) == "https://api.linkedin.com/rest/posts"
    assert req.headers["authorization"] == "Bearer AT"
    assert req.headers["linkedin-version"] == li.LINKEDIN_VERSION
    assert req.headers["x-restli-protocol-version"] == "2.0.0"
    body = json.loads(req.content)
    assert body["author"] == "urn:li:person:abc123"
    assert body["commentary"] == r"Hi {hashtag|\#|AI} \*bold\*"
    assert body["visibility"] == "PUBLIC" and body["lifecycleState"] == "PUBLISHED"
    assert body["distribution"]["feedDistribution"] == "MAIN_FEED"
    assert body["isReshareDisabledByAuthor"] is False


async def test_publish_401_tells_to_reconnect(tmp_path):
    api = make_api(tmp_path, lambda r: httpx.Response(401, json={"message": "nope"}))
    write_token(api)
    with pytest.raises(LinkedInAuthError, match="Reconnect"):
        await api.publish("x")


async def test_publish_429(tmp_path):
    api = make_api(tmp_path, lambda r: httpx.Response(429))
    write_token(api)
    with pytest.raises(LinkedInRateLimitError):
        await api.publish("x")


async def test_publish_without_or_with_expired_token(tmp_path):
    api = make_api(tmp_path, lambda r: httpx.Response(500))
    with pytest.raises(LinkedInAuthError, match="not connected"):
        await api.publish("x")
    write_token(api, expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    with pytest.raises(LinkedInAuthError, match="expired"):
        await api.publish("x")
    st = api.status()
    assert st["connected"] is False and st["days_left"] == 0


def test_status_disconnected(tmp_path):
    api = LinkedInAPI(token_path=tmp_path / "none.json")
    assert api.status() == {"connected": False, "expires_at": None, "days_left": None, "name": None}
