"""Durable daily LLM budget (architecture §9.2). Reserved atomically BEFORE every attempt."""

from __future__ import annotations

from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RESERVE_SQL = text(
    """
    INSERT INTO llm_usage (day, calls)
    SELECT :today, 1 WHERE :cap > 0
    ON CONFLICT (day) DO UPDATE SET calls = llm_usage.calls + 1
      WHERE llm_usage.calls < :cap
    RETURNING calls
    """
)


async def reserve_call(session: AsyncSession, today: date, cap: int) -> bool:
    """True if one more attempt fits in today's cap. No row returned means the cap is reached."""
    calls = await session.scalar(RESERVE_SQL, {"today": today, "cap": cap})
    return calls is not None
