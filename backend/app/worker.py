"""Worker entrypoint: `python -m app.worker`.

Only the holder of a Postgres advisory lock (on a dedicated connection) runs the loops, which makes the
in-process token bucket, in-flight set and LLM budget accounting globally correct (architecture §2, ADR-004).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.clock import SystemClock
from app.core.logging import configure_logging
from app.core.settings import Settings, get_settings
from app.db.session import create_engine, create_sessionmaker
from app.maintenance.service import Maintenance
from app.polling.executor import PollExecutor
from app.polling.rate_limiter import AimdTokenBucket
from app.polling.scheduler import Dispatcher
from app.polling.writer import PollWriter
from app.summaries.worker import SummaryWorker

logger = logging.getLogger("app.worker")

LEADER_LOCK_KEY = 0x50554C5345  # "PULSE"
LOCK_RETRY_SECONDS = 5.0
HEARTBEAT_SECONDS = 5.0
MAINTENANCE_SECONDS = 3600.0


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _maintenance_loop(
    maintenance: Maintenance, stop: asyncio.Event, leader_id: str, bucket: AimdTokenBucket
) -> None:
    clock = SystemClock()
    leader_since = clock.now()
    loop = asyncio.get_running_loop()
    last_hourly = float("-inf")
    while not stop.is_set():
        if loop.time() - last_hourly >= MAINTENANCE_SECONDS:
            last_hourly = loop.time()  # even on failure: never hammer the DB every heartbeat
            try:
                await maintenance.ensure_partitions()
                await maintenance.apply_retention()
            except Exception:
                logger.exception("partition maintenance / retention failed; retrying in an hour")
        try:
            await maintenance.heartbeat(leader_id, leader_since, bucket)
        except Exception:
            logger.exception("heartbeat failed")
        await _sleep_or_stop(stop, HEARTBEAT_SECONDS)


async def _watch_leader_lock(lock_conn: AsyncConnection, stop: asyncio.Event, lost: asyncio.Event) -> None:
    """The advisory lock lives on `lock_conn`; if that connection dies, Postgres releases the lock and a
    standby may become leader. Probe it every few seconds and stop this worker if it is gone."""
    while not stop.is_set():
        await _sleep_or_stop(stop, HEARTBEAT_SECONDS)
        if stop.is_set():
            return
        try:
            held = await asyncio.wait_for(
                lock_conn.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                        "AND pid = pg_backend_pid() AND objid = :k AND granted)"
                    ),
                    {"k": LEADER_LOCK_KEY & 0xFFFFFFFF},
                ),
                timeout=5,
            )
            await lock_conn.commit()
        except Exception:
            held = False
        if not held:
            logger.error("leader lock lost; stopping so the container restarts and re-elects")
            lost.set()
            stop.set()
            return


async def run(settings: Settings, stop: asyncio.Event) -> None:
    engine = create_engine(settings)
    sessionmaker = create_sessionmaker(engine)
    clock = SystemClock()
    leader_id = f"{socket.gethostname()}:{os.getpid()}"

    async with engine.connect() as lock_conn:
        while not stop.is_set():
            got = await lock_conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LEADER_LOCK_KEY})
            await lock_conn.commit()
            if got:
                break
            logger.info("standby: another worker holds the leader lock")
            await _sleep_or_stop(stop, LOCK_RETRY_SECONDS)
        if stop.is_set():
            await engine.dispose()
            return
        logger.info("leader lock acquired", extra={"leader": leader_id})

        limits = httpx.Limits(max_connections=settings.source_max_concurrency + settings.llm_max_concurrency)
        async with httpx.AsyncClient(limits=limits, follow_redirects=False) as http:
            bucket = AimdTokenBucket(settings.source_rate_limit_rps, settings.source_rate_min_rps)
            executor = PollExecutor(http, bucket, settings, clock)
            dispatcher = Dispatcher(sessionmaker, executor, PollWriter(sessionmaker, settings), settings, clock)
            summaries = SummaryWorker(sessionmaker, http, settings, clock)
            maintenance = Maintenance(sessionmaker, settings, clock)
            lost = asyncio.Event()
            await asyncio.gather(
                dispatcher.run_forever(stop),
                summaries.run_forever(stop),
                _maintenance_loop(maintenance, stop, leader_id, bucket),
                _watch_leader_lock(lock_conn, stop, lost),
            )
    await engine.dispose()
    logger.info("worker stopped")
    if lost.is_set():
        raise SystemExit(1)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)

    async def _main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run(settings, stop)

    asyncio.run(_main())


if __name__ == "__main__":
    main()
