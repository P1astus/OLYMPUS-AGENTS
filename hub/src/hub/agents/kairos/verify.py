"""Read product prices and availability from public product documents."""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from .models import safe_text
from .public import domain_matches, public_get

_BLOCKED = re.compile(
    r"verify (?:that )?you are (?:a )?human|robot check|captcha challenge|access denied"
    r"|attention required! \| cloudflare|<title>just a moment\.\.\.</title>|cf-challenge|challenge-platform",
    re.I,
)
_WORD = re.compile(r"[^\W_]+")
_GENERIC = {"find", "show", "buy", "best", "cheap", "from", "with", "new", "used", "refurbished", "offer",
            "price", "deal", "under", "and", "the", "for", "size", "europe", "shipping", "laptop", "shoes",
            "jacket", "phone", "headphones", "camera", "naar", "voor", "nieuw", "goedkoop"}
_OUT = {"outofstock", "soldout", "discontinued", "preorder", "presale", "backorder", "unavailable", "false"}
BOT_PROTECTION = "Blocked by the shop's bot protection"


class ProductPage(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.title = ""
        self.meta: dict[str, str] = {}
        self.items: dict[str, str] = {}
        self.documents = []
        self._capture = None
        self._parts = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title" or (tag == "script" and attrs.get("type") in {"application/ld+json", "application/json"}):
            self._capture, self._parts = tag, []
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if tag == "meta" and key and attrs.get("content"):
            self.meta[key] = attrs["content"]
        for item in (attrs.get("itemprop") or "").split():
            value = attrs.get("content") or attrs.get("href") or attrs.get("value")
            if value:
                self.items[item] = value
            elif item == "price":
                self._capture, self._parts = (tag, item), []

    def handle_data(self, data):
        if self._capture:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if self._capture == tag or (isinstance(self._capture, tuple) and self._capture[0] == tag):
            content = "".join(self._parts).strip()
            if tag == "title":
                self.title = content
            elif tag == "script":
                try:
                    self.documents.append(json.loads(content))
                except ValueError:
                    pass
            else:
                self.items[self._capture[1]] = content
            self._capture, self._parts = None, []


@dataclass(frozen=True)
class ProductPrice:
    price: float
    currency: str
    title: str
    final_url: str
    read_at: datetime
    condition: str | None
    business_seller: bool
    private_seller: bool
    seller: str | None
    seller_rating: float | None


def money(value) -> float | None:
    if isinstance(value, str):
        value = re.sub(r"[\s€£$]", "", value)
        if "," in value and "." in value:
            decimal_separator = "," if value.rfind(",") > value.rfind(".") else "."
            grouping_separator = "." if decimal_separator == "," else ","
            value = value.replace(grouping_separator, "").replace(decimal_separator, ".")
        elif "," in value:
            value = value.replace(",", "." if len(value.rsplit(",", 1)[-1]) <= 2 else "")
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        amount = float(value)
    except ValueError:
        return None
    return amount if 0 < amount < float("inf") else None


def _nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from _nodes(item)
    elif isinstance(value, dict):
        yield value
        yield from _nodes(value.get("@graph"))
        yield from _nodes(value.get("mainEntity"))
        yield from _nodes(value.get("hasVariant"))


def _types(node) -> set[str]:
    types = node.get("@type", [])
    if isinstance(types, str):
        types = [types]
    if not isinstance(types, list):
        return set()
    return {urlsplit(kind).path.rsplit("/", 1)[-1] for kind in types if isinstance(kind, str)}


def _check_title(title: str, query: str) -> bool:
    requested = {word for word in _WORD.findall(query.casefold()) if len(word) >= 3} - _GENERIC
    words = set(_WORD.findall(title.casefold()))
    return bool(requested & words)


def _term(value) -> str:
    if not isinstance(value, (str, bool)):
        return ""
    return str(value).rstrip("/").rsplit("/", 1)[-1].casefold()


def _same_size(value, size: str) -> bool:
    if isinstance(value, list):
        return any(_same_size(entry, size) for entry in value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("value")
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return False
    return str(value).strip().casefold().removeprefix("eu ") == size.strip().casefold().removeprefix("eu ")


def extract_price(html: str, query: str, url: str, read_at: datetime, *, size: str | None = None) -> ProductPrice:
    page = ProductPage(html)
    products = [row for row in _nodes(page.documents) if "Product" in _types(row)]
    title = page.title or page.meta.get("og:title") or next(
        (item["name"] for item in products if isinstance(item.get("name"), str)), "",
    )
    if not _check_title(title, query):
        raise ValueError("Page title does not match the search query.")

    if size is not None:
        if any(product.get("size") for product in products):
            products = [product for product in products if _same_size(product.get("size"), size)]
            if not products:
                raise ValueError("Requested size was not found on the product page.")
        elif not _same_size(page.items.get("size") or page.meta.get("product:size"), size):
            raise ValueError("Requested size could not be verified on the product page.")

    offers = []
    for product in products:
        product_name = product.get("name")
        if isinstance(product_name, str) and not _check_title(product_name, query):
            continue
        entries = product.get("offers") or []
        for offer in entries if isinstance(entries, list) else [entries]:
            if isinstance(offer, dict) and "AggregateOffer" not in _types(offer):
                offers.append(offer)

    availability = page.items.get("availability") or page.meta.get("product:availability")
    if _term(availability) in _OUT or (offers and all(_term(row.get("availability")) in _OUT for row in offers)):
        raise ValueError("Out of stock.")

    available = [row for row in offers if _term(row.get("availability")) not in _OUT]
    prices = {(amount, row["priceCurrency"].upper(), _term(row.get("itemCondition")))
              for row in available if (amount := money(row.get("price"))) is not None
              and isinstance(row.get("priceCurrency"), str)}
    if len(prices) > 1:
        raise ValueError("Multiple page prices or conditions could not be tied to one offer.")
    if len(available) < len(offers) and not prices:
        raise ValueError("Could not tie the fallback price to an in-stock offer.")

    if prices:
        price, currency, condition = prices.pop()
    elif size is not None and any(product.get("size") for product in products):
        raise ValueError("No readable price for the requested size.")
    else:
        price = money(page.meta.get("product:price:amount"))
        currency = page.meta.get("product:price:currency", "")
        if price is None or not currency:
            price = money(page.items.get("price"))
            currency = page.items.get("priceCurrency", "") or page.meta.get("product:price:currency", "")
        condition = _term(page.items.get("itemCondition"))
    currency = currency.strip().upper()
    if price is None or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("No readable price and currency on the product page.")

    sellers = [row["seller"] for row in available if isinstance(row.get("seller"), dict)]
    seller_types = [_types(seller) for seller in sellers]
    business = any(kinds & {"Organization", "Corporation", "LocalBusiness", "OnlineStore", "Store"}
                   for kinds in seller_types) or bool(re.search(
        r'"(?:isBusinessSeller|businessSeller)"\s*:\s*true\b|(?:sprzedaje firma|sprzedaż przez firmę)',
        html, re.I,
    ))
    private = any("Person" in kinds for kinds in seller_types) or bool(re.search(
        r'"(?:isBusinessSeller|businessSeller)"\s*:\s*false\b|sprzedaje osoba prywatna', html, re.I,
    ))
    business = business and not private
    condition_label = {
        "newcondition": "new", "usedcondition": "used", "refurbishedcondition": "refurbished",
        "damagedcondition": "used",
    }.get(condition)
    seller_name, seller_rating = None, None
    for seller in sellers:
        if "Person" in _types(seller) or not business:
            continue
        if isinstance(seller.get("name"), str):
            seller_name = safe_text(seller["name"])[:120]
        rating = seller.get("aggregateRating")
        if isinstance(rating, dict) and isinstance(rating.get("ratingValue"), (str, int, float)):
            seller_rating = money(str(rating["ratingValue"]).removesuffix("%"))
        break
    if business and seller_rating is None and (match := re.search(
        r'"(?:sellerRating|positiveFeedbackPercentage)"\s*:\s*"?([0-9]+(?:[.,]\d+)?)', html, re.I,
    )):
        seller_rating = money(match[1])
    return ProductPrice(price, currency, safe_text(title)[:250], url, read_at, condition_label,
                        business, private, seller_name, seller_rating)


async def verify_product(
    client: httpx.AsyncClient, url: str, domain: str, query: str, *, size: str | None = None,
) -> ProductPrice:
    try:
        async with asyncio.timeout(15):
            response = await public_get(client, url, domain)
        status, html, final_url = response.status_code, response.text, str(response.url)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ValueError("Product page request failed or timed out.") from exc
    read_at = datetime.now(UTC)
    if not domain_matches(final_url, domain):
        raise ValueError("Product page redirected off the approved shop domain.")
    if status in {403, 429} or _BLOCKED.search(html[:12000]):
        raise ValueError(f"{BOT_PROTECTION}; open the link to see the price.")
    if not 200 <= status < 300:
        raise ValueError(f"Shop page could not be read (HTTP {status}).")
    return extract_price(html, query, final_url, read_at, size=size)
