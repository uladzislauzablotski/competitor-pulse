from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.maintenance.service import Maintenance, partition_end
from app.polling.rate_limiter import AimdTokenBucket

pytestmark = pytest.mark.integration


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def test_partition_end() -> None:
    assert partition_end("polls_2026_12") == datetime(2027, 1, 1, tzinfo=UTC)
    assert partition_end("polls_default") is None


async def test_partitions_and_retention_drop_only_old_partitions(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS polls_2020_01 PARTITION OF polls "
                "FOR VALUES FROM ('2020-01-01 00:00+00') TO ('2020-02-01 00:00+00')"
            )
        )
    maintenance = Maintenance(sessionmaker, settings, FixedClock(datetime.now(UTC)))
    await maintenance.ensure_partitions()
    dropped = await maintenance.apply_retention()
    assert "polls_2020_01" in dropped


async def test_retention_boundary_is_exactly_90_days(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS polls_2021_03 PARTITION OF polls "
                "FOR VALUES FROM ('2021-03-01 00:00+00') TO ('2021-04-01 00:00+00')"
            )
        )
    end = datetime(2021, 4, 1, tzinfo=UTC)
    one_us_early = Maintenance(sessionmaker, settings, FixedClock(end + timedelta(days=90) - timedelta(microseconds=1)))
    assert "polls_2021_03" not in await one_us_early.apply_retention()  # newest row may be < 90 days old
    exactly = Maintenance(sessionmaker, settings, FixedClock(end + timedelta(days=90)))
    assert "polls_2021_03" in await exactly.apply_retention()


async def test_heartbeat_feeds_stats(
    client: AsyncClient, settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    bucket = AimdTokenBucket(4.5, 0.2)
    bucket.on_rate_limited(2)
    await Maintenance(sessionmaker, settings, FixedClock(datetime.now(UTC))).heartbeat(
        "host:1", datetime.now(UTC), bucket
    )
    stats = (await client.get("/api/stats")).json()
    assert stats["worker"]["leader"] == "host:1"
    assert stats["worker"]["currentRps"] == pytest.approx(2.25)
    assert stats["worker"]["rateLimitedLastHour"] == 1
    assert stats["worker"]["pausedUntil"] is not None
    assert stats["llm"] == {"callsToday": 0, "dailyCap": settings.llm_daily_cap}
