"""Displayed competitor status and poll counters (architecture §5.2). Pure."""

from __future__ import annotations

from dataclasses import dataclass

from app.diff.model import Availability, CompetitorStatus, PollOutcome


@dataclass(frozen=True, slots=True)
class Counters:
    consecutive_failures: int = 0
    consecutive_not_found: int = 0


def next_counters(prev: Counters, outcome: PollOutcome) -> Counters:
    if outcome is PollOutcome.FAILED:
        return Counters(prev.consecutive_failures + 1, prev.consecutive_not_found)
    if outcome is PollOutcome.NOT_FOUND:
        return Counters(0, prev.consecutive_not_found + 1)
    return Counters(0, 0)


def derive_status(availability: Availability, counters: Counters, unreachable_after: int) -> CompetitorStatus:
    if counters.consecutive_failures >= unreachable_after:
        return CompetitorStatus.UNREACHABLE
    if availability is Availability.LISTED:
        return CompetitorStatus.ACTIVE
    if availability is Availability.DELISTED:
        return CompetitorStatus.DELISTED
    if counters.consecutive_not_found >= 1:
        return CompetitorStatus.NOT_FOUND
    return CompetitorStatus.PENDING
