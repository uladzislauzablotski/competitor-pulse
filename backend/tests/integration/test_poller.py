"""Dispatcher + executor + writer against a respx-mocked source and a real PostgreSQL."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import SystemClock
from app.core.settings import Settings
from app.db.models import Competitor, Poll, SummaryJob
from app.polling.executor import PollExecutor
from app.polling.rate_limiter import AimdTokenBucket
from app.polling.scheduler import Dispatcher
from app.polling.writer import PollWriter

pytestmark = pytest.mark.integration

SOURCE = "http://source.test"
BASE = {"title": "Acme CRM", "tagline": "Simple CRM", "price": "$39/mo", "description": "Track leads."}


async def _no_sleep(_: float) -> None:
    return None


async def _poll_once(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    """Make every tracked competitor due, then run one dispatcher tick to completion."""
    async with sessionmaker() as session, session.begin():
        for row in await session.scalars(select(Competitor)):
            row.next_poll_at = row.added_at
    cfg = settings.model_copy(update={"listing_source_url": SOURCE})
    async with httpx.AsyncClient() as http:
        bucket = AimdTokenBucket(1000, 0.2)
        executor = PollExecutor(http, bucket, cfg, SystemClock(), sleep=_no_sleep)
        dispatcher = Dispatcher(sessionmaker, executor, PollWriter(sessionmaker, cfg), cfg, SystemClock())
        await dispatcher.tick()
        await dispatcher.drain()


def _serve(**listing: Any) -> None:
    respx.get(f"{SOURCE}/listings/acme-crm").mock(return_value=httpx.Response(200, json={**BASE, **listing}))


async def _snapshots(client: AsyncClient) -> list[dict[str, Any]]:
    response = await client.get("/api/competitors/acme-crm/snapshots")
    assert response.status_code == 200
    data: list[dict[str, Any]] = response.json()
    return data


@respx.mock
async def test_full_lifecycle(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await client.post("/api/competitors", json={"id": "acme-crm"})

    _serve(promoBanner="Sale")
    await _poll_once(settings, sessionmaker)
    _serve(price="USD 39 per month", promoBanner="Webinar")  # noise only
    await _poll_once(settings, sessionmaker)
    _serve(price="$29/mo")  # structural → template
    await _poll_once(settings, sessionmaker)
    _serve(price="$29/mo", tagline="The CRM small teams love")  # free text → LLM job
    await _poll_once(settings, sessionmaker)
    respx.get(f"{SOURCE}/listings/acme-crm").mock(return_value=httpx.Response(404, json={}))
    await _poll_once(settings, sessionmaker)
    respx.get(f"{SOURCE}/listings/acme-crm").mock(return_value=httpx.Response(503, json={}))
    await _poll_once(settings, sessionmaker)

    snaps = await _snapshots(client)
    kinds = [(s["outcome"], s["changeKind"], s["summaryStatus"]) for s in reversed(snaps)]
    assert kinds == [
        ("ok", "baseline", "baseline"),
        ("ok", "none", "not_needed"),
        ("ok", "content", "ready"),
        ("ok", "content", "pending"),
        ("not_found", "delisted", "ready"),
        ("failed", "unknown", "poll_failed"),
    ]
    by_kind = list(reversed(snaps))
    assert by_kind[2]["summary"] == "Price dropped from $39/mo to $29/mo (−26%)."
    assert by_kind[2]["summarySource"] == "template"
    assert by_kind[3]["changes"] == [{"field": "tagline", "before": "Simple CRM", "after": "The CRM small teams love"}]
    assert by_kind[4]["summary"] == "Acme CRM is no longer listed at the source."
    assert by_kind[5]["summaryReason"] == "The listing could not be fetched (http_5xx after 3 attempts)."

    async with sessionmaker() as session:
        jobs = await session.scalar(select(func.count()).select_from(SummaryJob))
        assert jobs == 1
        competitor = await session.get(Competitor, "acme-crm")
        assert competitor is not None
        assert (competitor.availability, competitor.status, competitor.consecutive_failures) == (
            "delisted",
            "delisted",
            1,
        )

    _serve(price="$29/mo", tagline="The CRM small teams love")
    await _poll_once(settings, sessionmaker)
    relisted = (await _snapshots(client))[0]
    assert (relisted["changeKind"], relisted["summary"]) == ("relisted", "Acme CRM is listed at the source again.")


@respx.mock
async def test_unknown_id_becomes_not_found_with_backoff(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await client.post("/api/competitors", json={"id": "acme-crm"})
    respx.get(f"{SOURCE}/listings/acme-crm").mock(return_value=httpx.Response(404, json={}))
    await _poll_once(settings, sessionmaker)
    await _poll_once(settings, sessionmaker)

    competitor = (await client.get("/api/competitors/acme-crm")).json()
    assert competitor["status"] == "not_found"
    [latest, _] = await _snapshots(client)
    assert latest["summaryReason"] == "This competitor was not found at the source."
    async with sessionmaker() as session:
        row = await session.get(Competitor, "acme-crm")
        assert row is not None
        assert row.consecutive_not_found == 2
        assert row.last_polled_at is not None
        gap = (row.next_poll_at - row.last_polled_at).total_seconds()
        assert gap == pytest.approx(2 * settings.poll_interval_seconds, rel=0.11)


@respx.mock
async def test_removed_competitor_is_not_polled(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await client.post("/api/competitors", json={"id": "acme-crm"})
    await client.delete("/api/competitors/acme-crm")
    route = respx.get(f"{SOURCE}/listings/acme-crm").mock(return_value=httpx.Response(200, json=BASE))
    await _poll_once(settings, sessionmaker)
    assert not route.called
    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(Poll)) == 0
