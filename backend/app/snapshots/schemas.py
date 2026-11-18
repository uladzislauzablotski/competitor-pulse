from __future__ import annotations

from datetime import datetime

from app.diff.model import ChangeKind, PollOutcome
from app.schemas_base import ApiModel
from app.summaries.routing import SummarySource, SummaryStatus


class FieldChangeOut(ApiModel):
    field: str
    before: str | None
    after: str | None


class PollErrorOut(ApiModel):
    kind: str
    attempts: int
    http_status: int | None = None


class SnapshotOut(ApiModel):
    id: int
    fetched_at: datetime
    outcome: PollOutcome
    title: str | None
    tagline: str | None
    price: str | None
    description: str | None
    missing_fields: list[str]
    changed: bool
    change_kind: ChangeKind
    changes: list[FieldChangeOut]
    summary: str | None
    summary_status: SummaryStatus
    summary_source: SummarySource | None
    summary_reason: str | None
    fallback_summary: str | None
    error: PollErrorOut | None
