from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.diff.detect import PreviousState, detect_change
from app.diff.model import Availability, ChangeKind, FieldChange, PollOutcome
from app.normalize.listing import CanonicalListing, normalize_listing
from app.normalize.price import parse_price
from app.summaries.reasons import ReasonInput, summary_reason
from app.summaries.routing import SummarySource, SummaryStatus, decide_initial_summary
from app.summaries.templates import fallback_summary, price_sentence, structural_summary

BASE = {"title": "Acme CRM", "tagline": "Simple CRM", "price": "$39/mo", "description": "Track leads."}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("$39/mo", "$29/mo", "Price dropped from $39/mo to $29/mo (−26%)."),
        ("€8/seat/mo", "€10/seat/mo", "Price increased from €8/seat/mo to €10/seat/mo (+25%)."),
        ("€10/seat/mo", "€96/yr", "Pricing changed from €10/seat/mo to €96/yr."),
        ("$39/mo", "€39/mo", "Pricing changed from $39/mo to €39/mo."),
        ("€96/yr", "Free", "Now free (was €96/yr)."),
        ("Free forever", "$49/mo", "No longer free: now $49/mo."),
        ("$39/mo", "Contact sales", 'Price changed from "$39/mo" to "Contact sales".'),
    ],
)
def test_price_sentence(before: str, after: str, expected: str) -> None:
    assert price_sentence(parse_price(before), parse_price(after)) == expected


def test_price_removed_sentence() -> None:
    assert price_sentence(parse_price("$29/mo"), None) == "Price removed from the listing (was $29/mo)."


def test_structural_summary_price_first_then_title() -> None:
    before = CanonicalListing(title="Lumen Docs", price=parse_price("$12/mo"))
    after = CanonicalListing(title="Lumen Wiki", price=parse_price("$10/mo"))
    assert structural_summary(before, after, ["title", "price"]) == (
        'Price dropped from $12/mo to $10/mo (−17%). Renamed from "Lumen Docs" to "Lumen Wiki".'
    )


def test_fallback_summary_orders_fields_and_skips_long_text() -> None:
    before = CanonicalListing(tagline="A", price=parse_price("$39/mo"), description="x" * 200)
    after = CanonicalListing(tagline="B", price=parse_price("$29/mo"), description="y" * 200)
    changes = [
        FieldChange("description", "x" * 200, "y" * 200),
        FieldChange("price", "$39/mo", "$29/mo"),
        FieldChange("tagline", "A", "B"),
    ]
    assert fallback_summary(changes, before, after) == (
        'Tagline changed from "A" to "B". Price dropped from $39/mo to $29/mo (−26%). Description changed.'
    )


def test_fallback_summary_removed_field() -> None:
    assert fallback_summary([FieldChange("tagline", "A", None)], CanonicalListing(), CanonicalListing()) == (
        "Tagline removed."
    )


# ---------------------------------------------------------------- routing


def _route(prev_av: Availability, outcome: PollOutcome, templates: bool = True, **overrides: object):  # type: ignore[no-untyped-def]
    previous = normalize_listing(BASE).listing
    observation = normalize_listing({**BASE, **overrides}) if outcome in (PollOutcome.OK, PollOutcome.PARTIAL) else None
    change = detect_change(PreviousState(prev_av, previous), outcome, observation)
    return decide_initial_summary(
        outcome=outcome, change=change, previous=previous, competitor_id="acme-crm", templates_enabled=templates
    )


def test_route_price_only_is_template() -> None:
    summary = _route(Availability.LISTED, PollOutcome.OK, price="$29/mo")
    assert (summary.status, summary.source) == (SummaryStatus.READY, SummarySource.TEMPLATE)
    assert summary.text == "Price dropped from $39/mo to $29/mo (−26%)."


def test_route_tagline_goes_to_llm() -> None:
    assert _route(Availability.LISTED, PollOutcome.OK, tagline="New tagline").status is SummaryStatus.PENDING


def test_route_mixed_change_goes_to_llm() -> None:
    summary = _route(Availability.LISTED, PollOutcome.OK, tagline="New", price="$29/mo")
    assert summary.needs_llm_job


def test_route_templates_disabled_sends_price_to_llm() -> None:
    assert _route(Availability.LISTED, PollOutcome.OK, templates=False, price="$29/mo").needs_llm_job


def test_route_delisted_and_relisted_templates() -> None:
    assert _route(Availability.LISTED, PollOutcome.NOT_FOUND).text == "Acme CRM is no longer listed at the source."
    assert _route(Availability.DELISTED, PollOutcome.OK).text == "Acme CRM is listed at the source again."
    assert _route(Availability.DELISTED, PollOutcome.OK, templates=False).source is SummarySource.TEMPLATE


@pytest.mark.parametrize(
    ("prev_av", "outcome", "status"),
    [
        (Availability.NEVER_SEEN, PollOutcome.OK, SummaryStatus.BASELINE),
        (Availability.LISTED, PollOutcome.OK, SummaryStatus.NOT_NEEDED),
        (Availability.LISTED, PollOutcome.FAILED, SummaryStatus.POLL_FAILED),
        (Availability.NEVER_SEEN, PollOutcome.NOT_FOUND, SummaryStatus.NOT_NEEDED),
        (Availability.DELISTED, PollOutcome.NOT_FOUND, SummaryStatus.NOT_NEEDED),
    ],
)
def test_route_statuses(prev_av: Availability, outcome: PollOutcome, status: SummaryStatus) -> None:
    assert _route(prev_av, outcome).status is status


# ---------------------------------------------------------------- reasons


def _reason(status: SummaryStatus, **kw: object) -> str | None:
    base: dict[str, object] = {
        "status": status,
        "outcome": PollOutcome.OK,
        "change_kind": ChangeKind.CONTENT,
        "attempts": 1,
        "error_kind": None,
        "summary_attempts": 0,
        "summary_error": None,
        "llm_max_attempts": 3,
        "daily_cap": 2000,
        "cap_reset_at": None,
    }
    base.update(kw)
    return summary_reason(ReasonInput(**base))  # type: ignore[arg-type]


def test_reasons_match_canonical_table() -> None:
    assert _reason(SummaryStatus.READY) is None
    assert _reason(SummaryStatus.PENDING) == "Summary is being generated."
    assert _reason(SummaryStatus.PENDING, summary_attempts=1, summary_error="timeout") == (
        "Retrying the AI summary (attempt 2 of 3) after timeout. The change is shown below."
    )
    assert _reason(SummaryStatus.NOT_NEEDED, change_kind=ChangeKind.NONE) == (
        "No meaningful change since the previous snapshot."
    )
    assert _reason(SummaryStatus.NOT_NEEDED, outcome=PollOutcome.NOT_FOUND, change_kind=ChangeKind.UNKNOWN) == (
        "This competitor was not found at the source."
    )
    assert _reason(SummaryStatus.NOT_NEEDED, outcome=PollOutcome.NOT_FOUND, change_kind=ChangeKind.NONE) == (
        "Still not listed at the source."
    )
    assert _reason(SummaryStatus.POLL_FAILED, error_kind="timeout", attempts=3) == (
        "The listing could not be fetched (timeout after 3 attempts)."
    )
    assert _reason(SummaryStatus.CAP_REACHED, daily_cap=0) == (
        "AI summaries are disabled (daily budget is 0). The change is shown below."
    )
    reset = datetime(2026, 11, 18, tzinfo=UTC)
    assert _reason(SummaryStatus.CAP_REACHED, cap_reset_at=reset) == (
        "Daily AI budget (2000 calls) reached; summary queued for after 2026-11-18 00:00 UTC. "
        "The change is shown below."
    )
