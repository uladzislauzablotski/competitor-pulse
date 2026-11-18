from __future__ import annotations

import pytest

from app.normalize.listing import CanonicalListing, normalize_listing
from app.normalize.price import FREE, Period, PriceKind, parse_price
from app.normalize.text import canonicalize_text

# ---------------------------------------------------------------- text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Track leads & deals in one place.", "Track leads & deals in one place."),
        ("Track leads &amp; deals in one place.", "Track leads & deals in one place."),
        ("Track&nbsp;leads & deals", "Track leads & deals"),
        ("Track leads", "Track leads"),
        ("  Acme CRM ", "Acme CRM"),
        ("Acme CRM\n", "Acme CRM"),
        ("Simple  CRM   for  small teams", "Simple CRM for small teams"),
        ("Acme​CRM", "AcmeCRM"),
        ("ACME crm", "ACME crm"),  # case preserved
    ],
)
def test_canonicalize_text_variants(raw: str, expected: str) -> None:
    assert canonicalize_text(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "\n", 42, ["x"], {"a": 1}])
def test_canonicalize_text_missing(raw: object) -> None:
    assert canonicalize_text(raw) is None


# ---------------------------------------------------------------- price


@pytest.mark.parametrize(
    ("raw", "minor", "currency", "period", "display"),
    [
        ("$39/mo", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$39 / month", 3900, "USD", Period.MONTH, "$39/mo"),
        ("USD 39 per month", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$39.00/mo", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$ 39/mo", 3900, "USD", Period.MONTH, "$39/mo"),
        ("€8/seat/mo", 800, "EUR", Period.SEAT_MONTH, "€8/seat/mo"),
        ("€8 / seat / month", 800, "EUR", Period.SEAT_MONTH, "€8/seat/mo"),
        ("EUR 8 per seat per month", 800, "EUR", Period.SEAT_MONTH, "€8/seat/mo"),
        ("€8.00/seat/mo", 800, "EUR", Period.SEAT_MONTH, "€8/seat/mo"),
        ("€96/yr", 9600, "EUR", Period.YEAR, "€96/yr"),
        ("€96 / year", 9600, "EUR", Period.YEAR, "€96/yr"),
        ("EUR 96 per year", 9600, "EUR", Period.YEAR, "€96/yr"),
        ("£12/mo", 1200, "GBP", Period.MONTH, "£12/mo"),
        ("CHF 39/mo", 3900, "CHF", Period.MONTH, "CHF 39/mo"),
        ("CHF 39 per month", 3900, "CHF", Period.MONTH, "CHF 39/mo"),
        ("39 USD/mo", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$19.50/mo", 1950, "USD", Period.MONTH, "$19.50/mo"),
        ("$19.5/mo", 1950, "USD", Period.MONTH, "$19.50/mo"),
        ("$1,299.00/yr", 129900, "USD", Period.YEAR, "$1299/yr"),
        ("$12,000/yr", 1200000, "USD", Period.YEAR, "$12000/yr"),
        ("€39,50/mo", 3950, "EUR", Period.MONTH, "€39.50/mo"),
        ("$39/MO", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$39 PER MONTH", 3900, "USD", Period.MONTH, "$39/mo"),
        ("$39", 3900, "USD", Period.MONTH, "$39/mo"),
    ],
)
def test_parse_price_amount_formats(raw: str, minor: int, currency: str, period: Period, display: str) -> None:
    price = parse_price(raw)
    assert price is not None
    assert price.kind is PriceKind.AMOUNT
    assert (price.amount_minor, price.currency, price.period, price.display) == (minor, currency, period, display)


@pytest.mark.parametrize(
    "raw", ["Free", "free", "Free forever", "FREE FOREVER", "$0/mo", "€0/seat/mo", "USD 0 per month"]
)
def test_parse_price_free_variants(raw: str) -> None:
    assert parse_price(raw) == FREE


@pytest.mark.parametrize(
    "raw",
    ["$39/week", "$39 per user", "Contact sales", "from $39", "$39/mo + VAT", "39/mo", "$39 USD/mo", "usd 39/mo"],
)
def test_parse_price_unparsed_keeps_canonical_text(raw: str) -> None:
    price = parse_price(raw)
    assert price is not None
    assert price.kind is PriceKind.UNPARSED
    assert price.display == canonicalize_text(raw)


@pytest.mark.parametrize("raw", [None, "", "  ", 39, True, []])
def test_parse_price_missing(raw: object) -> None:
    assert parse_price(raw) is None


def test_parse_price_structured_object() -> None:
    price = parse_price({"amount": 39, "currency": "USD", "period": "month"})
    assert price is not None
    assert price.display == "$39/mo"


def test_parse_price_all_source_variants_hash_equal() -> None:
    variants = ["$39/mo", "$39 / month", "USD 39 per month", "$39.00/mo"]
    hashes = {CanonicalListing(price=parse_price(v)).content_hash() for v in variants}
    assert len(hashes) == 1


# ---------------------------------------------------------------- listing

NOISY = {
    "promoBanner": "Spring sale: 20% off annual plans",
    "renderedAt": "2026-11-17T10:00:00Z",
    "requestId": "5b0d…",
    "viewerCount": 117,
    "cache": {"hit": True, "ageSeconds": 12},
    "id": "acme-crm",
}


def test_normalize_listing_drops_noise_and_ignores_key_order() -> None:
    a = normalize_listing(
        {
            **NOISY,
            "title": "Acme CRM",
            "tagline": "Simple CRM for small teams",
            "price": "$39/mo",
            "description": "Track leads & deals.",
        }
    )
    b = normalize_listing(
        {
            "description": "Track leads &amp; deals.\n",
            "price": "USD 39 per month",
            "tagline": "  Simple  CRM for small teams ",
            "title": "Acme CRM",
            "promoBanner": "Webinar Thursday",
            "viewerCount": 3,
        }
    )
    assert a.missing == frozenset()
    assert a.listing.content_hash() == b.listing.content_hash()


@pytest.mark.parametrize("damage", [None, "", "   "])
def test_normalize_listing_reports_missing(damage: object) -> None:
    obs = normalize_listing({"title": "Acme", "tagline": damage, "price": "$1/mo", "description": "d"})
    assert obs.missing == frozenset({"tagline"})
    assert obs.listing.tagline is None


def test_normalize_listing_all_missing_is_empty() -> None:
    assert normalize_listing({"promoBanner": "x"}).is_empty


def test_canonical_json_shape() -> None:
    listing = CanonicalListing(title="A", tagline=None, price=parse_price("$39/mo"), description="d")
    assert listing.canonical_json() == (
        '{"description":"d","price":{"amount_minor":3900,"currency":"USD","kind":"amount","period":"month"},'
        '"tagline":null,"title":"A"}'
    )


@pytest.mark.parametrize("text", ["Sales&regulatory", "R&D", "A & B", "Copy&paste;", "AT&T", "a&ltb", "&copy 2026"])
def test_canonicalize_text_entity_variants_hash_equal(text: str) -> None:
    """The source sometimes sends '&' as '&amp;': both variants must canonicalize identically."""
    assert canonicalize_text(text) == canonicalize_text(text.replace("&", "&amp;"))
