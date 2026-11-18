"""Deterministic summaries (PRD-004 FR-2, FR-31, FR-32; architecture §5.5). Pure."""

from __future__ import annotations

from collections.abc import Iterable

from app.diff.model import FieldChange
from app.normalize.listing import CanonicalListing, Field
from app.normalize.price import Price, PriceKind

STRUCTURAL_FIELDS: frozenset[Field] = frozenset({"price", "title"})
FALLBACK_ORDER: tuple[Field, ...] = ("title", "tagline", "price", "description")
MAX_QUOTED_CHARS = 120
MINUS = "−"  # typographic minus (U+2212)


def delisted_text(name: str) -> str:
    return f"{name} is no longer listed at the source."


def relisted_text(name: str) -> str:
    return f"{name} is listed at the source again."


def price_sentence(before: Price | None, after: Price | None) -> str:
    if after is None and before is not None:
        return f"Price removed from the listing (was {before.display})."
    if before is None and after is not None:
        return f"Price added: {after.display}."
    if before is None or after is None:
        return "Price changed."
    if PriceKind.UNPARSED in (before.kind, after.kind):
        return f'Price changed from "{before.display}" to "{after.display}".'
    if after.kind is PriceKind.FREE:
        return f"Now free (was {before.display})."
    if before.kind is PriceKind.FREE:
        return f"No longer free: now {after.display}."
    same_terms = before.currency == after.currency and before.period == after.period
    old, new = before.amount_minor, after.amount_minor
    if same_terms and old is not None and new is not None and old > 0 and old != new:
        pct = round((new - old) / old * 100)
        if new < old:
            return f"Price dropped from {before.display} to {after.display} ({MINUS}{abs(pct)}%)."
        return f"Price increased from {before.display} to {after.display} (+{pct}%)."
    return f"Pricing changed from {before.display} to {after.display}."


def title_sentence(before: str | None, after: str | None) -> str:
    if after is None:
        return f'Title removed from the listing (was "{before}").'
    if before is None:
        return f'Title added: "{after}".'
    return f'Renamed from "{before}" to "{after}".'


def structural_summary(before: CanonicalListing, after: CanonicalListing, fields: Iterable[Field]) -> str:
    """Template for a change limited to price and/or title (price sentence first, FR-32)."""
    changed = set(fields)
    parts: list[str] = []
    if "price" in changed:
        parts.append(price_sentence(before.price, after.price))
    if "title" in changed:
        parts.append(title_sentence(before.title, after.title))
    return " ".join(parts)


def _quotable(value: str | None) -> bool:
    return value is not None and len(value) <= MAX_QUOTED_CHARS


def fallback_summary(changes: Iterable[FieldChange], before: CanonicalListing, after: CanonicalListing) -> str:
    """Deterministic text from the field diff, used when the LLM summary failed / is unusable / over cap."""
    by_field = {change.field: change for change in changes}
    parts: list[str] = []
    for name in FALLBACK_ORDER:
        change = by_field.get(name)
        if change is None:
            continue
        if name == "price":
            parts.append(price_sentence(before.price, after.price))
            continue
        label = name.capitalize()
        if change.after is None:
            parts.append(f"{label} removed.")
        elif change.before is None:
            parts.append(f'{label} added: "{change.after}".' if _quotable(change.after) else f"{label} added.")
        elif _quotable(change.before) and _quotable(change.after):
            parts.append(f'{label} changed from "{change.before}" to "{change.after}".')
        else:
            parts.append(f"{label} changed.")
    return " ".join(parts)
