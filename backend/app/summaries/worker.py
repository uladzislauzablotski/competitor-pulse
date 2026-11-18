"""Outbox consumer: turns queued summary_jobs into LLM summaries (architecture §9, PRD-004).

The poll row is always committed before a job exists, so nothing here can lose a poll. The LLM call
runs outside any DB transaction; each state change is a short transaction of its own.

Fencing: claiming a job sets status='running' and next_attempt_at=<lease>. Every later write of that
job is conditional on `status='running' AND next_attempt_at=<lease>`, and the poll row is only touched
when that job update matched. A job re-queued by the reaper (or re-claimed by another run) can
therefore never be overwritten by a slow, stale run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from sqlalchemy import ColumnElement, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.settings import Settings
from app.db.mapping import version_to_listing
from app.db.models import ListingVersion, Poll, SummaryCache, SummaryJob
from app.diff.model import ChangeKind, FieldChange
from app.normalize.listing import FIELDS, CanonicalListing
from app.snapshots.service import next_utc_midnight
from app.summaries.budget import reserve_call
from app.summaries.llm_client import LlmResult, LlmResultKind, complete
from app.summaries.prompt import PROMPT_VERSION, build_messages
from app.summaries.routing import SummarySource, SummaryStatus
from app.summaries.templates import STRUCTURAL_FIELDS, structural_summary

logger = logging.getLogger(__name__)

RETRY_BACKOFF_SECONDS = (30.0, 120.0)
JITTER = 0.10
MIDNIGHT_SPREAD_SECONDS = 300.0  # deferred jobs don't all fire at 00:00:00

CLAIM_SQL = text(
    """
    UPDATE summary_jobs SET status = 'running', next_attempt_at = :lease_until
    WHERE id IN (
        SELECT id FROM summary_jobs
        WHERE status IN ('queued', 'deferred') AND next_attempt_at <= :now
        ORDER BY created_at
        LIMIT :limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
    """
)
# A lease that expired means the run crashed or hung: that counts as a failed attempt, so a job that
# reliably kills the worker cannot loop forever (and burn budget) — it ends `failed` after max attempts.
REAP_SQL = text(
    """
    UPDATE summary_jobs
    SET attempts = attempts + 1,
        last_error = 'lease expired',
        status = CASE WHEN attempts + 1 >= :max_attempts THEN 'failed' ELSE 'queued' END,
        next_attempt_at = :now
    WHERE status = 'running' AND next_attempt_at < :now
    RETURNING id, status, poll_id, poll_fetched_at, attempts
    """
)


@dataclass(frozen=True, slots=True)
class Claim:
    job_id: int
    lease: datetime


class SummaryWorker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        settings: Settings,
        clock: Clock,
        *,
        rand: random.Random | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._http = http
        self._settings = settings
        self._clock = clock
        self._rand = rand or random.Random()
        self._tasks: set[asyncio.Task[None]] = set()
        # the model is part of the cache key: switching from the mock to a real model must not
        # keep serving "Mock AI summary …" texts from the cache
        self._cache_version = f"{PROMPT_VERSION}:{settings.llm_model}"

    # ------------------------------------------------------------ loop

    async def claim(self) -> list[Claim]:
        free = self._settings.llm_max_concurrency - len(self._tasks)
        if free <= 0:
            return []
        now = self._clock.now()
        lease = now + timedelta(seconds=2 * self._settings.llm_timeout_seconds)
        async with self._sessionmaker() as session, session.begin():
            rows = await session.execute(CLAIM_SQL, {"now": now, "lease_until": lease, "limit": free})
            return [Claim(row[0], lease) for row in rows]

    async def reap(self) -> int:
        now = self._clock.now()
        async with self._sessionmaker() as session, session.begin():
            rows = (
                await session.execute(REAP_SQL, {"now": now, "max_attempts": self._settings.llm_max_attempts})
            ).all()
            for _job_id, status, poll_id, fetched_at, attempts in rows:
                values: dict[str, object] = {"summary_attempts": attempts, "summary_error": "timeout"}
                values["summary_status"] = SummaryStatus.FAILED if status == "failed" else SummaryStatus.PENDING
                await session.execute(
                    update(Poll).where(Poll.id == poll_id, Poll.fetched_at == fetched_at).values(**values)
                )
        if rows:
            logger.warning("reaped summary jobs with an expired lease", extra={"count": len(rows)})
        return len(rows)

    async def tick(self) -> int:
        claimed = await self.claim()
        for claim in claimed:
            task = asyncio.create_task(self._safe_process(claim))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return len(claimed)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def run_forever(self, stop: asyncio.Event) -> None:
        last_reap = float("-inf")
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            try:
                if loop.time() - last_reap >= 30:
                    last_reap = loop.time()
                    await self.reap()
                await self.tick()
            except Exception:
                logger.exception("summary tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1.0)
        await self.drain()

    async def _safe_process(self, claim: Claim) -> None:
        try:
            await self.process(claim)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("summary job crashed", extra={"job": claim.job_id})
            # a crash is a failed attempt (counted, retried with backoff, eventually `failed`)
            with contextlib.suppress(Exception):
                async with self._sessionmaker() as session:
                    job = await session.get(SummaryJob, claim.job_id)
                if job is not None:
                    await self._handle_failure(
                        claim, job, job.attempts + 1, LlmResult(LlmResultKind.RETRYABLE, error="network")
                    )

    # ------------------------------------------------------------ one job

    async def process(self, claim: Claim) -> None:
        settings = self._settings
        async with self._sessionmaker() as session:
            job = await session.get(SummaryJob, claim.job_id)
            if job is None:
                return
            poll = await session.get(Poll, (job.poll_id, job.poll_fetched_at))
            before_row = await session.get(ListingVersion, job.from_version_id)
            after_row = await session.get(ListingVersion, job.to_version_id)
        if poll is None or before_row is None or after_row is None:
            await self._finish_job(claim, "done", "poll or versions no longer exist")
            return

        before = version_to_listing(before_row) or CanonicalListing()
        after = version_to_listing(after_row) or CanonicalListing()
        changes = [
            FieldChange(name, before.display(name), after.display(name))
            for name in FIELDS
            if name in (poll.changed_fields or [])
        ]
        relisted = poll.change_kind == ChangeKind.RELISTED

        if not relisted:  # a relisting adds context to the text, so it is never served from the cache
            cached = await self._cache_get(job.competitor_id, before_row.content_hash, after_row.content_hash)
            if cached is not None:
                await self._store_ready(claim, job, cached, SummarySource.CACHE, job.attempts, None)
                return

        if settings.llm_daily_cap == 0:  # LLM disabled: nothing will ever be retried; close the job
            await self._finish_job(
                claim, "done", "LLM disabled (LLM_DAILY_CAP=0)", poll_status=SummaryStatus.CAP_REACHED
            )
            return

        now = self._clock.now()
        async with self._sessionmaker() as session, session.begin():
            if not await reserve_call(session, now.date(), settings.llm_daily_cap):
                until = next_utc_midnight(now) + timedelta(seconds=self._rand.uniform(0, MIDNIGHT_SPREAD_SECONDS))
                await self._defer(session, claim, job, until)
                return
            # budget reserved: a job deferred earlier is being worked on again
            await session.execute(
                update(Poll)
                .where(
                    Poll.id == job.poll_id,
                    Poll.fetched_at == job.poll_fetched_at,
                    Poll.summary_status == SummaryStatus.CAP_REACHED,
                )
                .values(summary_status=SummaryStatus.PENDING)
            )

        hint_fields = {c.field for c in changes} & STRUCTURAL_FIELDS
        hint = structural_summary(before, after, hint_fields) if hint_fields else None
        result = await complete(
            self._http,
            base_url=settings.llm_base,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            messages=build_messages(job.competitor_id, changes, before, after, hint, relisted=relisted),
            timeout_seconds=settings.llm_timeout_seconds,
            max_chars=settings.llm_max_summary_chars,
        )
        attempts = job.attempts + 1
        logger.info(
            "llm attempt",
            extra={"job": job.id, "competitor": job.competitor_id, "result": str(result.kind), "error": result.error},
        )
        if result.kind is LlmResultKind.OK and result.text is not None:
            cache = None if relisted else (before_row.content_hash, after_row.content_hash)
            await self._store_ready(claim, job, result.text, SummarySource.LLM, attempts, cache)
            return
        await self._handle_failure(claim, job, attempts, result)

    # ------------------------------------------------------------ fenced writes

    @staticmethod
    def _fenced(claim: Claim) -> tuple[ColumnElement[bool], ...]:
        return (
            SummaryJob.id == claim.job_id,
            SummaryJob.status == "running",
            SummaryJob.next_attempt_at == claim.lease,
        )

    async def _update_job(self, session: AsyncSession, claim: Claim, **values: object) -> bool:
        result = await session.execute(
            update(SummaryJob).where(*self._fenced(claim)).values(**values).returning(SummaryJob.id)
        )
        owned = result.first() is not None
        if not owned:
            logger.warning("stale summary run discarded (lease lost)", extra={"job": claim.job_id})
        return owned

    async def _update_poll(self, session: AsyncSession, job: SummaryJob, **values: object) -> None:
        await session.execute(
            update(Poll).where(Poll.id == job.poll_id, Poll.fetched_at == job.poll_fetched_at).values(**values)
        )

    async def _handle_failure(self, claim: Claim, job: SummaryJob, attempts: int, result: LlmResult) -> None:
        final = result.kind is LlmResultKind.FATAL or attempts >= self._settings.llm_max_attempts
        async with self._sessionmaker() as session, session.begin():
            if final:
                status = SummaryStatus.UNUSABLE if result.kind is LlmResultKind.UNUSABLE else SummaryStatus.FAILED
                if await self._update_job(session, claim, status="failed", attempts=attempts, last_error=result.error):
                    await self._update_poll(
                        session, job, summary_status=status, summary_attempts=attempts, summary_error=result.error
                    )
                return
            base = result.retry_after or RETRY_BACKOFF_SECONDS[min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            delay = base * (1 + self._rand.uniform(-JITTER, JITTER))
            next_at = self._clock.now() + timedelta(seconds=delay)
            if await self._update_job(
                session, claim, status="queued", attempts=attempts, last_error=result.error, next_attempt_at=next_at
            ):
                await self._update_poll(
                    session,
                    job,
                    summary_status=SummaryStatus.PENDING,
                    summary_attempts=attempts,
                    summary_error=result.error,
                )

    async def _defer(self, session: AsyncSession, claim: Claim, job: SummaryJob, until: datetime) -> None:
        if await self._update_job(session, claim, status="deferred", next_attempt_at=until):
            await self._update_poll(session, job, summary_status=SummaryStatus.CAP_REACHED)
            logger.info("llm budget reached; job deferred", extra={"job": job.id, "until": until.isoformat()})

    async def _store_ready(
        self,
        claim: Claim,
        job: SummaryJob,
        summary: str,
        source: SummarySource,
        attempts: int,
        cache: tuple[str, str] | None,
    ) -> None:
        """Summary, job completion and cache entry in ONE transaction (PRD-004 FR-13)."""
        async with self._sessionmaker() as session, session.begin():
            if not await self._update_job(session, claim, status="done", attempts=attempts):
                return
            await self._update_poll(
                session,
                job,
                summary_status=SummaryStatus.READY,
                summary_text=summary,
                summary_source=source,
                summary_error=None,
                summary_attempts=attempts,
            )
            if cache is not None:
                await session.execute(
                    insert(SummaryCache)
                    .values(
                        competitor_id=job.competitor_id,
                        from_hash=cache[0],
                        to_hash=cache[1],
                        prompt_version=self._cache_version,
                        summary_text=summary,
                        created_at=self._clock.now(),
                    )
                    .on_conflict_do_nothing()
                )

    async def _finish_job(
        self, claim: Claim, status: str, reason: str, *, poll_status: SummaryStatus | None = None
    ) -> None:
        async with self._sessionmaker() as session, session.begin():
            job = await session.get(SummaryJob, claim.job_id)
            if await self._update_job(session, claim, status=status, last_error=reason) and poll_status and job:
                await self._update_poll(session, job, summary_status=poll_status)

    async def _cache_get(self, competitor_id: str, from_hash: str, to_hash: str) -> str | None:
        async with self._sessionmaker() as session:
            return await session.scalar(
                select(SummaryCache.summary_text).where(
                    SummaryCache.competitor_id == competitor_id,
                    SummaryCache.from_hash == from_hash,
                    SummaryCache.to_hash == to_hash,
                    SummaryCache.prompt_version == self._cache_version,
                )
            )
