"""Domain enums and value objects for change detection (architecture §5)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.normalize.listing import Field


class Availability(StrEnum):
    NEVER_SEEN = "never_seen"
    LISTED = "listed"
    DELISTED = "delisted"


class PollOutcome(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    NOT_FOUND = "not_found"
    FAILED = "failed"


class ChangeKind(StrEnum):
    BASELINE = "baseline"
    NONE = "none"
    CONTENT = "content"
    DELISTED = "delisted"
    RELISTED = "relisted"
    UNKNOWN = "unknown"


class CompetitorStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DELISTED = "delisted"
    NOT_FOUND = "not_found"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True, slots=True)
class FieldChange:
    field: Field
    before: str | None
    after: str | None
