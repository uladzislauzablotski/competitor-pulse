"""Price parsing (PRD-003 FR-3…FR-8, architecture §7.2). Pure; never raises."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from app.normalize.text import canonicalize_text


class PriceKind(StrEnum):
    AMOUNT = "amount"
    FREE = "free"
    UNPARSED = "unparsed"


class Period(StrEnum):
    MONTH = "month"
    YEAR = "year"
    SEAT_MONTH = "seat_month"


SYMBOL_TO_CODE = {"$": "USD", "€": "EUR", "£": "GBP"}
CODE_TO_SYMBOL = {code: symbol for symbol, code in SYMBOL_TO_CODE.items()}
PERIOD_SUFFIX = {Period.MONTH: "/mo", Period.YEAR: "/yr", Period.SEAT_MONTH: "/seat/mo"}

_PERIOD_ALIASES: dict[str, Period] = {
    "": Period.MONTH,  # only when the source gives no period at all
    "/mo": Period.MONTH,
    "/month": Period.MONTH,
    "per month": Period.MONTH,
    "/yr": Period.YEAR,
    "/year": Period.YEAR,
    "per year": Period.YEAR,
    "/seat/mo": Period.SEAT_MONTH,
    "/seat/month": Period.SEAT_MONTH,
    "per seat per month": Period.SEAT_MONTH,
}
_FREE_WORDS = {"free", "free forever"}

_PRICE_RE = re.compile(
    r"^(?:(?P<sym>[$€£])\s*|(?P<pre>[A-Z]{3})\s+)?"
    r"(?P<num>\d+(?:,\d+)*(?:\.\d+)?)"
    r"(?:\s*(?!PER\b)(?P<post>[A-Z]{3})(?![A-Za-z]))?"
    r"\s*(?P<period>.*)$"
)
# A comma followed by exactly three digits is a thousands separator; a trailing ",d" / ",dd" is a decimal comma.
_NUMBER_RE = re.compile(r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:[.,](?P<frac>\d{1,2}))?")


@dataclass(frozen=True, slots=True)
class Price:
    kind: PriceKind
    display: str
    amount_minor: int | None = None
    currency: str | None = None
    period: Period | None = None

    def canonical(self) -> dict[str, object]:
        """Canonical JSON object used for hashing (architecture §7.2 step 5)."""
        if self.kind is PriceKind.AMOUNT:
            return {
                "kind": "amount",
                "amount_minor": self.amount_minor,
                "currency": self.currency,
                "period": str(self.period),
            }
        if self.kind is PriceKind.FREE:
            return {"kind": "free"}
        return {"kind": "unparsed", "display": self.display}


FREE = Price(kind=PriceKind.FREE, display="Free")


def _unparsed(text: str) -> Price:
    return Price(kind=PriceKind.UNPARSED, display=text)


def _to_minor(number: str) -> int | None:
    match = _NUMBER_RE.fullmatch(number)
    if match is None:
        return None
    whole = int(match["int"].replace(",", ""))
    frac = (match["frac"] or "").ljust(2, "0")
    return whole * 100 + int(frac or "0")


def _normalize_period(raw: str) -> Period | None:
    text = re.sub(r"\s*/\s*", "/", raw.strip().lower())
    text = re.sub(r"\s+", " ", text)
    return _PERIOD_ALIASES.get(text)


def format_amount(amount_minor: int) -> str:
    whole, cents = divmod(amount_minor, 100)
    return str(whole) if cents == 0 else f"{whole}.{cents:02d}"


def make_amount_price(amount_minor: int, currency: str, period: Period) -> Price:
    if amount_minor == 0:
        return FREE
    symbol = CODE_TO_SYMBOL.get(currency)
    prefix = symbol if symbol else f"{currency} "
    display = f"{prefix}{format_amount(amount_minor)}{PERIOD_SUFFIX[period]}"
    return Price(kind=PriceKind.AMOUNT, display=display, amount_minor=amount_minor, currency=currency, period=period)


def _parse_mapping(value: Mapping[str, object]) -> Price | None:
    amount, currency, period = value.get("amount"), value.get("currency"), value.get("period")
    if isinstance(amount, bool) or not isinstance(amount, int | float):
        return None
    if not isinstance(currency, str) or not isinstance(period, str):
        return None
    try:
        parsed_period = Period(period)
    except ValueError:
        return None
    return make_amount_price(round(amount * 100), currency.upper(), parsed_period)


def parse_price(value: object) -> Price | None:
    """Parse a raw price value. Returns None when the field is missing (null / empty / non-string)."""
    if isinstance(value, Mapping):
        return _parse_mapping(value)
    text = canonicalize_text(value)
    if text is None:
        return None
    if text.lower() in _FREE_WORDS:
        return FREE

    match = _PRICE_RE.match(text)
    if match is None:
        return _unparsed(text)
    sym, pre, post = match["sym"], match["pre"], match["post"]
    if sum(part is not None for part in (sym, pre, post)) != 1:
        return _unparsed(text)
    amount_minor = _to_minor(match["num"])
    if amount_minor is None:
        return _unparsed(text)
    if amount_minor == 0:
        return FREE
    period = _normalize_period(match["period"])
    if period is None:
        return _unparsed(text)
    currency = SYMBOL_TO_CODE[sym] if sym else (pre or post or "")
    return make_amount_price(amount_minor, currency, period)
