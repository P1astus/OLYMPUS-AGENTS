"""Calculate destination costs for one item under Kairos's estimate model."""

from .fx import Rates
from .models import DutyClass
from .settings import Country, KairosSettings, Shop


def landed_cost(
    price_eur: float, currency: str, shipping: float | None, destination: Country,
    shop: Shop, duty_class: DutyClass, settings: KairosSettings, fx: Rates,
) -> tuple[dict | None, str | None]:
    if destination not in shop.ships_to:
        return None, f"doesn't ship to {destination}"

    estimates = []
    if shipping is None:
        shipping_eur = settings.default_shipping[destination]
        estimates.append("Default shipping estimate")
    else:
        shipping_eur = fx.euros(shipping, currency)
        estimates.append("Public shipping quote; destination and seller terms can vary")

    item, vat, duty, fees = price_eur, 0.0, 0.0, 0.0
    vat_rate = settings.vat_rates[destination]
    if shop.eu:
        if shop.country not in settings.vat_rates:
            return None, f"No VAT rate configured for {shop.country}"
        item = price_eur / (1 + settings.vat_rates[shop.country])
        vat = item * vat_rate
        if destination != shop.country:
            estimates.append("Destination VAT estimate")
    elif shop.ddp:
        estimates.append("Taxes and duties assumed included in the listed price (DDP)")
    else:
        if duty_class not in settings.duty_rates:
            return None, f"No duty estimate configured for {duty_class}"
        customs_value = price_eur + shipping_eur
        # Since July 2026 the EU charges a flat duty per item on consignments up to EUR 150.
        duty = customs_value * settings.duty_rates[duty_class] if customs_value > 150 else settings.low_value_duty_eur
        vat = (customs_value + duty) * vat_rate
        fees = settings.handling_fee_eur
        estimates.extend(["Import duty estimate", "Import VAT estimate", "Handling fee estimate"])
        if customs_value <= 150:
            estimates.append("EU flat low-value duty per item")

    return {
        "item_eur": round(item, 2), "shipping_eur": round(shipping_eur, 2),
        "vat_eur": round(vat, 2), "duty_eur": round(duty, 2), "fees_eur": round(fees, 2),
        "total_eur": round(item + shipping_eur + vat + duty + fees, 2), "estimates": estimates,
    }, None
