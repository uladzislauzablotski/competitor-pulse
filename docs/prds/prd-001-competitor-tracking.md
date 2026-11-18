# PRD-001: Competitor Tracking (add / list / remove)

## Document Info

| Field | Value |
|---|---|
| ID | PRD-001 |
| Title | Competitor Tracking |
| Status | Accepted |
| Version | 1.3 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): availability model separate from status, re-add keeps last known status, global 422 envelope and error codes, removed competitors readable via GET, testable AC-6/AC-12 with global `failNext` caveat, tiers, unified p95 target.<br>1.3 — Decision (changes 1.1): a removed competitor is not exposed — `GET /api/competitors/{id}` and its snapshots return `404`; history is restored on re-add; `removedAt` dropped from the contract (FR-10, FR-12, AC-16). |
| Related ADRs | [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md), [ADR-001](../adrs/adr-001-python-fastapi-backend.md), [ADR-002](../adrs/adr-002-postgresql-sqlalchemy-alembic.md) |
| Depends on | [PRD-000](prd-000-product-overview.md) |
| Architecture | [§5.2 Competitor status](../architecture/architecture.md#52-availability-and-competitor-status), [§6 Data model](../architecture/architecture.md#6-data-model-postgresql), [§10 REST API](../architecture/architecture.md#10-rest-api) |

---

## 1. Summary

Users manage the set of tracked competitors by id: add, list, view one, and remove. Tracking is the entry point to the whole system. Adding a competitor schedules an immediate first poll. Removing it stops polling but keeps its history (soft delete). Re-adding restores tracking and history. Every competitor has a lifecycle **status** (`pending`, `active`, `delisted`, `not_found`, `unreachable`) derived from poll outcomes, so the list view can show at a glance whether a competitor is healthy, gone, or was never found.

The displayed status is **derived** from two persisted facts that are kept separately: the competitor's **availability** at the source (`never_seen` / `listed` / `delisted`) and its count of consecutive failed polls. Keeping availability separate means a run of failures (`unreachable`) never erases whether the competitor was listed or delisted, so delist/relist detection stays correct.

## 2. Background & Problem

The listing source **does not publish which ids exist**. A `404` means either "this id does not exist" or "this competitor is not listed at the moment". The two cannot be told apart from a single response. The brief explicitly asks us to *decide what happens when a user adds an id that the source does not know*.

Options considered (full reasoning in [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md)):

| Option | Problem |
|---|---|
| Reject the add if a synchronous probe returns 404 | Wrongly rejects competitors that are temporarily delisted. The probe can also hit 429, 5xx or a timeout, and the user would have to wait up to 15 s × 3 attempts. It also ties the API to the source and spends rate-limit tokens outside the scheduler. |
| Accept silently and keep polling at the normal rate | Wastes rate budget on typos forever, and the user gets no feedback. |
| **Accept, poll immediately in the background, expose `not_found`, back off exponentially (chosen)** | The user sees a clear status within seconds and can fix a typo. A real competitor that is temporarily delisted is picked up once it reappears. |

Removal is a second decision: hard delete loses history that the 90-day requirement says users must be able to see. Soft delete keeps it, and re-adding the same id restores it.

## 3. Goals / Non-goals

**Goals**
- Add, list, get and remove competitors through the contract API.
- Make the "unknown id" case explicit and non-destructive.
- Expose status and freshness fields so the list view can show "changed in the last 24 h" and health.
- Idempotent, predictable semantics for duplicates and re-adds.

**Non-goals**
- Discovering or suggesting valid ids, or autocompletion.
- Bulk import.
- Renaming ids, aliases, grouping or tags.
- Per-competitor poll intervals (tiering is a production recommendation in ADR-008, not an MVP feature).

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a PM, I want to add a competitor by typing its id, so that it starts being tracked right away. |
| US-2 | As a PM, I want to be told immediately if the id is malformed, so that I don't wait for a poll to find a typo. |
| US-3 | As a PM, I want to see that an id was **never found** at the source, so that I can tell a typo from a real competitor. |
| US-4 | As a PM, I want to see all tracked competitors with their status, last poll time and last change time. |
| US-5 | As a PM, I want to see which competitors changed in the last 24 hours. |
| US-6 | As a PM, I want to remove a competitor so that it stops being polled. |
| US-7 | As a PM, I want to re-add a competitor I removed by mistake and get its history back. |
| US-8 | As a PM, I want a competitor that keeps failing to be marked as unreachable, so that I know its data is stale. |

## 5. Functional Requirements

**Tiers** ([PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers)): all FRs are **P0** except — **P1:** FR-8 (global error envelope), FR-12 (`GET` by id), FR-18–FR-24 (status lifecycle refinements, availability model, `not_found` back-off counter). **P2:** none.

### 5.1 Adding

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | `POST /api/competitors` with body `{ "id": string }` MUST create a tracked competitor and return `201 Created` with the `Competitor` representation. | MUST |
| FR-2 | The id MUST match `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` (1–100 chars, starts with an alphanumeric). Otherwise the API MUST return `422` with `{"error": {"code": "invalid_id", "message": …}}`. Leading and trailing whitespace MUST be trimmed before validation. | MUST |
| FR-3 | The id MUST be stored exactly as given after trimming (case-sensitive). The source treats ids as opaque path segments. | MUST |
| FR-4 | Adding an id that is currently tracked (not removed) MUST return `409` with `{"error": {"code": "already_tracked", …}}`. | MUST |
| FR-5 | Adding an id that was previously removed MUST restore it: clear `removed_at`, set `next_poll_at = now()`, keep all existing history, keep `availability`, `first_seen_at` and `current_version_id`, and return `201`. The returned (and displayed) status is the **last known status** derived from the preserved state — not `pending` — until the next poll refreshes it. | MUST |
| FR-6 | A newly added competitor MUST have `availability = never_seen`, `status = pending`, `added_at = now()`, `next_poll_at = now()` (an immediate first poll by the worker). | MUST |
| FR-7 | The API process MUST NOT call the listing source synchronously while handling the request. The first poll is performed by the worker through the shared rate limiter. | MUST |
| FR-8 | Request bodies MUST be validated strictly: a missing `id`, a non-string `id` or a non-object body MUST return `422`. Extra unknown fields are ignored (they do not cause an error). **All** validation failures, including FastAPI's own `RequestValidationError`, MUST be rendered by a global exception handler in the project's error envelope `{"error": {"code": "validation_error", "message": string, "details": [ … ]}}` — never FastAPI's default `{"detail": …}`. The full set of API error codes is: `validation_error` (422, malformed body or query), `invalid_id` (422, id fails the regex), `already_tracked` (409), `not_found` (404), `internal` (500/503). | MUST |

### 5.2 Listing and reading

| ID | Requirement | Priority |
|---|---|---|
| FR-9 | `GET /api/competitors` MUST return all non-removed competitors as `[Competitor]`, sorted by `id` ascending. | MUST |
| FR-10 | Each `Competitor` MUST contain at least `id`, and SHOULD contain `status`, `addedAt`, `firstSeenAt`, `lastPolledAt`, `lastChangeAt`, `changedInLast24h`, `consecutiveFailures`. | MUST (id) / SHOULD (rest) |
| FR-11 | `changedInLast24h` MUST be `true` iff `last_change_at` is within the last 24 hours of server time. `last_change_at` is updated by every poll with `changed = true` (content, delisted or relisted). The silent completion of an incomplete baseline (PRD-003) is not a change and MUST NOT update it. | MUST |
| FR-12 | `GET /api/competitors/{id}` MUST return the `Competitor` for a tracked id and `404 not_found` for an id that was never added, was purged by retention, **or is currently removed**. A removed competitor's history stays stored (FR-17) and becomes visible again after the id is re-added (FR-5). The list endpoint (FR-9) excludes removed competitors. | MUST |

### 5.3 Removing

| ID | Requirement | Priority |
|---|---|---|
| FR-13 | `DELETE /api/competitors/{id}` MUST soft-delete the competitor (`removed_at = now()`) and return `204 No Content`. | MUST |
| FR-14 | Deleting an id that is not tracked (never added or already removed) MUST return `404`. | MUST |
| FR-15 | After removal the worker MUST NOT start new polls for the competitor. A poll already in flight MAY complete and be stored. | MUST |
| FR-16 | Queued summary jobs for a removed competitor MAY still complete. Their results stay attached to historic polls. | MAY |
| FR-17 | Removed competitors' polls MUST be retained until regular retention drops them (PRD-003). | MUST |

### 5.4 Status lifecycle

| ID | Requirement | Priority |
|---|---|---|
| FR-18 | Each competitor MUST persist an **availability** fact, separate from the displayed status: `never_seen` (no successful observation yet), `listed` (the latest non-failed poll returned a listing), `delisted` (seen before, the latest non-failed poll returned 404). Availability is changed **only** by non-failed polls: `ok`/`partial` → `listed`; `not_found` → `delisted` if `first_seen_at` is set, otherwise stays `never_seen`. `failed` polls never change it. | MUST |
| FR-19 | The displayed status MUST be derived by a pure function, in this order: (1) `unreachable` if `consecutive_failures ≥ UNREACHABLE_AFTER_FAILURES` (default 5); (2) `pending` if the competitor has had no non-failed poll since it was first added and `availability = never_seen`; (3) otherwise from availability — `listed` → `active`, `delisted` → `delisted`, `never_seen` → `not_found`. | MUST |
| FR-20 | `consecutive_failures` MUST increment on every `failed` poll and reset to 0 on **any** non-`failed` outcome (`ok`, `partial`, `not_found`). Therefore `unreachable` is cleared by the next non-failed poll, including a 404 (which is a definitive answer from the source), and the status falls back to the one implied by availability. | MUST |
| FR-21 | Availability, status, counters and the poll row MUST be written by the worker in the same transaction (PRD-003). | MUST |
| FR-22 | Change detection for delisting and relisting MUST use availability, not the displayed status (PRD-003 FR-14): a 404 while `availability = listed` is a `delisted` change; a listing while `availability = delisted` is a `relisted` change. A competitor that is `unreachable` keeps its availability, so `delisted → failures → 200` is still reported as `relisted`, and `delisted → failures → 404` does **not** emit a second `delisted`. | MUST |
| FR-23 | The `not_found` back-off MUST be driven by a persisted `consecutive_not_found` counter (incremented on every 404 while `availability = never_seen`, reset by any listing). It MUST NOT reuse `consecutive_failures` (which a 404 resets). See PRD-002 FR-3. | MUST |
| FR-24 | A pending competitor that fails 1–4 times stays `pending` (with `consecutiveFailures` shown in the UI). On the 5th consecutive failure it becomes `unreachable`. | MUST |

## 6. Acceptance Criteria

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** an empty system, **when** `POST /api/competitors {"id":"acme-crm"}`, **then** `201`, body has `id: "acme-crm"`, `status: "pending"`, and `GET /api/competitors` includes it. | FR-1, FR-6, FR-9 |
| AC-2 | **Given** the request above, **when** it is processed, **then** the API makes no HTTP call to the listing source (verified via source `/control/stats` request count or respx). | FR-7 |
| AC-3 | **Given** `{"id":"  acme-crm  "}`, **when** posted, **then** it is stored as `acme-crm`. | FR-2, FR-3 |
| AC-4 | **Given** ids `""`, `"-abc"`, `"a/b"`, `"a b"`, `"../control/reset"` and a 101-char id, **when** posted, **then** each returns `422` with `error.code = "invalid_id"`. **Given** bodies `{"id": 42}`, `{}`, `[]` and `"acme-crm"`, **when** posted, **then** each returns `422` with `error.code = "validation_error"` and a non-empty `error.details`, and the response has no top-level `detail` key. Nothing is stored in either case. | FR-2, FR-8 |
| AC-5 | **Given** `acme-crm` is tracked, **when** it is posted again, **then** `409 already_tracked` and the existing record is unchanged. | FR-4 |
| AC-6 | **Given** `acme-crm` was polled successfully 3 times (status `active`) and then removed, **when** it is posted again, **then** the response is `201` with `status: "active"` (the last known status, not `pending`), the same `firstSeenAt`, the 3 historic snapshots are still returned by the snapshots endpoint, and a new poll runs within one dispatcher tick. | FR-5 |
| AC-7 | **Given** an id the source does not know (`no-such-co`), **when** it is added and the worker polls it, **then** status becomes `not_found` and the timeline shows a `not_found` snapshot with `summaryStatus` explaining that the competitor was not found at the source. | FR-19, FR-6 |
| AC-8 | **Given** a `not_found` competitor, **when** subsequent polls also return 404, **then** the interval between polls doubles up to `NOT_FOUND_MAX_INTERVAL_SECONDS` (see PRD-002). | FR-19 (via PRD-002) |
| AC-9 | **Given** a `not_found` competitor that later starts returning 200, **when** polled, **then** status becomes `active`, `first_seen_at` is set, and the snapshot is `changeKind: baseline`. | FR-18, FR-19 |
| AC-10 | **Given** an `active` competitor, **when** the source starts returning 404 (illustrative: `ferry-pay` delisted versions), **then** status becomes `delisted`, `lastChangeAt` updates, `changedInLast24h` is true. | FR-11, FR-19 |
| AC-11 | **Given** a `delisted` competitor, **when** the source returns 200 again, **then** status becomes `active` and the snapshot is `changeKind: relisted`. | FR-18 |
| AC-12 | **Given** exactly one tracked competitor, `active` (the source's `failNext` is **global**, so other tracked competitors would consume it), **when** the source is configured with `failNext = 5 × SOURCE_MAX_ATTEMPTS` (= 15 with the default 3 attempts), **then** 5 consecutive polls are stored as `failed` and the status becomes `unreachable`. **When** the next poll succeeds, the status returns to `active` and `consecutiveFailures` is 0. **When** instead the next poll returns 404, `unreachable` is also cleared and the status becomes `delisted`. | FR-19, FR-20 |
| AC-13 | **Given** a tracked competitor, **when** `DELETE /api/competitors/acme-crm`, **then** `204`, it disappears from the list, and no new polls are made for it (source per-competitor stats stop growing). | FR-13, FR-15 |
| AC-14 | **Given** an untracked id, **when** DELETE, **then** `404`. **When** DELETE twice, **then** the second is `404`. | FR-14 |
| AC-15 | **Given** a competitor whose last change was 23 h ago, **then** `changedInLast24h: true`. **Given** 25 h ago, **then** `false`. **Given** no change ever, **then** `false`. | FR-11 |
| AC-16 | **Given** a removed competitor, **when** `GET /api/competitors/{id}` or `GET /api/competitors/{id}/snapshots`, **then** `404` with `error.code = "not_found"`, **and** `GET /api/competitors` does not include it; **when** it is re-added, **then** both endpoints return `200` and the snapshots include the old history. **Given** an id that was never added, **when** `GET /api/competitors/{id}`, **then** `404` with `error.code = "not_found"`. | FR-9, FR-12 |
| AC-17 | **Given** a `delisted` competitor (availability `delisted`), **when** 5 polls fail in a row and then the source returns a listing, **then** the status goes `delisted → unreachable → active` and the last snapshot is `changeKind: relisted`. **When** instead the source returns 404 after the failures, **then** the status is `delisted` again and **no** new `delisted` change is recorded. | FR-18, FR-22 |
| AC-18 | **Given** a never-seen id answered by 404 three times in a row, **then** `consecutive_not_found = 3`, `consecutiveFailures = 0`, status `not_found`. | FR-20, FR-23 |
| AC-19 | **Given** a newly added competitor whose first 2 polls fail, **then** its status is still `pending` with `consecutiveFailures: 2`. | FR-24 |

## 7. API / Data contracts

### `Competitor`

```jsonc
{
  "id": "acme-crm",
  "status": "active",               // pending | active | delisted | not_found | unreachable
  "addedAt": "2026-11-17T10:00:00Z",
  "firstSeenAt": "2026-11-17T10:00:02Z",   // null until the first successful observation
  "lastPolledAt": "2026-11-17T10:15:04Z",  // null while pending
  "lastChangeAt": "2026-11-17T10:15:04Z",  // null if never changed
  "changedInLast24h": true,
  "consecutiveFailures": 0
}
```

### Endpoints

| Method | Path | Success | Errors |
|---|---|---|---|
| GET | `/api/competitors` | `200 [Competitor]` (non-removed only) | — |
| POST | `/api/competitors` `{ "id": string }` | `201 Competitor` | `422 invalid_id`, `422 validation_error`, `409 already_tracked` |
| GET | `/api/competitors/{id}` | `200 Competitor` (tracked only) | `404 not_found` (never added or removed) |
| DELETE | `/api/competitors/{id}` | `204` | `404 not_found` |

Error body (global handler, all endpoints): `{"error": {"code": string, "message": string, "details"?: array}}`. Codes: `validation_error`, `invalid_id`, `already_tracked`, `not_found`, `internal`.

### Persistence (from architecture §6)

`competitors(id PK, status, availability, added_at, removed_at, first_seen_at, last_polled_at, last_change_at, next_poll_at, consecutive_failures, consecutive_not_found, current_version_id)` with a partial index on `next_poll_at WHERE removed_at IS NULL`. `status` is stored denormalized for cheap listing but is always recomputed by the pure derivation function (FR-19) inside the poll transaction.

## 8. Edge Cases & Error Handling

| Case | Behaviour |
|---|---|
| Id with URL-special characters | Rejected by the regex. The source client also `quote()`s the id path segment as defence in depth. |
| Case variants (`Acme-CRM` vs `acme-crm`) | Treated as distinct ids (the source is case-sensitive). Documented in the README. |
| Concurrent duplicate POSTs | The primary key guarantees one row. The loser gets `409`. |
| DELETE while a poll is in flight | The poll completes and is stored. No new poll is scheduled (the claim query filters `removed_at IS NULL`). |
| Re-add while summary jobs are deferred | The jobs proceed normally. History is intact. |
| Re-add after a long removal | The next poll is compared with the pre-removal `current_version_id`. If the listing changed meanwhile, this is **one** `content` change whose summary covers everything that changed during the gap (the timeline shows the gap between the two rows). Documented in the README as a known simplification. |
| Competitor delisted for months | Stays `delisted` and is polled at the normal interval (to catch a relisting). Shown in the list with its status. |
| Delisted competitor that then fails repeatedly | Shown as `unreachable`; availability stays `delisted`, so the next listing is a `relisted` change (FR-22). |
| DB unavailable | `503` with `{"error":{"code":"internal","message":"database unavailable"}}`. `/api/health` reports it. |

## 9. Non-functional requirements

- Add, list and remove respond in **< 200 ms p95** locally (the single performance target used in every PRD, PRD-000 §9). None of them performs outbound I/O.
- All request and response models are Pydantic v2 with strict types. Service functions are mypy `--strict` clean.
- The router contains no business logic; status derivation lives in a pure function that is unit-tested.

## 10. Out of Scope

Hard delete or purge endpoint, bulk add, id discovery, per-competitor intervals, labels, ownership.

## 11. Dependencies

- PRD-002 (worker picks up `next_poll_at`), PRD-003 (status written with poll rows).
- PostgreSQL schema from the initial Alembic migration.

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | Should ids be lower-cased? | **Decided:** no. Case is preserved because the source matches case-sensitively. |
| OQ-2 | Should `not_found` competitors be auto-removed after N days? | **Decided:** no for the MVP. Back-off keeps their cost low. Revisit in production. |
| OQ-3 | What status does a re-added competitor show before its first new poll? | **Closed:** its last known status (FR-5). `next_poll_at = now()` refreshes it within seconds. |
| OQ-4 | A real competitor that is temporarily delisted at add time is `not_found` and backs off up to 6 h. Acceptable? | **Accepted limitation**, stated in the README (known limitations). |

## 13. Verification plan

- **Unit:** id validator (table of valid and invalid ids), the availability transition and status derivation functions (every transition in FR-18–FR-24, including `delisted → unreachable → relisted`), and the `changedInLast24h` computation with a fixed clock.
- **Integration (API + Postgres):** AC-1, AC-3–AC-6, AC-13–AC-16. Run against the real DB with an httpx `AsyncClient`; AC-4 asserts the error envelope shape.
- **Integration (worker):** AC-7–AC-12, AC-17–AC-19 with a respx-mocked source returning 404, 200, then 404 and 5xx sequences.
- **Chaos:** add an unknown id plus a known id against the real source. Use `/control/advance` to step through a delisted version and check that `delisted` → `relisted` is shown. To observe `unreachable`, track **exactly one** competitor (the source's `failNext` is global) and set `failNext = 5 × SOURCE_MAX_ATTEMPTS` (15 by default).
- **E2E:** Playwright adds an id, sees it in the list, removes it, and sees it disappear.
