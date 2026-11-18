"""Conversions between ORM rows and domain value objects."""

from __future__ import annotations

from app.db.models import ListingVersion
from app.normalize.listing import CanonicalListing
from app.normalize.price import Period, Price, PriceKind


def version_to_listing(row: ListingVersion | None) -> CanonicalListing | None:
    if row is None:
        return None
    price: Price | None = None
    if row.price_kind is not None and row.price_display is not None:
        price = Price(
            kind=PriceKind(row.price_kind),
            display=row.price_display,
            amount_minor=row.price_amount_minor,
            currency=row.price_currency,
            period=Period(row.price_period) if row.price_period else None,
        )
    return CanonicalListing(title=row.title, tagline=row.tagline, price=price, description=row.description)


def listing_columns(listing: CanonicalListing) -> dict[str, object]:
    price = listing.price
    return {
        "content_hash": listing.content_hash(),
        "title": listing.title,
        "tagline": listing.tagline,
        "description": listing.description,
        "price_kind": str(price.kind) if price else None,
        "price_amount_minor": price.amount_minor if price else None,
        "price_currency": price.currency if price else None,
        "price_period": str(price.period) if price and price.period else None,
        "price_display": price.display if price else None,
    }
