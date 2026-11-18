"""Summary outbox worker against a respx-mocked LLM and a real PostgreSQL (PRD-004)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import SystemClock
from app.core.settings import Settings
from app.db.models import Competitor, LlmUsage, Poll, SummaryCache, SummaryJob
from app.diff.model import PollOutcome
from app.normalize.listing import normalize_listing
from app.polling.writer import PollRecord, PollWriter
from app.summaries.routing import SummarySource
from app.summaries.worker import SummaryWorker

pytestmark = pytest.mark.integration

LLM = "http://llm.test/v1"
BASE = {"title": "Acme CRM", "tagline": "Simple CRM", "price": "$39/mo", "description": "Track leads."}


def _ok(text: str = "Mock AI summary (not a real model).") -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"index": 0, "message": {"content": text}, "finish_reason": "stop"}], "model": "m"}
    )


def _cfg(settings: Settings, **overrides: Any) -> Settings:
    return settings.model_copy(update={"llm_base_url": LLM, **overrides})


async def _make_change(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, competitor_id: str = "acme-crm", **listing: Any
) -> None:
    """Baseline + one free-text change → exactly one queued summary job."""
    now = datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        if await session.get(Competitor, competitor_id) is None:
            session.add(Competitor(id=competitor_id, added_at=now, next_poll_at=now))
    writer = PollWriter(sessionmaker, settings)
    await writer.write(PollRecord(competitor_id, now, PollOutcome.OK, normalize_listing(BASE), 1))
    changed = normalize_listing({**BASE, "tagline": "The CRM small teams love", **listing})
    await writer.write(PollRecord(competitor_id, now + timedelta(seconds=1), PollOutcome.OK, changed, 1))


async def _run(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, rounds: int = 1) -> None:
    """Process every open job `rounds` times, ignoring backoff times (tests drive the clock)."""
    async with httpx.AsyncClient() as http:
        worker = SummaryWorker(sessionmaker, http, settings, SystemClock())
        for _ in range(rounds):
            async with sessionmaker() as session, session.begin():
                await session.execute(
                    update(SummaryJob)
                    .where(SummaryJob.status.in_(["queued", "deferred"]))
                    .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
                )
            await worker.tick()
            await worker.drain()


async def _latest(client: AsyncClient) -> dict[str, Any]:
    snaps: list[dict[str, Any]] = (await client.get("/api/competitors/acme-crm/snapshots")).json()
    return snaps[0]


@respx.mock
async def test_llm_success_stores_summary_budget_and_cache(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    route = respx.post(f"{LLM}/chat/completions").mock(return_value=_ok("Acme repositioned its tagline."))
    await _make_change(sessionmaker, cfg)
    assert (await _latest(client))["summaryStatus"] == "pending"

    await _run(sessionmaker, cfg)
    snap = await _latest(client)
    assert (snap["summaryStatus"], snap["summarySource"], snap["summary"]) == (
        "ready",
        "llm",
        "Acme repositioned its tagline.",
    )
    sent = route.calls.last.request.read().decode()
    assert "Changed fields:\\n<changes>\\ntagline: Simple CRM -> The CRM small teams love" in sent
    async with sessionmaker() as session:
        assert await session.scalar(select(LlmUsage.calls)) == 1
        assert await session.scalar(select(SummaryCache.summary_text)) == "Acme repositioned its tagline."


@respx.mock
async def test_repeated_transition_uses_cache(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    route = respx.post(f"{LLM}/chat/completions").mock(return_value=_ok("A/B flip."))
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg)
    await _make_change(sessionmaker, cfg)  # back to BASE, then the same flip again
    await _run(sessionmaker, cfg, rounds=2)
    assert route.call_count == 2  # first flip + the reverse transition; the repeated flip is cached
    snap = await _latest(client)
    assert (snap["summarySource"], snap["summary"]) == ("cache", "A/B flip.")


@respx.mock
async def test_5xx_retries_then_failed_with_fallback(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    respx.post(f"{LLM}/chat/completions").mock(return_value=httpx.Response(500, json={"error": {}}))
    await _make_change(sessionmaker, cfg)

    await _run(sessionmaker, cfg)
    snap = await _latest(client)
    assert snap["summaryStatus"] == "pending"
    assert snap["summaryReason"] == (
        "Retrying the AI summary (attempt 2 of 3) after http_5xx. The change is shown below."
    )
    assert snap["fallbackSummary"] is None

    await _run(sessionmaker, cfg, rounds=2)
    snap = await _latest(client)
    assert snap["summaryStatus"] == "failed"
    assert snap["summaryReason"] == "The AI summary failed after 3 attempts (http_5xx). The change is shown below."
    assert snap["fallbackSummary"] == 'Tagline changed from "Simple CRM" to "The CRM small teams love".'
    assert snap["changes"][0]["field"] == "tagline"


@pytest.mark.parametrize(
    ("response", "status", "error"),
    [
        (httpx.Response(401, json={}), "failed", "http_4xx"),
        (httpx.Response(200, json={"foo": 1}), "failed", "invalid_response"),
    ],
)
@respx.mock
async def test_non_retryable_errors_fail_immediately(
    client: AsyncClient,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    response: httpx.Response,
    status: str,
    error: str,
) -> None:
    cfg = _cfg(settings)
    route = respx.post(f"{LLM}/chat/completions").mock(return_value=response)
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg, rounds=3)
    assert route.call_count == 1
    snap = await _latest(client)
    assert snap["summaryStatus"] == status
    assert f"after 1 attempts ({error})" in snap["summaryReason"]


@respx.mock
async def test_unusable_after_retries(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    respx.post(f"{LLM}/chat/completions").mock(return_value=_ok("   "))
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg, rounds=3)
    snap = await _latest(client)
    assert snap["summaryStatus"] == "unusable"
    assert snap["summaryReason"].startswith("The AI returned an unusable answer (empty)")
    assert snap["fallbackSummary"] is not None


@respx.mock
async def test_timeout_is_retryable(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    respx.post(f"{LLM}/chat/completions").mock(side_effect=[httpx.ReadTimeout("slow"), _ok("Recovered.")])
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg, rounds=2)
    snap = await _latest(client)
    assert (snap["summaryStatus"], snap["summary"]) == ("ready", "Recovered.")


@respx.mock
async def test_cap_reached_defers_and_never_calls_llm(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings, llm_daily_cap=1)
    route = respx.post(f"{LLM}/chat/completions").mock(return_value=_ok())
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg)
    await _make_change(sessionmaker, cfg, description="Now with AI follow-up reminders.")
    await _run(sessionmaker, cfg)
    assert route.call_count == 1
    snap = await _latest(client)
    assert snap["summaryStatus"] == "cap_reached"
    assert snap["fallbackSummary"] is not None
    async with sessionmaker() as session:
        job = await session.scalar(select(SummaryJob).where(SummaryJob.status == "deferred"))
        assert job is not None
        assert job.next_attempt_at.hour == 0


@respx.mock
async def test_cap_zero_disables_llm(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings, llm_daily_cap=0)
    route = respx.post(f"{LLM}/chat/completions").mock(return_value=_ok())
    await _make_change(sessionmaker, cfg)
    await _run(sessionmaker, cfg)
    assert not route.called
    app_snap = await _latest(client)
    assert app_snap["summaryStatus"] == "cap_reached"


async def test_reaper_requeues_expired_running_jobs(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    await _make_change(sessionmaker, cfg)
    async with sessionmaker() as session, session.begin():
        await session.execute(
            update(SummaryJob).values(status="running", next_attempt_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    async with httpx.AsyncClient() as http:
        assert await SummaryWorker(sessionmaker, http, cfg, SystemClock()).reap() == 1


async def test_stale_run_cannot_overwrite_a_reaped_job(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Fencing: a run whose lease expired (job re-queued by the reaper) must not write anything."""
    cfg = _cfg(settings)
    await _make_change(sessionmaker, cfg)
    async with httpx.AsyncClient() as http:
        worker = SummaryWorker(sessionmaker, http, cfg, SystemClock())
        async with sessionmaker() as session, session.begin():
            await session.execute(update(SummaryJob).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
        [claim] = await worker.claim()
        async with sessionmaker() as session, session.begin():  # simulate the reaper taking the job back
            await session.execute(update(SummaryJob).values(status="queued", next_attempt_at=datetime.now(UTC)))
        async with sessionmaker() as session:
            job = await session.get(SummaryJob, claim.job_id)
        assert job is not None
        await worker._store_ready(claim, job, "stale text", SummarySource.LLM, 1, None)
    async with sessionmaker() as session:
        job = await session.get(SummaryJob, claim.job_id)
        assert job is not None
        assert job.status == "queued"
        texts = (await session.scalars(select(Poll.summary_text).where(Poll.summary_text.is_not(None)))).all()
        assert "stale text" not in texts


async def test_reaper_counts_expired_lease_as_attempt_and_fails_at_max(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    await _make_change(sessionmaker, cfg)
    async with httpx.AsyncClient() as http:
        worker = SummaryWorker(sessionmaker, http, cfg, SystemClock())
        for _ in range(cfg.llm_max_attempts):
            async with sessionmaker() as session, session.begin():
                await session.execute(
                    update(SummaryJob).values(
                        status="running", next_attempt_at=datetime.now(UTC) - timedelta(minutes=1)
                    )
                )
            await worker.reap()
    async with sessionmaker() as session:
        job = await session.scalar(select(SummaryJob))
        assert job is not None
        assert (job.status, job.attempts) == ("failed", cfg.llm_max_attempts)
        poll = await session.scalar(select(Poll).where(Poll.changed))
        assert poll is not None
        assert poll.summary_status == "failed"


async def test_removed_while_polling_gets_no_llm_job(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    cfg = _cfg(settings)
    now = datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        session.add(Competitor(id="acme-crm", added_at=now, next_poll_at=now))
    writer = PollWriter(sessionmaker, cfg)
    await writer.write(PollRecord("acme-crm", now, PollOutcome.OK, normalize_listing(BASE), 1))
    async with sessionmaker() as session, session.begin():
        row = await session.get(Competitor, "acme-crm")
        assert row is not None
        row.removed_at = now
    changed = normalize_listing({**BASE, "tagline": "New"})
    await writer.write(PollRecord("acme-crm", now + timedelta(seconds=1), PollOutcome.OK, changed, 1))
    async with sessionmaker() as session:
        assert await session.scalar(select(SummaryJob)) is None
