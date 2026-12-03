"""Apply the verification window when returning persisted deal results."""

from datetime import datetime

from .models import fresh, product_offer_groups

EXPIRED = "Price verification expired. Run a new search for current prices."


def current_prices(brief: dict) -> dict:
    if brief["agent"] != "kairos":
        return brief
    data = brief["data"]
    current_data, expired = data.copy(), []
    for key in ("offers", "alternatives"):
        if key not in data:
            continue
        current = []
        for offer in data[key]:
            try:
                recently_read = fresh(datetime.fromisoformat(offer["read_at"]))
            except (KeyError, ValueError, TypeError):
                recently_read = False
            if recently_read:
                current.append(offer)
            else:
                expired.append({"url": offer["url"], "reason": EXPIRED})
        current_data[key] = current
    if not expired:
        return brief
    current_data["unverified"] = data.get("unverified", []) + expired
    if "offer_groups" in data:
        current_data["offer_groups"] = product_offer_groups(current_data.get("offers", []))
    return brief | {"summary": EXPIRED, "body": EXPIRED, "data": current_data}


def history_text(role: str, text: str) -> str:
    # Chat rows have no offer timestamps. The deal brief carries price verification.
    if role == "assistant" and "€" in text and (text.startswith("Top ") or " Also: " in text):
        return "Deal search complete. Open the deal brief for current prices."
    return text
