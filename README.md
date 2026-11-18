# CompetitorPulse

Tracks competitor product listings over time and explains, in plain English, what changed between two consecutive snapshots — **only when the change matters to a product manager**.

A portfolio project: a small but production-minded data pipeline — poll a hostile third-party source within a strict global rate limit, normalize messy responses, detect meaningful changes, keep a 90-day history, and summarize changes with an LLM under a hard daily budget. Requirements and the production context it is designed for are in the [product brief](docs/brief.md).

```
React (nginx :5173) ──/api──▶ api (FastAPI :8000) ──▶ PostgreSQL ◀── worker
                                                                     ├─ poller ──────▶ listing source (:4002)
                                                                     ├─ summary worker ▶ LLM (mock :4001 / OpenAI-compatible)
                                                                     └─ maintenance (partitions, retention, heartbeat)
```

- **api** — REST only; never calls the source or the LLM.
- **worker** — single leader (Postgres advisory lock) that owns all outbound traffic: a rate-limited poller, an LLM outbox consumer and maintenance.
- Full design: [docs/architecture/architecture.md](docs/architecture/architecture.md) · decisions: [docs/adrs/](docs/adrs/) · requirements: [docs/brief.md](docs/brief.md), [docs/prds/](docs/prds/) · scaling further: [docs/scaling.md](docs/scaling.md).

## Quick start

Requirements: Docker with Compose v2. For local development also Python 3.13 + [uv](https://docs.astral.sh/uv/), Node 20+ and pnpm.

```bash
docker compose up --build      # or: make up   (detached)
```

That starts six services — `postgres`, `api`, `worker`, `frontend`, and two local simulators — `listing-source` (a deliberately unreliable third-party site) and `mock-llm` (an OpenAI-compatible stub), built from `files/` with no bind mounts, so nothing depends on host file sharing. `api` and `worker` apply migrations on start (serialised by a Postgres advisory lock), so running `up` again is always safe. No `.env` is needed. `make up` does the same and returns once everything is healthy.

| URL | What |
|---|---|
| http://localhost:5173 | UI |
| http://localhost:8000/docs | API (OpenAPI) |
| http://localhost:8000/api/stats | operational counters (LLM budget, queue, polls/hour, worker state) |
| http://localhost:4002/control/stats | listing-source simulator |
| http://localhost:4001/control/stats | mock LLM (`callCount`) |

Add `acme-crm`, `north-analytics`, `ferry-pay`, `orbit-hr` or `lumen-docs` in the UI; the source moves each competitor to its next version every 2 minutes, and the worker polls every 60 s locally (`POLL_INTERVAL_SECONDS`).

### Pointing at other instances

| To use… | Set |
|---|---|
| another listing source | `LISTING_SOURCE_URL=http://host.docker.internal:5000` (any URL; from inside Docker use `host.docker.internal` for the host) |
| a real LLM (OpenAI, Ollama, any Chat-Completions API) | `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` |

Put them in `.env` (see [.env.example](.env.example) for every variable) or in the shell, then `docker compose up`. The built-in source/mock containers keep running idle; the worker does not depend on them. If your own source must use host port 4002/4001, move the built-in ones with `SOURCE_PORT` / `LLM_PORT`. All published ports bind to `127.0.0.1` only.

## Which LLM

The **mock LLM** (`files/mock-llm`) is the default. It echoes the first 160 characters of the prompt, so the prompt puts the **field diff first** — the echoed text is still a meaningful "summary". Any OpenAI-compatible endpoint works by changing the three variables above.

**Templates vs. LLM.** Structural changes are summarized by **deterministic templates** — exact, free and instant:

- price (`Price dropped from $39/mo to $29/mo (−26%).`, `Pricing changed from €10/seat/mo to €96/yr.`, `Now free (was €96/yr).`)
- title (`Renamed from "A" to "B".`), delisted / relisted, and removed price/title.

The **LLM** is used for free text — every change that involves the **tagline or description** (the whole change in one prompt). So a price-only change does **not** increase the mock's `callCount`; a tagline/description change does. `SUMMARY_TEMPLATES_ENABLED=false` sends every content change to the LLM.

When the LLM summary is **failed, unusable or over the daily cap**, the snapshot keeps `summary = null` with an explanatory `summaryReason`, and additionally carries a deterministic **`fallbackSummary`** (e.g. `Tagline changed from "A" to "B".`), shown in the UI as "Automatic". The structured diff (`changes[]`) is always present.

## Main decisions (and what I considered instead)

| Topic | Decision | Alternatives considered | ADR |
|---|---|---|---|
| Backend language | **Python 3.13 + FastAPI**, `mypy --strict`, Pydantic v2, no `Any`. Strict mypy + Pydantic at every I/O boundary give the same typing guarantees as strict TypeScript (see ADR-001 for the full reasoning). | TypeScript/Fastify, Go | [001](docs/adrs/adr-001-python-fastapi-backend.md) |
| Database | PostgreSQL 17, SQLAlchemy 2 async, **Alembic** migrations | SQLite, TimescaleDB | [002](docs/adrs/adr-002-postgresql-sqlalchemy-alembic.md) |
| What counts as a change | Only `title`, `tagline`, `price`, `description` after canonicalization (HTML entities, whitespace, NBSP, zero-width; price parsed into amount/currency/period — 4 formats, free variants, thousands separators). `promoBanner`, `renderedAt`, `viewerCount`, key order etc. are noise. Compared with the **last known complete state**, not the previous poll. Case/punctuation changes count. | Raw JSON diff, LLM decides, fuzzy similarity, debounce (confirm on the next poll) | [003](docs/adrs/adr-003-normalization-and-change-detection.md) |
| Partial listings | A missing field is carried forward; **3 consecutive absences of the same field** = really removed. An incomplete first snapshot is completed silently. | Treat as removal immediately; re-fetch | [003](docs/adrs/adr-003-normalization-and-change-detection.md) |
| Rate limit | Global token bucket **4.5 rps, capacity 1**, every attempt (incl. retries) takes a token. On `429`: global pause for `Retry-After` + **AIMD** (rate × 0.5 per 429 pause window, floor 0.2; +0.1 rps per 10 s without 429) — converges even if the source turns out to allow only 1 rps. `429` is never a failed poll. | Fixed rate only; Celery/Redis; per-competitor timers | [004](docs/adrs/adr-004-scheduler-and-rate-limiting.md) |
| Scheduling | `next_poll_at` per competitor in the DB, oldest-due first, `FOR UPDATE SKIP LOCKED` claim + in-memory in-flight set; retries 2 s / 4 s ±20 %; timeout 15 s (source slow path 8 s, hang 60 s); not-found back-off up to 6 h | Cron batches, APScheduler | [004](docs/adrs/adr-004-scheduler-and-rate-limiting.md) |
| LLM integration | **Transactional outbox**: the poll is committed first, the LLM runs later in its own job — an LLM problem can never lose a poll. Retry timeouts/5xx/429/unusable; fail fast on other 4xx and malformed responses. Plain-text validation (the mock cannot return JSON). Listing text is untrusted → delimited and escaped in the prompt. | Synchronous call in the poll; JSON mode | [005](docs/adrs/adr-005-llm-outbox-budget-and-failure-states.md) |
| LLM cap | Atomic `INSERT … ON CONFLICT … WHERE calls < cap` reservation **before every attempt** (counts attempts, not successes). At the cap the job is **deferred to the next UTC midnight** and shown as "queued"; nothing is dropped. Repeated transitions (A/B flips) reuse a **summary cache**. `LLM_DAILY_CAP=0` disables the LLM. | Drop over-cap changes; count only successes | [005](docs/adrs/adr-005-llm-outbox-budget-and-failure-states.md) |
| History storage | Narrow `polls` table (every poll, incl. unchanged and failed) **range-partitioned by month**, listing text deduplicated in `listing_versions`; retention drops whole partitions (data kept 90–120 days) | Full snapshot per poll, run-length ranges, time-series DB | [006](docs/adrs/adr-006-history-storage-and-retention.md) |
| Unknown ids | **Accepted** (201) → `pending` → `not_found` with back-off. A 404 also happens for real competitors that are temporarily delisted, so rejecting would make them impossible to add. Status is derived from a persisted `availability` (`never_seen` / `listed` / `delisted`) so delist/relist survives failure streaks. Removal is soft; a removed competitor returns 404 and its history reappears when re-added. | Reject on 404 at add time | [007](docs/adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md) |

**API details:** snapshots are paginated (`limit` default 100, max 500) with an opaque cursor in the `X-Next-Cursor` header and `changedOnly=true`; the body is still a plain `[Snapshot]` array. `Snapshot` adds `outcome`, `changeKind`, `changes`, `summaryStatus`, `summaryReason`, `summarySource`, `fallbackSummary`, `missingFields`, `error`. Errors use `{"error": {"code", "message"}}`.

## The production numbers don't fit — what I'd do ([ADR-008](docs/adrs/adr-008-production-capacity-tradeoffs.md))

- **Polling:** 6,000 competitors every 15 min needs **6.67 rps**, the source allows **5**. At 4.5 rps a full cycle takes **≈ 22 min**. The scheduler stretches the interval gracefully (oldest-due first, overdue count in `/api/stats`). I'd propose **tiered polling** (volatile competitors every 15 min, stable ones every 30–60 min) or negotiating a higher limit.
- **LLM:** ≈ 380k polls/day vs **2,000 calls/day** (≈ 1 summary per competitor per 3 days). Strict noise filtering, templates for structural changes, the summary cache for repeated transitions, and deferral at the cap keep us inside it; batching several changes per call is the next lever.
- **Storage:** ≈ 35M poll rows per 90 days (≈ 5–9 GB) — narrow rows, deduplicated listing text, monthly partitions, partition-drop retention.

What changes at 10× and 100× this load: [docs/scaling.md](docs/scaling.md).

## Left out on purpose / known limitations

- Auth, multi-tenancy, notifications; cloud deployment.
- Horizontal scaling of the poller: a single leader is enforced; scaling out needs a shared (Redis) rate limiter.
- Deferred LLM jobs can accumulate if changes persistently exceed the cap (shown as "queued", processed oldest first).
- A competitor delisted at add time may be detected up to 6 h late (not-found back-off).
- A really removed field is reported only after 3 consecutive absences.
- Rows that land in the default partition are logged, not moved.
- A standby (second) worker is designed but not shipped in the compose file.
- Deferred summary jobs are not purged by retention (only finished ones are); a long cap overrun keeps their rows until they run.

## Makefile

`make help` lists every target. The most useful ones:

| Task | Command |
|---|---|
| Start / stop the whole system | `make up` · `make down` · `make reset` (also deletes the DB volume) |
| Status and logs | `make ps` · `make logs` · `make stats` |
| Add the sample competitors | `make smoke` |
| Install dependencies for local dev | `make install` |
| Run api / worker / UI locally (hot reload) | `make deps migrate`, then in three terminals `make api`, `make worker`, `make web` |
| Tests | `make test` (all) · `make test-unit` (no DB) · `make test-integration` |
| Lint, format, types, everything | `make lint` · `make fmt` · `make typecheck` · `make check` |
| Live test matrix against the running stack | `make live-test` |
| Browser E2E (Playwright) against the running stack | `make e2e-install` once, then `make e2e` (headless). Watch it: `make e2e-headed` (visible browser, `T="…"` to pick tests) or `make e2e-ui` (Playwright UI mode). `make e2e-report` for the HTML report |

CI (`.github/workflows/ci.yml`) runs ruff, `mypy --strict` and the full pytest suite against a real PostgreSQL 17 service, plus the frontend typecheck, lint and build, on every push.

### Local development

```bash
make install            # uv sync + pnpm install
make deps migrate       # postgres + source simulator + mock LLM in Docker, then migrations
make api                # terminal 1: FastAPI on :8000 with reload
make worker             # terminal 2: worker against localhost:4002 / :4001 (POLL_INTERVAL_SECONDS=15)
make web                # terminal 3: Vite on :5173, proxies /api to :8000
```

Integration tests create and migrate their own `pulse_test` database on `localhost:5432` (`make deps` first).

### Verifying failure handling

The source simulator and the mock LLM can be made hostile through their `/control` endpoints (wrapped by make targets):

| Scenario | Command | Expected |
|---|---|---|
| Freeze versions, then change one competitor | `make source-freeze` · `make source-advance ID=acme-crm` | one `content` change; price/title → template, tagline/description → LLM |
| Source 5xx (global counter!) | `make source-fail N=15` | 5 failed polls of one competitor (3 attempts each) → `unreachable`; no false change afterwards |
| Partial listings | `make source-partial N=2` | `partial` outcome, values carried forward, no change |
| Hanging requests | `make source-timeout N=1` | attempt aborted after 15 s, retried; other competitors keep being polled |
| Rate limit far below ours | `make source-rate RPS=1` | a few 429s, AIMD converges below 1 rps, 429s never become failed polls |
| LLM down / slow | `make llm-fail N=10` · `make llm-slow MS=30000` | retries with "Retrying …" reason, then `failed` + `fallbackSummary` |
| Everything back to normal | `make source-reset llm-reset` | — |

The full test matrix with edge cases and results is in [docs/testing/test-matrix.md](docs/testing/test-matrix.md); `make live-test` runs its API/worker part (35 scenarios) and `make e2e` its browser part (20 Playwright journeys in [tests/e2e](tests/e2e), including network-mocked API failures and an XSS check). Both reset the local database.

## AI tools

Built with **Claude Code** (Claude Opus) in a spec-driven workflow: PRDs and ADRs first, then implementation behind a plan gate, with hooks that enforced the hard rules (app code never reads the simulator's fixtures; ruff + mypy must pass before a change is done). Independent sub-agents reviewed the docs for conflicts before any code was written. I made the product and design decisions; the AI did most of the typing.

**Where I changed what the AI proposed** (full list: [docs/ai-usage-log.md](docs/ai-usage-log.md)):

- The AI proposed asking the LLM for **JSON output** validated by a schema. I changed it to **plain-text validation**: the mock only echoes its input and can never return JSON, so every summary would have been "unusable".
- The AI put the source simulator and mock LLM behind a **Compose profile** so they could be skipped when pointing at real services. An independent review caught that profiled services don't start without the profile, which would have broken `docker compose up`; there is no profile now.
- The AI proposed calling the LLM for **every** change including price; I decided structural changes (price, title, delist/relist) get exact **templates**, and the LLM is reserved for free text.
