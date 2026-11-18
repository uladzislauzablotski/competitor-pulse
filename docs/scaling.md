# Scaling beyond the production context

How the architecture behaves if the load grows beyond the numbers in the [product brief](brief.md) (6,000 competitors, a 5 rps source limit), and what I would change at each step. Trade-offs within the brief's own numbers are in [ADR-008](adrs/adr-008-production-capacity-tradeoffs.md).

## Where the current architecture holds

| Scale | Verdict |
|---|---|
| **5 rps, 6k competitors** (the brief) | ✅ The simplest correct design: Postgres is both the schedule and the queue; one leader worker with an in-memory token bucket. |
| **50–500 rps, 100k–1M** | ✅ Works with targeted changes: a token bucket in Redis, N pollers (claiming already uses `FOR UPDATE SKIP LOCKED`), batched poll writes. |
| **5k+ rps** | ⚠️ Postgres writes become the bottleneck: every poll is a transaction and a row in `polls`. |
| **100k+ rps** | ❌ Needs a different architecture. The limit is write and storage volume (≈ 8.6 bn poll rows per day), not the job queue. |

**Up to 100k rps the bottleneck is the source's rate limit, not the worker.** At 5 rps, 100k competitors take ≈ 6 hours per full cycle, however many workers there are. The levers:
- adaptive polling frequency;
- a higher limit or a change feed from the source;
- conditional requests (`ETag` / `If-Modified-Since`).

## First changes at 10× growth

1. **Token bucket in Redis** (GCRA or a Lua script). Today only the in-memory bucket requires a single poller.
2. **N pollers.** The claim query is already safe for concurrent workers.
3. **The LLM queue becomes a separate deployment without the leader lock.** It is already ready to scale out:
   - the daily budget is an atomic counter in Postgres;
   - jobs are claimed with `SKIP LOCKED`;
   - writes are protected by lease fencing.
4. **Maintenance stays a single instance** — it does seconds of work per hour.

## Why not Celery (or another broker) here

- **No global limit.** Celery's `rate_limit` is per worker, while the source's limit is global.
- **The scheduler does not scale.** Celery beat is a single process with a list of schedules: not built for millions of periodic tasks, and overkill for 6k.
- **Atomicity is lost.** With a broker, every write goes to two places (DB and broker). Today a poll and its LLM job commit in one Postgres transaction (transactional outbox). With a broker you still need an outbox.
- **More infrastructure** to run and monitor.

Postgres-backed queues (the pg-boss pattern, Graphile Worker, River) handle thousands of jobs per second; this system needs 4.5.

## At 100k+ rps — a distributed crawler

```
Scheduler ─▶ Frontier ─▶ Fetchers ─▶ Parse + Diff ─▶ Change events ─▶ LLM summaries / alerts
(sharded)    (Kafka,     (Go, N)     (stateful,      (Kafka)
             by host)                 keyed)
                            │             │
                raw responses → S3   current state → KV (Redis/Cassandra)
                                     changes → Postgres · poll log → ClickHouse
```

- **Scheduler.**
  - Shards by `hash(id) % N`; each instance owns its shards.
  - A timing wheel (time buckets) instead of table scans.
  - Adaptive frequency (volatile pages more often) and priorities.
- **Frontier.** Kafka, partitioned **by host**. All requests to one site go to one fetcher, so the per-site limit lives locally in it, with no distributed locks.
- **Fetchers.**
  - Go: thousands of connections per process, connection pooling, DNS cache.
  - Politeness: a token bucket per host, AIMD on 429 and `Retry-After`.
  - Conditional requests and compression.
  - Retries through a delay queue; backpressure instead of buffering in memory.
- **Parse + Diff.**
  - As here: a field allow-list, canonicalization, a content hash.
  - The hash is compared with the current state in the KV store; ~99 % of polls stop there.
  - Partitioned by key, so events for one page stay in order.
- **Storage fit for purpose.**
  - Raw responses → S3.
  - Changes (few, user-facing) → Postgres.
  - Every poll → ClickHouse (columnar, billions of rows).
  - Retention by partition or TTL.
- **Consumers.** A change-events topic, read independently by LLM summaries (the same outbox and budget as here), notifications and analytics.
- **Non-negotiable.**
  - Metrics: rps per host, 429 and error rates, queue lag, overdue polls.
  - Idempotent processing.
  - Bandwidth: 100k rps × ~50 KB ≈ 5 GB/s. Adaptive frequency and `ETag` make this manageable.

The building blocks are the same as in this project:

| In this project | In a distributed crawler |
|---|---|
| Schedule in the DB | Scheduler |
| Token bucket with AIMD | Per-host politeness |
| Normalization → hash | Parse + Diff |
| Transactional outbox | Change-event consumers |
| Partition drops | ClickHouse / TTL |

They are just split into independently scalable stages.
