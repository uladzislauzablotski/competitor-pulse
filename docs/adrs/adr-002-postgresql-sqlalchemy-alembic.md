# ADR-002: PostgreSQL 17 + SQLAlchemy 2 (async) + Alembic

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer

## Context

The brief requires a real database with migrations, set up with one command, using an established migration tool. A flat file is not an option.

The persistence workload, sized for the production context (see [ADR-006](adr-006-history-storage-and-retention.md) and [ADR-008](adr-008-production-capacity-tradeoffs.md)):

| Data | Volume | Access pattern |
|---|---|---|
| `competitors` | 6,000 rows | Hot: scheduler claims due rows every second (`next_poll_at`), list view |
| `polls` | ≈ 380k rows/day at the 4.5 rps ceiling → **≈ 35M rows** over 90 days (≈ 52M if the unreachable 15-min target were met) | Append-only writes (~4.5/s), reads by `(competitor_id, fetched_at DESC, id DESC)` with an opaque cursor, bulk retention |
| `listing_versions` | Small: one row per *distinct* listing per competitor | Lookup by `(competitor_id, content_hash)` |
| `summary_jobs` | Tens to low thousands of rows/day | Queue semantics: claim with `FOR UPDATE SKIP LOCKED` |
| `llm_usage` | 1 row/day | Atomic conditional increment |

Additional requirements derived from other ADRs:

- **Transactional outbox** ([ADR-005](adr-005-llm-outbox-budget-and-failure-states.md)): the poll row and its summary job must commit in the same transaction.
- **Queue claiming** by several loops without double processing: `SELECT … FOR UPDATE SKIP LOCKED`.
- **Single-leader worker** ([ADR-004](adr-004-scheduler-and-rate-limiting.md)): `pg_try_advisory_lock`.
- **Atomic budget reservation**: one guarded upsert `INSERT … SELECT … WHERE :cap > 0 ON CONFLICT … DO UPDATE … WHERE calls < :cap RETURNING` (`architecture.md` §9.2).
- **Time-based retention** on tens of millions of rows: native range partitioning and `DROP`/`DETACH PARTITION`.
- Must run in `docker compose` with no external accounts.

## Decision Drivers

- **Must** be a real database with migrations applied by one command.
- **Must** support row-level locking with `SKIP LOCKED`, advisory locks, and atomic conditional updates.
- **Must** handle tens of millions of append-only rows with cheap time-based deletion.
- **Should** be typed end-to-end from Python ([ADR-001](adr-001-python-fastapi-backend.md)).
- **Should** be boring and well-known.
- **Should** allow raw SQL where an ORM is a poor fit (partition DDL, budget update).

## Considered Options

### Option 1: SQLite (+ Alembic)

- **Pros:** Zero setup, a single file, perfect for local demos; Alembic supports it.
- **Cons:** Single writer — the poller, the summary worker and the API would contend on one write lock; no `SKIP LOCKED`, no advisory locks, no partitioning; retention would be row-by-row `DELETE` on tens of millions of rows; not credible for the production context we are asked to design for.

### Option 2: PostgreSQL + SQLAlchemy 2.0 async (asyncpg) + Alembic

- **Pros:** Every required primitive is native (`SKIP LOCKED`, `pg_try_advisory_lock`, `RETURNING`, declarative range partitioning, partial indexes, `text[]`). SQLAlchemy 2.0's typed `Mapped[...]` models satisfy mypy `--strict`. Alembic autogenerate for ordinary tables + hand-written `op.execute()` for partitions. asyncpg is the fastest Python driver.
- **Cons:** An extra container; Alembic autogenerate does not understand partitioned tables (handwritten migration needed); async SQLAlchemy has sharp edges (lazy loading is forbidden — must use explicit `selectinload`/queries).

### Option 3: PostgreSQL + raw SQL (asyncpg directly) + a migration runner (e.g. yoyo, dbmate)

- **Pros:** Full control, no ORM magic, fastest execution.
- **Cons:** Hand-written row mapping and typing for every query (mypy sees `Record`/`Any`); weaker "established migration tool for your stack" story than Alembic; more code for the same result.

### Option 4: Prisma-style schema-first ORM (e.g. Prisma Client Python)

- **Pros:** Declarative schema file, generated typed client, migrations from schema diffs.
- **Cons:** Prisma Client Python is community-maintained and lags upstream; requires a Node binary in the image; poor support for partitioned tables and `SKIP LOCKED`; would fight the design rather than help it.

### Option 5: TimescaleDB (Postgres extension) hypertables for `polls`

- **Pros:** Automatic time partitioning ("chunks"), built-in retention policies (`add_retention_policy`), compression of old chunks — tailor-made for a poll log.
- **Cons:** Non-standard image and extension; licensing nuances for some features; a managed Postgres may not have it; native partitioning already gives us 90 % of the benefit for this volume. Kept as a **production option** in [ADR-006](adr-006-history-storage-and-retention.md).

## Decision

We will use **PostgreSQL 17** (official `postgres:17` image) accessed through **SQLAlchemy 2.0 in async mode with the asyncpg driver**, and manage schema with **Alembic**. Migrations run with `alembic upgrade head` on service start, serialised by an advisory lock ([ADR-011](adr-011-self-contained-startup.md); originally a one-shot `migrate` service, ADR-010). Where the ORM is a poor fit (partition DDL, the LLM budget increment, queue claiming) we use **typed `text()`/Core statements** inside repositories.

## Rationale

- Postgres provides every concurrency primitive the design relies on; choosing anything else would mean re-implementing locks, queues and retention in application code.
- Alembic is the idiomatic Python choice.
- SQLAlchemy 2.0's typed declarative models keep mypy `--strict` happy without stubs.
- Partitioning `polls` by month is the cleanest answer to "90 days of history including unchanged and failed polls" at tens of millions of rows ([ADR-006](adr-006-history-storage-and-retention.md)).

## Consequences

### Positive

- One command (`docker compose up`) brings up a migrated database.
- Correct concurrency under failure: a crashed worker releases its advisory lock and its row locks automatically when its connection drops.
- Retention costs a metadata operation (`DROP TABLE polls_2026_08`) instead of deleting millions of rows and bloating the table.

### Negative

- Async SQLAlchemy forbids implicit lazy loads; repositories must load exactly what they need (that is also a design benefit).
- The partitioned `polls` table needs its primary key to include the partition key: `PRIMARY KEY (id, fetched_at)`. We deliberately declare **no foreign keys pointing to `polls`**: a FK into a partitioned table blocks `DROP`/`DETACH PARTITION`, which is our retention mechanism. `summary_jobs` keeps `(poll_id, poll_fetched_at)` as a plain reference; the worker treats a missing poll row as "drop the job".
- Alembic autogenerate must be reviewed by hand; partition DDL is written manually.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Writes to a month with no partition fail | Initial migration creates partitions for the current month + 3 months ahead **and** a `DEFAULT` partition as a safety net; the maintenance loop (at start and hourly) keeps 3 months pre-created ([ADR-006](adr-006-history-storage-and-retention.md)). Rows that land in `polls_default` are logged at ERROR; moving them is out of scope. |
| Connection pool exhaustion when 32 polls run concurrently | Each poll holds a session only for its final short transaction (HTTP happens outside any transaction). `DB_POOL_SIZE`: **20 in the worker** (32 executors + 4 LLM workers + dispatcher/maintenance only need a connection for milliseconds each) plus one dedicated connection for the advisory lock; **10 in the api**; `max_overflow=10`. |
| Long transactions holding locks during HTTP calls | Rule: **never perform network I/O inside a DB transaction** — claim → commit → fetch → open new transaction → write. |
| Migration drift between environments | `alembic upgrade head` runs on every `docker compose up`; `alembic check` in the test suite verifies models match migrations. |

## Implementation Notes

- `backend/app/db/engine.py` — `create_async_engine(settings.database_url, pool_size=settings.db_pool_size, max_overflow=10, pool_pre_ping=True)`; `async_sessionmaker(expire_on_commit=False)`.
- `backend/app/db/models.py` — `DeclarativeBase` subclass; `Mapped[...]` columns; StrEnums stored as `text` with `CHECK` constraints (simpler to migrate than Postgres `ENUM` types).
- `backend/migrations/versions/0001_initial.py` — ordinary tables via `op.create_table`; `polls` via `op.execute("CREATE TABLE polls (...) PARTITION BY RANGE (fetched_at)")` + initial partitions + `polls_default`.
- Typed raw statements, e.g. the budget reservation:

```python
RESERVE_CALL = text("""
    INSERT INTO llm_usage (day, calls)
    SELECT :today, 1 WHERE :cap > 0
    ON CONFLICT (day) DO UPDATE SET calls = llm_usage.calls + 1
      WHERE llm_usage.calls < :cap
    RETURNING calls
""")
# no row returned  ⇒ cap reached (also for LLM_DAILY_CAP=0 — the insert path is guarded)
```

- Queue claim (oldest first by creation time, so deferred jobs keep their place after the daily reset):

```sql
SELECT id FROM summary_jobs
WHERE status IN ('queued','deferred') AND next_attempt_at <= now()
ORDER BY created_at
LIMIT :batch
FOR UPDATE SKIP LOCKED;
```

## Verification

- `docker compose up` on a clean volume → `migrate` exits 0 → `api` `/api/health` returns 200.
- `alembic downgrade base && alembic upgrade head` succeeds (migrations are reversible).
- Integration test inserts polls across a month boundary and asserts they land in the right partitions (`SELECT tableoid::regclass`).
- Concurrency test: two coroutines claim summary jobs concurrently → no job claimed twice.

## Related Decisions

- [ADR-001](adr-001-python-fastapi-backend.md) — language and typing.
- [ADR-004](adr-004-scheduler-and-rate-limiting.md) — advisory-lock leader, `next_poll_at` claiming.
- [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) — outbox and budget rely on transactions and atomic updates.
- [ADR-006](adr-006-history-storage-and-retention.md) — partitioning and retention.
- [ADR-010](adr-010-docker-compose-runtime.md) — compose runtime; [ADR-011](adr-011-self-contained-startup.md) — `api` and `worker` run `alembic upgrade head` on start, serialised by an advisory lock (replaced the `migrate` one-shot service).

## References

- PostgreSQL declarative partitioning: <https://www.postgresql.org/docs/17/ddl-partitioning.html>
- `SELECT … FOR UPDATE SKIP LOCKED`: <https://www.postgresql.org/docs/17/sql-select.html#SQL-FOR-UPDATE-SHARE>
- Advisory locks: <https://www.postgresql.org/docs/17/explicit-locking.html#ADVISORY-LOCKS>
- SQLAlchemy asyncio: <https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html>
- Alembic: <https://alembic.sqlalchemy.org/>

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Budget SQL:** the previous upsert inserted `calls = 1` without checking the cap, so `LLM_DAILY_CAP=0` still allowed one call per day; replaced by the guarded form shared with `architecture.md` §9.2 and ADR-005.
- **No FK to `polls`:** removed the statement that FKs to `polls` "must carry both columns" — such a FK would block partition drops.
- **Queue order:** claim by `created_at`, not `next_attempt_at`, so deferred jobs are processed oldest-first after the reset.
- **Numbers and pool:** volume aligned to ≈ 380k polls/day / ≈ 35M rows; pool sizes made explicit (`DB_POOL_SIZE` 20 worker / 10 api); partitions kept 3 months ahead.
