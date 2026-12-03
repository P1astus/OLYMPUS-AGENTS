import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from hub.agents.hermes import HermesPlugin, briefing, data, plugin, sec
from hub.agents.hermes.settings import HermesSettings, load_settings
from hub.api import create_app
from hub.config import Settings
from hub.core.db import AgentSetting, Brief, select, session
from hub.core.plugin import Registry

NOW = datetime(2026, 11, 30, 7, tzinfo=UTC)


@pytest.fixture
def market(monkeypatch):
    fixture = json.loads((Path(__file__).parent / "fixtures/hermes_market.json").read_text())

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def get_info(self):
            if self.symbol == "BAD":
                raise TimeoutError
            return fixture["quotes"].get(self.symbol)

        def history(self, **kwargs):
            assert kwargs["timeout"] > 0
            if self.symbol == "BAD":
                raise TimeoutError
            return pd.DataFrame({"Close": fixture["history"].get(self.symbol, [])})

        @property
        def fast_info(self):
            return {"lastPrice": self.get_info()["regularMarketPrice"] if self.get_info() else None}

        def get_calendar(self):
            return {"Earnings Date": [date.fromisoformat(day) for day in
                                      fixture["earnings"].get(self.symbol, [])]}

    class Clock:
        @staticmethod
        def now(tz):
            return NOW.astimezone(tz)

    monkeypatch.setattr(data.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(data, "datetime", Clock)
    monkeypatch.setattr(data, "US_LARGE_CAPS", ("AMD", "NVDA", "ORCL", "TSLA"))
    monkeypatch.setattr(data.edgar, "recent_filings", lambda tickers, today: [])
    return fixture


def test_snapshot_collects_quotes_movers_and_earnings(market):
    settings = HermesSettings(watchlist=["AMD", "TSLA", "BAD"])
    snapshot = data.build_snapshot(settings)
    assert datetime.fromisoformat(snapshot["as_of"]) == NOW
    assert [row["ticker"] for row in snapshot["futures"]] == ["NQ=F", "ES=F", "YM=F", "^STOXX50E"]
    assert snapshot["futures"][0]["change_pct"] == 0.42
    amd, tesla, bad = snapshot["watchlist"]
    assert amd == {
        "ticker": "AMD", "name": "Advanced Micro Devices", "last": 110, "previous_close": 100,
        "change_pct": 10, "currency": "USD", "pre_market": 108, "post_market": 111,
        "pre_market_change_pct": 8,
    }
    assert tesla["change_pct"] == -2
    assert bad["error"] == "price unavailable" and bad["last"] is None
    assert [row["ticker"] for row in snapshot["big_movers"]] == ["AMD", "NVDA"]
    assert snapshot["earnings"] == [{"ticker": "AMD", "date": "2026-12-02"},
                                    {"ticker": "AMD", "date": "2026-12-07"}]
    json.dumps(snapshot, allow_nan=False)


def test_edgar_headers_rate_limit_cache_and_filing_fields(market, monkeypatch):
    requests = []
    clock = [100.0]

    def respond(request):
        requests.append((request, clock[0]))
        if str(request.url) == sec.TICKERS_URL:
            return httpx.Response(200, json=market["tickers"])
        assert str(request.url) == f"{sec.SUBMISSIONS_URL}/CIK0000002488.json"
        return httpx.Response(200, json=market["submissions"])

    client = httpx.Client
    monkeypatch.setattr(sec.httpx, "Client", lambda: client(transport=httpx.MockTransport(respond)))
    from hub.config import get_settings
    monkeypatch.setattr(get_settings(), "sec_contact_email", "")  # ignore the owner's real .env
    monkeypatch.setattr(sec, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sec, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    edgar = sec.EdgarClient()
    filings = edgar.recent_filings(["AMD", "ASML.AS"], NOW.date())
    assert [filing["form"] for filing in filings] == ["4", "8-K", "10-Q", "10-K"]
    assert filings[1] == {
        "ticker": "AMD", "form": "8-K", "date": "2026-11-30",
        "url": "https://www.sec.gov/Archives/edgar/data/2488/000000248826000005/report.htm",
    }
    assert edgar.recent_filings(["AMD"], NOW.date()) == filings
    assert len(requests) == 3
    assert all(request.headers["User-Agent"] == "Olympus personal hub (non-commercial)"
               for request, _ in requests)
    assert all(next_request - current >= 0.2
               for (_, current), (_, next_request) in zip(requests, requests[1:]))
    clock[0] += 86400
    edgar.recent_filings(["AMD"], NOW.date())
    assert str(requests[-2][0].url) == sec.TICKERS_URL


def _save_settings(**values):
    with session() as db:
        db.merge(AgentSetting(agent="hermes", data=HermesSettings(**values).model_dump()))
        db.commit()


async def test_brief_retries_bad_numbers_filters_items_and_builds_summary(market, monkeypatch):
    _save_settings(watchlist=["AMD", "TSLA", "BAD"])

    def story(text, url="https://www.reuters.com/markets/report", label="reported"):
        sources = [{"title": "Market report", "url": url}] if url else []
        return {"text": text, "label": label, "sources": sources}

    draft = {
        "summary": "Model summary with 25%.",
        "your_stocks": [
            {"ticker": "AMD", **story("AMD rose +10.00%.")},
            {"ticker": "TSLA", **story("Tesla fell 87%.")},
            {"ticker": "AMD", **story("You should buy AMD.")},
            {"ticker": "AMD", **story("No citation.", None)},
        ],
        "big_news": [
            {"headline": "Chip sector gains", **story("Nasdaq futures rose 0.42%.")},
            {"headline": "Unverified +99% move", **story("A company moved.")},
            {"headline": "Invalid citation", **story("A company moved.", "javascript:alert(1)")},
            {"headline": "Aggregator site", **story("A company moved.", "https://www.tickrlab.com/briefs/x")},
        ],
        "macro": [
            {"headline": "CPI cooler than expected", **story("CPI rose 2.7% year on year.")},
            {"headline": "Guessed figure", **story("Yields may hit 9.9%.", label="likely")},
        ],
        "ai": [
            {"headline": "Lab raises money", **story("A lab raised 40 billion.", "https://openai.com/index/news")},
            {"headline": "Blog rumour", **story("A rumour.", "https://randomblog.example/ai")},
        ],
    }
    codex = AsyncMock(return_value=SimpleNamespace(output=draft))
    publish = AsyncMock()
    monkeypatch.setattr(briefing, "run_codex", codex)
    monkeypatch.setattr(plugin, "publish_brief", publish)
    await HermesPlugin().run_brief()
    assert codex.await_count == 2
    _, schema = codex.await_args.args
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"summary", "your_stocks", "macro", "ai", "big_news"}
    assert all(call.kwargs["search"] is True and call.kwargs["allow_shell"] is False
               for call in codex.await_args_list)
    assert all(token in codex.await_args.args[0] for token in ("25%", "87%", "+99%"))
    kwargs = publish.await_args.kwargs
    assert kwargs["title"] == "Morning brief" and kwargs["kind"] == "daily"
    assert kwargs["summary"] == (
        "Nasdaq futures +0.42%. 1 of 3 of your stocks up in pre-market, 0 down. "
        "Big news: Chip sector gains."
    )
    assert len(kwargs["data"]["your_stocks"]) == len(kwargs["data"]["big_news"]) == 1
    # Sourced macro figures survive as reported facts; a guessed figure and untrusted sites are dropped.
    assert [m["headline"] for m in kwargs["data"]["macro"]] == ["CPI cooler than expected"]
    assert [a["headline"] for a in kwargs["data"]["ai"]] == ["Lab raises money"]
    assert {s["url"] for s in kwargs["sources"]} == {
        "https://www.reuters.com/markets/report", "https://openai.com/index/news"}
    assert "price unavailable" in kwargs["body"]
    assert "+10.00%" in kwargs["body"] and "-2.00%" in kwargs["body"]
    assert "87%" not in kwargs["body"] and "should buy" not in kwargs["body"]


def test_quotes_and_settings_use_authenticated_routes_and_cache(market, monkeypatch, tmp_path):
    settings = Settings(_env_file=None, app_passcode="pass", data_dir=tmp_path)
    registry = Registry()
    registry.register(HermesPlugin())
    app = create_app(start_background=False, registry=registry, settings=settings)
    headers = {"Authorization": "Bearer pass"}
    with TestClient(app) as client:
        url = "/api/agents/hermes/settings"
        assert client.get("/api/hermes/quotes").status_code == 401
        bad = client.put(url, headers=headers, json={"watchlist": ["BAD"]})
        assert bad.status_code == 422 and "BAD" in bad.json()["detail"]
        assert client.put(url, headers=headers, json={"watchlist": ["AMD"] * 61}).status_code == 422
        assert client.put(url, headers=headers, json={"watchlist": ["amd"], "include_eu": False}).status_code == 200
        quote_calls = []
        build_quotes = data.build_quotes

        def build(config):
            quote_calls.append(config.watchlist)
            return build_quotes(config)

        monkeypatch.setattr(data, "build_quotes", build)
        clock = [100.0]
        monkeypatch.setattr(plugin, "monotonic", lambda: clock[0])
        first = client.get("/api/hermes/quotes", headers=headers).json()
        assert set(first) == {"as_of", "futures", "watchlist"}
        assert len(first["futures"]) == 3 and first["watchlist"][0]["ticker"] == "AMD"
        assert client.get("/api/hermes/quotes", headers=headers).json() == first
        assert quote_calls == [["AMD"]]
        clock[0] += 60
        assert client.get("/api/hermes/quotes", headers=headers).status_code == 200
        assert quote_calls == [["AMD"], ["AMD"]]
        assert client.put(url, headers=headers, json={"watchlist": ["TSLA"]}).status_code == 200
        assert client.get("/api/hermes/quotes", headers=headers).json()["watchlist"][0]["ticker"] == "TSLA"
        row = client.get("/api/agents", headers=headers).json()[0]
        assert row["job"] == "Markets" and row["tagline"] == HermesPlugin.tagline


async def test_chat_edits_watchlist_then_answers_using_latest_snapshot(market, monkeypatch):
    _save_settings(watchlist=["TSLA"])
    hermes = HermesPlugin()
    events = [event async for event in hermes.chat("add AMD, DROP TSLA")]
    assert events[-1][0] == "done" and "updated immediately" in events[-1][1]["text"]
    assert load_settings().watchlist == ["AMD"]

    snapshot = data.build_snapshot(load_settings())
    with session() as db:
        db.add(Brief(agent="hermes", kind="daily", title="Morning", summary="Market summary", body="",
                     data={"snapshot": snapshot}))
        db.commit()
    codex = AsyncMock(return_value=SimpleNamespace(output={"reply": "AMD had a positive session."}))
    monkeypatch.setattr(plugin, "run_codex", codex)
    events = [event async for event in hermes.chat("How did AMD trade?")]
    assert events[-1][1]["text"] == "AMD had a positive session."
    assert codex.await_args.kwargs["search"] is True
    assert codex.await_args.kwargs["allow_shell"] is False
    assert snapshot["as_of"] in codex.await_args.args[0]
    with session() as db:
        assert db.exec(select(AgentSetting).where(AgentSetting.agent == "hermes")).one().data["watchlist"] == ["AMD"]


def test_trusted_sources():
    assert briefing.trusted("https://www.reuters.com/x")
    assert briefing.trusted("https://investor.nvidia.com/news")
    assert briefing.trusted("https://deepmind.google/discover")
    assert not briefing.trusted("https://www.tickrlab.com/briefs/1")
    assert not briefing.trusted("https://reuters.com.evil.example/x")
