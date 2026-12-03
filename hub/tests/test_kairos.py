import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlmodel import select

from hub.agents import load_plugins
from hub.agents.kairos import KairosPlugin
from hub.agents.kairos import plugin as kairos
from hub.agents.kairos.flights import check_flights, flight_queries, google, merge_ryanair, ryanair, sample_days
from hub.agents.kairos.flights.common import FareResults
from hub.agents.kairos.fx import ECB_URL, FxCache, Rates
from hub.agents.kairos.history import current_prices
from hub.agents.kairos.landed import landed_cost
from hub.agents.kairos.models import Request
from hub.agents.kairos.public import guard_url
from hub.agents.kairos.settings import KairosSettings, Shop
from hub.agents.kairos.shops import Candidate, Candidates, check_products, shop_for
from hub.agents.kairos.verify import verify_product
from hub.core.db import Brief, ChatMessage, session
from hub.core.plugin import Registry

RATES = Rates("2026-11-27", {"EUR": 1.0, "PLN": 4, "GBP": .8, "USD": 1.2, "CAD": 1.5})
SHOP_URL = "https://www.coolblue.nl/product/123/sony.html"
TITLE = "<title>Sony WH-1000XM5 headphones</title>"
ECB_XML = """<Envelope><Cube><Cube time="2026-11-27"><Cube currency="PLN" rate="4"/>
<Cube currency="USD" rate="1.2"/><Cube currency="GBP" rate=".8"/><Cube currency="CAD" rate="1.5"/>
</Cube></Cube></Envelope>"""


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("Kairos tests must use MockTransport.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


def request_data(**values):
    request = dict(
        category="electronics", query="Sony WH-1000XM5", origin_airports=[], destination=None,
        date_from=None, date_to=None, return_from=None, return_to=None, flexible_days=0, bags="none",
        budget_eur=None, size=None, condition="any", missing=None,
    )
    return Request.model_validate(request | values)


def product_html(*, amount=249, currency="EUR", availability="InStock", seller=None):
    offer = {"@type": "Offer", "price": amount, "priceCurrency": currency,
             "availability": f"https://schema.org/{availability}"}
    if seller:
        offer["seller"] = seller
    data = {"@graph": [{"@type": "Product", "name": "Sony WH-1000XM5", "offers": offer}]}
    return TITLE + f'<script type="application/ld+json">{json.dumps(data)}</script>'


def make_candidate(**values):
    return Candidate.model_validate(dict(
        shop="Coolblue", url=SHOP_URL, title="Model guess", price=85, currency="EUR", condition="new",
        seller=None, shipping_nl=0, shipping_pl=None, returns=None,
    ) | values)


def make_transport(html, **kwargs):
    return httpx.MockTransport(lambda _: httpx.Response(200, text=html, **kwargs))


def test_eu_landed_and_pln_conversion():
    settings = KairosSettings()
    shop = shop_for("https://www.x-kom.pl/p/123", settings.shops)
    price_eur = RATES.euros(492, "PLN")
    nl, reason = landed_cost(price_eur, "PLN", 40, "NL",
                             shop.model_copy(update={"ships_to": ["NL", "PL"]}), "electronics", settings, RATES)
    pl, _ = landed_cost(price_eur, "PLN", None, "PL", shop, "electronics", settings, RATES)
    assert reason is None
    assert nl == {"item_eur": 100, "shipping_eur": 10, "vat_eur": 21, "duty_eur": 0,
                  "fees_eur": 0, "total_eur": 131, "estimates": [
                      "Public shipping quote; destination and seller terms can vary", "Destination VAT estimate",
                  ]}
    assert pl["shipping_eur"] == 4.99
    assert pl["total_eur"] == 127.99
    assert "Default shipping estimate" in pl["estimates"]
    assert landed_cost(price_eur, "PLN", 0, "NL", shop, "electronics", settings, RATES) == (
        None, "doesn't ship to NL",
    )


@pytest.mark.parametrize(("destination", "vat", "total"), [("NL", 51.74, 315.64), ("PL", 56.67, 320.57)])
def test_non_eu_landed(destination, vat, total):
    settings = KairosSettings()
    shop = shop_for("https://www.grailed.com/listings/42", settings.shops)
    breakdown, reason = landed_cost(200, "EUR", 20, destination, shop, "clothing", settings, RATES)
    assert reason is None
    assert breakdown["duty_eur"] == 26.40
    assert breakdown["vat_eur"] == vat
    assert breakdown["fees_eur"] == 17.50
    assert breakdown["total_eur"] == total
    low, _ = landed_cost(100, "EUR", 10, destination, shop, "clothing", settings, RATES)
    assert low["duty_eur"] == 3.0  # EU flat low-value duty per item
    assert low["vat_eur"] == round(113 * (0.21 if destination == "NL" else 0.23), 2)


def test_ddp_landed():
    settings = KairosSettings()
    shop = shop_for("https://www.ssense.com/en-nl/item/42", settings.shops)
    breakdown, _ = landed_cost(200, "EUR", 20, "NL", shop, "clothing", settings, RATES)
    assert breakdown["total_eur"] == 220
    assert breakdown["vat_eur"] + breakdown["duty_eur"] + breakdown["fees_eur"] == 0
    assert "DDP" in breakdown["estimates"][-1]


async def test_ecb_conversion_and_cache():
    calls = []

    def response(req):
        calls.append(str(req.url))
        return httpx.Response(200, text=ECB_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        cache = FxCache()
        rates = await cache.get(client)
        assert await cache.get(client) is rates
    assert calls == [ECB_URL]
    assert rates.date == "2026-11-27"
    assert rates.euros(400, "PLN") == 100
    with pytest.raises(ValueError, match="No verified ECB"):
        rates.euros(100, "JPY")


@pytest.mark.parametrize(("html", "price"), [
    (product_html(), 249),
    (TITLE + '<meta property="product:price:amount" content="144,99">'
     '<meta property="product:price:currency" content="EUR">', 144.99),
    (TITLE + '<span itemprop=price>€ 1.249,95</span><meta itemprop=priceCurrency content=EUR>', 1249.95),
])
async def test_verify_page_price(html, price):
    async with httpx.AsyncClient(transport=make_transport(html)) as client:
        offer = await verify_product(client, SHOP_URL, "coolblue.nl", "Sony WH-1000XM5")
    assert offer.currency == "EUR"
    assert offer.price == price
    assert datetime.now(UTC) - offer.read_at < timedelta(seconds=5)


@pytest.mark.parametrize(("html", "reason"), [
    (TITLE, "No readable price"),
    (product_html(availability="OutOfStock"), "Out of stock"),
    (product_html().replace("Sony WH-1000XM5", "Apple AirPods Max"), "does not match"),
])
async def test_unverified_product(html, reason):
    async with httpx.AsyncClient(transport=make_transport(html)) as client:
        with pytest.raises(ValueError, match=reason):
            await verify_product(client, SHOP_URL, "coolblue.nl", "Sony WH-1000XM5")


@pytest.mark.parametrize(("status", "html"), [
    (403, ""), (429, ""), (200, "<title>Just a moment...</title>"),
])
async def test_blocked_shop_returns_link_without_retry(status, html):
    calls = []

    def page(request):
        calls.append(str(request.url))
        return httpx.Response(status, text=html)

    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as client:
        with pytest.raises(ValueError, match="open the link"):
            await verify_product(client, SHOP_URL, "coolblue.nl", "Sony WH-1000XM5")
    assert calls == [SHOP_URL]


@pytest.mark.parametrize("target", ["checkout", "LOGIN", "basket", "cart", "payment", "signin", "account",
                                    "%256cogin"])
async def test_guard_blocks_purchase_and_account_urls(target):
    url = f"https://www.coolblue.nl/{target}"
    with pytest.raises(ValueError, match="blocked"):
        guard_url(url)


async def test_redirect_to_cart_is_never_requested():
    calls = []

    def page(req):
        calls.append(str(req.url))
        return httpx.Response(302, headers={"Location": "/checkout"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as client:
        with pytest.raises(ValueError, match="permitted public"):
            await verify_product(client, SHOP_URL, "coolblue.nl", "Sony WH-1000XM5")
    assert calls == [SHOP_URL]


@pytest.mark.parametrize("url", ["https://coolblue.nl.example.net/item", "http://coolblue.nl/item",
                                "https://coolblue.nl@elsewhere.com/item", "https://notcoolblue.nl/item"])
def test_shop_domain_allowlist(url):
    assert shop_for(url, KairosSettings().shops) is None
    assert shop_for(SHOP_URL, KairosSettings().shops).name == "Coolblue"


async def test_candidate_price_ignored_references_separate_allegro_private_skipped():
    allegro = "https://allegro.pl/oferta/sony-42"
    candidates = Candidates(candidates=[
        make_candidate(),
        make_candidate(url="https://tweakers.net/pricewatch/123/sony/prijsgeschiedenis/"),
        make_candidate(url=allegro, shop="Allegro", currency="PLN"),
        make_candidate(url="https://coolblue.nl.other.com/p/1"),
    ], duty_class="electronics")

    def page(req):
        data = product_html(seller={"@type": "Person"}) if str(req.url) == allegro else product_html()
        return httpx.Response(200, text=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as client:
        offers, unverified, references = await check_products(
            candidates, request_data(), KairosSettings(), client, RATES,
        )
    assert [offer["price"] for offer in offers] == [249]
    assert offers[0]["to_nl"]["total_eur"] == 249
    assert "business seller" in unverified[1]["reason"]
    assert references[0]["shop"] == "Tweakers Pricewatch"


async def test_ryanair_endpoint_and_recorded_response(monkeypatch):
    data = json.loads((Path(__file__).parent / "fixtures" / "ryanair_cheapest_per_day.json").read_text())
    rows = data["outbound"]["fares"]
    january = rows[-1] | {
        "day": "2027-01-01", "departureDate": "2027-01-01T09:05:00", "arrivalDate": "2027-01-01T11:05:00",
    }
    months = []
    client_class = httpx.AsyncClient

    def get_fares(req):
        assert req.url.path == "/farfnd/v4/oneWayFares/CRL/KRK/cheapestPerDay"
        assert req.url.params["currency"] == "EUR"
        month = req.url.params["outboundMonthOfDate"]
        months.append(month)
        if month == "2026-12-01":
            return httpx.Response(200, json=data)
        return httpx.Response(200, json={"outbound": {"fares": [january]}})

    def client(**kwargs):
        return client_class(transport=httpx.MockTransport(get_fares), **kwargs)

    monkeypatch.setattr(ryanair.httpx, "AsyncClient", client)
    fares = await ryanair.search("CRL", "KRK", date(2026, 12, 18), date(2026, 12, 20))
    assert [fare.depart_at.day for fare in fares] == [18, 19, 20]
    assert [fare.price_eur for fare in fares] == [282.99, 209.96, 220.22]
    assert all((fare.origin, fare.dest, fare.currency) == ("CRL", "KRK", "EUR") for fare in fares)
    assert "dateOut=2026-12-19" in fares[1].booking_url
    assert fares[1].arrive_at == datetime(2026, 12, 19, 23, 35)
    months.clear()
    fares = await ryanair.search("CRL", "KRK", date(2026, 12, 20), date(2027, 1, 1))
    assert months == ["2026-12-01", "2027-01-01"]
    assert [fare.depart_at.date().isoformat() for fare in fares] == ["2026-12-20", "2026-12-21", "2027-01-01"]

    filtered = {"outbound": {"fares": [rows[0], rows[1] | {"soldOut": True}, rows[2] | {"price": None},
                                        rows[3], rows[3]]}}
    fare, = ryanair.parse_fares(filtered, "CRL", "KRK", datetime.now(UTC))
    assert fare.depart_at.day == 20


def test_ranking_top_five_and_freshness():
    now = datetime.now(UTC)
    offers = [{"kind": "product", "url": SHOP_URL, "to_nl": {"total_eur": i + 10},
               "price_eur": i, "read_at": now.isoformat(), "scam_flags": []}
              for i in [12, 1, 25, 17, 19, 11, 20]]
    offers.append(offers[1] | {"read_at": (now - timedelta(minutes=16)).isoformat()})
    offers.append(offers[1] | {"to_nl": None, "price_eur": 25, "scam_flags": []})
    unverified = []
    ranked, count = kairos.rank_offers(offers, unverified, request_data(), 5)
    assert [offer["price_eur"] for offer in ranked] == [1, 11, 12, 17, 19]
    assert count == 8
    assert ranked[0]["scam_flags"]
    assert "older than 15 minutes" in unverified[0]["reason"]


def test_flight_alternatives_compare_bag_inclusive_totals_to_cheapest_requested():
    request = request_data(category="flight", origin_airports=["EIN"])

    def offer(iata, fare, bag):
        return {"kind": "flight", "airport": {"iata": iata}, "fare_eur": fare, "bag_fee_eur_est": bag,
                "total_eur": round(fare + bag, 2), "read_at": datetime.now(UTC).isoformat()}

    best = offer("EIN", 75, 25)
    threshold = offer("CRL", 65, 25)
    nearby = [offer("CRL", 65.01, 25), offer("NRN", 50, 50), threshold]
    ranked, count, alternatives = kairos._rank_flights([offer("EIN", 90, 25), best, *nearby], [], request, 5)
    assert ranked[0] == best
    assert count == 2
    assert alternatives == [threshold | {"saving_eur": 10}]
    assert kairos._rank_flights(nearby, [], request, 5) == ([], 0, [])

    ranked, count, _ = kairos._rank_flights(
        [offer("EIN", fare, 20) for fare in (80, 90, 60, 70, 50, 40)], [], request, 5,
    )
    assert count == 6
    assert [row["total_eur"] for row in ranked] == [60, 70, 80, 90, 100]


async def test_followup_is_scoped_and_merged_and_never_searches_before_answer(monkeypatch):
    agent = KairosPlugin()
    partial = request_data(category="flight", query="Krakow", missing="When would you like to depart?")
    calls = []

    async def fake(prompt, schema, **kwargs):
        calls.append((prompt, kwargs))
        return SimpleNamespace(output=partial.model_dump(mode="json"))

    monkeypatch.setattr(kairos, "run_codex", fake)
    first, second = uuid4(), uuid4()

    async def chat(chat_id, message):
        token = kairos.kairos_chat_id.set(chat_id)
        try:
            return [event async for event in agent.chat(message)]
        finally:
            kairos.kairos_chat_id.reset(token)

    events = await chat(first, "Find me a Krakow flight. me@example.org")
    assert events[-1] == ("done", {"text": partial.missing})
    await chat(second, "Next year")
    await chat(first, "Next year")
    assert all(kwargs["label"] == "kairos:parse" and not kwargs["search"] and kwargs["effort"] == "low"
               for _, kwargs in calls)
    assert all(kwargs["ephemeral"] and not kwargs["allow_shell"] for _, kwargs in calls)
    assert "me@example.org" not in calls[0][0]
    assert "Prior request: null" in calls[1][0]
    assert 'Prior request: {"category":"flight","query":"Krakow"' in calls[2][0]
    with session() as db:
        assert len(db.exec(select(ChatMessage)).all()) == 6
        assert not db.exec(select(Brief)).all()
    await agent.shutdown()


async def test_followup_expiry(monkeypatch):
    agent = KairosPlugin()
    monkeypatch.setattr(kairos, "_TTL_SECONDS", 0)
    agent._remember((None, None), request_data(missing="Which model?"))
    await asyncio.sleep(.001)
    assert not agent._partials


async def test_global_lock_returns_busy_and_releases_when_chat_is_closed():
    first = KairosPlugin().chat("Sony")
    await anext(first)
    events = [event async for event in KairosPlugin().chat("Krakow")]
    assert "busy" in events[0][1]["text"]
    await first.aclose()
    assert not kairos._search_lock.locked()


async def test_product_chat_delivers_sse_and_persists_brief(monkeypatch):
    agent = KairosPlugin()
    calls = []
    request = request_data(colour="blue")
    media_expert = "https://www.mediaexpert.pl/product/sony"

    async def fake(prompt, schema, **kwargs):
        calls.append(kwargs["label"])
        if kwargs["label"] == "kairos:parse":
            return SimpleNamespace(output=request.model_dump(mode="json"))
        assert kwargs["search"]
        assert "site:coolblue.nl" in prompt
        candidates = Candidates(candidates=[make_candidate(), make_candidate(url=media_expert)],
                                duty_class="electronics")
        return SimpleNamespace(output=candidates.model_dump(mode="json"))

    def page(req):
        if str(req.url) == media_expert:
            return httpx.Response(403)
        return httpx.Response(200, text=ECB_XML if str(req.url) == ECB_URL else product_html())

    monkeypatch.setattr(kairos, "run_codex", fake)
    client_class = httpx.AsyncClient

    def client(**kwargs):
        return client_class(transport=httpx.MockTransport(page), **kwargs)

    monkeypatch.setattr(kairos.httpx, "AsyncClient", client)
    events = [event async for event in agent.chat("Find Sony WH-1000XM5 for me.")]
    assert calls == ["kairos:parse", "kairos:search"]
    assert [event for event, _ in events][-2:] == ["offers", "done"]
    payload, summary = events[-2][1], events[-1][1]["text"]
    assert payload["offers"][0]["price"] == 249
    assert payload["offer_groups"] == {"new": [0]}
    assert len(payload["unverified"]) == 1
    assert payload["unverified"][0]["url"] == media_expert
    assert "open the link" in payload["unverified"][0]["reason"]
    assert payload["fx"]["date"] == "2026-11-27"
    assert "€249.00" in summary
    with session() as db:
        brief = db.exec(select(Brief)).one()
        assert brief.kind == "on_demand"
        assert brief.summary == summary
        assert brief.data == payload
        assert brief.sources == [{"title": offer["shop"], "url": offer["url"]} for offer in payload["offers"]]
        assert [entry.text for entry in db.exec(select(ChatMessage)).all()] == [request.query, summary]


async def test_registered_on_demand_only():
    registry = Registry()
    load_plugins(registry)
    agent = registry.get("kairos")
    assert isinstance(agent, KairosPlugin)
    assert agent.scheduled_jobs() == []
    assert agent.rate_limits() == {}
    assert await agent.status() == {"searches_left": None}
    with pytest.raises(ValueError):
        await agent.execute_action(None)
    with pytest.raises(ValueError):
        await agent.execute_approval(None)


def test_brief_and_history_api_hide_expired_prices(settings):
    from fastapi.testclient import TestClient

    from hub.api import create_app

    settings.llm_provider = "openai"
    settings.app_passcode = "kairos-test"
    registry = Registry()
    registry.register(KairosPlugin())
    old = (datetime.now(UTC) - timedelta(minutes=16)).isoformat()
    current = datetime.now(UTC).isoformat()
    summary = "Top 2 of 2 verified offers. Cheapest estimated delivery to NL is Coolblue at €85.00."
    with session() as db:
        brief = Brief(agent="kairos", kind="on_demand", title="Sony", body=summary, summary=summary,
                      data={"offers": [{"read_at": old, "price": 85, "url": SHOP_URL, "condition": "new"},
                                       {"read_at": current, "price": 249, "url": SHOP_URL, "condition": "new"}],
                            "offer_groups": {"new": [0, 1]}, "unverified": []})
        db.add(brief)
        db.add(ChatMessage(agent="kairos", role="assistant", text=summary))
        db.commit()

    app = create_app(start_background=False, registry=registry, settings=settings)
    with TestClient(app, headers={"Authorization": "Bearer kairos-test"}) as client:
        result, = client.get("/api/briefs?agent=kairos").json()
        assert "expired" in result["summary"]
        assert [row["price"] for row in result["data"]["offers"]] == [249]
        assert result["data"]["offer_groups"] == {"new": [0]}
        assert result["data"]["unverified"][0]["url"] == SHOP_URL
        message, = client.get("/api/chat/history?agent=kairos").json()
        assert "€" not in message["text"]


async def test_public_business_seller_rating():
    seller = {"@type": "Organization", "name": "Sony Retail",
              "aggregateRating": {"ratingValue": 4.9}}
    async with httpx.AsyncClient(transport=make_transport(product_html(seller=seller))) as client:
        product = await verify_product(client, SHOP_URL, "coolblue.nl", "Sony WH-1000XM5")
    assert product.business_seller
    assert product.seller == "Sony Retail"
    assert product.seller_rating == 4.9


async def test_requested_size_uses_price_for_that_variant():
    data = {"@type": "ProductGroup", "hasVariant": [
        {"@type": "Product", "size": "41", "offers": {"price": 90, "priceCurrency": "EUR"}},
        {"@type": "Product", "size": "42", "offers": {"price": 120, "priceCurrency": "EUR"}},
    ]}
    html = f'<title>Hoka Clifton</title><script type="application/ld+json">{json.dumps(data)}</script>'
    async with httpx.AsyncClient(transport=make_transport(html)) as client:
        price = await verify_product(client, SHOP_URL, "coolblue.nl", "Hoka Clifton", size="EU 42")
        assert price.price == 120
        with pytest.raises(ValueError, match="Requested size was not found"):
            await verify_product(client, SHOP_URL, "coolblue.nl", "Hoka Clifton", size="43")


def test_cloudflare_block_page_is_reported_as_blocked():
    from hub.agents.kairos.verify import _BLOCKED

    assert _BLOCKED.search("<title>Attention Required! | Cloudflare</title>")
    assert _BLOCKED.search("<html><head><title>Just a moment...</title>")


GOOGLE_DAY = date(2026, 12, 20)
TEST_KEY = "mock-credential-with/special+characters"
GOOGLE_DATA = json.loads((Path(__file__).parent / "fixtures" / "gflights_oneway.json").read_text())
GOOGLE_ORIGINS = ("EIN", "CRL", "NRN", "CGN", "MST", "LGG")
GOOGLE_QUERY = (GOOGLE_ORIGINS, ("KRK",), GOOGLE_DAY)


@pytest.fixture
def mock_serpapi(monkeypatch, settings):
    settings.serpapi_key = TEST_KEY
    monkeypatch.setattr(kairos, "get_settings", lambda: settings)
    monkeypatch.setattr(google, "_quota", {})
    monkeypatch.setattr(google, "_cache", {})
    client_class = httpx.AsyncClient

    def respond(handler):
        def client(**kwargs):
            return client_class(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(google.httpx, "AsyncClient", client)
        return settings

    return respond


def test_google_parses_recorded_one_way_fares():
    fares = google.parse_fares(GOOGLE_DATA, datetime.now(UTC))
    assert [fare.price_eur for fare in fares] == [224, 236, 259, 221, 229, 260, 345, 381, 1374]
    direct = fares[0]
    assert (direct.origin, direct.dest, direct.flight_no, direct.stops, direct.total_duration_min) == (
        "EIN", "KRK", "FR 5891", 0, 110,
    )
    assert direct.depart_at == datetime(2026, 12, 20, 19, 30)
    assert direct.arrive_at == datetime(2026, 12, 20, 21, 20)
    assert direct.booking_url.endswith("Flights%20to%20KRK%20from%20EIN%20on%202026-12-20%20one%20way")
    mixed = fares[4]
    assert (mixed.airline, mixed.stops, mixed.total_duration_min, mixed.source) == (
        "Eurowings + Austrian", 1, 1155, "google",
    )
    assert [(stop.airport, stop.minutes) for stop in mixed.layovers] == [("VIE", 1010)]
    assert " / " in mixed.flight_no
    assert fares[-1].stops == 2
    assert [stop.airport for stop in fares[-1].layovers] == ["MUC", "VIE"]


def _ryanair_fare(fare, price, **updates):
    return replace(fare, price_eur=price, raw_price=price, source="api",
                   booking_url=ryanair.booking_url(fare.origin, fare.dest, fare.depart_at.date()),
                   total_duration_min=None, **updates)


def test_ryanair_merge_matches_nonstrict_seconds_but_requires_same_minute_and_airports():
    fares = google.parse_fares(GOOGLE_DATA, datetime.now(UTC))
    ein, crl = fares[0], fares[3]
    exact = _ryanair_fare(ein, 223.99, depart_at=ein.depart_at.replace(second=47))
    other = _ryanair_fare(crl, 219.75, depart_at=crl.depart_at + timedelta(minutes=1))
    for_different_airport = _ryanair_fare(crl, 30, dest="WAW")
    connection = replace(ein, stops=1)
    merged = merge_ryanair([ein, crl, fares[4], connection], [exact, other, for_different_airport])
    assert [(fare.price_eur, fare.source) for fare in merged] == [
        (223.99, "api"), (221, "google"), (229, "google"), (224, "google"), (219.75, "api"), (30, "api"),
    ]
    assert merged[0].booking_url == exact.booking_url
    assert merged[0].total_duration_min == 110
    assert merged[0].flight_no == "FR 5891"


async def test_google_budget_counts_uncached_batch_and_falls_back_to_ryanair(mock_serpapi, monkeypatch):
    paths = []

    def respond(req):
        paths.append(req.url.path)
        assert req.url.path == "/account.json"
        return httpx.Response(200, json={"plan_searches_left": 16})

    settings = mock_serpapi(respond)
    request = request_data(category="flight", origin_airports=["EIN"], destination=["KRK"],
                           date_from=GOOGLE_DAY, date_to=GOOGLE_DAY + timedelta(days=1))
    airport_settings = KairosSettings(airports=KairosSettings().airports[:1])
    outbound, inbound = flight_queries(request, airport_settings, GOOGLE_DAY)
    results = await google.search_days(outbound, settings)

    async def recheck(origin, dest, start, end):
        assert (origin, dest, start, end) == ("EIN", "KRK", GOOGLE_DAY, request.date_to)
        return [_ryanair_fare(google.parse_fares(GOOGLE_DATA, datetime.now(UTC))[0], 223.99)]

    monkeypatch.setattr(ryanair, "search", recheck)
    offers, problems = await check_flights(outbound, inbound, results, request, airport_settings, RATES)
    assert paths == ["/account.json"]
    assert [offer["fare_eur"] for offer in offers] == [223.99]
    assert problems == [{"reason": "Google Flights monthly quota almost used (16 left)"}]
    assert (await KairosPlugin().status())["searches_left"] == 16


async def test_google_cache_and_account_expiry(mock_serpapi, monkeypatch, caplog):
    requests = []
    clock = 100.0
    monkeypatch.setattr(google, "monotonic", lambda: clock)
    caplog.set_level(logging.DEBUG)

    def respond(req):
        requests.append(req.url.path)
        if req.url.path == "/account.json":
            assert dict(req.url.params) == {"api_key": TEST_KEY}
            return httpx.Response(200, json={"plan_searches_left": 16, "api_key": TEST_KEY})
        assert req.url.path == "/search.json"
        assert dict(req.url.params) == {
            "engine": "google_flights", "departure_id": ",".join(GOOGLE_ORIGINS), "arrival_id": "KRK",
            "outbound_date": "2026-12-20", "type": "2", "currency": "EUR", "hl": "en", "gl": "nl",
            "api_key": TEST_KEY,
        }
        return httpx.Response(200, json=GOOGLE_DATA)

    settings = mock_serpapi(respond)

    async def search():
        return await google.search_google(list(GOOGLE_ORIGINS), ["KRK"], GOOGLE_DAY, settings)

    assert len(await search()) == 9
    assert google.searches_left(settings) == 15
    clock += google.ACCOUNT_TTL + 1
    assert len(await search()) == 9
    assert requests == ["/account.json", "/search.json"]
    assert google.searches_left(settings) is None
    clock += google.SEARCH_TTL
    assert len(await search()) == 9
    assert requests == ["/account.json", "/search.json"] * 2
    assert TEST_KEY not in caplog.text
    assert "api_key" not in caplog.text


@pytest.mark.parametrize("failure", ["http", "body", "timeout", "transport", "account"])
async def test_google_never_exposes_api_key_in_reasons(mock_serpapi, caplog, failure):
    caplog.set_level(logging.DEBUG)

    def respond(req):
        if req.url.path == "/account.json":
            if failure == "account":
                return httpx.Response(401, json={"error": str(req.url)})
            return httpx.Response(200, json={"plan_searches_left": 40})
        if failure == "http":
            return httpx.Response(500, json={"error": str(req.url)})
        if failure == "timeout":
            raise httpx.ReadTimeout(str(req.url), request=req)
        if failure == "transport":
            raise httpx.ConnectError(str(req.url), request=req)
        return httpx.Response(200, json={"error": str(req.url)})

    settings = mock_serpapi(respond)
    result = await google.search_google(["EIN"], ["KRK"], GOOGLE_DAY, settings)
    assert isinstance(result, FareResults)
    assert result.reason and not result.url and not result
    assert "api_key" not in result.reason + caplog.text
    assert TEST_KEY not in result.reason + caplog.text


def test_flight_dates_prefer_requested_days_and_cap_both_directions():
    start = date(2026, 12, 10)
    end = start + timedelta(days=1)
    assert sample_days(start, end, 20, start - timedelta(days=2)) == [
        date(2026, 12, day) for day in (10, 11, 9, 12, 8)
    ]
    assert sample_days(start, date(2027, 1, 31), 20, start) == [
        date(2026, 12, day) for day in (10, 11, 12, 13, 14)
    ]
    request = request_data(category="flight", origin_airports=["EIN"], destination=["KRK", "WAW"],
                           date_from=start, date_to=end, return_from=date(2026, 12, 20),
                           return_to=date(2026, 12, 30), flexible_days=20)
    outbound, inbound = flight_queries(request, KairosSettings(), start)
    assert len(outbound) == len(inbound) == 5
    assert outbound[0][:2] == tuple(reversed(inbound[0][:2]))
    assert outbound[0][0][0] == "EIN" and "CRL" in outbound[0][0]


@pytest.mark.parametrize("nonstop_only", [False, True])
async def test_round_trip_itinerary_and_bag_estimates(monkeypatch, nonstop_only):
    request = request_data(category="flight", origin_airports=["EIN"], destination=["KRK"],
                           date_from=GOOGLE_DAY, date_to=GOOGLE_DAY, return_from=date(2026, 12, 27),
                           return_to=date(2026, 12, 27), bags="cabin", nonstop_only=nonstop_only)
    settings = KairosSettings(airports=KairosSettings().airports[:1])
    outbound, inbound = flight_queries(request, settings, GOOGLE_DAY)
    direct = google.parse_fares(GOOGLE_DATA, datetime.now(UTC))[0]
    returning = replace(direct, origin="KRK", dest="EIN", depart_at=datetime(2026, 12, 27, 11),
                        arrive_at=datetime(2026, 12, 27, 13), booking_url="https://www.google.com/travel/flights")
    lufthansa = replace(direct, airline="Lufthansa", carriers=("Lufthansa",))
    connection = replace(returning, airline="Lufthansa", carriers=("Lufthansa",), stops=1)
    results = {outbound[0]: [direct, lufthansa], inbound[0]: [returning, connection]}

    async def recheck(origin, dest, start, end):
        fare = direct if origin == "EIN" else returning
        return [_ryanair_fare(fare, 100)]

    monkeypatch.setattr(ryanair, "search", recheck)
    offers, problems = await check_flights(outbound, inbound, results, request, settings, RATES)
    assert not problems
    ryanair_offer, *other = offers
    assert (ryanair_offer["fare_eur"], ryanair_offer["bag_fee_eur_est"], ryanair_offer["total_eur"]) == (200, 50, 250)
    assert ryanair_offer["price_note"] is None
    assert ryanair_offer["source"] == "api"
    assert "dateIn=2026-12-27" in ryanair_offer["url"]
    assert ryanair_offer["airport_travel_estimate"] and ryanair_offer["airport"]["minutes"] == 105
    if nonstop_only:
        assert not other
    else:
        lufthansa_offer, = other
        assert lufthansa_offer["return_stops"] == 1
        assert lufthansa_offer["return_url"] == returning.booking_url
        assert lufthansa_offer["bag_fee_eur_est"] == 0
        assert lufthansa_offer["bag_note"] == "cabin bag usually included"
        checked_request = request.model_copy(update={"bags": "checked"})
        checked_offers, _ = await check_flights(outbound, inbound, results, checked_request, settings, RATES)
        assert checked_offers[1]["bag_fee_eur_est"] == 70


async def test_flight_chat_rechecks_ryanair_and_publishes_nearby_alternatives(monkeypatch):
    start = date.today() + timedelta(days=2)
    request = request_data(category="flight", query="Eindhoven to Kraków", origin_airports=["EIN"],
                           destination=["KRK"], date_from=start, date_to=start, bags="cabin", nonstop_only=True)
    settings = KairosSettings(airports=KairosSettings().airports[:3])
    ein, lufthansa, _, crl, *_ = google.parse_fares(GOOGLE_DATA, datetime.now(UTC))

    def move(fare):
        return replace(fare, depart_at=datetime.combine(start, fare.depart_at.time()),
                       arrive_at=datetime.combine(start, fare.arrive_at.time()))

    ein, lufthansa, crl = map(move, (ein, lufthansa, crl))
    lufthansa = replace(lufthansa, origin="EIN", price_eur=100, raw_price=100)

    async def model(prompt, schema, **kwargs):
        assert kwargs["label"] == "kairos:parse" and not kwargs["search"]
        assert "nonstop_only" in schema["properties"] and "direct flights only" in prompt
        return SimpleNamespace(output=request.model_dump(mode="json"))

    async def google_search(queries, _):
        assert queries == [(("EIN", "CRL", "NRN"), ("KRK",), start)]
        return {queries[0]: [ein, lufthansa, crl]}

    async def recheck(origin, dest, lower, upper):
        assert dest == "KRK" and lower == upper == start
        return {"EIN": [_ryanair_fare(ein, 223.99)], "CRL": [_ryanair_fare(crl, 199.50)], "NRN": []}[origin]

    async def rates(*args):
        return RATES

    monkeypatch.setattr(kairos, "load_settings", lambda: settings)
    monkeypatch.setattr(kairos, "run_codex", model)
    monkeypatch.setattr(FxCache, "get", rates)
    monkeypatch.setattr(google, "search_days", google_search)
    monkeypatch.setattr(ryanair, "search", recheck)
    events = [event async for event in KairosPlugin().chat("Search from Eindhoven, direct only")]
    assert [body["text"] for name, body in events if name == "status"] == [
        "Reading your deal request…", "Searching Google Flights…", "Re-checking Ryanair prices…",
    ]
    assert [event for event, _ in events][-2:] == ["offers", "done"]
    payload, summary = events[-2][1], events[-1][1]["text"]
    offer, = payload["offers"]
    assert offer["stops"] == 0 and offer["duration_min"] == 110 and offer["total_eur"] == 248.99
    nearby, = payload["alternatives"]
    assert nearby["airport"]["iata"] == "CRL" and nearby["saving_eur"] == 24.49
    expected = f"Top 1 of 1 flights. Cheapest: Ryanair EIN→KRK {start:%a} {start.day} {start:%b} 19:30, €223.99 + bag est. €25."
    assert summary == expected + f" Also: Brussels-Charleroi {start.day} {start:%b} €224.50, 180 min away."
    with session() as db:
        brief = db.exec(select(Brief)).one()
        assert brief.data == payload
        assert brief.sources[-1]["url"] == nearby["url"]

    expired = nearby | {"read_at": (datetime.now(UTC) - timedelta(minutes=16)).isoformat()}
    view = current_prices({"agent": "kairos", "data": payload | {"alternatives": [expired]}, "summary": summary})
    assert not view["data"]["alternatives"]
    assert view["data"]["offers"] == payload["offers"]
    assert "expired" in view["summary"]
