"""One poll of one competitor: rate-limited attempts with retries, then a single stored outcome (§7.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from app.core.clock import Clock
from app.core.settings import Settings
from app.diff.model import PollOutcome
from app.normalize.listing import Observation, normalize_listing
from app.polling.rate_limiter import AimdTokenBucket
from app.polling.schedule import retry_backoff_seconds
from app.polling.writer import PollRecord
from app.source.client import AttemptKind, AttemptResult, fetch_listing


class PollExecutor:
    def __init__(
        self,
        http: httpx.AsyncClient,
        bucket: AimdTokenBucket,
        settings: Settings,
        clock: Clock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._bucket = bucket
        self._settings = settings
        self._clock = clock
        self._sleep = sleep

    async def _attempt(self, competitor_id: str) -> AttemptResult:
        await self._bucket.acquire()
        return await fetch_listing(
            self._http, self._settings.source_base, competitor_id, self._settings.source_timeout_seconds
        )

    async def poll(self, competitor_id: str) -> PollRecord:
        attempts = 0
        latency = 0
        last: AttemptResult | None = None
        while attempts < self._settings.source_max_attempts:
            result = await self._attempt(competitor_id)
            if result.kind is AttemptKind.RATE_LIMITED:
                # our own pacing problem: global pause + AIMD decrease; never counted as an attempt
                self._bucket.on_rate_limited(result.retry_after)
                continue
            attempts += 1
            latency += result.latency_ms
            last = result

            if result.kind is AttemptKind.OK and result.body is not None:
                observation: Observation = normalize_listing(result.body)
                if not observation.is_empty:
                    outcome = PollOutcome.PARTIAL if observation.missing else PollOutcome.OK
                    return self._record(competitor_id, outcome, observation, attempts, latency, result)
                last = AttemptResult(AttemptKind.RETRYABLE, http_status=200, error_kind="invalid_body")
            elif result.kind is AttemptKind.NOT_FOUND:
                return self._record(competitor_id, PollOutcome.NOT_FOUND, None, attempts, latency, result)
            elif result.kind is AttemptKind.TERMINAL:
                break

            if attempts < self._settings.source_max_attempts:
                await self._sleep(retry_backoff_seconds(attempts))

        if last is None:
            raise RuntimeError("poll finished without any attempt")
        return self._record(competitor_id, PollOutcome.FAILED, None, attempts, latency, last)

    def _record(
        self,
        competitor_id: str,
        outcome: PollOutcome,
        observation: Observation | None,
        attempts: int,
        latency: int,
        result: AttemptResult,
    ) -> PollRecord:
        return PollRecord(
            competitor_id=competitor_id,
            fetched_at=self._clock.now(),
            outcome=outcome,
            observation=observation,
            attempts=attempts,
            http_status=result.http_status,
            error_kind=result.error_kind if outcome is PollOutcome.FAILED else None,
            latency_ms=latency,
        )
