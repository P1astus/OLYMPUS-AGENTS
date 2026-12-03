"""Editable Kairos defaults stored in the agent settings table."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from hub.core.db import AgentSetting, session

from .models import DutyClass, IATA, Money
from .public import domain_matches

Country = Literal["NL", "PL"]


class Airport(BaseModel):
    iata: IATA
    name: str
    minutes: int = Field(ge=0)
    mode: Literal["train", "car"]


class BagFees(BaseModel):
    cabin: Money
    checked: Money


class Shop(BaseModel):
    name: str
    domain: str
    country: str = Field(pattern=r"^[A-Z]{2}$")
    eu: bool
    categories: list[Literal["electronics", "designer"]]
    ships_to: list[Country]
    ddp: bool = False
    reference: bool = False

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, domain: str) -> str:
        domain = domain.lower().strip().rstrip(".")
        if not domain_matches(f"https://{domain}", domain):
            raise ValueError("Enter a public shop domain without a path or port.")
        return domain


def default_shops() -> list[Shop]:
    electronics = [
        ("Tweakers Pricewatch", "tweakers.net", "NL", ("NL",)),
        ("Coolblue", "coolblue.nl", "NL", ("NL",)),
        ("MediaMarkt NL", "mediamarkt.nl", "NL", ("NL",)),
        ("Bol", "bol.com", "NL", ("NL",)),
        ("Amazon.nl", "amazon.nl", "NL", ("NL",)),
        ("Amazon.de", "amazon.de", "DE", ("NL", "PL")),
        ("Alternate", "alternate.nl", "NL", ("NL",)),
        ("Megekko", "megekko.nl", "NL", ("NL",)),
        ("Back Market", "backmarket.nl", "NL", ("NL",)),
        ("x-kom", "x-kom.pl", "PL", ("PL",)),
        ("Media Expert", "mediaexpert.pl", "PL", ("PL",)),
        ("RTV Euro AGD", "euro.com.pl", "PL", ("PL",)),
        ("Morele", "morele.net", "PL", ("PL",)),
        ("Allegro", "allegro.pl", "PL", ("NL", "PL")),
    ]
    designer = [
        ("Farfetch", "farfetch.com", "NL", ("NL", "PL")),
        ("Mytheresa", "mytheresa.com", "DE", ("NL", "PL")),
        ("SSENSE", "ssense.com", "CA", ("NL", "PL")),
        ("END.", "endclothing.com", "GB", ("NL", "PL")),
        ("Vestiaire Collective", "vestiairecollective.com", "FR", ("NL", "PL")),
        ("Grailed", "grailed.com", "US", ("NL", "PL")),
        ("Vitkac", "vitkac.com", "PL", ("NL", "PL")),
        ("Moliera2", "moliera2.com", "PL", ("PL",)),
        ("Zalando.pl", "zalando.pl", "PL", ("PL",)),
        ("Zalando Lounge", "zalando-lounge.pl", "PL", ("PL",)),
        ("Lyst", "lyst.com", "GB", ("NL", "PL")),
    ]
    return [
        Shop(name=name, domain=domain, country=country, eu=country not in {"CA", "GB", "US"},
             categories=[category], ships_to=list(destinations), ddp=name in {"SSENSE", "END."},
             reference=name in {"Tweakers Pricewatch", "Lyst"})
        for category, rows in (("electronics", electronics), ("designer", designer))
        for name, domain, country, destinations in rows
    ]


class KairosSettings(BaseModel):
    home_city: str = "Amsterdam"
    airports: list[Airport] = [
        Airport(iata="EIN", name="Eindhoven", minutes=105, mode="train"),
        Airport(iata="CRL", name="Brussels-Charleroi", minutes=180, mode="car"),
        Airport(iata="NRN", name="Weeze", minutes=140, mode="car"),
        Airport(iata="CGN", name="Cologne/Bonn", minutes=180, mode="car"),
        Airport(iata="LGG", name="Liège", minutes=180, mode="car"),
        Airport(iata="AMS", name="Amsterdam", minutes=20, mode="train"),
        Airport(iata="BRU", name="Brussels", minutes=145, mode="train"),
    ]
    polish_airports: list[IATA] = ["KRK", "KTW", "WMI", "WAW", "WRO", "GDN", "POZ"]
    bag_fees: dict[str, BagFees] = {
        "Ryanair": BagFees(cabin=25, checked=40),
        "Wizz Air": BagFees(cabin=28, checked=50),
        "easyJet": BagFees(cabin=30, checked=44),
        "Transavia": BagFees(cabin=25, checked=40),
        "Vueling": BagFees(cabin=25, checked=45),
        "Volotea": BagFees(cabin=25, checked=40),
        "Eurowings": BagFees(cabin=22, checked=35),
        "Norwegian": BagFees(cabin=20, checked=35),
    }
    full_service_checked_bag_eur: Money = 35
    # Add a brand's verified EU storefront here to enable its domain for designer searches.
    shops: list[Shop] = Field(default_factory=default_shops)
    vat_rates: dict[str, Money] = {
        "PL": .23, "NL": .21, "DE": .19, "FR": .20, "IT": .22, "ES": .21,
    }
    duty_rates: dict[DutyClass, Money] = {
        "electronics": 0, "clothing": .12, "footwear": .08, "textile_footwear": .17,
        "bags": .03, "watches": .045, "jewellery": .025,
    }
    handling_fee_eur: Money = 17.50
    low_value_duty_eur: float = Field(default=3.0, ge=0)  # EU flat duty per item under EUR 150 (from 2026-07-01)
    default_shipping: dict[Country, Money] = {"NL": 6.95, "PL": 4.99}
    max_offers: int = Field(default=5, ge=1, le=5)

    @model_validator(mode="after")
    def required_rates(self):
        if not {"NL", "PL"} <= self.vat_rates.keys() or not {"NL", "PL"} <= self.default_shipping.keys():
            raise ValueError("Supply VAT and default shipping for NL and PL.")
        if len({airport.iata for airport in self.airports}) != len(self.airports):
            raise ValueError("Airport codes must be unique.")
        if len({shop.domain for shop in self.shops}) != len(self.shops):
            raise ValueError("Shop domains must be unique.")
        return self


def load_settings() -> KairosSettings:
    with session() as db:
        row = db.get(AgentSetting, "kairos")
        return KairosSettings.model_validate(row.data) if row else KairosSettings()
