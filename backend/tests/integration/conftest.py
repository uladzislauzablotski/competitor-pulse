"""Integration fixtures: a dedicated `pulse_test` database migrated with Alembic, truncated per test."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.db.session import create_engine, create_sessionmaker
from app.main import create_app

TEST_DB = "pulse_test"
ADMIN_DSN = os.environ.get("TEST_ADMIN_DSN", "postgresql://pulse:pulse@localhost:5432/pulse")
TEST_URL = os.environ.get("TEST_DATABASE_URL", f"postgresql+asyncpg://pulse:pulse@localhost:5432/{TEST_DB}")
BACKEND = Path(__file__).resolve().parents[2]
TABLES = "polls, summary_jobs, summary_cache, llm_usage, worker_state, listing_versions, competitors"


async def _ensure_database() -> None:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=3)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"PostgreSQL not reachable ({exc}); start it with `docker compose up -d postgres`")
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", TEST_DB)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        await conn.close()


@pytest.fixture(scope="session")
async def settings() -> Settings:
    await _ensure_database()
    env = {**os.environ, "DATABASE_URL": TEST_URL}
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=env,
        check=True,
        capture_output=True,
    )
    return Settings(_env_file=None, database_url=TEST_URL, poll_interval_seconds=60)  # type: ignore[call-arg]


@pytest.fixture(scope="session")
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings)
    yield engine
    await engine.dispose()


@pytest.fixture
async def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    return create_sessionmaker(engine)


@pytest.fixture
async def client(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    app.state.sessionmaker = sessionmaker
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
