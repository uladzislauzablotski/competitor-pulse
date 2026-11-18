"""Dispatcher: claims due competitors (oldest first) and runs polls concurrently (architecture §8).

The in-memory in-flight set prevents concurrent double polls inside the leader; moving `next_poll_at`
forward by POLL_LEASE_SECONDS in the claim statement only covers crash recovery.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.settings import Settings
from app.diff.model import PollOutcome
from app.polling.executor import PollExecutor
from app.polling.writer import PollRecord, PollWriter

logger = logging.getLogger(__name__)

SHUTDOWN_GRACE_SECONDS = 8.0  # below Docker's default 10 s stop timeout

CLAIM_SQL = text(
    """
    UPDATE competitors SET next_poll_at = :lease_until
    WHERE id IN (
        SELECT id FROM competitors
        WHERE removed_at IS NULL AND next_poll_at <= :now AND NOT (id = ANY(:inflight))
        ORDER BY next_poll_at
        LIMIT :limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
    """
)


class Dispatcher:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        executor: PollExecutor,
        writer: PollWriter,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._executor = executor
        self._writer = writer
        self._settings = settings
        self._clock = clock
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def claim(self) -> list[str]:
        free = self._settings.source_max_concurrency - len(self._inflight)
        if free <= 0:
            return []
        now = self._clock.now()
        async with self._sessionmaker() as session, session.begin():
            rows = await session.execute(
                CLAIM_SQL,
                {
                    "now": now,
                    "lease_until": now + timedelta(seconds=self._settings.poll_lease_seconds),
                    "inflight": list(self._inflight),
                    "limit": free,
                },
            )
            return [row[0] for row in rows]

    async def _run_one(self, competitor_id: str) -> None:
        try:
            try:
                record = await self._executor.poll(competitor_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                # never lose a poll silently: record it as failed so counters and status move on
                logger.exception("poll crashed", extra={"competitor": competitor_id})
                record = PollRecord(
                    competitor_id=competitor_id,
                    fetched_at=self._clock.now(),
                    outcome=PollOutcome.FAILED,
                    observation=None,
                    attempts=1,
                    error_kind="internal",
                )
            await self._writer.write(record)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("poll could not be stored", extra={"competitor": competitor_id})
        finally:
            self._inflight.discard(competitor_id)

    async def tick(self) -> int:
        claimed = await self.claim()
        for competitor_id in claimed:
            self._inflight.add(competitor_id)
            task = asyncio.create_task(self._run_one(competitor_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return len(claimed)

    async def drain(self, grace_seconds: float | None = None) -> None:
        """Wait for in-flight polls; on shutdown give up after `timeout` and cancel the rest
        (their competitors are re-polled after the lease)."""
        if not self._tasks:
            return
        tasks = set(self._tasks)
        _done, pending = await asyncio.wait(tasks, timeout=grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception("dispatcher tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1.0)
        await self.drain(grace_seconds=SHUTDOWN_GRACE_SECONDS)
