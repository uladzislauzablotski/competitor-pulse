"""Initial summary decision for a freshly stored poll (PRD-003 FR-23, PRD-004 FR-2/FR-30). Pure."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.diff.detect import ChangeResult
from app.diff.model import ChangeKind, PollOutcome
from app.normalize.listing import CanonicalListing
from app.summaries.templates import STRUCTURAL_FIELDS, delisted_text, relisted_text, structural_summary


class SummaryStatus(StrEnum):
    READY = "ready"
    PENDING = "pending"
    NOT_NEEDED = "not_needed"
    BASELINE = "baseline"
    POLL_FAILED = "poll_failed"
    FAILED = "failed"
    UNUSABLE = "unusable"
    CAP_REACHED = "cap_reached"


class SummarySource(StrEnum):
    LLM = "llm"
    CACHE = "cache"
    TEMPLATE = "template"


@dataclass(frozen=True, slots=True)
class InitialSummary:
    status: SummaryStatus
    text: str | None = None
    source: SummarySource | None = None

    @property
    def needs_llm_job(self) -> bool:
        return self.status is SummaryStatus.PENDING


def _template(text: str) -> InitialSummary:
    return InitialSummary(SummaryStatus.READY, text, SummarySource.TEMPLATE)


def decide_initial_summary(
    *,
    outcome: PollOutcome,
    change: ChangeResult,
    previous: CanonicalListing | None,
    competitor_id: str,
    templates_enabled: bool,
) -> InitialSummary:
    kind = change.change_kind
    if kind is ChangeKind.BASELINE:
        return InitialSummary(SummaryStatus.BASELINE)
    if kind is ChangeKind.NONE:
        return InitialSummary(SummaryStatus.NOT_NEEDED)
    if kind is ChangeKind.UNKNOWN:
        failed = outcome is PollOutcome.FAILED
        return InitialSummary(SummaryStatus.POLL_FAILED if failed else SummaryStatus.NOT_NEEDED)

    after = change.listing
    name = (after.title if after else None) or (previous.title if previous else None) or competitor_id
    if kind is ChangeKind.DELISTED:
        return _template(delisted_text(name))

    fields = set(change.changed_fields)
    if kind is ChangeKind.RELISTED and not fields:
        return _template(relisted_text(name))

    structural_only = fields <= STRUCTURAL_FIELDS
    if (templates_enabled and structural_only) and previous is not None and after is not None:
        text = structural_summary(previous, after, fields)
        if kind is ChangeKind.RELISTED:
            text = f"{relisted_text(name)} {text}"
        return _template(text)
    return InitialSummary(SummaryStatus.PENDING)
