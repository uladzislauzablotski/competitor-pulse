"""Global token bucket with a 429 pause and AIMD rate control (architecture §8, ADR-004).

Capacity is 1 token (no bursts). A 429 pauses the bucket until Retry-After and halves the rate
(floor SOURCE_RATE_MIN_RPS). Several 429s inside one pause window count as one decrease: they come from
requests issued before the pause. Every 10 s without a 429 the rate grows by 0.1 rps up to the configured rate.
Acquirers are served FIFO under one lock, so request starts are evenly spaced.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable

INCREASE_STEP_RPS = 0.1
INCREASE_EVERY_SECONDS = 10.0
DECREASE_FACTOR = 0.5
DEFAULT_RETRY_AFTER = 1.0
EPSILON = 1e-6  # float tolerance: never spin on 0.9999999 tokens


class AimdTokenBucket:
    def __init__(
        self,
        max_rps: float,
        min_rps: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._max = max_rps
        self._min = min_rps
        self._rate = max_rps
        self._now = monotonic
        self._sleep = sleep
        self._lock = asyncio.Lock()
        start = monotonic()
        self._tokens = 1.0
        self._updated = start
        self._paused_until = start
        self._last_adjust = start
        self._last_429 = float("-inf")
        self._rate_limited_at: deque[float] = deque()

    @property
    def current_rps(self) -> float:
        return self._rate

    @property
    def paused_for(self) -> float:
        return max(0.0, self._paused_until - self._now())

    def rate_limited_last_hour(self) -> int:
        cutoff = self._now() - 3600
        while self._rate_limited_at and self._rate_limited_at[0] < cutoff:
            self._rate_limited_at.popleft()
        return len(self._rate_limited_at)

    def _refresh(self, now: float) -> None:
        if now - self._last_429 >= INCREASE_EVERY_SECONDS:
            steps = int((now - self._last_adjust) // INCREASE_EVERY_SECONDS)
            if steps > 0:
                self._rate = min(self._max, self._rate + INCREASE_STEP_RPS * steps)
                self._last_adjust += steps * INCREASE_EVERY_SECONDS
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(1.0, self._tokens + elapsed * self._rate)
        self._updated = now

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._now()
                if now < self._paused_until:
                    await self._sleep(max(self._paused_until - now, 0.001))
                    continue
                self._refresh(now)
                if self._tokens >= 1.0 - EPSILON:
                    self._tokens = max(0.0, self._tokens - 1.0)
                    return
                await self._sleep(max((1.0 - self._tokens) / self._rate, 0.001))

    def on_rate_limited(self, retry_after: float | None) -> None:
        now = self._now()
        if now >= self._paused_until:  # one decrease per pause window (PRD-002 FR-13)
            self._rate = max(self._min, self._rate * DECREASE_FACTOR)
        self._paused_until = max(self._paused_until, now + (retry_after or DEFAULT_RETRY_AFTER))
        self._tokens = 0.0
        self._updated = max(self._updated, self._paused_until)
        self._last_429 = self._paused_until  # recovery is measured from the end of the pause
        self._last_adjust = self._paused_until
        self._rate_limited_at.append(now)
