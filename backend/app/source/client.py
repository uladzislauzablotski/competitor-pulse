"""Listing-source HTTP client + response classification (architecture §7.1). One attempt per call."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from urllib.parse import quote

import httpx

MAX_BODY_BYTES = 1_000_000


class AttemptKind(StrEnum):
    OK = "ok"  # 200 with a JSON object
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    RETRYABLE = "retryable"
    TERMINAL = "terminal"


@dataclass(frozen=True, slots=True)
class AttemptResult:
    kind: AttemptKind
    body: Mapping[str, object] | None = None
    http_status: int | None = None
    error_kind: str | None = None  # timeout | http_5xx | http_other | network | invalid_body
    retry_after: float | None = None
    latency_ms: int = 0


MAX_RETRY_AFTER_SECONDS = 300.0


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds or HTTP-date; clamped to [0, MAX_RETRY_AFTER_SECONDS]. A zone-less date is treated as UTC."""
    if not value:
        return None
    value = value.strip()
    seconds: float
    if value.isdigit():
        seconds = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return min(max(0.0, seconds), MAX_RETRY_AFTER_SECONDS)


def listing_url(base: str, competitor_id: str) -> str:
    return f"{base}/listings/{quote(competitor_id, safe='')}"


async def _read_limited(response: httpx.Response) -> bytes | None:
    """Read the body but stop at MAX_BODY_BYTES (None = too large)."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_listing(
    client: httpx.AsyncClient, base: str, competitor_id: str, timeout_seconds: float
) -> AttemptResult:
    started = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        # asyncio.timeout bounds the WHOLE attempt; httpx.Timeout alone limits each phase separately
        async with asyncio.timeout(timeout_seconds):
            async with client.stream(
                "GET", listing_url(base, competitor_id), timeout=httpx.Timeout(timeout_seconds)
            ) as response:
                status = response.status_code
                retry_after = response.headers.get("retry-after")
                raw = await _read_limited(response) if status == 200 else None
    except (TimeoutError, httpx.TimeoutException):
        return AttemptResult(AttemptKind.RETRYABLE, error_kind="timeout", latency_ms=elapsed())
    except httpx.HTTPError:  # transport errors, decoding errors, protocol errors …
        return AttemptResult(AttemptKind.RETRYABLE, error_kind="network", latency_ms=elapsed())

    if status == 200:
        body: object = None
        if raw is not None:
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
        if not isinstance(body, dict):
            return AttemptResult(
                AttemptKind.RETRYABLE, http_status=status, error_kind="invalid_body", latency_ms=elapsed()
            )
        return AttemptResult(AttemptKind.OK, body=body, http_status=status, latency_ms=elapsed())
    if status == 404:
        return AttemptResult(AttemptKind.NOT_FOUND, http_status=status, latency_ms=elapsed())
    if status == 429:
        return AttemptResult(
            AttemptKind.RATE_LIMITED,
            http_status=status,
            retry_after=parse_retry_after(retry_after),
            latency_ms=elapsed(),
        )
    if status >= 500:  # body may be HTML — never parsed
        return AttemptResult(AttemptKind.RETRYABLE, http_status=status, error_kind="http_5xx", latency_ms=elapsed())
    return AttemptResult(AttemptKind.TERMINAL, http_status=status, error_kind="http_other", latency_ms=elapsed())
