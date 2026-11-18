"""Change detection (architecture §5.4, §7.3; PRD-003 FR-11…FR-18, FR-35). Pure: no I/O, no clock."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from app.diff.model import Availability, ChangeKind, FieldChange, PollOutcome
from app.normalize.listing import FIELDS, CanonicalListing, Field, Observation


@dataclass(frozen=True, slots=True)
class PreviousState:
    availability: Availability
    current: CanonicalListing | None  # last known (merged) state; for delisted: the pre-delisting state
    missing_streaks: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChangeResult:
    change_kind: ChangeKind
    availability: Availability
    listing: CanonicalListing | None  # merged state observed by this poll (None for not_found / failed)
    changes: tuple[FieldChange, ...] = ()
    missing_streaks: dict[str, int] = field(default_factory=dict)
    update_current: bool = False  # True → listing becomes the competitor's new current version

    @property
    def changed(self) -> bool:
        return self.change_kind in (ChangeKind.CONTENT, ChangeKind.DELISTED, ChangeKind.RELISTED)

    @property
    def changed_fields(self) -> tuple[Field, ...]:
        return tuple(change.field for change in self.changes)


def _next_streaks(
    prev: Mapping[str, int], missing: frozenset[Field], baseline: CanonicalListing | None
) -> dict[str, int]:
    """Consecutive absences per field. Only the absence of a KNOWN value counts (B-12); a field that is
    unknown (never observed, or already reported removed) keeps its streak, so filling a never-observed
    field stays a silent completion while the return of a removed field is still reported."""
    streaks: dict[str, int] = {}
    for name in FIELDS:
        if name not in missing:
            continue
        known = baseline is not None and baseline.get(name) is not None
        streaks[name] = prev.get(name, 0) + 1 if known else prev.get(name, 0)
    return {name: n for name, n in streaks.items() if n > 0}


def _merge(
    observation: Observation,
    baseline: CanonicalListing,
    removed_now: set[Field],
) -> CanonicalListing:
    merged = observation.listing
    for name in observation.missing:
        carried = None if name in removed_now else baseline.get(name)
        merged = merged.with_field(name, carried)
    return merged


def _field_changes(
    before: CanonicalListing,
    after: CanonicalListing,
    prev_streaks: Mapping[str, int],
    removed_now: set[Field],
    removal_after: int,
) -> tuple[FieldChange, ...]:
    """Differences that matter. Filling a never-observed field is a silent completion, not a change;
    a field that comes back after being reported removed (streak reached the threshold) is a change."""
    changes: list[FieldChange] = []
    for name in FIELDS:
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        if old is None and prev_streaks.get(name, 0) < removal_after:
            continue  # silent completion of an incomplete baseline
        if new is None and name not in removed_now:
            continue  # cannot happen after carry-forward; defensive
        changes.append(FieldChange(field=name, before=before.display(name), after=after.display(name)))
    return tuple(changes)


def detect_change(
    prev: PreviousState,
    outcome: PollOutcome,
    observation: Observation | None,
    removal_after: int = 3,
) -> ChangeResult:
    streaks = dict(prev.missing_streaks)

    if outcome is PollOutcome.FAILED:
        return ChangeResult(ChangeKind.UNKNOWN, prev.availability, None, missing_streaks=streaks)

    if outcome is PollOutcome.NOT_FOUND:
        if prev.availability is Availability.LISTED:
            return ChangeResult(ChangeKind.DELISTED, Availability.DELISTED, None, missing_streaks=streaks)
        if prev.availability is Availability.DELISTED:
            return ChangeResult(ChangeKind.NONE, Availability.DELISTED, None, missing_streaks=streaks)
        return ChangeResult(ChangeKind.UNKNOWN, Availability.NEVER_SEEN, None, missing_streaks=streaks)

    if observation is None:
        raise ValueError("ok/partial outcomes require an observation")

    new_streaks = _next_streaks(prev.missing_streaks, observation.missing, prev.current)

    if prev.availability is Availability.NEVER_SEEN or prev.current is None:
        return ChangeResult(
            ChangeKind.BASELINE,
            Availability.LISTED,
            observation.listing,
            missing_streaks=new_streaks,
            update_current=True,
        )

    baseline = prev.current
    removed_now = {
        name
        for name in observation.missing
        if new_streaks.get(name, 0) >= removal_after and baseline.get(name) is not None
    }
    merged = _merge(observation, baseline, removed_now)
    changes = _field_changes(baseline, merged, prev.missing_streaks, removed_now, removal_after)
    update_current = merged.content_hash() != baseline.content_hash()

    if prev.availability is Availability.DELISTED:
        kind = ChangeKind.RELISTED
    else:
        kind = ChangeKind.CONTENT if changes else ChangeKind.NONE
    return ChangeResult(
        kind,
        Availability.LISTED,
        merged,
        changes=changes,
        missing_streaks=new_streaks,
        update_current=update_current,
    )
