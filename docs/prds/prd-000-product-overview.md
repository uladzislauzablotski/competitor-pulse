# PRD-000: Product Overview — CompetitorPulse

## Document Info

| Field | Value |
|---|---|
| ID | PRD-000 |
| Title | Product Overview |
| Status | Accepted |
| Version | 1.3 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): delivery FRs (FR-14/15), capacity FR-16, priority tiers §5.1, unified p95 target, AC-1/AC-6 made testable, contract updated (cursor, `changedOnly`, removed competitors).<br>1.2 — Decision: structural changes (price, title, delist/relist) summarized by templates, LLM for tagline/description, `fallbackSummary`; FR-6, AC-3, AC-4 and OQ-1 updated, tiers adjusted.<br>1.3 — Decision (a field absent 3× in a row is reported as removed, PRD-003 FR-35) and removed-competitor handling (removed competitors return `404`; history restored on re-add): contract and lifecycle table updated. |
| Related ADRs | [ADR-001](../adrs/adr-001-python-fastapi-backend.md), [ADR-002](../adrs/adr-002-postgresql-sqlalchemy-alembic.md), [ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md), [ADR-010](../adrs/adr-010-docker-compose-runtime.md) |
| Depends on | — |
| Brief | [docs/brief.md](../brief.md) |
| Architecture | [docs/architecture/architecture.md](../architecture/architecture.md) |

---

## 1. Summary

CompetitorPulse tracks competitor product listings over time and uses an LLM to explain, in plain English, what changed between two consecutive meaningful states. A PM adds competitor ids. A background worker polls an unreliable, rate-limited listing source, normalizes each response to four PM-relevant fields, and records every poll. On a meaningful change it produces a short summary within a hard daily LLM budget. A minimal React UI shows the competitor list and a per-competitor timeline.

This PRD frames the product, its users, end-to-end flows and the cross-cutting requirements that every feature PRD inherits. Feature behaviour is specified in PRD-001 to PRD-006.

## 2. Background & Problem

The [product brief](../brief.md) calls for a backend-focused system whose hard parts are **persistence, scheduling and LLM integration**. The data source simulator (`files/listing-source/`) deliberately behaves like a hostile third-party website:

| Source behaviour | Why it matters |
|---|---|
| Extra fields, some changing on every request (`renderedAt`, `requestId`, `viewerCount`, `cache`, a rotating `promoBanner`), shuffled key order | Naive diffing reports a "change" on every poll and burns the LLM budget. |
| The same value in different formats (`$39/mo`, `$39 / month`, `USD 39 per month`, `$39.00/mo`; `Free` / `Free forever` / `$0/mo`; `&amp;`, `&nbsp;`, extra whitespace, trailing newline) | Format jitter must not count as a change. |
| Slow responses (~8 s), 5xx failures (sometimes HTML bodies), hanging connections (~60 s) | Polls need timeouts and retries, and must never crash the worker. |
| Partial listings (one field missing / empty / `null`) | Must not be read as "the description was removed". |
| 404 for unknown ids **and** for temporarily delisted competitors | Unknown ids and delistings cannot be told apart from one response. |
| Global rate limit, `429` + `Retry-After` | All requests, retries included, must share one budget. |

The production context makes the trade-offs explicit and **does not fit together**: 6,000 competitors polled every 15 min need 6.67 rps against a 5 rps limit. About 380k polls/day (at the ≈ 22 min cycle that 4.5 rps allows) must share 2,000 LLM calls/day. Users need ≥ 90 days of history, including unchanged and failed polls. The product has to make these trade-offs visible and defensible ([ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md)).

## 3. Goals / Non-goals

### Goals

- **G1 — Trustworthy history:** every poll is persisted with its outcome. Nothing is silently dropped, and failures are visible.
- **G2 — Signal, not noise:** a change is reported only when a PM-relevant field changed, or when the competitor was delisted or relisted.
- **G3 — Explained changes:** each meaningful change gets a short plain-English summary, or an explicit reason why there is none, plus the structured field diff.
- **G4 — Good citizen of external systems:** never exceed the source rate limit by design, and never exceed the LLM daily cap.
- **G5 — Operable:** one-command startup, configurable endpoints, observable counters.
- **G6 — Designed for production scale**, even though it runs locally.

### Non-goals

- Authentication, roles, multi-tenancy.
- Notifications (email, Slack, webhooks).
- Arbitrary website scraping; the only input is `GET /listings/:id`.
- A polished design system.
- Multi-leader horizontal scaling of the poller (one active worker; a standby is allowed).

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a PM, I want to add a competitor by id, so that it starts being tracked. |
| US-2 | As a PM, I want to remove a competitor, so that the list contains only what I care about. |
| US-3 | As a PM, I want to see which competitors changed in the last 24 hours, so that I know where to look first. |
| US-4 | As a PM, I want a newest-first timeline per competitor with the fetched time, the listing fields and a summary, so that I understand how the listing evolved. |
| US-5 | As a PM, I want to know **why** a summary is missing (no change, first snapshot, poll failed, AI failed, budget reached), so that I trust the tool. |
| US-6 | As a PM, I want to know if an id I added was never found at the source, so that I can fix a typo or wait for a relisting. |
| US-7 | As a PM, I want to be told when a competitor disappears or comes back, because that matters as much as a price change. |
| US-8 | As an operator, I want to point the system at another source or LLM by configuration, so that the simulators can be replaced by real services. |
| US-9 | As an operator, I want to see poll outcomes and LLM budget usage, so that I can verify the system behaves under failure. |

## 5. Functional Requirements (cross-cutting)

| ID | Requirement | Priority | Tier | Detailed in |
|---|---|---|---|---|
| FR-1 | The system MUST let the user add, list and remove tracked competitors by id. | MUST | P0 | PRD-001 |
| FR-2 | The system MUST poll every tracked competitor periodically with a configurable interval. | MUST | P0 | PRD-002 |
| FR-3 | The system MUST respect the source's global rate limit, including retries, and MUST honour `Retry-After` on 429. | MUST | P0 | PRD-002 |
| FR-4 | The system MUST persist every poll (ok, partial, not_found, failed) for at least `RETENTION_DAYS` (default 90). | MUST | P0 | PRD-003 |
| FR-5 | The system MUST decide whether each poll changed something meaningful compared with the competitor's last known complete state. | MUST | P0 | PRD-003 |
| FR-6 | On a meaningful content change the system MUST store a summary with the poll: a deterministic **template** for structural changes (price and/or title, delist/relist), an **LLM** summary for any change involving the tagline or description (Decision; `SUMMARY_TEMPLATES_ENABLED=false` sends every content change to the LLM). When an LLM summary is unavailable, a deterministic `fallbackSummary` is exposed. | MUST | P0 | PRD-004 |
| FR-7 | A problem with the LLM MUST NOT cause the loss or delay of a poll result. | MUST | P0 | PRD-004 |
| FR-8 | The system MUST NOT exceed `LLM_DAILY_CAP` LLM calls per UTC day. | MUST | P0 | PRD-004 |
| FR-9 | Every snapshot MUST expose a machine-readable `summaryStatus` and, when `summary` is null, a human-readable `summaryReason`. | MUST | P0 | PRD-004, PRD-005 |
| FR-10 | The system MUST provide a React UI with a competitor list view and a competitor timeline view. | MUST | P0 | PRD-005 |
| FR-11 | `docker compose up` MUST start the whole system, including the bundled source simulator and mock LLM, with migrations applied. | MUST | P0 | PRD-006 |
| FR-12 | The source base URL and the LLM endpoint MUST be configurable without code changes. | MUST | P0 | PRD-006 |
| FR-13 | The backend MUST obtain listings only over HTTP. It MUST NOT import the source code or read `listings.json`. | MUST | P0 | PRD-002, PRD-006 |
| FR-14 | The code MUST live in a single repository, `competitor-pulse`. | MUST | P0 | PRD-006 |
| FR-15 | The repository MUST contain a README that covers: how to run locally; which LLM option is used and how to configure it; how to point at a different source URL; the main decisions with the alternatives considered (linking the ADRs), including **why Python rather than TypeScript or Go**; the default snapshot page size (`limit=100`) as an additive deviation from the bare contract; **which changes are summarized by templates and which by the LLM** (so a price change without an LLM call is not misread as a broken integration); what was left out on purpose; which AI tools were used; and at least one concrete place where an AI proposal was changed, taken from [`docs/ai-usage-log.md`](../ai-usage-log.md). | MUST | P0 | PRD-006 |
| FR-16 | Under source-capacity overload, the effective poll interval MUST stretch gracefully: due competitors are polled oldest-first, none is starved, and staleness (`lastPolledAt`, `scheduler.overdue`) is visible. This is the product answer to "the numbers don't fit" ([ADR-008](../adrs/adr-008-production-capacity-tradeoffs.md)). | MUST | P1 | PRD-002, PRD-006 |

### 5.1 Priority tiers

The first version is a deliberately small MVP, so not everything marked MUST can be built at the same depth. Every FR in every PRD carries a **tier**. RFC-2119 keywords (MUST/SHOULD) describe the target behaviour; the tier describes the build order.

| Tier | Meaning | Examples |
|---|---|---|
| **P0** | Explicit requirements of the brief. The system is incomplete without them. | CRUD + validation, polling with a configurable interval, rate-limit compliance, normalization and change detection, every poll persisted, summary routing (templates for price/title/delist/relist, LLM via outbox for tagline/description), daily cap, `summaryStatus`/`summaryReason`, two React views, `docker compose up`, configurable URLs, README and repository. |
| **P1** | Resilience in the hard parts (persistence, scheduling, LLM integration). Build right after P0. | Retries with backoff, AIMD after 429, poll lease + in-flight set, attempt-aware LLM retry classes, `Retry-After` for the LLM, deferral at the cap, `fallbackSummary`, availability model, cursor pagination, global error envelope, overload behaviour (FR-16). |
| **P2 / stretch** | Valuable, but only if time remains. Designed and documented so the README can explain them. | Partition maintenance and partition-drop retention (the `polls` table **is** created partitioned from day one), standby worker, summary cache, `/api/stats` + `worker_state`, `changedOnly` filter, Playwright E2E, chaos scenario automation, the `SUMMARY_TEMPLATES_ENABLED=false` path, cloud deployment. |

Each feature PRD lists the tier of every FR in its own §5 ("Tier" line or column). When an FR is not listed in a P1/P2 line, it is P0.

## 6. Acceptance Criteria (end-to-end)

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** a fresh `docker compose up` with no `.env` file, **when** the user opens the UI and adds `acme-crm` *(illustrative id)*, **then** within one poll interval plus the retry budget (`POLL_INTERVAL_SECONDS` + 3 × `SOURCE_TIMEOUT_SECONDS`) the timeline shows a first successful snapshot with `changeKind: baseline`. If that first response was partial, the snapshot is still `baseline` and lists the absent fields in `missingFields` (PRD-003 AC-22). If all attempts failed, a `failed` row is shown instead and the baseline follows on a later poll. | FR-1, FR-2, FR-10, FR-11 |
| AC-2 | **Given** a tracked competitor and a frozen source (`versionIntervalSeconds: 0`) with `noise` and `formatVariants` on, **when** 10 polls happen, **then** all are `changeKind: none`, `summaryStatus: not_needed`, and the mock LLM `callCount` is unchanged. | FR-5, FR-6 |
| AC-3 | **Given** a tracked competitor, **when** the source advances it to a version with a different price only, **then** the next poll is `changed: true` with a `price` field diff and an immediate `ready` templated summary (`summarySource: template`, mock `callCount` unchanged). **When** it advances to a version with a different tagline or description, **then** the summary becomes `ready` with `summarySource: llm` once the worker has processed it (mock `callCount` +1). | FR-5, FR-6 |
| AC-4 | **Given** the mock LLM configured with `failNext: 10`, **when** a tagline/description change is detected, **then** the poll is visible immediately, and after retries `summaryStatus: failed` with a reason, the field diff and a `fallbackSummary`. | FR-6, FR-7, FR-9 |
| AC-5 | **Given** `LLM_DAILY_CAP=1` and two tagline/description changes on the same UTC day, **when** both are processed, **then** exactly one LLM call is made and the second snapshot shows `cap_reached`. | FR-8, FR-9 |
| AC-6 | **Given** the source rate limit lowered to 1 rps at runtime, **when** the worker keeps polling, **then** it obeys `Retry-After`, lowers its own rate (AIMD, PRD-002), records no 429 as a poll outcome, and within 2 minutes the source's 429 count stops growing while polls keep completing. | FR-3 |
| AC-7 | **Given** `LISTING_SOURCE_URL` and `LLM_BASE_URL` pointing at other hosts, **when** compose is restarted, **then** the system uses them with no code change. | FR-12 |
| AC-8 | **Given** a code review of `backend/`, **then** nothing references `listings.json` or imports from `files/`. | FR-13 |
| AC-9 | **Given** the repository, **when** someone opens it, **then** its README contains every item of FR-15, including a "why Python" paragraph and at least one dated entry quoted from `docs/ai-usage-log.md`. | FR-14, FR-15 |
| AC-10 | **Given** more due competitors than the rate budget can serve, **when** the scheduler runs for 10 minutes, **then** every competitor is polled at least once in oldest-first order and `/api/stats` reports a non-zero `scheduler.overdue`. | FR-16 |

## 7. API / Data contracts

The minimum contract from the brief is preserved and extended. See [architecture §10](../architecture/architecture.md#10-rest-api).

```
GET    /api/competitors                      -> [Competitor, ...]
POST   /api/competitors      { "id": string } -> 201 Competitor
DELETE /api/competitors/:id                  -> 204 No Content
GET    /api/competitors/:id                  -> Competitor          // 404 for never-added and removed competitors
GET    /api/competitors/:id/snapshots        -> [Snapshot, ...]   // newest first, ?limit=&before=&changedOnly=
                                                                   // next cursor in the X-Next-Cursor header
GET    /api/health                           -> 200
GET    /api/stats                            -> operational counters
```

The `Snapshot` shape is defined in PRD-003 §7 and must match architecture §10 exactly. Errors use the global envelope `{"error": {"code", "message", "details"?}}` (PRD-001 FR-8).

## 8. Edge Cases & Error Handling (product level)

| Situation | Product behaviour | Owner |
|---|---|---|
| Unknown id added | Accepted (201). Status `not_found` after the first poll. Polling backs off up to 6 h. | PRD-001 |
| Competitor delisted | `changeKind: delisted`, templated summary, status `delisted`. | PRD-003/004 |
| Competitor relisted | `changeKind: relisted`. Summary covers content differences if any. | PRD-003/004 |
| Source slow, failing or hanging | Timeouts plus retries. After exhaustion the poll is `failed` and visible in the timeline. | PRD-002 |
| Partial listing | Missing fields carried forward. Never a change on its own. | PRD-003 |
| LLM slow, failing, unusable or over cap | Poll unaffected. Summary status explains the reason; a deterministic `fallbackSummary` describes the change. | PRD-004 |
| Price-only or title-only change | Templated summary in the poll transaction, no LLM call. | PRD-004 |
| Worker restart | Due polls resume from `next_poll_at` (leased competitors at most `POLL_LEASE_SECONDS` later). Queued summary jobs resume from the outbox. | PRD-002/004 |
| Competitor removed | Polling stops; it disappears from the list and its page answers "Competitor not found" (`404`). History stays stored and comes back when the id is added again. | PRD-001/005 |

## 9. Non-functional requirements

| Area | Requirement |
|---|---|
| Reliability | No poll is lost because of the LLM. No crash on any source response shape. |
| Correctness | Zero false changes from noise or format variants (Success criterion S1). |
| Rate safety | Outbound requests ≤ `SOURCE_RATE_LIMIT_RPS` at all times. Global pause on 429. |
| Budget safety | `llm_usage.calls` ≤ `LLM_DAILY_CAP`, enforced atomically in the DB. |
| Performance | `GET /api/competitors` and a snapshots page (`limit=100`) respond in **< 200 ms p95** locally. This single target applies in every PRD. |
| Scale (design) | Data model and scheduler sized for 6,000 competitors, ~380k polls/day, 90-day retention. |
| Typing | Python: mypy `--strict` clean. Frontend: TypeScript `strict`. |
| Operability | One command to start. All behaviour configurable by env vars. Structured logs. |

## 10. Out of Scope

Auth, notifications, multiple sources, scraping HTML, cloud deployment (optional), horizontal scaling beyond one active worker, a design system, i18n.

## 11. Dependencies

- Bundled listing-source simulator (`files/listing-source/listing-source-server.mjs`, Node ≥ 18).
- Bundled mock LLM (`files/mock-llm/mock-llm-server.py`, Python 3), or any OpenAI-compatible endpoint.
- PostgreSQL 17, Docker Compose.

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | Should templated summaries be used for price-only changes to save budget? | **Decided (v1.2):** yes — templates by default for all structural changes (price, title, delist/relist), the LLM only for tagline/description, `fallbackSummary` when the LLM is unavailable; flag `SUMMARY_TEMPLATES_ENABLED` (default `true`). The LLM integration stays observable through free-text changes. |
| OQ-2 | Should "changed in the last 24h" include delist/relist events? | **Decided:** yes, they set `last_change_at`. The silent completion of an incomplete baseline does **not**. |
| OQ-3 | What is the business-acceptable poll staleness at 6,000 competitors? | **Open — business question.** Assumed 20–25 min until tiered polling is agreed (ADR-008). Stated in the README. |

## 13. Verification plan

- **Unit:** normalizer, price parser, change detection, token bucket, LLM output validator (PRD-003, PRD-004).
- **Integration:** API contract, poll executor against a respx-mocked source, outbox worker against a mocked LLM.
- **Chaos:** the full stack against the real source `/control/configure`, `/control/advance`, `/control/stats`, `/control/reset` and the mock LLM `/control/configure`, `/control/stats`, `/control/reset`. Scripted through the `make source-*` / `make llm-*` targets (PRD-006 §13).
- **E2E:** Playwright test: add a competitor and see snapshots in its timeline (PRD-005).
