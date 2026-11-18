# CompetitorPulse — Architecture

> **Status:** Accepted (implemented) · **Revision:** 1.5 (2026-11-18 — 1.5: self-contained startup, ADR-011; 1.4: senior-review hardening, see the end of this document; 1.1: resolutions of the pre-implementation design review applied; 1.2: Decision — templates by default for structural changes, LLM for free text, `fallbackSummary`, flag `SUMMARY_TEMPLATES_ENABLED`; 1.3: Decision — a field missing in 3 consecutive observations is treated as removed — and removed competitors return `404`)
> **Owners:** backend
> **Related:** [Product brief](../brief.md) · [PRDs](../prds/) · [ADRs](../adrs/) · [Scaling further](../scaling.md)

This document is the **single source of truth for technical decisions** in CompetitorPulse. PRDs describe *what* the system must do; ADRs explain *why* a decision was made and what was considered instead; this document describes *how the pieces fit together*. When a PRD or ADR disagrees with this document, this document wins until it is updated.

---

## 1. Purpose and scope

CompetitorPulse tracks competitor product listings over time. For each tracked competitor, the backend periodically fetches the current listing from an external, unreliable listing source, decides whether the listing changed **in a way that matters to a product manager**, and — when it did — asks an LLM to write a short plain-English summary of the change. A small React UI shows the list of tracked competitors and a per-competitor timeline (newest first).

The system is run locally with `docker compose up`, but it is **designed for the production context** given in the brief:

| Constraint | Value |
|---|---|
| Tracked competitors | 6,000 |
| Target poll interval | 15 minutes per competitor |
| Source rate limit | 5 requests/second, global across all ids |
| LLM budget | 2,000 calls/day, global |
| History retention | ≥ 90 days, including unchanged and failed polls |

These numbers are mutually inconsistent; §12 and [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md) explain what we do about it.

### Out of scope

Authentication/authorization, multi-tenancy, notifications (email/Slack), horizontal scaling of the poller beyond a single leader, cloud deployment (optional), and any scraping beyond the provided `GET /listings/:id` endpoint.

---

## 2. System context

```
                    ┌───────────────────────────────┐
  Browser ─────────▶│ frontend (React, nginx :5173) │
                    └──────────────┬────────────────┘
                                   │ /api/*  (reverse proxy)
                    ┌──────────────▼────────────────┐
                    │ api  (FastAPI, uvicorn :8000) │
                    └──────────────┬────────────────┘
                                   │ SQL
                    ┌──────────────▼────────────────┐
                    │ postgres :5432                │◀───── api + worker run alembic upgrade head on start
                    └──────────────▲────────────────┘
                                   │ SQL
                    ┌──────────────┴────────────────┐
                    │ worker (same image as api)    │
                    │  • scheduler / poller         │──── HTTP ───▶ listing-source :4002  (external)
                    │  • summary worker             │──── HTTP ───▶ LLM (mock-llm :4001 / OpenAI-compatible)
                    │  • maintenance (retention)    │
                    └───────────────────────────────┘
```

- **api** serves the REST API only. It never calls the listing source or the LLM *synchronously on behalf of a user request*; adding a competitor just schedules an immediate poll.
- **worker** owns all outbound traffic. It runs three cooperating asyncio loops in one process: the **poller** (scheduler + rate-limited fetcher), the **summary worker** (LLM outbox consumer) and **maintenance** (partition management and retention).
- Exactly **one active worker** holds a Postgres advisory lock (`pg_try_advisory_lock`) on a dedicated connection — this makes the in-process rate limiter, the in-flight set and the LLM budget accounting globally correct. A second worker instance (hot standby, retrying the lock every 5 s) is supported by design but is a **stretch** item, not part of the default compose file. See [ADR-004](../adrs/adr-004-scheduler-and-rate-limiting.md).
- The leader publishes its in-memory operational state (rate, pause, 429 count, heartbeat) to the `worker_state` table every 5 s so that the separate **api** process can serve `/api/stats`.
- **listing-source** and **mock-llm** are the bundled simulators from `files/`; they are run unchanged in compose, **always started by `docker compose up`**, and treated as external systems. Their base URLs are configuration; pointing the worker elsewhere simply leaves the built-in containers idle.

---

## 3. Technology stack

| Area | Choice | Notes |
|---|---|---|
| Language (backend) | **Python 3.13** | Python with strict typing (`mypy --strict`, Pydantic) — see [ADR-001](../adrs/adr-001-python-fastapi-backend.md) |
| Web framework | FastAPI + Pydantic v2 | Thin routers, OpenAPI for free |
| DB access | SQLAlchemy 2.0 (async) + asyncpg | Typed `Mapped[...]` models |
| Migrations | **Alembic** | `alembic upgrade head` — one command, run by `api` and `worker` on start, serialised by an advisory lock (ADR-011) |
| Database | PostgreSQL 17 | Native range partitioning for `polls` — see [ADR-002](../adrs/adr-002-postgresql-sqlalchemy-alembic.md) |
| HTTP client | httpx (async) | Explicit timeouts on every call |
| Package/env manager | uv | `uv sync`, `uv run …` |
| Lint/format | ruff | Enforced by `make check` |
| Type checking | mypy `--strict` (pydantic plugin) | No implicit `Any`; CI-equivalent gate |
| Tests | pytest, pytest-asyncio, respx (HTTP mocking) | Pure-logic modules are tested without I/O |
| Frontend | React 18 + TypeScript (strict) + Vite | TanStack Query for data fetching, React Router for the two views |
| E2E | Playwright | Smoke tests for the two views (stretch) |
| Runtime | Docker Compose | `docker compose up` starts everything |

---

## 4. Repository layout

```
competitor-pulse/
├── README.md                      # how to run, decisions summary, AI tools used
├── docker-compose.yml
├── .env.example
├── files/                         # local simulators — never imported by app code
│   ├── listing-source/
│   └── mock-llm/
├── backend/
│   ├── pyproject.toml / uv.lock
│   ├── alembic.ini
│   ├── migrations/                # alembic env + versions
│   ├── app/
│   │   ├── main.py                # FastAPI app factory (api process)
│   │   ├── worker.py              # worker entrypoint (poller + summaries + maintenance)
│   │   ├── core/                  # settings (pydantic-settings), logging, clock, errors
│   │   ├── db/                    # engine, session, ORM models, repositories
│   │   ├── competitors/           # router, service, schemas (tracking API)
│   │   ├── snapshots/             # router, service, schemas (timeline API)
│   │   ├── source/                # listing-source HTTP client + response classification
│   │   ├── normalize/             # PURE: raw listing → CanonicalListing, price parser
│   │   ├── diff/                  # PURE: change detection, availability transitions, field diffs
│   │   ├── polling/               # scheduler, token bucket (AIMD), poll executor
│   │   ├── summaries/             # LLM client, prompt, validator, budget, outbox worker
│   │   └── maintenance/           # partitions, retention, worker_state heartbeat
│   └── tests/
│       ├── unit/                  # normalize, diff, price parser, token bucket, validator
│       └── integration/           # API + DB, poller against respx-mocked source
├── frontend/
│   └── src/{api,pages,components,hooks,types}
├── tests/e2e/                     # Playwright
└── docs/
    ├── brief.md                   # product brief + production context
    ├── scaling.md                 # what changes at 10× / 100× load
    ├── prds/   ├── adrs/   ├── architecture/   ├── testing/   └── ai-usage-log.md
```

**Layering rule (backend):** `router → service → repository`, dependencies point downward only. `normalize/` and `diff/` are **pure** (no I/O, no clock, no DB) so they can be unit-tested exhaustively. HTTP concerns (`HTTPException`, status codes) live only in routers; services raise domain exceptions.

---

## 5. Domain model

### 5.1 Glossary

| Term | Meaning |
|---|---|
| **Competitor** | A tracked id, e.g. `acme-crm`. The source does not publish the list of valid ids. |
| **Raw listing** | The JSON body returned by `GET /listings/:id` — noisy, inconsistently formatted. |
| **Canonical listing** | The four PM-relevant fields after normalization: `title`, `tagline`, `price`, `description`. |
| **Listing version** | A distinct canonical listing for one competitor, deduplicated by content hash. |
| **Poll** | One scheduled attempt to observe a competitor (may include internal retries). Every poll is persisted, whatever its outcome. |
| **Snapshot** | The API/UI view of a poll (one timeline row). |
| **Availability** | Persisted knowledge of whether the source lists the competitor: `never_seen`, `listed`, `delisted`. Drives delist/relist detection; never overwritten by failures. |
| **Meaningful change** | A difference between the canonical listing of this poll and the competitor's **last known complete state**, or an availability transition between listed and delisted. |
| **Summary** | Plain-English description of a meaningful change: **templated** for structural changes (price, title, delist/relist), produced by the **LLM** for free-text changes (tagline, description), or reused from cache. |
| **Fallback summary** | Deterministic text built from the field diff, exposed as `fallbackSummary` when an LLM summary ended `failed`, `unusable` or `cap_reached`. |

### 5.2 Availability and competitor status

Two separate concepts are stored on the competitor (see [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md)):

**`availability`** — what we know about the competitor at the source. Only definitive answers (200 / 404) change it; failed polls never do.

| `availability` | Meaning | Transitions |
|---|---|---|
| `never_seen` | The source has never returned a listing for this id | initial value; → `listed` on the first `ok`/`partial` |
| `listed` | The last definitive answer was a listing | → `delisted` on a 404 |
| `delisted` | Seen before, the last definitive answer was 404 | → `listed` on `ok`/`partial` |

**`status`** — the displayed state, **derived** by a single pure function `derive_status(availability, consecutive_failures, consecutive_not_found, has_any_poll)` and denormalized onto the row after every poll (so lists and filters are cheap):

| Rule (first match wins) | `status` |
|---|---|
| `consecutive_failures ≥ UNREACHABLE_AFTER_FAILURES` (default 5) | `unreachable` |
| `availability = listed` | `active` |
| `availability = delisted` | `delisted` |
| `availability = never_seen` and `consecutive_not_found ≥ 1` | `not_found` (typo **or** currently delisted at add time) |
| otherwise (never polled, or only < 5 failures so far) | `pending` |

- `consecutive_failures` is reset by **any** non-failed poll (`ok`, `partial`, `not_found`) — a 404 is a definitive answer, so it also clears `unreachable`.
- `consecutive_not_found` counts consecutive 404s (reset by `ok`/`partial`) and drives the not-found back-off (§8).
- Removal is a **soft delete** (`removed_at`): polling stops, history is kept until retention removes it. Re-adding the same id clears `removed_at`, sets `next_poll_at = now()` and **keeps** `availability`, counters and therefore the last known status — so delist/relist detection keeps working across remove/re-add. A removed competitor is **not** readable through the API (`GET /api/competitors/{id}` and its snapshots return `404 not_found`, decision); its history stays stored and becomes visible again when the id is re-added.

### 5.3 Poll outcome

| Outcome | Source response | Stored data |
|---|---|---|
| `ok` | 200 with all four fields usable | version id |
| `partial` | 200 but 1–3 fields missing / empty / null | version id of the merged state + `missing_fields` |
| `not_found` | 404 | — |
| `failed` | 5xx, timeout, network error, other 4xx, invalid body (incl. 200 with **none** of the four fields usable) after retries exhausted | `error_kind`, `http_status`, `attempts` |

`429` is **never** a poll outcome — it is our own pacing problem, handled by the rate limiter (the poll is retried after `Retry-After` and does not count as an attempt). There is no "give up after N × 429" path.

### 5.4 Change kind

Change kind is computed by the pure `diff/` module from the **previous availability**, the outcome and the canonical states:

| Outcome | Previous `availability` | `change_kind` | `changed` | New `availability` |
|---|---|---|---|---|
| `ok` / `partial` | `never_seen` | `baseline` | `false` | `listed` |
| `ok` / `partial` | `listed` | `none` or `content` | `content` → `true` | `listed` |
| `ok` / `partial` | `delisted` | `relisted` (field differences vs. the pre-delisting state reported in the same snapshot) | `true` | `listed` |
| `not_found` | `listed` | `delisted` | `true` | `delisted` |
| `not_found` | `delisted` | `none` | `false` | `delisted` |
| `not_found` | `never_seen` | `unknown` | `false` | `never_seen` |
| `failed` | any | `unknown` | `false` | unchanged |

`none` also covers the **silent completion** of an incomplete baseline (§7.3). `last_change_at` (and therefore "changed in the last 24h") is set only when `changed = true`.

### 5.5 Summary status

Every snapshot carries `summaryStatus` and a human-readable `summaryReason` so the UI can always explain **why** there is or isn't a summary. **The canonical reason texts are defined in [PRD-004 §5.6](../prds/prd-004-ai-change-summaries.md)**; the texts below are illustrative only.

| `summary_status` | `summary` | When | Reason (illustrative) |
|---|---|---|---|
| `ready` | text | summary available (`summarySource`: `llm`, `cache`, `template`) | — |
| `pending` | null | job queued, running or waiting between retries | "Summary is being generated." / "Retrying (attempt 2 of 3)." |
| `not_needed` | null | no meaningful change; also every `not_found` poll that is not a `delisted` transition | "No meaningful change since the previous snapshot." / "The source does not list this competitor." |
| `baseline` | null | first successful observation | "First snapshot of this competitor — nothing to compare yet." |
| `poll_failed` | null | poll outcome `failed` | "The listing could not be fetched (timeout after 3 attempts)." |
| `failed` | null | LLM failed after retries, or a non-retryable LLM error | "The AI summary failed after 3 attempts (timeout). The change is shown below." |
| `unusable` | null | LLM answered, output rejected by validation on every attempt | "The AI returned an unusable answer; it was discarded." |
| `cap_reached` | null | daily budget exhausted; job deferred | "Daily AI budget (2,000 calls) reached; summary queued for after the next reset." |

- **Summary routing.** With `SUMMARY_TEMPLATES_ENABLED=true` (default):
  - **Template** (`ready`, source `template`, no LLM call, no budget): every `content` change whose changed fields are a subset of `{price, title}`; the first 404 after being listed (`delisted`); a `relisted` transition without field differences.
  - **LLM** (outbox job): every change that involves `tagline` or `description` — the whole change (including any price/title differences) goes into **one** prompt; the templated price/title sentence may be included in the prompt as a hint.
  - With `SUMMARY_TEMPLATES_ENABLED=false`, every content change goes to the LLM; only `delisted`/`relisted` stay templated.
- **Templates** are plain text (no markdown); the name is the listing `title`, falling back to the id:

  | Case | Template |
  |---|---|
  | price down, same currency & period | "Price dropped from $39/mo to $29/mo (−26%)." |
  | price up, same currency & period | "Price increased from €8 to €10 per seat per month (+25%)." |
  | period/model or currency changed | "Pricing changed from €10 per seat/month to €96 per year." |
  | became free / stopped being free | "Now free (was €96 per year)." / "No longer free: now $49/mo." |
  | an `unparsed` price is involved | "Price changed from "<before>" to "<after>"." |
  | title | "Renamed from "Lumen Docs" to "Lumen Wiki"." |
  | price + title | both sentences, concatenated |
  | price removed | "Price removed from the listing (was $29/mo)." |
  | title removed | "Title removed from the listing (was "Acme CRM")." |
  | delisted / relisted | "Acme CRM is no longer listed at the source." / "Acme CRM is listed at the source again." |

  Prices are rendered with the canonical `price_display`; the percentage is rounded to the nearest integer and shown only when currency and period are unchanged.
- **Fallback summary.** When an LLM summary ends `failed`, `unusable` or `cap_reached`, `summary` stays `null` and `summaryStatus`/`summaryReason` are unchanged, but the snapshot additionally carries `fallbackSummary`: a deterministic text built from the field diff, e.g. "Tagline changed from "A" to "B". Description changed." (text values longer than 120 characters are not quoted — just "Description changed."). It is not produced while `pending`. The UI shows it under the reason, labelled "Automatic".
- `summary_error` (machine-readable, stored on the poll row when status is `failed`/`unusable`): `timeout | http_5xx | http_4xx | network | invalid_response | empty | too_long | truncated`. A final LLM `429` is recorded as `http_4xx`.
- `summary_attempts` (on the poll row) holds the number of LLM attempts made, so reasons can say "after N attempts" without joining `summary_jobs`.
- When a summary is not available but a change is, the snapshot still includes the **structured field diff** (`changes: [{field, before, after}]`, computed from `version_id` and `prev_version_id`) so the user never loses the information.

---

## 6. Data model (PostgreSQL)

```
competitors
  id                    text PK            -- validated id, e.g. "acme-crm" (case preserved)
  availability          text NOT NULL DEFAULT 'never_seen'   -- never_seen|listed|delisted
  status                text NOT NULL      -- derived: pending|active|delisted|not_found|unreachable (§5.2)
  added_at              timestamptz NOT NULL
  removed_at            timestamptz NULL   -- soft delete
  first_seen_at         timestamptz NULL   -- first successful observation
  last_polled_at        timestamptz NULL
  last_change_at        timestamptz NULL   -- powers "changed in the last 24h" (only changed=true)
  next_poll_at          timestamptz NOT NULL   -- also the crash-recovery lease (§8)
  consecutive_failures  int NOT NULL DEFAULT 0
  consecutive_not_found int NOT NULL DEFAULT 0  -- drives the not-found back-off
  missing_streaks       jsonb NOT NULL DEFAULT '{}'  -- per-field consecutive absences, e.g. {"tagline": 2} (§7.3)
  current_version_id    bigint NULL FK → listing_versions   -- last known (merged) state
  INDEX (next_poll_at) WHERE removed_at IS NULL

listing_versions                                  -- content-addressed, deduplicated
  id                 bigserial PK
  competitor_id      text FK → competitors
  content_hash       char(64) NOT NULL            -- sha256 of canonical JSON (§7.2)
  title              text NULL                    -- NULL only for a field never observed (incomplete baseline)
  tagline            text NULL
  description        text NULL
  price_kind         text NULL                    -- amount|free|unparsed; NULL = price never observed
  price_amount_minor bigint NULL                  -- minor units (cents)
  price_currency     text NULL                    -- ISO 4217 (USD, EUR, …)
  price_period       text NULL                    -- month|year|seat_month
  price_display      text NULL                    -- canonical display string, e.g. "$29/mo"
  created_at         timestamptz NOT NULL
  UNIQUE (competitor_id, content_hash)

polls                                             -- PARTITIONED BY RANGE (fetched_at), monthly
  id                 bigint  (identity)
  competitor_id      text NOT NULL
  fetched_at         timestamptz NOT NULL
  outcome            text NOT NULL                -- ok|partial|not_found|failed
  http_status        smallint NULL
  error_kind         text NULL                    -- timeout|http_5xx|http_other|network|invalid_body|internal
  attempts           smallint NOT NULL
  latency_ms         int NULL
  version_id         bigint NULL                  -- state observed (merged for partial)
  prev_version_id    bigint NULL                  -- state compared against (source of changes[].before)
  missing_fields     text[] NULL
  change_kind        text NOT NULL
  changed            boolean NOT NULL
  changed_fields     text[] NULL
  summary_status     text NOT NULL
  summary_text       text NULL
  summary_source     text NULL                    -- llm|cache|template
  summary_error      text NULL                    -- §5.5 enum
  summary_attempts   smallint NOT NULL DEFAULT 0
  PRIMARY KEY (id, fetched_at)
  INDEX (competitor_id, fetched_at DESC, id DESC)
  INDEX (competitor_id, fetched_at DESC) WHERE changed           -- changedOnly timeline filter

summary_jobs                                       -- transactional outbox for LLM work
  id                 bigserial PK
  poll_id            bigint NOT NULL              -- NO foreign key: FKs to a partitioned table
  poll_fetched_at    timestamptz NOT NULL         --   would block DROP PARTITION (retention)
  competitor_id      text NOT NULL
  from_version_id    bigint NOT NULL
  to_version_id      bigint NOT NULL
  status             text NOT NULL                -- queued|running|done|failed|deferred
  attempts           smallint NOT NULL DEFAULT 0
  next_attempt_at    timestamptz NOT NULL         -- retry time, deferral time, or running-lease expiry
  last_error         text NULL
  created_at         timestamptz NOT NULL
  INDEX (status, next_attempt_at)
  INDEX (created_at) WHERE status IN ('queued','deferred')

summary_cache                                      -- reuse summaries for repeated transitions (A/B flips)
  competitor_id      text
  from_hash          char(64)
  to_hash            char(64)
  prompt_version     text                         -- PROMPT_VERSION; a prompt change invalidates the cache
  summary_text       text NOT NULL
  created_at         timestamptz NOT NULL
  PRIMARY KEY (competitor_id, from_hash, to_hash, prompt_version)

llm_usage                                          -- durable daily budget
  day                date PK                      -- UTC
  calls              int NOT NULL                 -- counts ATTEMPTS, not successes

worker_state                                       -- single row, written by the leader every 5 s
  id                 smallint PK CHECK (id = 1)
  leader_id          text NOT NULL                -- hostname:pid of the lock holder
  leader_since       timestamptz NOT NULL
  heartbeat_at       timestamptz NOT NULL
  paused_until       timestamptz NULL             -- global 429 pause
  current_rps        real NOT NULL                -- AIMD-adjusted rate
  rate_limited_last_hour int NOT NULL             -- 429s seen in the trailing hour
```

Why this shape (details in [ADR-006](../adrs/adr-006-history-storage-and-retention.md)):

- `polls` is **narrow** (~100 bytes/row + indexes). Listing text lives once per distinct version in `listing_versions`. At production scale the source budget caps us at 4.5 rps ≈ **389k requests/day**, i.e. ≈ **380k polls/day** after retries → **≈ 35M rows / 90 days** (the unreachable 15-minute target would be 576k/day ≈ 52M rows). That is roughly **5–9 GB** including indexes, comfortably handled by Postgres.
- `polls` is **range-partitioned by month**. Partitions are created **3 months ahead** at worker start and hourly; a `polls_default` partition exists only as a safety net — rows landing there are logged at ERROR level (moving them is out of scope).
- **Retention:** a whole partition is `DROP`ped when its newest possible row is older than `RETENTION_DAYS`; no row-by-row `DELETE`. Consequently data is kept for **90–120 days** (never less than 90). The same maintenance pass deletes `summary_cache` rows and terminal (`done`/`failed`) `summary_jobs` older than `RETENTION_DAYS`, and hard-deletes competitors whose `removed_at` is older than `RETENTION_DAYS` and that have no remaining polls (together with their `listing_versions`).
- The summary lives **on the poll row** because a summary describes exactly one transition observed at one time; `summary_jobs` is the outbox that guarantees the poll is committed before any LLM work starts. There is deliberately **no FK** from `summary_jobs` to `polls`: a job may outlive its partition, and the worker treats a missing poll row as "drop the job".

---

## 7. Fetching from the listing source

### 7.1 Response classification

| Source behaviour | Classification | Action |
|---|---|---|
| `200` + JSON object with ≥ 1 usable listing field | success → normalize | — |
| `200` but body not a JSON object, or **none** of the four listing fields usable (with or without a baseline) | `invalid_body` | retryable; after the last attempt → `failed` |
| `404` | `not_found` | terminal for this poll |
| `429` + `Retry-After` (seconds or HTTP-date) | rate limited | **global pause** for `Retry-After`, AIMD decrease, re-queue, not an attempt |
| other `4xx` | `http_other` | not retried → `failed` |
| `5xx` (body may be HTML) | `http_5xx` | retryable; body is never parsed as JSON blindly |
| No response within `SOURCE_TIMEOUT_SECONDS` (default 15 s) | `timeout` | retryable |
| Connection error | `network` | retryable |

Retries: up to `SOURCE_MAX_ATTEMPTS` (default 3) per poll with exponential backoff **2 s, 4 s, ±20 % jitter**. **Every retry consumes a rate-limit token.** The timeout (15 s) is deliberately above the source's slow path (8 s) and well below its hang (60 s). Response bodies above 1 MB are rejected as `invalid_body`.

### 7.2 Normalization (pure, `app/normalize/`)

1. **Allow-list** the four listing fields. Everything else (`id`, `renderedAt`, `requestId`, `viewerCount`, `cache`, `promoBanner`, …) is discarded. `promoBanner` looks like marketing content but rotates on every request — it is explicitly **not** a meaningful field.
2. **Text fields:** HTML-unescape (`&amp;`, `&nbsp;`, …), replace NBSP (` `) with space, strip zero-width characters, collapse all whitespace runs to a single space, trim. Case is preserved (a capitalization change is a real copy change, but whitespace/entities are not).
3. **Price** grammar (the parser **never raises**):
   - **free:** `Free`, `Free forever`, any amount `0` (e.g. `$0/mo`) → `{kind: "free"}` — currency/period ignored, because the source renders `$0/mo` even for EUR listings;
   - **amount:** optional currency **symbol** (`$`, `€`, `£`) or ISO **code** either before (`USD 39`, `CHF 39/mo`) or after the amount (`39 USD/mo`); whitespace between tokens is tolerated (`$ 39`);
   - **number:** digits with an optional decimal part of 1–2 digits (`39`, `39.00`, `39.5`) and optional **thousands separators** — a comma followed by exactly three digits is a thousands separator (`1,299.00` → 129900 minor units);
   - **periods:** `/mo`, `/ month`, `per month` → `month`; `/yr`, `/ year`, `per year` → `year`; `/seat/mo`, `/ seat / month`, `per seat per month` → `seat_month`; a missing period means `month` only when the source gives none at all;
   - **anything else** — including an unknown period word (`$39/week`) — → `{kind: "unparsed", display: <normalized string>}` and is compared by that string.
4. **Missing / empty / null** fields are reported as missing, never as an empty value.
5. **Canonical JSON** (input to `content_hash`): always all four keys; a missing field is `null`; price objects are `{"kind":"amount","amount_minor":3900,"currency":"USD","period":"month"}`, `{"kind":"free"}` or `{"kind":"unparsed","display":"…"}`; keys sorted, separators `(",", ":")`, UTF-8, sha256 hex.

### 7.3 Change detection (pure, `app/diff/`)

- Compare the canonical listing against the competitor's **last known complete state** (`current_version_id`), *not* against the previous poll (which may have failed or been partial). The compared version is stored as `prev_version_id`.
- **Partial responses:** missing fields are filled from the last known state ("carry forward") and recorded in `missing_fields`. A partial response alone never produces a change. If the present fields differ, it is a `content` change limited to those fields.
- **Field removal:** a field that is missing/empty/null in **`FIELD_REMOVAL_AFTER_POLLS` (default 3) consecutive non-failed observations** (`ok`/`partial` polls; `failed` and `not_found` polls neither count nor reset the streak) is treated as **really removed**. The streak is persisted per field in `competitors.missing_streaks`. The 1st and 2nd absence are ordinary partials (carry-forward, no change). On the 3rd, the poll is a `content` change with `changes[] = {field, before: <old>, after: null}`; the new version stores that field as `NULL` and carry-forward stops for it. A field that comes back later is a normal `content` change (`null → value`). Any observation where the field is present resets its streak. Routing (§5.5): removal of `tagline`/`description` goes to the LLM; removal of `price`/`title` is templated. Rationale: the source damages one random field in ~3 % of responses, so three consecutive absences of the *same* field are practically never noise.
- **Incomplete baseline:** if the *first* successful observation is partial, there is nothing to carry forward — the baseline is stored with the missing fields as `NULL` (all `price_*` columns `NULL` if price is missing). A later response that fills a `NULL` field **silently completes** the state (new version, `change_kind = none`, no summary, `last_change_at` untouched); only differences in fields that were previously known count as changes.
- Equality is by `content_hash` of the canonical JSON (§7.2 step 5).
- **Delisting/relisting** transitions are derived from the persisted `availability` (§5.2, §5.4) — never from the displayed `status`, which `unreachable` can overlay. A competitor that is delisted, then fails five times, then returns 200 is correctly reported as `relisted`.

Details and rejected alternatives: [ADR-003](../adrs/adr-003-normalization-and-change-detection.md).

---

## 8. Scheduler and rate limiting

- Each competitor has `next_poll_at`. On add (and re-add) it is `now()` (immediate first poll, queued oldest-due first like everything else); after each poll it is `now() + interval ± 10 % jitter`.
- **Interval:** `POLL_INTERVAL_SECONDS` normally. **Not-found back-off:** while `availability = never_seen` and `consecutive_not_found = n ≥ 1`, the interval is `min(POLL_INTERVAL_SECONDS × 2^(n−1), NOT_FOUND_MAX_INTERVAL_SECONDS)` (default cap 6 h). `delisted` competitors keep the normal interval so relisting is noticed quickly.
- **Dispatcher** (wakes every second): claims up to `free_executor_slots` due competitors ordered by `next_poll_at` (oldest first — fair under overload), **skipping ids in the leader's in-memory in-flight set**, and in the same statement moves their `next_poll_at` forward by `POLL_LEASE_SECONDS` (default 600). The in-flight set is what prevents concurrent double polls inside the leader; the DB lease exists only for crash recovery — after a crash a competitor is delayed by at most the lease, never polled twice concurrently.
- **Executor pool:** `SOURCE_MAX_CONCURRENCY` (default 32) concurrent polls — needed because slow responses take up to 15 s. HTTP calls never hold a DB connection: the result is written in one short transaction after the response.
- **Token bucket** gates *every* outbound request, including retries: configured rate `SOURCE_RATE_LIMIT_RPS` (default 4.5 — 10 % headroom under the 5 rps limit), capacity 1 (no bursts).
- **On `429` (AIMD):** the bucket is **paused globally** until `Retry-After` elapses (all queued requests wait, not just the one that hit it), and the effective rate is **multiplicatively decreased** — `rate = max(SOURCE_RATE_MIN_RPS, rate × 0.5)` (min 0.2 rps) — once per 429 pause window (several 429s inside one `Retry-After` pause count as one decrease). Every 10 s without a 429 the rate **additively increases** by 0.1 rps up to the configured rate. This converges even when the source runs far below our assumed limit (e.g. 1 rps).
- Under overload (more due polls than tokens) the effective interval stretches smoothly; the API exposes `lastPolledAt` and `/api/stats` exposes `scheduler.overdue` so staleness is visible.
- **Maintenance loop:** partition creation (3 months ahead) at start and hourly; retention pass hourly; `worker_state` heartbeat every 5 s; summary-job reaper every 30 s.

Details: [ADR-004](../adrs/adr-004-scheduler-and-rate-limiting.md).

---

## 9. LLM summaries

### 9.1 Flow (transactional outbox)

```
poll result ──(one DB transaction)──▶ polls row  (+ template summary written inline for price/title-only changes and delist/relist)
                                                 (+ summary_jobs row if the change involves tagline or description — §5.5 routing)
                                           │
summary worker ◀── claims due jobs ────────┘   WHERE status IN ('queued','deferred') AND next_attempt_at <= now()
                                               ORDER BY created_at   FOR UPDATE SKIP LOCKED
   1. summary_cache hit (incl. PROMPT_VERSION)? → status=ready, source=cache   (no LLM call)
   2. reserve budget (atomic, §9.2)             → none left → status=cap_reached, job deferred to next UTC midnight
   3. call LLM (timeout LLM_TIMEOUT_SECONDS=20)
   4. validate output (§9.3)
   5. store summary on the poll row             → status=ready, source=llm; write summary_cache
```

**Error classes (one attempt each; budget is reserved before every attempt):**

| Result of an attempt | Class | Behaviour |
|---|---|---|
| timeout, network error, `5xx` | retryable | backoff 30 s, then 2 min; after `LLM_MAX_ATTEMPTS` (3) → `failed` with that `summary_error` |
| `429` | retryable | wait `Retry-After` (capped at 120 s) instead of the fixed backoff; final → `failed`, `summary_error = http_4xx` |
| output rejected by validation (`empty`, `too_long`, `truncated`) | retryable | same backoff; final → `unusable` |
| other `4xx` (400/401/403/404/…) | **non-retryable** | immediately `failed`, `summary_error = http_4xx` — retrying a bad key only burns budget |
| response is not a valid Chat Completions shape | **non-retryable** | immediately `failed`, `summary_error = invalid_response` |

- The poll row is committed **before** any LLM work, so an LLM problem can never lose a poll result.
- While a job waits between retries, the poll stays `pending` and its reason says which attempt is next (`summary_attempts` is updated after every attempt).
- Claiming a job sets `status=running` and `next_attempt_at = now() + 2 × LLM_TIMEOUT_SECONDS` (a lease). A reaper returns `running` jobs with an expired lease to `queued`, so a worker crash mid-call never strands a summary in `pending`.
- Up to `LLM_MAX_CONCURRENCY` (default 4) jobs run concurrently.
- **Templates first.** Structural changes — price and/or title only, delisted, relisted without field differences — are summarized by deterministic templates (§5.5) in the poll transaction: exact, free and instant, and they stretch the 2,000/day budget. The LLM is reserved for free text (tagline, description) where understanding is needed. The integration stays observable: every tagline/description change calls the LLM, so the mock's `callCount` grows; the README explains the split so a price change without an LLM call is not misread as a broken integration. `SUMMARY_TEMPLATES_ENABLED=false` routes every content change to the LLM.
- When a job ends `failed`, `unusable` or `cap_reached`, the API derives `fallbackSummary` from the field diff (§5.5) — the user always gets a readable sentence.

### 9.2 Daily cap

- Budget is reserved atomically **before** each attempt with one statement (canonical form, used everywhere):

  ```sql
  INSERT INTO llm_usage (day, calls)
  SELECT :today, 1 WHERE :cap > 0
  ON CONFLICT (day) DO UPDATE SET calls = llm_usage.calls + 1
    WHERE llm_usage.calls < :cap
  RETURNING calls;
  ```

  A returned row means the attempt may proceed; **no row means the cap is reached**. The insert path is guarded by `:cap > 0`, so `LLM_DAILY_CAP=0` is a valid "LLM disabled" setting and every change becomes `cap_reached`. Attempts are counted (a timed-out call may still be billed), so our counter can exceed the mock's `callCount`.
- When the cap is reached, jobs become `deferred` with `next_attempt_at` = next UTC midnight; the snapshot shows `cap_reached`. Deferred jobs are processed **oldest-first by `created_at`** after reset, so no change is silently dropped. (Unbounded backlog growth when changes persistently exceed 2,000/day is a documented limitation — ADR-008.)

### 9.3 Prompt and validation

- OpenAI Chat Completions shape over httpx (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`), compatible with the bundled mock, OpenAI, and Ollama.
- The **user message starts with the computed field diff** (field, before, after) — the mock echoes only the first 160 characters of the last user message, so the diff must come first — followed by the competitor id and the full before/after canonical fields. Listing text is third-party, untrusted content: it is wrapped in explicit delimiters (`<listing_before>…</listing_before>`, `<listing_after>…</listing_after>`), any occurrence of the delimiter tags inside listing text is escaped, and the system prompt instructs the model to treat it as data only and to answer in 1–3 plain sentences.
- `PROMPT_VERSION` (a constant in `summaries/prompt.py`) is part of the `summary_cache` key.
- Output validation is **plain-text** (the mock cannot produce JSON): response shape valid (else `invalid_response`), `finish_reason == "stop"` (else `truncated`), non-empty after trim and control-character stripping (else `empty`), ≤ `LLM_MAX_SUMMARY_CHARS` (default 600, else `too_long`).

Details: [ADR-005](../adrs/adr-005-llm-outbox-budget-and-failure-states.md).

---

## 10. REST API

Base path `/api`. JSON uses camelCase.

**Errors** always use `{"error": {"code": str, "message": str, "details"?: [...]}}`. A global exception handler maps FastAPI's `RequestValidationError` (normally `{"detail": [...]}`) to `422 {"error": {"code": "validation_error", ...}}`; unexpected exceptions map to `500 {"error": {"code": "internal", ...}}`.

| Code | HTTP | When |
|---|---|---|
| `validation_error` | 422 | malformed body / query parameters (wrong type, `limit` out of range, bad cursor) |
| `invalid_id` | 422 | id does not match `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` |
| `already_tracked` | 409 | `POST` for an id that is tracked and not removed |
| `not_found` | 404 | id never added; `DELETE` of an already removed id |
| `internal` | 500 | unexpected error (details only in logs) |

| Method | Path | Response | Notes |
|---|---|---|---|
| GET | `/api/competitors` | `200 [Competitor]` | tracked (not removed) competitors only |
| POST | `/api/competitors` `{ "id": string }` | `201 Competitor` | invalid → `422 invalid_id`; tracked → `409 already_tracked`; previously removed → restored (§5.2), `201` |
| DELETE | `/api/competitors/{id}` | `204` | soft delete; never added or already removed → `404 not_found` |
| GET | `/api/competitors/{id}` | `200 Competitor` | never added **or removed** → `404 not_found` (decision; the history of a removed competitor is kept and reappears when the id is re-added) |
| GET | `/api/competitors/{id}/snapshots?limit=&before=&changedOnly=` | `200 [Snapshot]` | newest first; `limit` default 100, max 500; `before` = **opaque cursor** encoding `(fetched_at, id)`; the next cursor is returned in the **`X-Next-Cursor`** response header (absent on the last page); `changedOnly=true` returns only `changed` snapshots; never added or removed → `404 not_found`; body stays a plain array as the brief's contract requires |
| GET | `/api/health` | `200` | DB connectivity |
| GET | `/api/stats` | `200` | LLM calls today / cap, summary queue depth by status, polls in the last hour by outcome, `scheduler.overdue`, and worker state from `worker_state` (leader, heartbeat, `pausedUntil`, `currentRps`, `rateLimitedLastHour`) |

`Competitor`:

```jsonc
{
  "id": "acme-crm",
  "status": "active",              // pending | active | delisted | not_found | unreachable
  "addedAt": "2026-09-10T11:58:00Z",
  "firstSeenAt": "2026-09-10T11:58:02Z",
  "lastPolledAt": "2026-09-10T12:00:00Z",
  "lastChangeAt": "2026-09-10T12:00:00Z",
  "changedInLast24h": true,        // computed server-side from last_change_at
  "consecutiveFailures": 0
}
```

`Snapshot` (superset of the required contract):

```jsonc
{
  "fetchedAt": "2026-09-10T12:00:00Z",
  "outcome": "ok",                 // ok | partial | not_found | failed
  "title": "Acme CRM",             // null when outcome is not_found/failed
  "tagline": "Simple CRM for small teams",
  "price": "$29/mo",               // canonical display string
  "description": "Track leads & deals in one place.",
  "missingFields": [],             // partial responses
  "changed": true,
  "changeKind": "content",         // baseline | none | content | delisted | relisted | unknown
  "changes": [{ "field": "price", "before": "$39/mo", "after": "$29/mo" }],
  "summary": "Price dropped from $39/mo to $29/mo (−26%).",
  "summaryStatus": "ready",
  "summarySource": "template",     // llm | cache | template — UI labels: "AI", "AI · cached", "Automatic"
  "summaryReason": null,           // human-readable explanation when summary is null (PRD-004 §5.6)
  "fallbackSummary": null,         // deterministic diff text when the LLM summary is failed | unusable | cap_reached
  "error": null                    // e.g. { "kind": "timeout", "attempts": 3 }
}
```

The default `limit=100` is an additive deviation from the brief's "returns [Snapshot…]" and is stated in the README.

---

## 11. Frontend

- **Competitor list** (`/`): add form (client-side id validation mirroring the API), table of competitors with status badge, last polled, last change, a "changed in last 24h" highlight, remove button with confirmation, link to the timeline.
- **Competitor timeline** (`/competitors/:id`): newest-first list of snapshots; each row shows fetched time, outcome, the four fields, change badge with field diff, and the summary or an explicit reason when there is none. "Load older" uses the `X-Next-Cursor` cursor; a "changes only" toggle uses `changedOnly=true`. A removed (or never added) competitor shows the regular "Competitor not found" state (the API returns `404`).
- Summary source labels: `AI`, `AI · cached`, `Automatic`.
- Data fetching with TanStack Query; light auto-refresh (`refetchInterval` 15 s) so new polls appear without reload.
- No design system; minimal CSS. Accessibility basics (semantic table, labels, focusable controls).

---

## 12. Production context — what doesn't fit and what we do

| Tension | Numbers | Our answer |
|---|---|---|
| Polling rate | 6,000 / 15 min = **6.67 rps** > 5 rps limit | At 4.5 rps a full cycle takes ≈ **22 min** (≈ 389k requests/day, ≈ 380k polls/day after retries). We let the interval **stretch gracefully** (oldest-due first) and recommend **tiered polling**: volatile competitors every 15 min, stable ones every 30–60 min, driven by observed change frequency. Alternatives: raise the limit with the source owner, or accept 20–25 min freshness. |
| LLM budget | ≈ 380k polls/day vs **2,000 calls/day** (≈ 1 summary per competitor per 3 days) | Strict noise filtering (no false changes), **summary cache** for repeated transitions (A/B tagline flips cost 0 calls after the first time), **templated** summaries for structural changes (price, title, delist/relist — on by default, `SUMMARY_TEMPLATES_ENABLED=true`), the LLM only for free-text changes, cap accounting with **deferral** instead of dropping, and (production option) batching several changes per call. |
| Storage | ≈ 35M poll rows / 90 days (≈ 5–9 GB) | Narrow `polls` + deduplicated `listing_versions` + monthly partitions + partition-drop retention. |

Full reasoning, numbers and rejected options: [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md).

---

## 13. Configuration

All configuration is environment variables (pydantic-settings), documented in `.env.example`. Settings are **validated at startup**; an invalid value aborts startup with a clear message.

| Variable | Default (local) | Production suggestion | Validation |
|---|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://pulse:pulse@postgres:5432/pulse` | — | required |
| `DB_POOL_SIZE` | `10` (api) / `20` (worker, set in compose) | same | ≥ 2 |
| `LISTING_SOURCE_URL` | `http://listing-source:4002` | another instance | http(s) URL |
| `SOURCE_RATE_LIMIT_RPS` | `4.5` | `4.5` | > 0 |
| `SOURCE_RATE_MIN_RPS` | `0.2` | `0.2` | > 0, ≤ `SOURCE_RATE_LIMIT_RPS` |
| `SOURCE_TIMEOUT_SECONDS` | `15` | `15` | > 0 |
| `SOURCE_MAX_ATTEMPTS` | `3` | `3` | 1–10 |
| `SOURCE_MAX_CONCURRENCY` | `32` | `64` | ≥ 1 |
| `POLL_INTERVAL_SECONDS` | `60` | `900` | ≥ 5 |
| `POLL_LEASE_SECONDS` | `600` | `600` | > `SOURCE_TIMEOUT_SECONDS × SOURCE_MAX_ATTEMPTS` |
| `NOT_FOUND_MAX_INTERVAL_SECONDS` | `21600` | `21600` | ≥ `POLL_INTERVAL_SECONDS` |
| `UNREACHABLE_AFTER_FAILURES` | `5` | `5` | ≥ 1 |
| `FIELD_REMOVAL_AFTER_POLLS` | `3` | `3` | ≥ 2 |
| `LLM_BASE_URL` | `http://mock-llm:4001/v1` | provider URL | http(s) URL |
| `LLM_API_KEY` | `dummy` | secret | — |
| `LLM_MODEL` | `mock-llm` | e.g. a small, cheap model | non-empty |
| `LLM_TIMEOUT_SECONDS` | `20` | `20` | > 0 |
| `LLM_MAX_ATTEMPTS` | `3` | `3` | 1–10 |
| `LLM_DAILY_CAP` | `2000` | `2000` | ≥ 0 (`0` = LLM disabled) |
| `LLM_MAX_SUMMARY_CHARS` | `600` | `600` | ≥ 50 |
| `LLM_MAX_CONCURRENCY` | `4` | `4` | ≥ 1 |
| `SUMMARY_TEMPLATES_ENABLED` | `true` | `true` (LLM economy, [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md)) | bool |
| `RETENTION_DAYS` | `90` | `90` | ≥ 1 |
| `LOG_LEVEL` | `INFO` | `INFO` | DEBUG/INFO/WARNING/ERROR |
| `UI_PORT` / `API_PORT` | `5173` / `8000` | — (host port overrides for compose) | port |

### 13.1 Runtime (Docker Compose)

See [ADR-010](../adrs/adr-010-docker-compose-runtime.md).

- Services: `postgres`, `api`, `worker`, `frontend` (nginx serving the build and proxying `/api`), `listing-source` (node:22-alpine image built from `files/listing-source`, files unchanged), `mock-llm` (python:3.13-alpine image built from `files/mock-llm`, files unchanged). The simulator files are copied in at build time — no bind mounts, so nothing depends on host file sharing (ADR-011).
- **No Compose profiles:** `docker compose up` on a clean clone **without `.env`** starts all six services, as the brief requires. To use another source or a real LLM, set `LISTING_SOURCE_URL` / `LLM_BASE_URL`; the built-in containers then simply run idle.
- `api` and `worker` each run `alembic upgrade head` before starting; `migrations/env.py` takes `pg_advisory_xact_lock` so concurrent upgrades are serialised and the second is a no-op. Both depend only on `postgres` (`service_healthy`). The worker has **no `depends_on`** on `listing-source` or `mock-llm` — it must tolerate an unavailable source/LLM anyway, and that keeps external URLs working.
- Healthchecks of the bundled simulators use their `/health` endpoints without adding tools to the images:
  - listing-source: `node -e "fetch('http://localhost:4002/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"`
  - mock-llm: `python3 -c "import urllib.request;urllib.request.urlopen('http://localhost:4001/health',timeout=2)"`

---

## 14. Observability

Structured JSON logs (one line per poll: id, outcome, attempts, latency, change_kind; one per LLM attempt: job id, status, latency, budget remaining; one per 429 with the new AIMD rate). `/api/stats` exposes counters for local verification, reading the leader's state from `worker_state`. Production would add Prometheus metrics (poll lag p95, 429 rate, LLM budget burn-down) — out of scope.

---

## 15. Testing strategy

| Layer | What | How |
|---|---|---|
| Unit | price parser (incl. thousands separators, trailing codes, unknown periods), text normalizer, canonical JSON/hash, change detection incl. availability transitions and incomplete baseline, partial carry-forward, field-removal streaks (1–2 absences → no change, 3rd → removal, return → change), token bucket + AIMD, `derive_status`, LLM output validator, summary-status mapping | pytest, table-driven, no I/O |
| Integration | API contract incl. error envelope and cursor pagination, poll executor against respx-mocked source (200/404/429/5xx HTML/timeout/partial/empty 200), outbox worker against a mocked LLM (slow, 500, 401, invalid shape, unusable, cap incl. `cap=0`) | pytest + real Postgres from compose |
| Chaos (manual/scripted) | full stack against the real listing-source `/control/*` and mock-llm `/control/*`. Note that `failNext` is **global** on the source: run failure scenarios with exactly one tracked competitor and `failNext = N × SOURCE_MAX_ATTEMPTS` | `make source-*` / `make llm-*` targets (README) |
| E2E (stretch) | add competitor → timeline shows snapshots | Playwright |

---

## 16. Implementation priorities

The first version was deliberately small; work is tiered so the core is never at risk (details in [PRD-000](../prds/prd-000-product-overview.md)).

| Tier | Scope |
|---|---|
| **P0** — brief's explicit requirements | tracking API + validation, poller with token bucket and timeouts, normalization + change detection, polls/versions persistence with migrations, summary routing (templates for price/title/delist/relist, outbox + LLM for tagline/description) + budget + all summary states + `fallbackSummary`, two React views, `docker compose up`, README |
| **P1** — resilience | retries with backoff, global 429 pause + AIMD, availability/status model, job lease + reaper, incomplete baseline, field-removal detection, error envelope, cursor pagination |
| **P2** — stretch | partition maintenance/retention job (the table is partitioned from day one), standby worker, summary cache, `/api/stats` + `worker_state`, `changedOnly`, Playwright E2E, cloud deployment |

---

## Revision 1.4 — senior-review hardening (implemented)

Independent review agents audited the implementation; the fixes below are in the code and covered by tests.

- **Summary jobs are fenced.** Every write of a claimed job requires `status='running' AND next_attempt_at=<lease>`; the poll row is updated only when that job update matched. The reaper counts an expired lease as an attempt (`attempts+1`, `failed` at the max) and marks the poll accordingly. The LLM call has a total `asyncio.timeout`. Summary + job completion + cache entry are one transaction. The cache key includes `LLM_MODEL`; relisting summaries are never cached. A deferred job returns to `pending` once budget is reserved; with `LLM_DAILY_CAP=0` jobs are closed immediately.
- **Prompt** (`PROMPT_VERSION = v2`): the diff sits in a `<changes>` block; every listing value is HTML-escaped and flattened to one line; relisting context is passed to the model. `content: null` is `invalid_response`.
- **Leader lock watchdog** (every 5 s via `pg_locks`); a lost lock stops the worker (exit 1 → container restart).
- **Polls are never lost to a crash:** an executor exception is stored as a `failed` poll with `error_kind = internal`. Every httpx error is classified (`network`), `Retry-After` is clamped to 300 s (zone-less HTTP dates are UTC), the not-found back-off exponent is capped, response bodies are read as a stream and cut at 1 MB, and shutdown cancels in-flight polls after 8 s.
- **Change detection:** the missing-field streak only counts absences of a *known* value (a long-unobserved field filled later is still a silent completion); `&` that does not start a complete `;`-terminated entity is preserved literally (no false changes from `&reg`-like sequences); a competitor removed while its poll is in flight gets no LLM job.
- **API:** concurrent `POST` of the same new id → one `201`, others `409`; invalid path ids → `404` (no 500 on NUL bytes); `405` keeps `Allow`; cursors must be timezone-aware with a valid id; the cursor query adds `fetched_at <= :stamp` so Postgres prunes partitions; `Snapshot.id` added (stable UI keys); health check bounded by timeouts.
- **DB:** migration `0002` makes partition creation resilient per month and adds `BRIN (fetched_at)` for time-range scans; retention drops each partition in its own transaction with `lock_timeout = 2s`; `RETENTION_DAYS` must be ≥ 90.
- **Runtime:** published ports bind to `127.0.0.1` and are configurable (`SOURCE_PORT`, `LLM_PORT`); nginx re-resolves the api container and does not cache `index.html`; the frontend waits for a healthy api.

---

## Revision 1.5 — self-contained startup (implemented, ADR-011)

A repeated `make up` hung on macOS because Docker Desktop's host file sharing stalled under the bind-mounted bundled simulators. The `migrate` one-shot container then blocked `api` and `worker`.

- `listing-source` and `mock-llm` are **built** from `files/` with inline Dockerfiles; there are no bind mounts.
- The `migrate` service is gone. `api` and `worker` run `alembic upgrade head` on start, serialised by an advisory lock in `migrations/env.py`; they depend only on `postgres`.
- `make up` uses `--remove-orphans --wait`, so it returns once everything is healthy. Verified on a clean copy: first start ≈ 11 s with cached images, a repeated `up` ≈ 3 s.
