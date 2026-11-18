# PRD-002: Scheduled Polling & Rate Limiting

## Document Info

| Field | Value |
|---|---|
| ID | PRD-002 |
| Title | Scheduled Polling & Rate Limiting |
| Status | Accepted |
| Version | 1.1 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): AIMD rate adaptation after 429, FR-13 "give up after 10×429" removed, in-flight set + `POLL_LEASE_SECONDS`, back-off persisted in `consecutive_not_found`, config validation bounds, testable AC-1/4/5/6/9/13, source bucket capacity wording fixed, tiers. |
| Related ADRs | [ADR-004](../adrs/adr-004-scheduler-and-rate-limiting.md), [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md), [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md) |
| Depends on | [PRD-001](prd-001-competitor-tracking.md) |
| Architecture | [§7.1 Response classification](../architecture/architecture.md#71-response-classification), [§8 Scheduler and rate limiting](../architecture/architecture.md#8-scheduler-and-rate-limiting), [§13 Configuration](../architecture/architecture.md#13-configuration) |

---

## 1. Summary

A background **worker** polls every tracked competitor on a configurable interval, using `GET {LISTING_SOURCE_URL}/listings/{id}`. All outbound requests, retries included, pass through one **global token bucket** set below the source's limit. A `429` pauses the whole poller for `Retry-After` seconds and then lowers our own rate (additive-increase / multiplicative-decrease), so the worker converges on whatever limit the source really enforces. Each poll has hard timeouts, a bounded number of retries for transient failures, and a single persisted outcome (`ok`, `partial`, `not_found`, `failed`). Scheduling state lives in Postgres (`next_poll_at`), so restarts are safe and the effective interval stretches gracefully when the work exceeds the rate budget.

## 2. Background & Problem

The source:

| Behaviour | Detail (from `listing-source-server.mjs`) |
|---|---|
| Global rate limit | Token bucket, default 5 rps, capacity `max(1, rate)` — i.e. **5 tokens at 5 rps**, so the source tolerates short bursts up to the rate. Above it: `429` + `Retry-After` (seconds, ≥ 1). Our own bucket deliberately uses capacity **1** (no bursts) and 4.5 rps, to stay safely below it. Another deployment may run the source with a different `rateLimitPerSecond`. |
| Latency | 50–800 ms normally, 5% of requests take 8 s. |
| Failures | 3% `5xx` (500 JSON, **502 HTML**, 503 JSON). `failNext` forces N failures. |
| Hangs | 1% get no response; the socket is destroyed after 60 s. `timeoutNext` forces N. |
| Partial | 3% have one listing field missing, empty or null. |
| 404 | Unknown id **or** currently delisted. |

Production context: 6,000 competitors at a 15-minute interval would need **6.67 rps**. The limit is 5 rps. A design that assumes the interval is always met will either break the limit or silently fall behind. We need fair, observable degradation. See [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md).

Polling sequentially is not an option: one 8 s response would stall 40 token slots at 5 rps. Requests must be concurrent, while the *start* rate is limited.

## 3. Goals / Non-goals

**Goals**
- Never exceed the configured request rate. Recover correctly when the real limit is lower than configured (honour `Retry-After`, then adapt the rate downward with AIMD).
- Bounded time per poll: no hung workers.
- Every poll attempt cycle ends in exactly one persisted outcome.
- Restart-safe, DB-driven scheduling.
- Fair under overload: the competitors that have waited longest go first.
- Cheap handling of hopeless ids (exponential back-off for never-seen 404s).

**Non-goals**
- Multi-leader distributed rate limiting (one active worker holds an advisory lock; a Redis-based limiter is the documented production path).
- Adaptive per-competitor tiers (recommended in ADR-008, not implemented in the MVP).
- Conditional requests (ETag/If-Modified-Since): the source does not support them.

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a PM, I want each competitor checked regularly, so that the timeline is fresh. |
| US-2 | As a PM, I want failed checks recorded, so that I can tell "no change" from "we couldn't look". |
| US-3 | As an operator, I want to set the poll interval with one variable, so that I can demo quickly (60 s) or run at production cadence (900 s). |
| US-4 | As an operator, I want the system to stay within the source's rate limit automatically, even if the limit changes, so that we are never blocked. |
| US-5 | As an operator, I want a restart to resume polling where it left off without a thundering herd. |

## 5. Functional Requirements

**Tiers** ([PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers)): all FRs are **P0** except — **P1:** FR-3 (not_found back-off), FR-5 (lease + in-flight set), FR-13 (AIMD), FR-17 (retries with back-off), FR-24 (config validation bounds). **P2:** FR-8b (standby worker take-over).

### 5.1 Scheduling

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | The worker MUST poll each non-removed competitor whose `next_poll_at <= now()`. | MUST |
| FR-2 | After every completed poll, `next_poll_at` MUST be set to `now() + interval × (1 ± 0.10 random jitter)`, where `interval = POLL_INTERVAL_SECONDS` (default 60 locally, 900 in production). | MUST |
| FR-3 | For a never-seen competitor (`availability = never_seen`) the interval MUST double after each consecutive 404: `interval = min(POLL_INTERVAL_SECONDS × 2^(consecutive_not_found − 1), NOT_FOUND_MAX_INTERVAL_SECONDS)` (default cap 21600 s = 6 h). `consecutive_not_found` is a **persisted** column on `competitors` (PRD-001 FR-23) — it survives restarts and is not the same counter as `consecutive_failures`. The first successful observation resets it to 0. | MUST |
| FR-4 | `delisted` competitors (availability `delisted`, seen before) MUST be polled at the normal interval, so relisting is noticed promptly. | MUST |
| FR-5 | The dispatcher MUST claim due competitors ordered by `next_poll_at ASC` (oldest due first). It MUST NOT poll the same competitor twice concurrently. Two mechanisms together guarantee this: (a) the leader keeps an **in-memory set of in-flight competitor ids** and never dispatches an id that is in it — this alone prevents duplicates for as long as the process lives, however long a poll takes (retries, 429 pauses, token queueing); (b) the claim statement moves `next_poll_at` forward by a **lease** of `POLL_LEASE_SECONDS` (default 600) in the same statement, which only matters after a crash: a competitor whose poll died with the process becomes due again at most 10 minutes later. On completion `next_poll_at` is overwritten by FR-2/FR-3. | MUST |
| FR-6 | Newly added competitors (`next_poll_at = now()`) MUST be polled within a few seconds when the poller is not overloaded (dispatcher tick ≤ 1 s, subject to the rate limit). Under a backlog, a new competitor is queued by `next_poll_at` like any other due competitor: it is served after competitors that have been overdue longer. This is expected and visible via `scheduler.overdue` in `/api/stats`. | MUST |
| FR-7 | On worker start, competitors with `next_poll_at` far in the past MUST be processed oldest-first. They MUST NOT be reset to "now" all at once (no thundering herd). | MUST |
| FR-8 | Exactly one worker instance MUST be active, enforced with `pg_try_advisory_lock` on a dedicated connection. **FR-8b (P2):** a second instance MUST idle, retry acquisition every 5 s, and take over when the leader's session ends. | MUST |

### 5.2 Rate limiting

| ID | Requirement | Priority |
|---|---|---|
| FR-9 | Every outbound request to the source (first attempt and retries) MUST acquire a token from a single global token bucket with capacity 1 and the **current rate** `r`, which starts at `SOURCE_RATE_LIMIT_RPS` (default 4.5) and is adjusted by FR-13. | MUST |
| FR-10 | On `429`, the worker MUST pause **all** token issuance until `now() + Retry-After` (default 1 s if the header is missing or invalid). The same competitor MUST be retried after the pause; there is no limit on how many times a poll is re-queued because of 429, so every poll cycle still ends in exactly one persisted outcome. | MUST |
| FR-11 | A `429` MUST NOT count as a poll attempt and MUST NOT be persisted as a poll outcome. It MUST be logged and counted (in `worker_state.rate_limited_last_hour`, surfaced by `/api/stats`, PRD-006). | MUST |
| FR-12 | Concurrency of in-flight requests MUST be bounded by `SOURCE_MAX_CONCURRENCY` (default 32), independently of the token rate. | MUST |
| FR-13 | **AIMD rate adaptation**. After **each** `429`: `r = max(r × 0.5, SOURCE_RATE_MIN_RPS)` (default floor 0.2 rps). After every 10 s without a 429: `r = min(r + 0.1, SOURCE_RATE_LIMIT_RPS)`. Several 429s that arrive within the same `Retry-After` pause count as **one** decrease (they were caused by requests issued before the pause). The current rate is published in `worker_state.current_rps`. Rationale: a single fixed slow-down (e.g. 0.8× for 60 s) cannot cope with a source configured at 1 rps when we assume 4.5 rps; halving converges in two or three steps. | MUST |

### 5.3 Request execution, timeouts and retries

| ID | Requirement | Priority |
|---|---|---|
| FR-14 | Each request MUST have a total timeout of `SOURCE_TIMEOUT_SECONDS` (default 15 s; above the source's 8 s slow path, below its 60 s hang). | MUST |
| FR-15 | The id MUST be URL-encoded as a single path segment. | MUST |
| FR-16 | Responses MUST be classified as in architecture §7.1: `200` + JSON object → success; `200` non-object or invalid JSON → `invalid_body`; `404` → `not_found`; `429` → rate limited; `5xx` → `http_5xx` (the body is **never** parsed as JSON before checking the status and content type); timeout → `timeout`; connection error → `network`. Any other status (e.g. 400, 403) → `http_other`, treated as non-retryable `failed`. | MUST |
| FR-17 | Retryable classes (`http_5xx`, `timeout`, `network`, `invalid_body`) MUST be retried up to `SOURCE_MAX_ATTEMPTS` (default 3) total attempts, with exponential back-off of 2 s, then 4 s, ± 20% jitter. | MUST |
| FR-18 | When attempts are exhausted, the poll MUST be persisted with `outcome = failed`, `error_kind` = the last error class, `http_status` (if any), `attempts`, and `latency_ms` of the last attempt. | MUST |
| FR-19 | A `404` MUST end the poll immediately with `outcome = not_found` (no retries). | MUST |
| FR-20 | A successful response MUST be passed to normalization and change detection (PRD-003). The poll row, competitor status update and optional summary job MUST be written in **one DB transaction**. | MUST |
| FR-21 | `fetched_at` MUST be the server time when the final attempt's response was received (or when it failed). | MUST |
| FR-22 | The worker MUST survive any exception inside a single poll: log it, persist `failed` with `error_kind = internal`, and continue. | MUST |

### 5.4 Configuration

| ID | Requirement | Priority |
|---|---|---|
| FR-23 | `LISTING_SOURCE_URL`, `POLL_INTERVAL_SECONDS`, `POLL_LEASE_SECONDS`, `SOURCE_RATE_LIMIT_RPS`, `SOURCE_RATE_MIN_RPS`, `SOURCE_TIMEOUT_SECONDS`, `SOURCE_MAX_ATTEMPTS`, `SOURCE_MAX_CONCURRENCY`, `NOT_FOUND_MAX_INTERVAL_SECONDS` and `UNREACHABLE_AFTER_FAILURES` MUST be configurable by environment variables, with the defaults in architecture §13. | MUST |
| FR-24 | Invalid configuration MUST fail fast at startup with a clear message. Bounds: `SOURCE_RATE_LIMIT_RPS > 0`; `0 < SOURCE_RATE_MIN_RPS ≤ SOURCE_RATE_LIMIT_RPS`; `POLL_INTERVAL_SECONDS ≥ 5`; `1 ≤ SOURCE_MAX_ATTEMPTS ≤ 10`; `SOURCE_TIMEOUT_SECONDS > 0`; `SOURCE_MAX_CONCURRENCY ≥ 1`; `POLL_LEASE_SECONDS > SOURCE_TIMEOUT_SECONDS × SOURCE_MAX_ATTEMPTS`; `NOT_FOUND_MAX_INTERVAL_SECONDS ≥ POLL_INTERVAL_SECONDS`; `UNREACHABLE_AFTER_FAILURES ≥ 1`; `LISTING_SOURCE_URL` is an absolute http(s) URL. | MUST |

## 6. Acceptance Criteria

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** `POLL_INTERVAL_SECONDS=60`, one tracked competitor and a **respx-mocked source with zero latency**, **when** the worker runs for 5 minutes, **then** 5 ± 1 polls are recorded, and for every completed poll the stored `next_poll_at − fetched_at` lies within 54–66 s (spacing is measured from `next_poll_at`, not from wall-clock gaps, so latency and retries cannot make it flaky). | FR-1, FR-2 |
| AC-2 | **Given** a competitor is added, **when** the worker is idle, **then** its first poll is recorded within 3 s. | FR-6 |
| AC-3 | **Given** 50 tracked ids (mocked source) and `SOURCE_RATE_LIMIT_RPS=4.5`, **when** the worker runs for 60 s, **then** no 1-second window contains more than 5 outbound requests, and the total is ≤ 4.5 × 60 + 1. | FR-9, FR-12 |
| AC-4 | **Given** the real source with `rateLimitPerSecond: 1` set via `/control/configure` while the worker is configured for 4.5 rps, **when** polling continues for 2 minutes, **then** 429s occur at first, the worker pauses globally per `Retry-After` and halves its rate once per 429 pause window (down to ≈ 1 rps or below), the source's `byStatus["429"]` count **stops growing** within 2 minutes (at most occasional single 429s while AIMD probes upward), no poll row has a 429 outcome, and polls keep completing at ≈ 1 rps. | FR-10, FR-11, FR-13 |
| AC-5 | **Given** **exactly one** tracked competitor (the source's `failNext` is global — other competitors would consume it) and `/control/configure {"failNext": 2}`, **when** it is polled, **then** the poll succeeds on attempt 3 with `attempts = 3`, and one poll row is stored. | FR-17 |
| AC-6 | **Given** exactly one tracked competitor and `failNext: 3` (= `SOURCE_MAX_ATTEMPTS`), **when** it is polled, **then** one poll row with `outcome = failed`, `error_kind = http_5xx`, `attempts = 3` is stored. | FR-17, FR-18 |
| AC-7 | **Given** the source returns `502` with an HTML body, **when** polled, **then** the error is classified `http_5xx` without a JSON parse exception, and it is retried. | FR-16 |
| AC-8 | **Given** `timeoutNext: 1`, **when** polled, **then** the first attempt is aborted after about 15 s (not 60 s), and the retry succeeds. Other competitors keep being polled during those 15 s. | FR-12, FR-14 |
| AC-9 | **Given** 50 tracked competitors and `slowRate: 1, slowMs: 8000`, **when** the worker runs for 60 s after warm-up, **then** all polls succeed (8 s < 15 s timeout) and the completed-poll rate is **≥ 4.0 polls/s** averaged over the 60 s (concurrency keeps throughput at the token rate). | FR-12, FR-14 |
| AC-10 | **Given** an unknown id, **when** consecutive polls return 404, **then** the gaps grow 60 s → 120 s → 240 s … ≤ 6 h (± jitter), and each poll stores `outcome = not_found`. | FR-3, FR-19 |
| AC-11 | **Given** an `active` competitor that becomes delisted, **when** polled, **then** it continues at the normal interval. | FR-4 |
| AC-12 | **Given** the worker is stopped for 10 minutes with 20 competitors due, **when** it restarts, **then** they are processed oldest-first at the token rate, and no poll is duplicated. | FR-5, FR-7 |
| AC-13 *(P2)* | **Given** two worker containers, **when** both are running, **then** only one makes source requests (advisory lock). **When** the leader container is stopped gracefully, the other takes over within **30 s** (lock retried every 5 s). | FR-8 |
| AC-14 | **Given** an id containing `.` or `_`, **when** polled, **then** the request path is `/listings/<encoded id>`. | FR-15 |
| AC-15 | **Given** a normalizer bug raising an exception for one competitor, **when** polled, **then** a `failed` poll with `error_kind = internal` is stored and the worker keeps polling others. | FR-22 |
| AC-16 | **Given** `SOURCE_RATE_LIMIT_RPS=0`, or `POLL_INTERVAL_SECONDS=2`, or `SOURCE_MAX_ATTEMPTS=0`, **when** the worker starts, **then** it exits with a configuration error naming the variable. | FR-24 |
| AC-17 | **Given** a mocked source whose response for one competitor takes longer than `POLL_LEASE_SECONDS` in total (e.g. a lease of 5 s in the test, with three 3 s attempts), **when** the lease expires while the poll is still running, **then** the dispatcher does **not** start a second poll for that competitor, and exactly one poll row is stored. | FR-5 |
| AC-18 | **Given** a fake clock and the token bucket at `r = 4.5`, **when** three 429s arrive (one per pause window), **then** `r` becomes 2.25 → 1.125 → 0.5625; **when** 10 s pass without a 429, **then** `r = 0.6625`; **and** `r` never drops below `SOURCE_RATE_MIN_RPS` nor rises above `SOURCE_RATE_LIMIT_RPS`. Several 429s inside one pause window cause one decrease. | FR-13 |
| AC-19 | **Given** a worker crash while a poll is in flight, **when** the worker restarts, **then** that competitor is polled again no later than `POLL_LEASE_SECONDS` after the claim, and no other competitor is polled twice. | FR-5, FR-7 |

## 7. API / Data contracts

No new public endpoints. Fields written per poll (architecture §6, `polls`): `competitor_id`, `fetched_at`, `outcome`, `http_status`, `error_kind`, `attempts`, `latency_ms`. Competitor fields: `last_polled_at`, `next_poll_at`, `consecutive_failures`, `consecutive_not_found`, `availability`, `status`.

The worker publishes its in-memory scheduler state to the single-row table `worker_state` every 5 s (`leader_id`, `heartbeat_at`, `paused_until`, `current_rps`, `rate_limited_last_hour`), because the API is a separate process and cannot read worker memory. `/api/stats` (PRD-006) exposes from it and from SQL: polls in the last hour by outcome, 429s in the last hour, current paused-until, current rate, and the number of overdue competitors (scheduler lag).

`error_kind` enum: `timeout | http_5xx | http_other | network | invalid_body | internal`.

## 8. Edge Cases & Error Handling

| Case | Handling |
|---|---|
| `Retry-After` missing, non-numeric or HTTP-date | Integers are parsed. An HTTP-date is converted to seconds. Otherwise a 1 s default. Capped at 60 s. |
| 429 while other requests are in flight | They complete normally. New tokens wait for the pause. |
| Response body is huge or not UTF-8 | Bodies are capped at 1 MB. Decoding errors → `invalid_body`. |
| `Content-Type` is not JSON on a 200 | Try to parse. If it is not a JSON object → `invalid_body` (retryable). |
| JSON object but `id` differs from the requested id | Logged as a warning. Still normalized (the `id` field is noise). |
| Clock jump / DST | All times are UTC `timestamptz`. Intervals use a monotonic clock in memory. |
| Competitor removed mid-poll | The result is stored. No reschedule (the claim filters out removed rows). |
| DB outage | The poll loop backs off (1 → 30 s). In-memory results are not persisted. Nothing is acknowledged, so no false "success". |
| Interval shorter than the full cycle at the given rps | Natural stretch. `/api/stats` lag shows it. |
| Long 429 storm (source limit far below ours) | AIMD halves the rate per pause window down to `SOURCE_RATE_MIN_RPS`; polls are re-queued, never dropped. |
| Poll outlives its lease (long retries, many 429 pauses) | The in-memory in-flight set prevents a duplicate dispatch; the lease only matters after a crash. |

## 9. Non-functional requirements

- **Throughput:** ≈ `SOURCE_RATE_LIMIT_RPS` polls/second sustained, with concurrency ≥ rps × max latency (4.5 × 15 ≈ 68; the default 32 suits typical latency, 64 is suggested for production).
- **Memory:** constant in the number of competitors (claim in batches of ≤ 100).
- **Reliability:** no unhandled exception terminates the poll loop. A supervisor restarts loops that crash.
- **Typing:** the HTTP classification returns a typed union (`Success | NotFound | RateLimited | Failure`), so callers must handle every branch (mypy exhaustiveness via `assert_never`).
- **Testability:** clock, sleep and random are injectable. The token bucket is a pure, unit-tested class.

## 10. Out of Scope

Distributed limiter, adaptive per-competitor tiers, priority lanes, a circuit breaker beyond the global 429 pause + AIMD, ETag caching.

## 11. Dependencies

PRD-001 (competitor rows), PRD-003 (normalization and persistence of the outcome), the Postgres advisory lock, the httpx async client.

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | Should repeated 5xx for one competitor slow its polling? | **Decided:** no. `unreachable` status signals it. Back-off is reserved for never-seen ids. |
| OQ-2 | Should the rps self-tune downward after repeated 429s (AIMD)? | **Closed:** yes — AIMD, FR-13 (P1). The `Retry-After` pause alone leaves a steady stream of 429s when the source limit is below ours. |
| OQ-3 | Partial responses: re-fetch immediately for a complete copy? | **Decided:** no. It costs rate budget. Carry-forward handles it (PRD-003). |

## 13. Verification plan

- **Unit:** token bucket (rate, capacity 1, pause/resume, fake clock), AIMD controller (AC-18), back-off calculator (2 s/4 s/±20 % jitter; not_found doubling and cap), response classifier (a table of status × content-type × body), `Retry-After` parser, config validator (AC-16).
- **Integration (respx):** AC-1, AC-5–AC-7, AC-10, AC-14, AC-15, AC-17, AC-19 with scripted response sequences. AC-3 with a request timestamp recorder.
- **Chaos (real source, `/control/*`).** `failNext`, `timeoutNext` and `partialNext` are **global** on the source: scenarios that count failures must run with exactly one tracked competitor.
  - `POST /control/configure {"rateLimitPerSecond": 1}` → AC-4. Check `/control/stats` `byStatus["429"]` and `/api/stats` current rate.
  - `{"failNext": 3}` (one competitor), `{"timeoutNext": 1}`, `{"slowRate": 1}` → AC-6, AC-8, AC-9.
  - `{"errorRate": 0.3, "timeoutRate": 0.1}` for 5 minutes → the worker stays alive and the outcomes are distributed plausibly.
  - `POST /control/reset` between scenarios.
- **Compose:** run two `worker` replicas → AC-13.
