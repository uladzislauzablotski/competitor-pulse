from __future__ import annotations

from collections.abc import Mapping

import pytest

from app.diff.detect import ChangeResult, PreviousState, detect_change
from app.diff.model import Availability, ChangeKind, CompetitorStatus, FieldChange, PollOutcome
from app.diff.status import Counters, derive_status, next_counters
from app.normalize.listing import CanonicalListing, Observation, normalize_listing

BASE = {"title": "Acme CRM", "tagline": "Simple CRM", "price": "$39/mo", "description": "Track leads."}


def obs(**overrides: object) -> Observation:
    return normalize_listing({**BASE, **overrides})


def listed(listing: CanonicalListing | None = None, streaks: Mapping[str, int] | None = None) -> PreviousState:
    return PreviousState(Availability.LISTED, listing or obs().listing, dict(streaks or {}))


def poll(prev: PreviousState, observation: Observation | None, outcome: PollOutcome | None = None) -> ChangeResult:
    if outcome is None:
        outcome = PollOutcome.PARTIAL if observation and observation.missing else PollOutcome.OK
    return detect_change(prev, outcome, observation, removal_after=3)


def advance(prev: PreviousState, result: ChangeResult) -> PreviousState:
    current = result.listing if result.update_current else prev.current
    return PreviousState(result.availability, current, result.missing_streaks)


# ---------------------------------------------------------------- availability transitions


def test_first_listing_is_baseline() -> None:
    result = poll(PreviousState(Availability.NEVER_SEEN, None), obs())
    assert (result.change_kind, result.changed, result.availability) == (
        ChangeKind.BASELINE,
        False,
        Availability.LISTED,
    )
    assert result.update_current


def test_same_listing_with_format_noise_is_none() -> None:
    noisy = obs(price="USD 39 per month", tagline="  Simple&nbsp;CRM ", promoBanner="Sale!")
    result = poll(listed(), noisy)
    assert result.change_kind is ChangeKind.NONE
    assert not result.changed
    assert not result.update_current


def test_price_change_is_content() -> None:
    result = poll(listed(), obs(price="$29/mo"))
    assert result.change_kind is ChangeKind.CONTENT
    assert result.changes == (FieldChange("price", "$39/mo", "$29/mo"),)
    assert result.update_current


def test_capitalization_change_is_content() -> None:
    assert poll(listed(), obs(tagline="Simple crm")).change_kind is ChangeKind.CONTENT


@pytest.mark.parametrize(
    ("prev", "kind", "availability"),
    [
        (Availability.LISTED, ChangeKind.DELISTED, Availability.DELISTED),
        (Availability.DELISTED, ChangeKind.NONE, Availability.DELISTED),
        (Availability.NEVER_SEEN, ChangeKind.UNKNOWN, Availability.NEVER_SEEN),
    ],
)
def test_not_found_transitions(prev: Availability, kind: ChangeKind, availability: Availability) -> None:
    result = detect_change(PreviousState(prev, obs().listing), PollOutcome.NOT_FOUND, None)
    assert (result.change_kind, result.availability) == (kind, availability)


def test_failed_keeps_availability() -> None:
    result = detect_change(PreviousState(Availability.DELISTED, obs().listing), PollOutcome.FAILED, None)
    assert (result.change_kind, result.availability, result.changed) == (
        ChangeKind.UNKNOWN,
        Availability.DELISTED,
        False,
    )


def test_relisted_after_failures_is_detected() -> None:
    prev = PreviousState(Availability.LISTED, obs().listing)
    prev = advance(prev, detect_change(prev, PollOutcome.NOT_FOUND, None))
    for _ in range(6):
        prev = advance(prev, detect_change(prev, PollOutcome.FAILED, None))
    result = poll(prev, obs())
    assert result.change_kind is ChangeKind.RELISTED
    assert result.changed
    assert result.changes == ()


def test_relisted_with_diff_against_pre_delisting_state() -> None:
    prev = PreviousState(Availability.DELISTED, obs().listing)
    result = poll(prev, obs(price="$59/mo"))
    assert result.change_kind is ChangeKind.RELISTED
    assert result.changed_fields == ("price",)


# ---------------------------------------------------------------- partials and removal


def test_partial_carries_forward_and_is_not_a_change() -> None:
    result = poll(listed(), obs(tagline=None))
    assert result.change_kind is ChangeKind.NONE
    assert result.listing is not None
    assert result.listing.tagline == "Simple CRM"
    assert result.missing_streaks == {"tagline": 1}


def test_partial_with_other_field_changed_is_content_limited_to_that_field() -> None:
    result = poll(listed(), obs(tagline="", price="$29/mo"))
    assert result.changed_fields == ("price",)


def test_field_removed_after_three_consecutive_absences() -> None:
    prev = listed()
    kinds = []
    for _ in range(3):
        result = poll(prev, obs(tagline=None))
        kinds.append(result.change_kind)
        prev = advance(prev, result)
    assert kinds == [ChangeKind.NONE, ChangeKind.NONE, ChangeKind.CONTENT]
    assert result.changes == (FieldChange("tagline", "Simple CRM", None),)
    assert prev.current is not None
    assert prev.current.tagline is None

    fourth = poll(prev, obs(tagline=None))
    assert fourth.change_kind is ChangeKind.NONE  # removal is reported once

    back = poll(advance(prev, fourth), obs())
    assert back.change_kind is ChangeKind.CONTENT
    assert back.changes == (FieldChange("tagline", None, "Simple CRM"),)


def test_presence_resets_missing_streak() -> None:
    prev = listed()
    prev = advance(prev, poll(prev, obs(tagline=None)))
    prev = advance(prev, poll(prev, obs(tagline=None)))
    prev = advance(prev, poll(prev, obs()))
    assert prev.missing_streaks == {}
    assert poll(prev, obs(tagline=None)).change_kind is ChangeKind.NONE


def test_failed_and_not_found_do_not_touch_streaks() -> None:
    prev = listed(streaks={"tagline": 2})
    assert detect_change(prev, PollOutcome.FAILED, None).missing_streaks == {"tagline": 2}
    assert detect_change(prev, PollOutcome.NOT_FOUND, None).missing_streaks == {"tagline": 2}


def test_incomplete_baseline_is_silently_completed() -> None:
    first = poll(PreviousState(Availability.NEVER_SEEN, None), obs(price=None))
    assert first.change_kind is ChangeKind.BASELINE
    assert first.listing is not None
    assert first.listing.price is None

    prev = advance(PreviousState(Availability.NEVER_SEEN, None), first)
    second = poll(prev, obs())
    assert second.change_kind is ChangeKind.NONE
    assert second.update_current  # new version stored, but no change reported


# ---------------------------------------------------------------- status and counters


@pytest.mark.parametrize(
    ("availability", "failures", "not_found", "expected"),
    [
        (Availability.NEVER_SEEN, 0, 0, CompetitorStatus.PENDING),
        (Availability.NEVER_SEEN, 4, 0, CompetitorStatus.PENDING),
        (Availability.NEVER_SEEN, 5, 0, CompetitorStatus.UNREACHABLE),
        (Availability.NEVER_SEEN, 0, 1, CompetitorStatus.NOT_FOUND),
        (Availability.LISTED, 0, 0, CompetitorStatus.ACTIVE),
        (Availability.LISTED, 5, 0, CompetitorStatus.UNREACHABLE),
        (Availability.DELISTED, 0, 3, CompetitorStatus.DELISTED),
    ],
)
def test_derive_status(availability: Availability, failures: int, not_found: int, expected: CompetitorStatus) -> None:
    assert derive_status(availability, Counters(failures, not_found), unreachable_after=5) is expected


def test_counters() -> None:
    c = next_counters(Counters(), PollOutcome.FAILED)
    assert c == Counters(1, 0)
    c = next_counters(c, PollOutcome.NOT_FOUND)
    assert c == Counters(0, 1)  # a 404 is definitive: clears failures
    assert next_counters(c, PollOutcome.PARTIAL) == Counters(0, 0)


def test_incomplete_baseline_with_long_absence_is_still_a_silent_completion() -> None:
    prev = PreviousState(Availability.NEVER_SEEN, None)
    first = poll(prev, obs(tagline=None))
    prev = advance(prev, first)
    for _ in range(4):  # the never-observed field stays absent for a while
        prev = advance(prev, poll(prev, obs(tagline=None)))
    filled = poll(prev, obs())
    assert filled.change_kind is ChangeKind.NONE
    assert filled.update_current
