"""Operational counters for local verification (architecture §10, PRD-006 FR-21)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, select

from app.api_deps import ClockDep, SessionDep, SettingsDep
from app.db.models import Competitor, LlmUsage, Poll, SummaryJob, WorkerState

router = APIRouter(prefix="/api", tags=["stats"])


@router.get("/stats")
async def stats(session: SessionDep, settings: SettingsDep, clock: ClockDep) -> dict[str, Any]:
    now = clock.now()
    calls = await session.scalar(select(LlmUsage.calls).where(LlmUsage.day == now.date()))
    jobs = dict((await session.execute(select(SummaryJob.status, func.count()).group_by(SummaryJob.status))).all())
    polls = dict(
        (
            await session.execute(
                select(Poll.outcome, func.count())
                .where(Poll.fetched_at >= now - timedelta(hours=1))
                .group_by(Poll.outcome)
            )
        ).all()
    )
    tracked = await session.scalar(select(func.count()).where(Competitor.removed_at.is_(None)))
    overdue = await session.scalar(
        select(func.count()).where(
            Competitor.removed_at.is_(None),
            Competitor.next_poll_at < now - timedelta(seconds=settings.poll_interval_seconds),
        )
    )
    worker = await session.get(WorkerState, 1)
    return {
        "llm": {"callsToday": calls or 0, "dailyCap": settings.llm_daily_cap},
        "summaryJobs": jobs,
        "polls": {"lastHour": polls},
        "scheduler": {"tracked": tracked or 0, "overdue": overdue or 0},
        "worker": None
        if worker is None
        else {
            "leader": worker.leader_id,
            "leaderSince": worker.leader_since,
            "heartbeatAt": worker.heartbeat_at,
            "pausedUntil": worker.paused_until,
            "currentRps": worker.current_rps,
            "rateLimitedLastHour": worker.rate_limited_last_hour,
        },
    }
