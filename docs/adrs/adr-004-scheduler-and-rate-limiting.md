# ADR-004: DB-driven scheduler and global token-bucket rate limiting

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer

## Context

Every tracked competitor is polled periodically, on a configurable interval, within the source's global rate limit. The production context ([brief](../brief.md)): **6,000 competitors every 15 minutes** against a source that allows **at most 5 requests per second in total**.

Observed source behaviour (from `listing-source-server.mjs`) that the scheduler must survive:

| Behaviour | Detail | Consequence for the client |
|---|---|---|
| Global token bucket | Refills at `rateLimitPerSecond` (default 5); **capacity `max(1, rate)`** → 5 tokens at the default rate, i.e. a burst of at most ~5 requests | Requests must be **evenly paced**, not fired in batches at the top of the minute |
| `429` + `Retry-After` | When no token is available; `Retry-After` = `ceil((1 - tokens) / rate)` seconds, minimum 1 | Back off *globally*, not only for the request that got 429 |
| `429` responses do not consume tokens, but they **do** count toward request statistics | — | Hammering after a 429 is pointless and looks abusive |
| Normal latency | 50–800 ms | — |
| Slow path | 5 % of requests take **8 s** (`slowRate`, `slowMs`) | Sequential polling would collapse throughput; need concurrency |
| Hang | 1 % get **no response**; the socket is destroyed after **60 s** (`timeoutRate`, `timeoutMs`); forced via `timeoutNext` | Every request needs a hard client timeout |
| Errors | 3 % `5xx` (`500` JSON, `502` **HTML**, `503` JSON); forced via `failNext` | Retry, and never parse a 5xx body as JSON blindly |
| Other source settings | Another deployment of the source may run with **different settings** — the rate limit may be lower than 5 | Limit must be configurable *and* the client must adapt to 429s |

Arithmetic (details in [ADR-008](adr-008-production-capacity-tradeoffs.md)): 6,000 / 900 s = **6.67 rps** needed vs 5 rps allowed. A full cycle at our configured **4.5 rps** takes 6,000 / 4.5 ≈ 1,333 s ≈ **22 minutes**. The scheduler must therefore degrade *gracefully and fairly* under permanent overload, not fall over or starve some competitors.

## Decision Drivers

- **Must** never exceed the source's global rate limit in steady state, including retries.
- **Must** react to `429` by pausing *all* outbound requests for `Retry-After`.
- **Must** bound every request in time (60 s hangs exist).
- **Must** keep polling fair under overload: the stalest competitor goes first.
- **Must** survive restarts without losing the schedule or double-polling.
- **Must** make the interval configurable (`POLL_INTERVAL_SECONDS`).
- **Should** be simple enough to build and explain in the time budget.
- **Should** have a clear path to multiple worker instances in production.

## Considered Options

### Option 1: Fixed cron batches (APScheduler / cron every N minutes: "poll everyone")

- **Pros:** Very simple mental model; library support.
- **Cons:** Creates a thundering herd at each tick → immediate `429`s with a capacity-1 bucket; a batch that doesn't finish before the next tick overlaps with it; no persistence of per-competitor progress; under overload some competitors are always at the end of the batch (unfair). Rejected.

### Option 2: Per-competitor in-memory timers (`asyncio` task per competitor sleeping `interval`)

- **Pros:** Natural per-competitor cadence.
- **Cons:** 6,000 tasks whose phases drift together; state lost on restart (all fire at once on boot); still needs a shared limiter; adding/removing competitors requires task bookkeeping; not visible in the DB. Rejected.

### Option 3: Celery / RQ / Dramatiq + Redis with a beat scheduler and per-task rate limits

- **Pros:** Battle-tested queueing, retries, horizontal scale.
- **Cons:** Two extra moving parts (broker + beat); Celery's `rate_limit` is **per worker**, not global, so a global 5 rps still needs a custom limiter; beat has the same batching problem as Option 1; heavy for a first version. Rejected for v1; Redis remains the production path for a *distributed limiter* (Option 5).

### Option 4: DB-driven scheduler (`next_poll_at`) + single-leader dispatcher + in-process global token bucket (chosen)

- **Pros:** Schedule is durable and inspectable (`SELECT … ORDER BY next_poll_at`); restarts resume exactly; ordering by `next_poll_at` gives fairness for free; one process owns all outbound traffic so an in-process limiter is globally correct; no extra infrastructure.
- **Cons:** Single active poller (a hot standby can take over via advisory lock, but there is no parallel scale-out); the limiter state is lost on failover (harmless — it refills in a second).

### Option 5: Option 4 + distributed limiter in Redis (GCRA / token bucket via Lua) and multiple active workers

- **Pros:** Horizontal scale of HTTP concurrency; limiter survives a worker crash.
- **Cons:** At 5 rps a single asyncio process is nowhere near its limits — scaling out solves a problem we don't have; adds Redis. Documented as the **production path** if the limit were raised by orders of magnitude.

## Decision

We implement **Option 4**:

1. **Durable schedule.** Each competitor row has `next_poll_at` (indexed, partial on `removed_at IS NULL`). Adding (or re-adding) a competitor sets `next_poll_at = now()` → it is due immediately and is served oldest-due first like every other competitor (under a backlog it waits its turn). After each poll: `next_poll_at = now() + interval × U(0.9, 1.1)` (±10 % jitter so phases spread out and never re-align).
2. **Single leader.** The `worker` process acquires `pg_try_advisory_lock(<constant>)` on a dedicated connection at startup. If it fails, it idles and retries **every 5 s**. If the leader dies, its connection closes and the lock is released automatically. Running a second worker as a hot standby is supported by this design but is a **stretch** item (not in the default compose file); failover takes ≤ 30 s (lock retry + dead-connection detection).
3. **Dispatcher loop** (wakes every 1 s): claims up to `free_executor_slots` due competitors ordered by `next_poll_at ASC` (oldest first → fair under overload), **excluding ids in the leader's in-memory in-flight set**, and in the same statement pushes their `next_poll_at` forward by **`POLL_LEASE_SECONDS` (default 600)**. The in-flight set is what guarantees that one competitor is never polled twice concurrently inside the leader — however long a poll takes (token waits behind 32 executors, several 429 pauses, three 15 s attempts). The DB lease exists only for **crash recovery**: after a crash a competitor is delayed by at most the lease and the new leader never sees a tight re-poll loop.
4. **Executor pool** of `SOURCE_MAX_CONCURRENCY` (default 32) coroutines. Concurrency is needed because 5 % of requests take 8 s and retries back off for seconds; with 4.5 rps and up to ~15 s per slow request, ~70 requests can theoretically be in flight in the worst case, 32 is ample for typical latency and is configurable.
5. **Global token bucket** (`SOURCE_RATE_LIMIT_RPS`, default **4.5** = 10 % headroom below 5; **capacity 1**, i.e. strict pacing, no bursts). *Every* outbound request — first attempts **and retries** — awaits a token. The server's own bucket has capacity `max(1, rate)` (5 at the default); we deliberately never rely on that burst allowance, because the source may run a lower rate where the server's capacity shrinks to 1.
6. **Global 429 pause.** On `429`, the limiter enters `paused_until = now() + Retry-After` (seconds or HTTP-date; fallback 1 s if missing or invalid; capped at 60 s). All waiters block until then. The request that hit 429 is re-attempted **without** counting it as an attempt — 429 is our pacing problem, not a source failure, never appears as a poll outcome, and there is **no give-up path** (a poll always ends in a persisted outcome).
7. **Adaptive rate (AIMD).** The bucket's effective rate starts at `SOURCE_RATE_LIMIT_RPS`. On **every** 429 it is **multiplicatively decreased**: `rate = max(SOURCE_RATE_MIN_RPS, rate × 0.5)` (min 0.2 rps). Every **10 s without a 429** it is **additively increased** by 0.1 rps, up to `SOURCE_RATE_LIMIT_RPS`. From 4.5 rps against a 1 rps source: 4.5 → 2.25 → 1.125 → 0.56 within three 429s, then it creeps back up and oscillates just below 1 rps with an occasional 429 — instead of the steady 429 stream a fixed rate would cause. The current rate and the 429 count of the last hour are published to `worker_state` (`architecture.md` §6).
8. **Timeouts.** httpx `Timeout(connect=3, read=15, write=5, pool=5)`; overall per-attempt deadline `SOURCE_TIMEOUT_SECONDS=15` enforced with `asyncio.timeout`. 15 s is above the slow path (8 s) and far below the hang (60 s).
9. **Retries.** Up to `SOURCE_MAX_ATTEMPTS=3` attempts per poll for `timeout`, `network`, `http_5xx`, `invalid_body`; backoff **2 s, 4 s with ±20 % jitter**. `404` is terminal (it is information, not an error); other `4xx` are not retried (`http_other`). After the last failure the poll is recorded as `failed` with `error_kind`, `http_status`, `attempts`.
10. **Back-off for hopeless ids.** While `availability = never_seen`, the interval after `n = consecutive_not_found` consecutive 404s is `min(POLL_INTERVAL_SECONDS × 2^(n−1), NOT_FOUND_MAX_INTERVAL_SECONDS)` (6 h cap); the counter lives in `competitors.consecutive_not_found` and is reset by `ok`/`partial`. `delisted` (seen before) keeps the normal interval so relisting is caught quickly ([ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md)). `unreachable` keeps the normal interval (the problem is likely transient).
11. **No network I/O inside DB transactions.** Claim → commit → HTTP → new short transaction to write the result.

## Rationale

- Ordering by `next_poll_at` turns "6.67 rps demanded vs 4.5 supplied" into a uniform stretch of every competitor's interval to ~22 min, instead of some competitors never being polled.
- Strict pacing with capacity 1 matches the server's bucket shape; bursts are the main cause of 429s with such a small bucket.
- Making retries consume tokens is what keeps the limit honest under the 3 % error / 1 % hang regime; a "free retry" design would systematically exceed the limit during incidents — exactly when the source is most fragile.
- A single leader makes the in-process limiter and the outbound concurrency budget globally correct with no extra infrastructure; the advisory lock gives failover for free.

## Consequences

### Positive

- Durable, inspectable schedule; restart-safe; no thundering herd; fairness under overload.
- 429s are rare in steady state and handled globally when they happen.
- Every failure mode of the source is bounded in time and classified.

### Negative

- Throughput is capped by one process — fine at 5 rps, but a redesign (Option 5) is needed if the allowed rate grew by 100×.
- Leasing `next_poll_at` means a crash delays affected competitors by up to the lease (`POLL_LEASE_SECONDS`, 10 min) — acceptable for a rare event, and the price of never double-polling.
- Jitter means polls are not at exact wall-clock instants (irrelevant to users).

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| The source's `rateLimitPerSecond` is lower than our config | Global 429 pause + AIMD (×0.5 per 429 pause window, floor 0.2 rps, +0.1 rps per quiet 10 s) converges to just below the real limit; `SOURCE_RATE_LIMIT_RPS` env var documented in README. |
| A poll takes longer than the DB lease | Irrelevant for correctness: the in-memory in-flight set prevents a concurrent second poll; the lease only matters after a crash. |
| The source's `slowMs` is above 15 s | Those requests time out and are retried; poll recorded as `failed/timeout` after 3 attempts — visible, not silent. `SOURCE_TIMEOUT_SECONDS` is configurable. |
| Hangs pile up and exhaust executor slots | Hard per-attempt deadline (15 s) guarantees slot release. |
| Clock skew between DB and worker | All scheduling timestamps use the DB's `now()` in SQL; the worker only compares durations. |
| Two workers both think they are leader | Advisory lock is held on a dedicated session for the process lifetime; leadership is re-checked before each dispatch tick (`pg_advisory_lock` is session-scoped; losing the connection loses the lock and the loop stops). |

## Implementation Notes

```
app/polling/
  rate_limiter.py   class TokenBucket: async acquire(); on_rate_limited(retry_after); tick()  # pause + AIMD
  dispatcher.py     async run_dispatcher(...)  # leader loop: claim due (minus in-flight set) → executor
  executor.py       async poll_competitor(id) -> PollRecord  # attempts, classification, persistence
  leader.py         async with leadership(session): ...
app/source/
  client.py         async fetch_listing(id) -> SourceResponse  # httpx, timeouts, URL-encoding
  classify.py       classify(response | exception) -> Ok | NotFound | RateLimited(retry_after) | Retryable(kind)
```

Token bucket (sketch):

```python
class TokenBucket:
    def __init__(self, rate: float, clock: Clock) -> None: ...
    async def acquire(self) -> None:
        async with self._lock:                         # serialize waiters → FIFO-ish
            while True:
                now = self._clock.monotonic()
                if now < self._paused_until:
                    await asyncio.sleep(self._paused_until - now); continue
                self._tokens = min(1.0, self._tokens + (now - self._updated) * self._effective_rate())
                self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0; return
                await asyncio.sleep((1.0 - self._tokens) / self._effective_rate())

    def on_rate_limited(self, retry_after: float) -> None:      # AIMD: multiplicative decrease
        self._paused_until = max(self._paused_until, self._clock.monotonic() + min(retry_after, 60.0))
        self._rate = max(self._min_rate, self._rate * 0.5)
        self._last_429 = self._clock.monotonic()

    def tick(self) -> None:                                     # called every 10 s: additive increase
        if self._clock.monotonic() - self._last_429 >= 10.0:
            self._rate = min(self._max_rate, self._rate + 0.1)
```

Claim query (the in-flight set is passed in so a running poll is never re-claimed, even after its lease expires):

```sql
UPDATE competitors c
SET next_poll_at = now() + make_interval(secs => :lease_seconds)
WHERE c.id IN (
  SELECT id FROM competitors
  WHERE removed_at IS NULL AND next_poll_at <= now()
    AND id <> ALL(:in_flight_ids)
  ORDER BY next_poll_at
  LIMIT :free_slots
  FOR UPDATE SKIP LOCKED
)
RETURNING c.id;
```

Request URL is built as `f"{LISTING_SOURCE_URL}/listings/{quote(id, safe='')}"` — ids are validated ([ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md)) *and* encoded.

Config: `POLL_INTERVAL_SECONDS` (60 local / 900 prod), `POLL_LEASE_SECONDS` (600), `SOURCE_RATE_LIMIT_RPS` (4.5), `SOURCE_RATE_MIN_RPS` (0.2), `SOURCE_TIMEOUT_SECONDS` (15), `SOURCE_MAX_ATTEMPTS` (3), `SOURCE_MAX_CONCURRENCY` (32), `NOT_FOUND_MAX_INTERVAL_SECONDS` (21600), `UNREACHABLE_AFTER_FAILURES` (5). Validation bounds are in `architecture.md` §13.

## Verification

- **Unit:** token bucket with a fake clock — never more than `rate × t + 1` grants in any window `t`; `on_rate_limited()` blocks all waiters and halves the rate down to the floor; `tick()` restores 0.1 rps per quiet 10 s up to the configured rate; retries acquire tokens.
- **Unit:** dispatcher never returns an id that is in the in-flight set, even when its lease has expired.
- **Integration (respx):** sequence `429 (Retry-After: 2)` → `200` → the second request happens ≥ 2 s later and the poll has `attempts=1`; `502` HTML body → classified `http_5xx`, retried; hang → `timeout` after 15 s.
- **Live source:**
  ```bash
  curl -X POST localhost:4002/control/configure -d '{"rateLimitPerSecond": 1}'
  # add 5+ competitors, wait a few minutes
  curl localhost:4002/control/stats   # 429 count grows during the first seconds, then only occasionally (AIMD probing)
  curl localhost:8000/api/stats       # worker.currentRps settles just below 1; no poll recorded as failed because of 429
  # failure scenarios: failNext is GLOBAL on the source — track exactly one competitor
  curl -X POST localhost:4002/control/configure -d '{"failNext": 3}'
  # → one poll shows 3 attempts and becomes `failed`; with failNext 2 it succeeds on attempt 3
  ```
- **Restart:** kill the worker mid-cycle → on restart no competitor is polled twice within the lease and none is skipped.

## Related Decisions

- [ADR-002](adr-002-postgresql-sqlalchemy-alembic.md) — `SKIP LOCKED`, advisory locks.
- [ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md) — statuses driving back-off.
- [ADR-008](adr-008-production-capacity-tradeoffs.md) — overload math, tiered polling.

## References

- `files/listing-source/listing-source-server.mjs` — `takeToken`, `handleListing`, `latency`, `sendServerError`.
- RFC 9110 §10.2.3 `Retry-After`.
- httpx timeouts: <https://www.python-httpx.org/advanced/timeouts/>
- GCRA / token bucket background: <https://en.wikipedia.org/wiki/Generic_cell_rate_algorithm>
- AIMD: <https://en.wikipedia.org/wiki/Additive_increase/multiplicative_decrease>

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Adaptive rate:** the one-off 0.8× slow-down for 60 s could not reach a 1 rps source from 4.5 rps (3.6 rps is still far above it); replaced by AIMD (×0.5 per 429 pause window, floor `SOURCE_RATE_MIN_RPS`=0.2, +0.1 rps per quiet 10 s). Verification text aligned.
- **Lease:** a ~90 s lease is shorter than the worst-case poll and allowed a concurrent second poll; double-poll prevention now comes from an in-memory in-flight set, and the DB lease (`POLL_LEASE_SECONDS`=600) only covers crash recovery.
- **No give-up after repeated 429**, retry jitter ±20 %, corrected description of the source bucket capacity, not-found back-off counter made explicit (`consecutive_not_found`, G-2), standby worker marked stretch with ≤ 30 s failover and a 5 s lock retry.
