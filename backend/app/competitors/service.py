"""Competitor tracking (PRD-001). The API never calls the source; adding just schedules an immediate poll."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.competitors.schemas import CompetitorOut
from app.core.clock import Clock
from app.core.errors import AlreadyTrackedError, InvalidIdError, NotFoundError
from app.db.models import Competitor
from app.diff.model import Availability, CompetitorStatus

ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def validate_id(raw: str) -> str:
    competitor_id = raw.strip()
    if not ID_PATTERN.fullmatch(competitor_id):
        raise InvalidIdError(
            "Competitor id must be 1–100 characters: letters, digits, '.', '_' or '-', starting with a letter or digit."
        )
    return competitor_id


def to_out(row: Competitor, now: datetime) -> CompetitorOut:
    changed_recently = row.last_change_at is not None and row.last_change_at >= now - timedelta(hours=24)
    return CompetitorOut(
        id=row.id,
        status=CompetitorStatus(row.status),
        added_at=row.added_at,
        first_seen_at=row.first_seen_at,
        last_polled_at=row.last_polled_at,
        last_change_at=row.last_change_at,
        changed_in_last24h=changed_recently,
        consecutive_failures=row.consecutive_failures,
    )


class CompetitorService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._session = session
        self._clock = clock

    async def list(self) -> list[CompetitorOut]:
        rows = await self._session.scalars(
            select(Competitor).where(Competitor.removed_at.is_(None)).order_by(Competitor.id)
        )
        now = self._clock.now()
        return [to_out(row, now) for row in rows]

    async def get_tracked(self, competitor_id: str) -> Competitor:
        if not ID_PATTERN.fullmatch(competitor_id):  # e.g. NUL bytes would otherwise reach Postgres → 500
            raise NotFoundError(f"Competitor '{competitor_id}' is not tracked.")
        row = await self._session.get(Competitor, competitor_id)
        if row is None or row.removed_at is not None:
            raise NotFoundError(f"Competitor '{competitor_id}' is not tracked.")
        return row

    async def get(self, competitor_id: str) -> CompetitorOut:
        return to_out(await self.get_tracked(competitor_id), self._clock.now())

    async def add(self, raw_id: str) -> CompetitorOut:
        competitor_id = validate_id(raw_id)
        now = self._clock.now()
        try:
            return await self._add(competitor_id, now)
        except IntegrityError as exc:  # concurrent POST of the same new id: the loser gets 409, not 500
            raise AlreadyTrackedError(f"Competitor '{competitor_id}' is already tracked.") from exc

    async def _add(self, competitor_id: str, now: datetime) -> CompetitorOut:
        async with self._session.begin():
            row = await self._session.get(Competitor, competitor_id, with_for_update=True)
            if row is not None and row.removed_at is None:
                raise AlreadyTrackedError(f"Competitor '{competitor_id}' is already tracked.")
            if row is None:
                row = Competitor(
                    id=competitor_id,
                    availability=Availability.NEVER_SEEN,
                    status=CompetitorStatus.PENDING,
                    added_at=now,
                    next_poll_at=now,
                    consecutive_failures=0,
                    consecutive_not_found=0,
                    missing_streaks={},
                )
                self._session.add(row)
            else:  # restore a removed competitor: keep availability, counters and history (B-3)
                row.removed_at = None
                row.next_poll_at = now
        return to_out(row, now)

    async def remove(self, competitor_id: str) -> None:
        if not ID_PATTERN.fullmatch(competitor_id):
            raise NotFoundError(f"Competitor '{competitor_id}' is not tracked.")
        async with self._session.begin():
            row = await self._session.get(Competitor, competitor_id, with_for_update=True)
            if row is None or row.removed_at is not None:
                raise NotFoundError(f"Competitor '{competitor_id}' is not tracked.")
            row.removed_at = self._clock.now()
