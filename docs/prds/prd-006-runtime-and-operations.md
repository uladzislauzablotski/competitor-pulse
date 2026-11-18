# PRD-006: Runtime, Configuration & Operations

## Document Info

| Field | Value |
|---|---|
| ID | PRD-006 |
| Title | Runtime, Configuration & Operations |
| Status | Accepted |
| Version | 1.3 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): **no compose profile** — bundled simulators always start, healthcheck commands, worker no longer `depends_on` the bundled simulators, `worker_state` table behind `/api/stats`, exact AC-9 checks, `UI_PORT`/`API_PORT`, complete `.env.example` list, repository + `docs/ai-usage-log.md` deliverables, config bounds, global `failNext` caveat in chaos scenarios, OQ-1/OQ-3 closed, tiers.<br>1.2 — Decision: `SUMMARY_TEMPLATE_PRICE_ONLY` → `SUMMARY_TEMPLATES_ENABLED` (default `true`); README must explain template vs LLM routing; chaos C2 split into C2a/C2b, C8–C10 expect `fallbackSummary`.<br>1.3 — Decision: "permanently removed fields are carried forward" removed from the README known limitations (now detected, PRD-003 FR-35); `FIELD_REMOVAL_AFTER_POLLS` added to the configuration. |
| Related ADRs | [ADR-010](../adrs/adr-010-docker-compose-runtime.md), [ADR-002](../adrs/adr-002-postgresql-sqlalchemy-alembic.md), [ADR-004](../adrs/adr-004-scheduler-and-rate-limiting.md), [ADR-005](../adrs/adr-005-llm-outbox-budget-and-failure-states.md), [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md) |
| Depends on | [PRD-001](prd-001-competitor-tracking.md) … [PRD-005](prd-005-frontend.md) |
| Architecture | [§2 System context](../architecture/architecture.md#2-system-context), [§13 Configuration](../architecture/architecture.md#13-configuration), [§14 Observability](../architecture/architecture.md#14-observability), [§15 Testing strategy](../architecture/architecture.md#15-testing-strategy) |

---

## 1. Summary

The whole system starts with **`docker compose up`**: PostgreSQL, the **api** and the **worker** (both apply `alembic upgrade head` on start, serialised by an advisory lock — ADR-011), the **frontend** (nginx serving the built React app and proxying `/api`), and the **listing-source** and **mock-llm** simulators from `files/`. All behaviour is configured with environment variables documented in `.env.example`. The simulators can be replaced by real instances by changing two URLs. The system exposes `/api/health` and `/api/stats` for verification. A README covers running, configuring, the decisions made, deliberate omissions and the AI tools used. A scripted chaos procedure (`make source-*` / `make llm-*`) exercises every failure mode through the `/control/*` endpoints.

## 2. Background & Problem

From the brief:

- `docker compose up` must start the whole system, including the source simulator and the mock LLM, and both must be replaceable by real instances.
- A real database with migrations, set up with one command.
- The source and LLM base URLs must be configurable.
- The README covers: how to run locally, which LLM option and how to configure it, how to point at a different source URL, main decisions and alternatives, what was left out, AI tools used, and where the AI's proposal was changed.

People will run the system on their own machine, possibly with different fixtures (`FIXTURES_PATH`), seeds (`SEED`) and source settings. Startup must be deterministic and must not depend on anything outside the repository.

## 3. Goals / Non-goals

**Goals**
- One command to a working system on a clean machine (Docker only).
- Migrations applied automatically, idempotently, before the api and worker start.
- Every external dependency addressable by URL. Every tunable via env var.
- Fast feedback for verifying behaviour: health, stats, structured logs.
- A README that anyone can follow without reading the code.
- A repeatable chaos verification procedure.

**Non-goals**
- Cloud deployment (optional. If done, documented in a separate README section).
- CI/CD pipelines (a GitHub Actions workflow running lint, typecheck and tests is a SHOULD if time allows).
- Prometheus/Grafana, tracing.
- Secrets management beyond `.env`.

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a developer, I want to run `docker compose up` and open the UI, with no other setup. |
| US-2 | As an operator, I want to point the backend at my own listing source and LLM via environment variables. |
| US-3 | As an operator, I want to know which LLM option was used and how to switch to a real provider. |
| US-4 | As a developer, I want to read the main decisions and trade-offs in the README with links to ADRs. |
| US-5 | As an operator, I want to see poll outcomes, 429 counts, LLM usage and queue depth at a glance. |
| US-6 | As a developer, I want to run tests, lint and typecheck with single commands. |
| US-7 | As a developer, I want to reproduce failure scenarios (rate limit, 5xx, timeouts, partials, LLM slow or failing, cap) on demand. |

## 5. Functional Requirements

**Tiers** ([PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers)): all FRs are **P0** except — **P1:** FR-13 (full config bounds), FR-20 (health endpoint details). **P2:** FR-19 (`downgrade()`), FR-21 (`/api/stats` + `worker_state`), FR-26 (Playwright E2E), FR-28 (scripted chaos procedure — the README still documents it), cloud deployment.

### 5.1 Compose topology

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | `docker-compose.yml` MUST define the services `postgres`, `api`, `worker`, `frontend`, `listing-source`, `mock-llm`. *(Rev. ADR-011: the `migrate` service was removed.)* | MUST |
| FR-2 | `postgres`: image `postgres:17`, a named volume, a healthcheck (`pg_isready`). Credentials from env with local defaults. | MUST |
| FR-3 | Migrations: `api` and `worker` run `alembic upgrade head` before their main process; concurrent runs are serialised by a Postgres advisory lock in `migrations/env.py`, so the second is a no-op. *(Rev. ADR-011, replaced the one-shot `migrate` service.)* | MUST |
| FR-4 | `api` and `worker`: the same backend image with different commands (`uvicorn app.main:app` / `python -m app.worker`), `depends_on: postgres (service_healthy)` only. The api has a healthcheck on `/api/health`. The `worker` MUST NOT declare `depends_on` on `listing-source` or `mock-llm`: it must tolerate an unavailable source or LLM (failed polls, retried summaries), and a dependency would break runs against external instances. | MUST |
| FR-5 | `listing-source`: `node:22-alpine` image built from `files/listing-source` (files copied at build time, unchanged; no bind mount — ADR-011), port 4002. Healthcheck: `node -e "fetch('http://localhost:4002/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"`. | MUST |
| FR-6 | `mock-llm`: `python:3.13-alpine` image built from `files/mock-llm` (copied at build time, unchanged), port 4001. Healthcheck: `python3 -c "import urllib.request;urllib.request.urlopen('http://localhost:4001/health',timeout=2)"`. | MUST |
| FR-7 | `frontend`: a multi-stage build (node → nginx). nginx serves static files and proxies `/api/` to `api:8000`, passing response headers through unchanged (the timeline needs `X-Next-Cursor`). Exposed on `localhost:${UI_PORT:-5173}`. | MUST |
| FR-8 | Published ports: frontend `${UI_PORT:-5173}`, api `${API_PORT:-8000}`, listing-source 4002, mock-llm 4001, postgres 5432 (the last MAY be omitted or bound to localhost). | MUST |
| FR-9 | The backend MUST NOT mount or copy `files/` into its image. It MUST talk to the source and LLM over HTTP only. | MUST |
| FR-10 | `listing-source` and `mock-llm` MUST have **no `profiles:` key** and MUST always start with a plain `docker compose up`, with or without a `.env` file (decision — a profile would stop them from starting when `COMPOSE_PROFILES` is unset, which breaks the brief's "must start the whole system"). To use external instances, the reviewer only changes `LISTING_SOURCE_URL` / `LLM_BASE_URL`; the bundled simulators then keep running unused. | MUST |

### 5.2 Configuration

| ID | Requirement | Priority |
|---|---|---|
| FR-11 | All settings in architecture §13 MUST be read with pydantic-settings from the environment, with the documented defaults. | MUST |
| FR-12 | `.env.example` MUST list every variable with its default and a one-line comment. Compose MUST work **without** a `.env` file (defaults inline via `${VAR:-default}`). | MUST |
| FR-13 | Invalid configuration MUST fail fast at startup with a readable error naming the variable. Bounds: source and scheduler bounds as in PRD-002 FR-24; `LLM_DAILY_CAP ≥ 0` (0 = AI summaries disabled); `1 ≤ LLM_MAX_ATTEMPTS ≤ 10`; `LLM_TIMEOUT_SECONDS > 0`; `LLM_MAX_CONCURRENCY ≥ 1`; `LLM_MAX_SUMMARY_CHARS ≥ 50`; `RETENTION_DAYS ≥ 1`; URLs are absolute http(s). | MUST |
| FR-14 | Secrets (`LLM_API_KEY`) MUST never be logged or returned by any endpoint. | MUST |
| FR-15 | Switching to a real provider MUST require only `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` (e.g. OpenAI `https://api.openai.com/v1`, Ollama `http://host.docker.internal:11434/v1`). | MUST |

### 5.3 Migrations

| ID | Requirement | Priority |
|---|---|---|
| FR-16 | The schema MUST be created exclusively by Alembic migrations. No `create_all()` at runtime. | MUST |
| FR-17 | `alembic upgrade head` MUST be idempotent and runnable locally via `cd backend && uv run alembic upgrade head`. | MUST |
| FR-18 | The initial migration MUST create the partitioned `polls` table, a default partition, and partitions for the current month and the next three months, plus the `worker_state` table (single row). Ongoing partitions are maintained by the worker (PRD-003 FR-24). | MUST |
| FR-19 | Every migration MUST have a working `downgrade()`. | SHOULD |

### 5.4 Observability

| ID | Requirement | Priority |
|---|---|---|
| FR-20 | `GET /api/health` MUST return `200 {"status":"ok","db":"ok"}`, or `503` with `db: "error"` when the DB is unreachable. | MUST |
| FR-21 | `GET /api/stats` MUST return at least: `competitors` (counts by status), `polls.lastHour` (counts by outcome), `source.rateLimited429LastHour`, `source.pausedUntil`, `source.currentRps`, `scheduler.overdue` (competitors with `next_poll_at < now() - POLL_INTERVAL_SECONDS`), `llm.callsToday`, `llm.dailyCap`, `llm.remainingToday`, `summaries` (queued, running, deferred, failedLast24h), `worker` (`leaderId`, `heartbeatAt`, `alive` = heartbeat younger than 15 s). The API is a separate process and cannot read worker memory, so the in-memory values (`pausedUntil`, `currentRps`, 429 count, leader) come from the single-row **`worker_state`** table (decision: `leader_id`, `heartbeat_at`, `paused_until`, `current_rps`, `rate_limited_last_hour`) that the leader updates every 5 s; everything else is computed by SQL. | MUST |
| FR-22 | Logs MUST be structured JSON to stdout: one line per poll (`competitor_id`, `outcome`, `attempts`, `latency_ms`, `change_kind`) and per LLM attempt (`job_id`, `status`, `latency_ms`, `budget_remaining`), plus 429 pauses and leader changes. Log level via `LOG_LEVEL`. | MUST |

### 5.5 Developer workflow

| ID | Requirement | Priority |
|---|---|---|
| FR-23 | Backend commands (documented in the README and `Makefile`): `uv sync`, `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy app`. | MUST |
| FR-24 | Frontend commands: `pnpm install`, `pnpm dev`, `pnpm build`, `pnpm test`, `pnpm lint`, `pnpm typecheck`. | MUST |
| FR-25 | Integration tests MUST run against a real Postgres (compose `postgres` or a test container), not SQLite. | MUST |
| FR-26 | E2E: `pnpm exec playwright test` (or `npm run test:e2e` at the root) against the running compose stack. | SHOULD |

### 5.6 README

| ID | Requirement | Priority |
|---|---|---|
| FR-27 | The README MUST contain: overview and architecture diagram; quick start (`docker compose up`, URLs); configuration table; **which LLM was used** (mock by default) and how to switch providers; **which changes are summarized by templates (price, title, delist/relist) and which by the LLM (tagline, description)**, so a price change without an LLM call is not misread as a broken integration, plus the `SUMMARY_TEMPLATES_ENABLED=false` switch and the `fallbackSummary` shown when the LLM is unavailable; **how to point at a different source URL**; how to run tests, lint and typecheck; **main decisions** (what counts as a change, rate limit handling incl. AIMD, LLM cap handling, history storage, unknown ids) with alternatives considered and links to ADRs; **why Python rather than the TypeScript the brief prefers** (ADR-001); the additive API deviations (default `limit=100` + cursor on snapshots, removed competitors readable); the production-scale analysis (why the numbers don't fit and what we do — ADR-008); **what was left out on purpose** and the **known limitations** (a really removed field is reported only after 3 consecutive absences; deferred LLM jobs can accumulate; default-partition rows are not moved automatically; a competitor delisted at add time may be detected up to 6 h late; horizontal scaling needs a Redis limiter); **AI tools used**, and **at least one concrete place where the AI's proposal was changed**, quoted from `docs/ai-usage-log.md`; a chaos and verification guide. | MUST |
| FR-29 | The code MUST live in a single repository, **`competitor-pulse`** (PRD-000 FR-14). | MUST |
| FR-30 | `docs/ai-usage-log.md` MUST be maintained **append-only** during the whole project: one row per AI proposal that was rejected or changed (date, area, what the AI proposed, what we did instead, why). It is the source for the README's "changed AI proposal" item. | MUST |

### 5.7 Chaos verification

| ID | Requirement | Priority |
|---|---|---|
| FR-28 | A documented, repeatable procedure (`make` targets and a README section) MUST cover the scenarios in §13, using only `/control/*` endpoints and the public API. | MUST |

## 6. Acceptance Criteria

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** a clean clone with Docker and **no `.env`**, **when** `docker compose up --build`, **then** — once images are built (first build ≤ 5 min, NFR) — within 60 s all six services are up: `docker compose ps` shows `listing-source` and `mock-llm` running and healthy, the UI at `http://localhost:5173` loads, and `/api/health` is `200`. | FR-1–FR-8, FR-10, FR-12 |
| AC-2 | **Given** the stack is up, **when** `docker compose up` is run again, **then** it returns within seconds, the migrations are a no-op and data persists (named volume). | FR-17, FR-2 |
| AC-3 | **Given** `LISTING_SOURCE_URL=http://host.docker.internal:5000` (another instance), **when** the stack restarts, **then** compose starts without errors, the worker polls that host (verified in its `/control/stats`), and the bundled `listing-source` keeps running with no new requests. | FR-10, FR-11 |
| AC-4 | **Given** `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` set for a real provider, **then** summaries are produced by it with no code change, and the key never appears in logs or `/api/stats`. | FR-14, FR-15 |
| AC-5 | **Given** `SOURCE_RATE_LIMIT_RPS=-1`, **when** the worker starts, **then** it exits non-zero with a message naming the variable. | FR-13 |
| AC-6 | **Given** the backend image, **then** it contains no copy of `files/`, and `grep -r listings.json backend/` finds nothing. | FR-9 |
| AC-7 | **Given** a fresh database, **when** `alembic upgrade head` runs, **then** all tables (including `worker_state`) exist and `polls` is partitioned with a default partition plus the current month and the next three. *(P2)* **When** `alembic downgrade base`, **then** they are removed. | FR-16–FR-19 |
| AC-8 | **Given** the DB is stopped, **then** `/api/health` returns `503` and the worker logs reconnection attempts without exiting. | FR-20 |
| AC-9 | **Given** a quiet moment after some activity (no poll or summary in flight), **then** all of the following hold exactly: (a) the sum of `polls.lastHour.*` equals `SELECT count(*) FROM polls WHERE fetched_at > now() - interval '1 hour'` taken at the same moment; (b) `competitors.*` counts equal `GROUP BY status` over non-removed competitors; (c) `llm.callsToday` equals `llm_usage.calls` for today and is **≥** the mock's `/control/stats` `callCount` delta since the last reset (attempts vs successes); (d) `llm.remainingToday = llm.dailyCap − llm.callsToday`; (e) `summaries.*` equal the `summary_jobs` counts by status; (f) `worker.alive` is `true` and `worker.heartbeatAt` is less than 15 s old. | FR-21 |
| AC-10 | **Given** someone reads the README, **then** every item in FR-27 is present (checklist), including the "why Python" paragraph and an entry quoted from `docs/ai-usage-log.md`. | FR-27, FR-30 |
| AC-11 | **Given** changed files under `files/listing-source`, **when** `make up` (always `--build`), **then** the rebuilt `listing-source` serves them. Other fixtures are normally used by pointing `LISTING_SOURCE_URL` at another instance. *(Rev. ADR-011.)* | FR-5 |
| AC-12 | **Given** the `listing-source` container is stopped, **when** the stack is (re)started, **then** `api` and `worker` still start (no `depends_on` on it), and the worker records `failed` polls with `error_kind = network` until the source returns. | FR-4 |
| AC-13 | **Given** the repository, **then** `docs/ai-usage-log.md` has at least one entry. | FR-29, FR-30 |

## 7. API / Data contracts

### `/api/stats` (example)

```jsonc
{
  "competitors": { "pending": 0, "active": 4, "delisted": 1, "not_found": 1, "unreachable": 0 },
  "polls": { "lastHour": { "ok": 220, "partial": 7, "not_found": 30, "failed": 3 } },
  "source": { "rateLimited429LastHour": 0, "pausedUntil": null, "currentRps": 4.5 },
  "scheduler": { "overdue": 0 },
  "llm": { "callsToday": 12, "dailyCap": 2000, "remainingToday": 1988 },
  "summaries": { "queued": 0, "running": 0, "deferred": 0, "failedLast24h": 1 },
  "worker": { "leaderId": "worker-1f3a", "heartbeatAt": "2026-11-17T10:00:05Z", "alive": true }
}
```

### `.env.example` (variables)

Backend (architecture §13): `DATABASE_URL`, `LISTING_SOURCE_URL`, `POLL_INTERVAL_SECONDS`, `POLL_LEASE_SECONDS`, `SOURCE_RATE_LIMIT_RPS`, `SOURCE_RATE_MIN_RPS`, `SOURCE_TIMEOUT_SECONDS`, `SOURCE_MAX_ATTEMPTS`, `SOURCE_MAX_CONCURRENCY`, `NOT_FOUND_MAX_INTERVAL_SECONDS`, `UNREACHABLE_AFTER_FAILURES`, `FIELD_REMOVAL_AFTER_POLLS`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_TIMEOUT_SECONDS`, `LLM_MAX_ATTEMPTS`, `LLM_DAILY_CAP`, `LLM_MAX_SUMMARY_CHARS`, `LLM_MAX_CONCURRENCY`, `SUMMARY_TEMPLATES_ENABLED`, `RETENTION_DAYS`, `LOG_LEVEL`.

Compose-only: `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `UI_PORT`, `API_PORT`, `SOURCE_PORT`, `LLM_PORT`. There is no `COMPOSE_PROFILES` (FR-10).

## 8. Edge Cases & Error Handling

| Case | Handling |
|---|---|
| Port already in use on the host | Ports are overridable via env (`UI_PORT`, `API_PORT`). Documented. |
| Bundled source simulator or mock LLM down | `api`/`worker` still run (no `depends_on`); polls fail as `network`, summaries retry, and both recover automatically. |
| A migration fails | `api`/`worker` exit before starting and are restarted by Compose; the alembic error is in `docker compose logs api worker`. |
| Another source on the host machine | Use `host.docker.internal` (documented. Linux needs `extra_hosts: host-gateway`, set in compose). |
| Apple Silicon / x86 | Only multi-arch official images are used. |
| Worker restarted mid-cycle | Resumes from the DB (PRD-002, PRD-004). |
| Two worker replicas (`--scale worker=2`) | One leader. The other is idle (advisory lock). |

## 9. Non-functional requirements

- Cold start (images built) to a healthy stack < 60 s. The first build < 5 min on a typical laptop.
- Images: backend based on `python:3.13-slim` with uv, non-root user. Frontend on `nginx:alpine`.
- Reproducibility: `uv.lock` and `pnpm-lock.yaml` committed. Pinned image tags.
- Typing and quality gates: ruff, mypy `--strict`, tsc `--noEmit`, ESLint, all passing before every commit.

## 10. Out of Scope

Kubernetes, Terraform, cloud deployment (optional), CI/CD beyond an optional lint/test workflow, metrics backends, log aggregation.

## 11. Dependencies

Docker Engine ≥ 24 with Compose v2. Internet access for the first image pulls. Simulator files under `files/`.

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | Should `listing-source` and `mock-llm` be behind a compose profile so only real instances can be run? | **Closed:** no. A service with `profiles:` does not start unless its profile is active, so a clean `docker compose up` without `.env` would not start them. They always start and simply stay unused when the URLs point elsewhere (FR-10). |
| OQ-2 | Deploy to the cloud? | **Decided:** P2 — only if time remains after all P0/P1 work. Not a dependency of anything else. |
| OQ-3 | Architecture §13 lacks `LOG_LEVEL`, `LLM_MAX_CONCURRENCY` and the port overrides. | **Closed:** architecture §13 lists them; the full `.env.example` list is in §7. |

## 13. Verification plan (chaos scenarios)

Run against the full compose stack. Reset both services between scenarios: `POST :4002/control/reset`, `POST :4001/control/reset`.

**Caveat:** the source's `failNext`, `timeoutNext` and `partialNext` (and the mock's `failNext`) are **global counters**, consumed by whichever request comes next. Scenarios that count failures (C4, C5, C6, and PRD-001 AC-12) MUST run with **exactly one tracked competitor**, and counts are expressed per attempt: N failed polls need `failNext = N × SOURCE_MAX_ATTEMPTS`.

| # | Scenario | Control call | Expected (PRD reference) |
|---|---|---|---|
| C1 | Noise only, frozen versions | source `{"versionIntervalSeconds": 0}` | 0 changes. Mock `callCount` flat (PRD-003 AC-7) |
| C2a | Structural change | source `/control/advance {"id": …}` to a price-only or title-only version | `content` change, `summarySource=template`, mock `callCount` unchanged (PRD-004 AC-20/22) |
| C2b | Free-text change | advance to a version with a different tagline or description | `content` change, `pending` → `ready` with `summarySource=llm`, mock `callCount` +1 (PRD-003 AC-10, PRD-004 AC-2) |
| C3 | Rate limit lowered | source `{"rateLimitPerSecond": 1}` | 429 pauses, AIMD lowers `source.currentRps` to ≈ 1, the source's 429 count stops growing within 2 min. No 429 poll rows (PRD-002 AC-4) |
| C4 | Source 5xx burst (one competitor) | source `{"failNext": 3}` | `failed` poll with `attempts=3` (PRD-002 AC-6). With `{"failNext": 15}` → `unreachable` (PRD-001 AC-12) |
| C5 | Source hang (one competitor) | source `{"timeoutNext": 1}` | Abort at about 15 s, retry succeeds (PRD-002 AC-8) |
| C6 | Partial listing (one competitor) | source `{"partialNext": 3}` | `partial`, no change (PRD-003 AC-8) |
| C7 | Delist / relist | advance through a delisted version | `delisted` → `relisted` (PRD-003 AC-13/14) |
| C8 | LLM slow | mock `{"latencyMs": 30000}` | "Retrying the AI summary (attempt 2 of 3)…" between attempts, then `failed/timeout` with a `fallbackSummary`. Polls unaffected (PRD-004 AC-4). Trigger with a tagline/description change |
| C9 | LLM failing | mock `{"failNext": 10}` | `failed/http_5xx`, the diff and a `fallbackSummary` visible (PRD-004 AC-6, AC-24) |
| C10 | LLM cap | `LLM_DAILY_CAP=1` + two tagline/description changes | `cap_reached` with a `fallbackSummary` on the second (PRD-004 AC-8, AC-24) |
| C11 | Unknown id | add `no-such-co` | `not_found`, back-off (PRD-001 AC-7, PRD-002 AC-10) |
| C12 | High error mix | source `{"errorRate":0.3,"timeoutRate":0.1,"partialRate":0.2}` for 5 min | The worker stays up. `/api/stats` plausible. No false changes |

Evidence for each scenario: `/api/stats`, source `/control/stats`, mock `/control/stats`, a timeline screenshot or API output. These are recorded in the README's verification section.
