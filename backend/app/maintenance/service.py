"""Partitions, retention and the worker_state heartbeat (architecture §6, §8)."""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.settings import Settings
from app.db.models import WorkerState
from app.polling.rate_limiter import AimdTokenBucket

logger = logging.getLogger(__name__)

PARTITION_RE = re.compile(r"^polls_(\d{4})_(\d{2})$")
MONTHS_AHEAD = 3


def partition_end(name: str) -> datetime | None:
    match = PARTITION_RE.match(name)
    if match is None:
        return None
    year, month = int(match[1]), int(match[2])
    first_next = date(year + (month == 12), month % 12 + 1, 1)
    return datetime(first_next.year, first_next.month, 1, tzinfo=UTC)


class Maintenance:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, clock: Clock) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._clock = clock

    async def ensure_partitions(self) -> int:
        async with self._sessionmaker() as session, session.begin():
            created = int(await session.scalar(text("SELECT ensure_poll_partitions(:m)"), {"m": MONTHS_AHEAD}) or 0)
            stray = await session.scalar(text("SELECT count(*) FROM polls_default"))
        if stray:
            logger.error("rows landed in polls_default", extra={"rows": stray})
        return created

    async def apply_retention(self) -> list[str]:
        """Drop whole partitions whose newest possible row is older than RETENTION_DAYS (data kept 90–120 days).

        DROP takes an ACCESS EXCLUSIVE lock on `polls`; each partition is dropped in its own short transaction
        with a lock_timeout so a long reader can never stall poll writes behind a queued DROP.
        """
        cutoff = self._clock.now() - timedelta(days=self._settings.retention_days)
        async with self._sessionmaker() as session:
            names = (
                await session.scalars(
                    text(
                        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                        "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'polls'"
                    )
                )
            ).all()
        dropped: list[str] = []
        for name in sorted(names):
            end = partition_end(name)
            if end is None or end > cutoff:
                continue
            try:
                async with self._sessionmaker() as session, session.begin():
                    await session.execute(text("SET LOCAL lock_timeout = '2s'"))
                    await session.execute(text(f'DROP TABLE "{name}"'))  # name matched PARTITION_RE
                dropped.append(name)
            except DBAPIError:
                logger.warning("could not drop partition (lock timeout); retrying next run", extra={"partition": name})
        async with self._sessionmaker() as session, session.begin():
            params = {"cutoff": cutoff}
            await session.execute(text("DELETE FROM summary_cache WHERE created_at < :cutoff"), params)
            await session.execute(
                text("DELETE FROM summary_jobs WHERE status IN ('done', 'failed') AND created_at < :cutoff"), params
            )
            await session.execute(
                text(
                    "DELETE FROM competitors c WHERE c.removed_at < :cutoff "
                    "AND NOT EXISTS (SELECT 1 FROM polls p WHERE p.competitor_id = c.id)"
                ),
                params,
            )
        if dropped:
            logger.info("retention dropped partitions", extra={"partitions": dropped})
        return dropped

    async def heartbeat(self, leader_id: str, leader_since: datetime, bucket: AimdTokenBucket) -> None:
        now = self._clock.now()
        paused = bucket.paused_for
        values = {
            "id": 1,
            "leader_id": leader_id,
            "leader_since": leader_since,
            "heartbeat_at": now,
            "paused_until": now + timedelta(seconds=paused) if paused > 0 else None,
            "current_rps": bucket.current_rps,
            "rate_limited_last_hour": bucket.rate_limited_last_hour(),
        }
        stmt = insert(WorkerState).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["id"], set_={k: stmt.excluded[k] for k in values if k != "id"}
        )
        async with self._sessionmaker() as session, session.begin():
            await session.execute(stmt)
