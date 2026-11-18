"""Raw listing → canonical listing (PRD-003 FR-1, FR-9, FR-10). Pure."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal

from app.normalize.price import Price, parse_price
from app.normalize.text import canonicalize_text

Field = Literal["title", "tagline", "price", "description"]
FIELDS: tuple[Field, ...] = ("title", "tagline", "price", "description")
TEXT_FIELDS: tuple[Field, ...] = ("title", "tagline", "description")


@dataclass(frozen=True, slots=True)
class CanonicalListing:
    """The four PM-relevant fields. None means "not known" (missing, never observed or removed)."""

    title: str | None = None
    tagline: str | None = None
    price: Price | None = None
    description: str | None = None

    def get(self, field: Field) -> str | Price | None:
        value: str | Price | None = getattr(self, field)
        return value

    def display(self, field: Field) -> str | None:
        value = self.get(field)
        if isinstance(value, Price):
            return value.display
        return value

    def with_field(self, field: Field, value: str | Price | None) -> CanonicalListing:
        if field == "price":
            if value is not None and not isinstance(value, Price):
                raise TypeError("price must be a Price")
            return replace(self, price=value)
        if isinstance(value, Price):
            raise TypeError(f"{field} must be text")
        if field == "title":
            return replace(self, title=value)
        if field == "tagline":
            return replace(self, tagline=value)
        return replace(self, description=value)

    def canonical_json(self) -> str:
        payload = {
            "title": self.title,
            "tagline": self.tagline,
            "price": self.price.canonical() if self.price else None,
            "description": self.description,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    @property
    def name(self) -> str | None:
        return self.title


@dataclass(frozen=True, slots=True)
class Observation:
    """A normalized 200 response: present fields plus the set of missing ones."""

    listing: CanonicalListing
    missing: frozenset[Field]

    @property
    def is_empty(self) -> bool:
        return len(self.missing) == len(FIELDS)


def normalize_listing(raw: Mapping[str, object]) -> Observation:
    """Keep only the four listing fields (noise such as promoBanner, renderedAt, requestId is dropped)."""
    title = canonicalize_text(raw.get("title"))
    tagline = canonicalize_text(raw.get("tagline"))
    description = canonicalize_text(raw.get("description"))
    price = parse_price(raw.get("price"))
    listing = CanonicalListing(title=title, tagline=tagline, price=price, description=description)
    missing = frozenset(field for field in FIELDS if listing.get(field) is None)
    return Observation(listing=listing, missing=missing)
