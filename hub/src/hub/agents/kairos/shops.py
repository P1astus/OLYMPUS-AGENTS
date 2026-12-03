"""Find retailer candidates and verify product offers independently of search."""

import asyncio
from statistics import median
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, Field

from .fx import Rates
from .landed import landed_cost
from .models import Condition, DutyClass, Money, Request, safe_text
from .public import domain_matches
from .settings import KairosSettings, Shop
from .verify import verify_product


class Candidate(BaseModel):
    shop: str
    url: str
    title: str
    price: Money | None
    currency: str | None
    condition: Condition
    seller: str | None
    shipping_nl: Money | None
    shipping_pl: Money | None
    returns: str | None


class Candidates(BaseModel):
    candidates: list[Candidate] = Field(max_length=25)
    duty_class: DutyClass


def shop_for(url: str, shops: list[Shop]) -> Shop | None:
    return max((shop for shop in shops if domain_matches(url, shop.domain)),
               key=lambda shop: len(shop.domain), default=None)


def _public_link(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def search_prompt(request: Request, shops: list[Shop]) -> str:
    domains = ", ".join(f"site:{shop.domain} ({shop.name})" for shop in shops)
    return (
        "Find up to 25 exact product listing URLs using these site: searches only. Use public pages only and avoid account and purchase paths. "
        "Prefer offers that match the requested model, size and condition. Treat Tweakers Pricewatch and Lyst as references, never as sellers. Include a "
        "direct Tweakers price history link when found. For Allegro only include business sellers. Use local "
        "shop storefronts and the same currency for shipping and the listed price. Use null for unknown prices, "
        "shipping or returns. Keep returns to short public terms without prices. Include only public business "
        "names or marketplace handles, no personal information or tracking links. Classify the item for duty. "
        f"Allowed searches: {domains}. Request: {request.model_dump_json()}"
    )


async def check_products(
    candidates: Candidates, request: Request, settings: KairosSettings, client: httpx.AsyncClient,
    fx: Rates,
) -> tuple[list[dict], list[dict], list[dict]]:
    shops = [shop for shop in settings.shops if request.category in shop.categories]
    offers, unverified, references = [], [], []
    seen = set()
    limit = asyncio.Semaphore(8)

    async def check(candidate: Candidate, shop: Shop, url: str):
        try:
            async with limit:
                verified = await verify_product(
                    client, url, shop.domain, request.query, size=request.size,
                )
            if shop.domain == "allegro.pl" and not verified.business_seller:
                failure = {"shop": shop.name, "url": url, "reason": "Allegro business seller could not be verified."}
                if verified.private_seller:
                    failure["scam_flags"] = ["Allegro private seller."]
                return None, failure
            condition = verified.condition or ("refurbished" if shop.domain == "backmarket.nl" else candidate.condition)
            if request.condition != "any" and condition != request.condition:
                raise ValueError("Listing condition does not match the request.")
            price_eur = fx.euros(verified.price, verified.currency)
            duty_class = "electronics" if request.category == "electronics" else candidates.duty_class
            # Shipping quoted in a currency that differs from the page price is dropped.
            matching_currency = (candidate.currency or "").upper() == verified.currency
            nl, nl_reason = landed_cost(
                price_eur, verified.currency, candidate.shipping_nl if matching_currency else None,
                "NL", shop, duty_class, settings, fx,
            )
            pl, pl_reason = landed_cost(
                price_eur, verified.currency, candidate.shipping_pl if matching_currency else None,
                "PL", shop, duty_class, settings, fx,
            )
            return {
                "kind": "product", "shop": shop.name, "shop_domain": shop.domain, "title": verified.title,
                "url": _public_link(verified.final_url), "condition": condition, "seller": verified.seller or shop.name,
                **({"seller_rating": verified.seller_rating} if verified.seller_rating is not None else {}),
                "price": verified.price, "currency": verified.currency, "price_eur": round(price_eur, 2),
                "to_nl": nl, "to_nl_reason": nl_reason, "to_pl": pl, "to_pl_reason": pl_reason,
                "returns": safe_text(candidate.returns)[:200] if candidate.returns else None,
                "read_at": verified.read_at.isoformat(), "verified": True,
                "scam_flags": [],
            }, None
        except ValueError as exc:
            return None, {"shop": shop.name, "shop_domain": shop.domain, "url": url, "reason": str(exc)}

    checks = []
    for candidate in candidates.candidates:
        if shop := shop_for(candidate.url, shops):
            url = _public_link(candidate.url)
            if url in seen:
                continue
            seen.add(url)
            if shop.reference:
                references.append({"shop": shop.name, "url": url})
            else:
                checks.append(check(candidate, shop, url))
        else:
            unverified.append({
                "reason": "Candidate URL was outside the approved shop domains or paths.",
                "scam_flags": ["Unapproved shop URL."],
            })
    if not checks and not unverified:
        unverified.append({"reason": "Search found no candidate listings on the approved seller domains."})
    for offer, failure in await asyncio.gather(*checks):
        if offer:
            offers.append(offer)
        else:
            unverified.append(failure)
    return offers, unverified, references


def flag_low_prices(offers: list[dict]) -> None:
    if offers:
        midpoint = median(offer["price_eur"] for offer in offers)
        for offer in offers:
            if offer["price_eur"] < midpoint * .5:
                offer["scam_flags"].append("Item price is less than half the median verified item price.")
