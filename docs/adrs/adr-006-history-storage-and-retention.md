# ADR-006: History storage — narrow poll log, deduplicated versions, partitioned retention

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer

## Context

The timeline needs history. Production context ([brief](../brief.md)): users must see each competitor's history, **including polls where nothing changed and polls that failed**, for **at least 90 days**.

So the unit of history is **every poll**, not every change. Volume at the production scale:

| Effective interval | Polls/competitor/day | Polls/day (×6,000) | Rows over 90 days |
|---|---|---|---|
| 15 min (target, not achievable at 5 rps) | 96 | 576,000 | **51.8 M** |
| 20 min (theoretical max at 5 rps) | 72 | 432,000 | **38.9 M** |
| ≈22 min (at configured 4.5 rps, [ADR-008](adr-008-production-capacity-tradeoffs.md)) | ≈63–65 | ≈380,000 polls (≈389k requests incl. retries) | **≈35 M** |

Content characteristics:

- The four listing fields total a few hundred bytes (title, tagline, price string, a description sentence or two).
- Listings change **rarely** relative to the poll rate: most polls observe exactly the same canonical content as the previous one. A competitor typically has a handful of distinct versions over 90 days.
- Failed and `not_found` polls carry no listing content at all.

Read patterns:

- Timeline: one competitor, newest first, paginated (`(competitor_id, fetched_at DESC)` range scan).
- List view: per-competitor `last_polled_at`, `last_change_at` (kept denormalized on `competitors`).
- Summary worker: before/after versions for a job.

## Decision Drivers

- **Must** keep every poll (ok / partial / not_found / failed) for ≥ 90 days.
- **Must** serve the timeline for one competitor quickly, with pagination (≈ 6,000–8,600 rows per competitor in 90 days).
- **Must** remove expired history cheaply, without long `DELETE`s, table bloat or vacuum storms.
- **Should** avoid storing the same listing text tens of thousands of times.
- **Should** stay on a standard Postgres (any managed Postgres must work).
- **Should** keep the write path to one short transaction per poll.

## Considered Options

### Option 1: Full snapshot per poll (store all four fields on every poll row)

- **Pros:** Simplest queries; each row self-contained.
- **Cons:** Repeats ~300–600 bytes of identical text on ~35–52 M rows → **~20–30 GB** of mostly duplicate text plus TOAST overhead; slower scans; retention deletes more data. Rejected.

### Option 2: Store only changes (event log of versions), drop unchanged polls

- **Pros:** Tiny.
- **Cons:** **Violates the requirement** — users must see unchanged and failed polls. Rejected.

### Option 3: Run-length "observation ranges" (one row per uninterrupted run of identical observations: `version_id, first_seen, last_seen, count`)

- **Pros:** Extremely compact (~a few rows per competitor per day); still able to *render* unchanged polls as "observed N times between t1 and t2".
- **Cons:** Loses per-poll detail (exact timestamps, latency, attempts, interleaved failures split runs); updates the "current" range row on every poll (write amplification and contention on hot rows); more complex timeline rendering and pagination; failures still need their own rows. Considered seriously; **kept as a production option** if storage ever becomes the bottleneck.

### Option 4: Narrow per-poll log + content-addressed `listing_versions` + monthly range partitions (chosen)

- **Pros:** Exactly one row per poll (meets the requirement literally); listing text stored once per distinct version; append-only writes; retention by `DROP PARTITION` is O(1); standard Postgres.
- **Cons:** Joins `polls → listing_versions` on read (cheap, by PK); partitioned tables require composite PKs and partition maintenance.

### Option 5: Time-series database (TimescaleDB hypertable, ClickHouse)

- **Pros:** Native chunking, compression (10–20× on such repetitive data), retention policies.
- **Cons:** Extra engine or extension; other environments may not have it; native partitioning is enough at ~10 GB. Production option for very long retention.

### Option 6: Hot DB + cold object storage (Parquet in S3 after N days)

- **Pros:** Cheap long-term archive, analytics-friendly.
- **Cons:** Not needed for 90 days; two read paths. Mentioned only as a future option if retention grows to years.

## Decision

We will use **Option 4**:

1. **`listing_versions`** — one row per *distinct* canonical listing per competitor, `UNIQUE (competitor_id, content_hash)`; columns for the four canonical fields plus the canonical price object (`price_kind`, `price_amount_minor`, `price_currency`, `price_period`) and `price_display`. Inserted with `INSERT … ON CONFLICT (competitor_id, content_hash) DO NOTHING RETURNING id` (+ select on conflict).
2. **`polls`** — one **narrow** row per poll (~100–120 bytes): `competitor_id`, `fetched_at`, `outcome`, `http_status`, `error_kind`, `attempts`, `latency_ms`, `version_id`, `prev_version_id` (the state compared against — the source of `changes[].before`), `missing_fields`, `change_kind`, `changed`, `changed_fields`, and the summary fields (`summary_status`, `summary_text`, `summary_source`, `summary_error`, `summary_attempts`). The summary lives on the poll row because it describes exactly that observed transition.
3. **Partitioning:** `polls` is `PARTITION BY RANGE (fetched_at)` with **monthly** partitions (`polls_2026_11`, …), `PRIMARY KEY (id, fetched_at)`, index `(competitor_id, fetched_at DESC, id DESC)` on each partition (plus a partial index `WHERE changed` for the `changedOnly` filter), plus a `polls_default` safety partition. **No foreign keys point to `polls`** — they would block `DROP PARTITION`.
4. **Partition maintenance** (worker `maintenance` loop, **at start and hourly**): ensure partitions exist for the current month and the **next three**; never write to `polls_default` in normal operation (rows there are logged at ERROR; moving them is out of scope).
5. **Retention:** drop a monthly partition once its **newest possible row** is older than `RETENTION_DAYS` (90). Because partitions are monthly, data is kept between 90 and ~120 days — always ≥ 90 as required. In the same hourly pass, with bounded `DELETE … LIMIT` batches: orphaned `listing_versions` (no remaining poll references, not `current_version_id`), `done`/`failed` `summary_jobs` older than retention, `summary_cache` entries older than retention, and **competitors whose `removed_at` is older than `RETENTION_DAYS` and that have no remaining polls** (hard delete together with their versions).
6. **Denormalized "current" data on `competitors`:** `current_version_id`, `last_polled_at`, `last_change_at` are updated in the poll transaction so the list view never scans `polls`.
7. **Pagination:** `GET /api/competitors/{id}/snapshots?limit=100&before=<cursor>&changedOnly=true|false` — keyset pagination on `(fetched_at, id)` descending. `before` is an **opaque cursor** (base64 of `fetched_at` + `id`) so rows with identical timestamps are neither skipped nor duplicated; the next cursor is returned in the **`X-Next-Cursor`** response header (absent on the last page). `limit` default 100, max 500. `changedOnly=true` returns only `changed` snapshots — over 90 days a competitor has ~6–8 thousand rows, so finding changes needs a filter. The default call (no params) still returns the newest page as a plain JSON array, preserving the brief's contract; the default limit is stated in the README. Snapshots of a removed competitor remain readable.

## Rationale

- One row per poll satisfies the requirement literally — no reconstruction logic, no ambiguity when a reviewer asks "show me the failed poll at 03:15".
- Deduplicating text by `content_hash` removes the dominant storage cost; polls are reduced to fixed-width metadata.
- Monthly partitions are the sweet spot: few enough tables (~4–5 live), large enough to make drops meaningful, and partition pruning keeps timeline queries on 1–2 partitions.
- `DROP TABLE` on a partition is instantaneous and leaves no bloat — the cleanest possible retention.

## Consequences

### Positive

- Storage estimate (see math below) **≈ 5–9 GB** for 90 days at production scale (≈ 6.3 GB at the ≈ 22 min cycle) — a single modest Postgres instance.
- Append-only, contention-free write path.
- Timeline queries are index range scans touching ≤ 2 partitions per page.

### Negative

- Composite primary key `(id, fetched_at)`; references to a poll carry both columns (`summary_jobs.poll_id` + `poll_fetched_at`) but are **not** declared as foreign keys, so the application must tolerate a reference to a dropped poll (the summary worker drops such jobs).
- Partition maintenance is our code (no pg_partman); a bug could leave a month without a partition (mitigated by the default partition).
- Retention granularity is monthly → up to ~30 extra days kept.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Missing future partition → inserts fail | `polls_default` catches rows; maintenance creates 3 months ahead; the startup pass runs before polling begins. |
| Rows land in `polls_default` and are never dropped | Maintenance logs at ERROR. Postgres refuses to create a partition whose range overlaps rows already in the default partition, so recovery is a manual detach-move-reattach procedure — **out of scope** and documented as a known limitation; with partitions kept 3 months ahead it requires the worker to be down for months. |
| Timeline for a competitor with thousands of rows is heavy for the UI | Keyset pagination; UI "Load older"; optional "collapse unchanged" rendering on the client. |
| Sizing underestimated (e.g. many failures with long error text) | `error_kind` is an enum-like short string; raw error bodies are **not** stored (only logged, truncated). |

## Implementation Notes

Sizing math (per row, approximate):

```
heap tuple header                 ~24 B
competitor_id (text, ~12 chars)   ~13 B
fetched_at                          8 B
id (bigint)                         8 B
outcome / change_kind / summary_status (short text)  ~20 B
http_status, attempts (smallint)    4 B
latency_ms (int)                    4 B
version_id (bigint)                 8 B
changed (bool) + null bitmap        ~2 B
alignment / padding               ~10 B
-------------------------------------------
heap                             ≈100–120 B
PK index (id, fetched_at)         ≈ 30 B
(competitor_id, fetched_at) idx   ≈ 40 B
-------------------------------------------
total                            ≈170–190 B / poll

35 M rows × ~180 B ≈ 6.3 GB     (≈22 min cycle)
52 M rows × ~180 B ≈ 9.4 GB     (15 min target)
summary_text on the ~0.5 % of polls with changes: negligible
listing_versions: 6,000 × ~10 versions × ~600 B ≈ 36 MB
```

Initial partition DDL (Alembic, handwritten):

```sql
CREATE TABLE polls (
  id             bigint GENERATED BY DEFAULT AS IDENTITY,
  competitor_id  text        NOT NULL,
  fetched_at     timestamptz NOT NULL,
  ...,
  PRIMARY KEY (id, fetched_at)
) PARTITION BY RANGE (fetched_at);

CREATE TABLE polls_2026_11 PARTITION OF polls
  FOR VALUES FROM ('2026-11-01') TO ('2026-12-01');
CREATE TABLE polls_default PARTITION OF polls DEFAULT;
CREATE INDEX ON polls (competitor_id, fetched_at DESC, id DESC);      -- propagates to partitions
CREATE INDEX ON polls (competitor_id, fetched_at DESC) WHERE changed;  -- changedOnly filter
```

Timeline query (keyset on the decoded cursor `(:before_ts, :before_id)`; fetch `limit + 1` rows to know whether to emit `X-Next-Cursor`):

```sql
SELECT p.*, v.title, v.tagline, v.description, v.price_display,
       pv.title AS prev_title, pv.tagline AS prev_tagline,
       pv.description AS prev_description, pv.price_display AS prev_price_display
FROM polls p
LEFT JOIN listing_versions v  ON v.id  = p.version_id
LEFT JOIN listing_versions pv ON pv.id = p.prev_version_id
WHERE p.competitor_id = :id
  AND (:before_ts IS NULL OR (p.fetched_at, p.id) < (:before_ts, :before_id))
  AND (NOT :changed_only OR p.changed)
ORDER BY p.fetched_at DESC, p.id DESC
LIMIT :limit_plus_one;
```

Modules: `app/maintenance/partitions.py` (`ensure_partitions(now, months_ahead=3)`, `drop_expired(now, retention_days)`), `app/maintenance/retention.py` (orphans, jobs, cache, removed competitors), `app/snapshots/repository.py`, `app/snapshots/cursor.py` (encode/decode, validation → `422 validation_error`).

Config: `RETENTION_DAYS` (90).

## Verification

- Integration test: insert polls dated in three different months → each lands in its partition (`SELECT tableoid::regclass, count(*) FROM polls GROUP BY 1`).
- Retention test with an injected clock: partitions older than 90 days + month boundary are dropped; the newest partition is never dropped; data younger than 90 days is never removed.
- `EXPLAIN` of the timeline query shows partition pruning and an index scan.
- Pagination test: several polls with an **identical `fetched_at`** spread across a page boundary → the cursor returns every row exactly once; `X-Next-Cursor` is absent on the last page; a malformed cursor → `422 validation_error`.
- `changedOnly=true` returns only `changed` rows, newest first.
- Unchanged and failed polls appear in the timeline (`failNext` on the source → a `failed` snapshot is visible in the UI).

## Related Decisions

- [ADR-002](adr-002-postgresql-sqlalchemy-alembic.md) — Postgres partitioning capability.
- [ADR-003](adr-003-normalization-and-change-detection.md) — `content_hash` definition.
- [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) — summary fields on the poll row.
- [ADR-008](adr-008-production-capacity-tradeoffs.md) — volume numbers.

## References

- PostgreSQL partitioning: <https://www.postgresql.org/docs/17/ddl-partitioning.html>
- Keyset pagination: <https://use-the-index-luke.com/no-offset>
- TimescaleDB retention/compression (production option).

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Cursor:** `before` became an opaque `(fetched_at, id)` cursor with `X-Next-Cursor`, fixing skipped/duplicated rows at equal timestamps; `changedOnly` filter added.
- **Schema:** `prev_version_id` and `summary_attempts` on `polls`; no FKs to `polls`.
- **Maintenance:** partitions 3 months ahead, at start and hourly; default-partition recovery declared out of scope; retention now also covers `summary_cache` and long-removed competitors.
- **Numbers:** ≈ 380k polls/day, 5–9 GB.
