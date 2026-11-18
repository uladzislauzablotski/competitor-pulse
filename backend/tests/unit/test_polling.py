from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.core.clock import SystemClock
from app.core.settings import Settings
from app.diff.model import Availability, PollOutcome
from app.polling.executor import PollExecutor
from app.polling.rate_limiter import AimdTokenBucket
from app.polling.schedule import next_interval_seconds
from app.source.client import AttemptKind, fetch_listing, listing_url, parse_retry_after

BASE = "http://source.test"
LISTING = {"title": "Acme", "tagline": "t", "price": "$39/mo", "description": "d", "promoBanner": "x"}


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


# ---------------------------------------------------------------- token bucket


async def test_bucket_spaces_requests_at_configured_rate() -> None:
    t = FakeTime()
    bucket = AimdTokenBucket(4.5, 0.2, monotonic=t.monotonic, sleep=t.sleep)
    start = t.now
    for _ in range(10):
        await bucket.acquire()
    # first token immediately, then one every 1/4.5 s (capacity 1: no burst)
    assert t.now - start == pytest.approx(9 / 4.5)


async def test_bucket_429_pauses_and_halves_rate_then_recovers() -> None:
    t = FakeTime()
    bucket = AimdTokenBucket(4.0, 0.2, monotonic=t.monotonic, sleep=t.sleep)
    await bucket.acquire()
    bucket.on_rate_limited(retry_after=3)
    assert bucket.current_rps == 2.0
    before = t.now
    await bucket.acquire()
    assert t.now - before >= 3  # waited for Retry-After
    for _ in range(4):  # one 429 per pause window → one halving each: 2.0 → 1.0 → 0.5 → 0.25 → floor 0.2
        bucket.on_rate_limited(1)
        t.now += 1
    assert bucket.current_rps == pytest.approx(0.2)  # floor
    assert bucket.rate_limited_last_hour() == 5
    t.now += 99  # 100 s since the last 429 without another one → +0.1 rps per 10 s
    await bucket.acquire()
    # recovery is measured from the END of the 1 s pause: 99 s → 9 steps of +0.1
    assert bucket.current_rps == pytest.approx(0.2 + 0.9)


async def test_bucket_several_429s_in_one_pause_window_halve_once() -> None:
    t = FakeTime()
    bucket = AimdTokenBucket(4.5, 0.2, monotonic=t.monotonic, sleep=t.sleep)
    # a burst of in-flight requests all come back 429 at about the same time
    for _ in range(8):
        bucket.on_rate_limited(retry_after=2)
        t.now += 0.05
    assert bucket.current_rps == pytest.approx(2.25)  # one decrease, not 4.5 × 0.5^8
    assert bucket.rate_limited_last_hour() == 8
    t.now += 2  # the pause is over; the next 429 is a new window
    bucket.on_rate_limited(retry_after=2)
    assert bucket.current_rps == pytest.approx(1.125)


def test_next_interval_backoff_for_never_seen() -> None:
    def interval(n: int) -> float:
        return next_interval_seconds(
            base=60, not_found_cap=3600, availability=Availability.NEVER_SEEN, consecutive_not_found=n, rand=lambda: 0.5
        )

    assert [interval(n) for n in (0, 1, 2, 3, 10)] == [60, 60, 120, 240, 3600]
    delisted = next_interval_seconds(
        base=60, not_found_cap=3600, availability=Availability.DELISTED, consecutive_not_found=9, rand=lambda: 0.5
    )
    assert delisted == 60


# ---------------------------------------------------------------- client classification


def test_parse_retry_after() -> None:
    assert parse_retry_after("2") == 2.0
    now = datetime(2026, 11, 17, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("Tue, 17 Nov 2026 12:00:05 GMT", now) == 5.0
    assert parse_retry_after("Tue, 17 Nov 2026 12:00:07 -0000", now) == 7.0  # zone-less → UTC, no TypeError
    assert parse_retry_after("999999") == 300.0  # clamped
    assert parse_retry_after("garbage") is None


def test_next_interval_does_not_overflow() -> None:
    interval = next_interval_seconds(
        base=60, not_found_cap=21600, availability=Availability.NEVER_SEEN, consecutive_not_found=5000, rand=lambda: 0.5
    )
    assert interval == 21600


def test_listing_url_encodes_id() -> None:
    assert listing_url(BASE, "a/b c") == f"{BASE}/listings/a%2Fb%20c"


@pytest.mark.parametrize(
    ("response", "kind", "error_kind"),
    [
        (httpx.Response(200, json=LISTING), AttemptKind.OK, None),
        (httpx.Response(200, text="<html>oops</html>"), AttemptKind.RETRYABLE, "invalid_body"),
        (httpx.Response(200, json=["not", "an", "object"]), AttemptKind.RETRYABLE, "invalid_body"),
        (httpx.Response(404, json={"error": "not_found"}), AttemptKind.NOT_FOUND, None),
        (httpx.Response(429, headers={"retry-after": "2"}), AttemptKind.RATE_LIMITED, None),
        (httpx.Response(502, text="<html><h1>502 Bad Gateway</h1></html>"), AttemptKind.RETRYABLE, "http_5xx"),
        (httpx.Response(400, json={}), AttemptKind.TERMINAL, "http_other"),
    ],
)
@respx.mock
async def test_fetch_listing_classification(
    response: httpx.Response, kind: AttemptKind, error_kind: str | None
) -> None:
    respx.get(f"{BASE}/listings/acme").mock(return_value=response)
    async with httpx.AsyncClient() as http:
        result = await fetch_listing(http, BASE, "acme", 5)
    assert (result.kind, result.error_kind) == (kind, error_kind)


@respx.mock
async def test_fetch_listing_timeout_and_network() -> None:
    route = respx.get(f"{BASE}/listings/acme")
    async with httpx.AsyncClient() as http:
        route.mock(side_effect=httpx.ReadTimeout("slow"))
        assert (await fetch_listing(http, BASE, "acme", 5)).error_kind == "timeout"
        route.mock(side_effect=httpx.ConnectError("down"))
        assert (await fetch_listing(http, BASE, "acme", 5)).error_kind == "network"
        route.mock(side_effect=httpx.DecodingError("bad gzip"))
        assert (await fetch_listing(http, BASE, "acme", 5)).error_kind == "network"


@respx.mock
async def test_fetch_listing_rejects_huge_body() -> None:
    respx.get(f"{BASE}/listings/acme").mock(return_value=httpx.Response(200, content=b"{" + b" " * 1_100_000 + b"}"))
    async with httpx.AsyncClient() as http:
        assert (await fetch_listing(http, BASE, "acme", 5)).error_kind == "invalid_body"


# ---------------------------------------------------------------- executor


def _executor(http: httpx.AsyncClient, t: FakeTime) -> PollExecutor:
    settings = Settings(_env_file=None, listing_source_url=BASE, source_max_attempts=3)  # type: ignore[call-arg, arg-type]
    bucket = AimdTokenBucket(1000, 0.2, monotonic=t.monotonic, sleep=t.sleep)
    return PollExecutor(http, bucket, settings, SystemClock(), sleep=t.sleep)


@respx.mock
async def test_executor_retries_5xx_then_succeeds() -> None:
    respx.get(f"{BASE}/listings/acme").mock(
        side_effect=[httpx.Response(503, json={}), httpx.Response(500, text="x"), httpx.Response(200, json=LISTING)]
    )
    t = FakeTime()
    async with httpx.AsyncClient() as http:
        record = await _executor(http, t).poll("acme")
    assert (record.outcome, record.attempts) == (PollOutcome.OK, 3)
    assert t.slept[:2] == [pytest.approx(2, rel=0.21), pytest.approx(4, rel=0.21)]


@respx.mock
async def test_executor_429_is_not_an_attempt() -> None:
    respx.get(f"{BASE}/listings/acme").mock(
        side_effect=[httpx.Response(429, headers={"retry-after": "1"})] * 4 + [httpx.Response(200, json=LISTING)]
    )
    async with httpx.AsyncClient() as http:
        record = await _executor(http, FakeTime()).poll("acme")
    assert (record.outcome, record.attempts) == (PollOutcome.OK, 1)


@respx.mock
async def test_executor_exhausted_retries_is_failed() -> None:
    respx.get(f"{BASE}/listings/acme").mock(side_effect=httpx.ReadTimeout("hang"))
    async with httpx.AsyncClient() as http:
        record = await _executor(http, FakeTime()).poll("acme")
    assert (record.outcome, record.attempts, record.error_kind) == (PollOutcome.FAILED, 3, "timeout")


@respx.mock
async def test_executor_empty_200_is_invalid_body_and_retried() -> None:
    respx.get(f"{BASE}/listings/acme").mock(return_value=httpx.Response(200, json={"promoBanner": "x"}))
    async with httpx.AsyncClient() as http:
        record = await _executor(http, FakeTime()).poll("acme")
    assert (record.outcome, record.attempts, record.error_kind) == (PollOutcome.FAILED, 3, "invalid_body")


@respx.mock
async def test_executor_partial_and_terminal() -> None:
    route = respx.get(f"{BASE}/listings/acme")
    async with httpx.AsyncClient() as http:
        route.mock(return_value=httpx.Response(200, json={**LISTING, "tagline": None}))
        partial = await _executor(http, FakeTime()).poll("acme")
        assert partial.outcome is PollOutcome.PARTIAL
        assert partial.observation is not None
        assert partial.observation.missing == frozenset({"tagline"})
        route.mock(return_value=httpx.Response(403, json={}))
        terminal = await _executor(http, FakeTime()).poll("acme")
        assert (terminal.outcome, terminal.attempts, terminal.error_kind) == (PollOutcome.FAILED, 1, "http_other")
