"""Persist one poll in a single transaction (PRD-003 FR-19…FR-23, PRD-004 FR-1).

poll row + version upsert + competitor update + (optionally) summary_jobs row — all or nothing.
The LLM is never called here: a change that needs an LLM only gets a queued outbox job.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.db.mapping import listing_columns, version_to_listing
from app.db.models import Competitor, ListingVersion, Poll, SummaryJob
from app.diff.detect import PreviousState, detect_change
from app.diff.model import Availability, PollOutcome
from app.diff.status import Counters, derive_status, next_counters
from app.normalize.listing import CanonicalListing, Observation
from app.polling.schedule import next_interval_seconds
from app.summaries.routing import decide_initial_summary

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PollRecord:
    competitor_id: str
    fetched_at: datetime
    outcome: PollOutcome
    observation: Observation | None
    attempts: int
    http_status: int | None = None
    error_kind: str | None = None
    latency_ms: int | None = None


async def _upsert_version(session: AsyncSession, competitor_id: str, listing: CanonicalListing, now: datetime) -> int:
    columns = listing_columns(listing)
    stmt = (
        insert(ListingVersion)
        .values(competitor_id=competitor_id, created_at=now, **columns)
        .on_conflict_do_nothing(index_elements=["competitor_id", "content_hash"])
        .returning(ListingVersion.id)
    )
    version_id = await session.scalar(stmt)
    if version_id is None:
        version_id = await session.scalar(
            select(ListingVersion.id).where(
                ListingVersion.competitor_id == competitor_id,
                ListingVersion.content_hash == columns["content_hash"],
            )
        )
    if version_id is None:
        raise RuntimeError("listing version upsert returned no id")
    return version_id


class PollWriter:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings

    async def write(self, record: PollRecord) -> Poll | None:
        settings = self._settings
        now = record.fetched_at
        async with self._sessionmaker() as session, session.begin():
            competitor = await session.get(Competitor, record.competitor_id, with_for_update=True)
            if competitor is None:
                logger.info("poll dropped: competitor purged", extra={"competitor": record.competitor_id})
                return None

            current_row = (
                await session.get(ListingVersion, competitor.current_version_id)
                if competitor.current_version_id
                else None
            )
            previous = version_to_listing(current_row)
            prev_state = PreviousState(
                Availability(competitor.availability), previous, dict(competitor.missing_streaks or {})
            )
            change = detect_change(
                prev_state, record.outcome, record.observation, removal_after=settings.field_removal_after_polls
            )
            summary = decide_initial_summary(
                outcome=record.outcome,
                change=change,
                previous=previous,
                competitor_id=competitor.id,
                templates_enabled=settings.summary_templates_enabled,
            )

            version_id: int | None = None
            if change.listing is not None:
                version_id = await _upsert_version(session, competitor.id, change.listing, now)

            missing = sorted(record.observation.missing) if record.observation else None
            poll = Poll(
                competitor_id=competitor.id,
                fetched_at=now,
                outcome=record.outcome,
                http_status=record.http_status,
                error_kind=record.error_kind,
                attempts=record.attempts,
                latency_ms=record.latency_ms,
                version_id=version_id,
                prev_version_id=competitor.current_version_id,
                missing_fields=missing or None,
                change_kind=change.change_kind,
                changed=change.changed,
                changed_fields=list(change.changed_fields) or None,
                summary_status=summary.status,
                summary_text=summary.text,
                summary_source=summary.source,
                summary_attempts=0,
            )
            session.add(poll)
            await session.flush()

            removed = competitor.removed_at is not None  # removed while this poll was in flight
            if (
                summary.needs_llm_job
                and not removed
                and version_id is not None
                and competitor.current_version_id is not None
            ):
                session.add(
                    SummaryJob(
                        poll_id=poll.id,
                        poll_fetched_at=now,
                        competitor_id=competitor.id,
                        from_version_id=competitor.current_version_id,
                        to_version_id=version_id,
                        status="queued",
                        attempts=0,
                        next_attempt_at=now,
                        created_at=now,
                    )
                )

            counters = next_counters(
                Counters(competitor.consecutive_failures, competitor.consecutive_not_found), record.outcome
            )
            competitor.availability = change.availability
            competitor.consecutive_failures = counters.consecutive_failures
            competitor.consecutive_not_found = counters.consecutive_not_found
            competitor.status = derive_status(change.availability, counters, settings.unreachable_after_failures)
            competitor.missing_streaks = change.missing_streaks
            competitor.last_polled_at = now
            if change.changed:
                competitor.last_change_at = now
            if record.outcome in (PollOutcome.OK, PollOutcome.PARTIAL) and competitor.first_seen_at is None:
                competitor.first_seen_at = now
            if change.update_current and version_id is not None:
                competitor.current_version_id = version_id
            competitor.next_poll_at = now + timedelta(
                seconds=next_interval_seconds(
                    base=settings.poll_interval_seconds,
                    not_found_cap=settings.not_found_max_interval_seconds,
                    availability=change.availability,
                    consecutive_not_found=counters.consecutive_not_found,
                )
            )
        logger.info(
            "poll stored",
            extra={
                "competitor": record.competitor_id,
                "outcome": str(record.outcome),
                "attempts": record.attempts,
                "latency_ms": record.latency_ms,
                "change_kind": str(change.change_kind),
                "summary_status": str(summary.status),
            },
        )
        return poll
