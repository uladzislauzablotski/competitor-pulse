"""Canonical user-facing reasons (PRD-004 §5.6 — the single source of these texts). Pure."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.diff.model import ChangeKind, PollOutcome
from app.summaries.routing import SummaryStatus


@dataclass(frozen=True, slots=True)
class ReasonInput:
    status: SummaryStatus
    outcome: PollOutcome
    change_kind: ChangeKind
    attempts: int  # source attempts of the poll
    error_kind: str | None
    summary_attempts: int
    summary_error: str | None
    llm_max_attempts: int
    daily_cap: int
    cap_reset_at: datetime | None


def summary_reason(r: ReasonInput) -> str | None:
    match r.status:
        case SummaryStatus.READY:
            return None
        case SummaryStatus.PENDING:
            if r.summary_attempts >= 1:
                return (
                    f"Retrying the AI summary (attempt {r.summary_attempts + 1} of {r.llm_max_attempts}) "
                    f"after {r.summary_error or 'an error'}. The change is shown below."
                )
            return "Summary is being generated."
        case SummaryStatus.NOT_NEEDED:
            if r.outcome is PollOutcome.NOT_FOUND:
                if r.change_kind is ChangeKind.NONE:
                    return "Still not listed at the source."
                return "This competitor was not found at the source."
            return "No meaningful change since the previous snapshot."
        case SummaryStatus.BASELINE:
            return "First snapshot of this competitor — nothing to compare yet."
        case SummaryStatus.POLL_FAILED:
            return f"The listing could not be fetched ({r.error_kind or 'error'} after {r.attempts} attempts)."
        case SummaryStatus.FAILED:
            return (
                f"The AI summary failed after {r.summary_attempts} attempts "
                f"({r.summary_error or 'error'}). The change is shown below."
            )
        case SummaryStatus.UNUSABLE:
            return (
                f"The AI returned an unusable answer ({r.summary_error or 'invalid'}); it was discarded. "
                "The change is shown below."
            )
        case SummaryStatus.CAP_REACHED:
            if r.daily_cap == 0:
                return "AI summaries are disabled (daily budget is 0). The change is shown below."
            reset = r.cap_reset_at.strftime("%Y-%m-%d %H:%M UTC") if r.cap_reset_at else "the next reset"
            return (
                f"Daily AI budget ({r.daily_cap} calls) reached; summary queued for after {reset}. "
                "The change is shown below."
            )
