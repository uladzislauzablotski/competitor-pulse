"""Timeline read model (PRD-003 FR-26…FR-33, PRD-004 §5.6). Newest first, opaque (fetched_at, id) cursor."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.clock import Clock
from app.core.errors import InvalidCursorError
from app.core.settings import Settings
from app.db.mapping import version_to_listing
from app.db.models import ListingVersion, Poll
from app.diff.model import ChangeKind, FieldChange, PollOutcome
from app.normalize.listing import CanonicalListing, Field
from app.snapshots.schemas import FieldChangeOut, PollErrorOut, SnapshotOut
from app.summaries.reasons import ReasonInput, summary_reason
from app.summaries.routing import SummarySource, SummaryStatus
from app.summaries.templates import fallback_summary

FALLBACK_STATUSES = {SummaryStatus.FAILED, SummaryStatus.UNUSABLE, SummaryStatus.CAP_REACHED}


@dataclass(frozen=True, slots=True)
class Page:
    items: list[SnapshotOut]
    next_cursor: str | None


def encode_cursor(fetched_at: datetime, poll_id: int) -> str:
    raw = f"{fetched_at.isoformat()}|{poll_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, raw_id = base64.urlsafe_b64decode(padded).decode().split("|")
        fetched_at, poll_id = datetime.fromisoformat(stamp), int(raw_id)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidCursorError("Invalid pagination cursor.") from exc
    if fetched_at.tzinfo is None or not 1 <= poll_id < 2**63:
        raise InvalidCursorError("Invalid pagination cursor.")
    return fetched_at, poll_id


def next_utc_midnight(now: datetime) -> datetime:
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _changes(poll: Poll, before: CanonicalListing | None, after: CanonicalListing | None) -> list[FieldChange]:
    if not poll.changed_fields:
        return []
    before = before or CanonicalListing()
    after = after or CanonicalListing()
    names: list[Field] = [name for name in ("title", "tagline", "price", "description") if name in poll.changed_fields]
    return [FieldChange(field=name, before=before.display(name), after=after.display(name)) for name in names]


class SnapshotService:
    def __init__(self, session: AsyncSession, settings: Settings, clock: Clock) -> None:
        self._session = session
        self._settings = settings
        self._clock = clock

    async def list(self, competitor_id: str, *, limit: int, before: str | None, changed_only: bool) -> Page:
        current = aliased(ListingVersion)
        previous = aliased(ListingVersion)
        query = (
            select(Poll, current, previous)
            .outerjoin(current, current.id == Poll.version_id)
            .outerjoin(previous, previous.id == Poll.prev_version_id)
            .where(Poll.competitor_id == competitor_id)
        )
        if changed_only:
            query = query.where(Poll.changed)  # matches the partial index predicate
        if before is not None:
            stamp, poll_id = decode_cursor(before)
            # the row comparison is the exact keyset condition; the plain `fetched_at <=` lets Postgres
            # prune partitions (it cannot prune on a row comparison)
            query = query.where(Poll.fetched_at <= stamp, tuple_(Poll.fetched_at, Poll.id) < tuple_(stamp, poll_id))
        query = query.order_by(Poll.fetched_at.desc(), Poll.id.desc()).limit(limit + 1)
        rows = (await self._session.execute(query)).all()

        now = self._clock.now()
        items = [self._to_snapshot(poll, cur, prev, now) for poll, cur, prev in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1][0]
            next_cursor = encode_cursor(last.fetched_at, last.id)
        return Page(items=items, next_cursor=next_cursor)

    def _to_snapshot(
        self, poll: Poll, cur: ListingVersion | None, prev: ListingVersion | None, now: datetime
    ) -> SnapshotOut:
        outcome = PollOutcome(poll.outcome)
        status = SummaryStatus(poll.summary_status)
        change_kind = ChangeKind(poll.change_kind)
        after = version_to_listing(cur) if outcome in (PollOutcome.OK, PollOutcome.PARTIAL) else None
        before = version_to_listing(prev)
        changes = _changes(poll, before, after)

        reason = summary_reason(
            ReasonInput(
                status=status,
                outcome=outcome,
                change_kind=change_kind,
                attempts=poll.attempts,
                error_kind=poll.error_kind,
                summary_attempts=poll.summary_attempts,
                summary_error=poll.summary_error,
                llm_max_attempts=self._settings.llm_max_attempts,
                daily_cap=self._settings.llm_daily_cap,
                cap_reset_at=next_utc_midnight(now),
            )
        )
        fallback = None
        if status in FALLBACK_STATUSES and changes:
            fallback = fallback_summary(changes, before or CanonicalListing(), after or CanonicalListing())

        error = None
        if outcome is PollOutcome.FAILED:
            error = PollErrorOut(kind=poll.error_kind or "error", attempts=poll.attempts, http_status=poll.http_status)

        return SnapshotOut(
            id=poll.id,
            fetched_at=poll.fetched_at,
            outcome=outcome,
            title=after.title if after else None,
            tagline=after.tagline if after else None,
            price=after.display("price") if after else None,
            description=after.description if after else None,
            missing_fields=list(poll.missing_fields or []),
            changed=poll.changed,
            change_kind=change_kind,
            changes=[FieldChangeOut(field=c.field, before=c.before, after=c.after) for c in changes],
            summary=poll.summary_text if status is SummaryStatus.READY else None,
            summary_status=status,
            summary_source=SummarySource(poll.summary_source) if poll.summary_source else None,
            summary_reason=reason,
            fallback_summary=fallback,
            error=error,
        )
