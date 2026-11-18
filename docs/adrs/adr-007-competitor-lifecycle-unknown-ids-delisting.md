# ADR-007: Competitor lifecycle — unknown ids, delisting and soft delete

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer

## Context

From the brief:

- *"Add and remove a tracked competitor by id."*
- *"The source does not tell you in advance which ids exist. Decide what happens when a user adds an id that the source does not know."*
- *"A competitor can disappear from the source and come back later."*

From the source behaviour (`listing-source-server.mjs`, `README.md`):

- `404 {"error":"not_found"}` is returned **both** for ids the source has never heard of **and** for known competitors in a `{ "delisted": true }` period. The two are **indistinguishable in a single response**.
- Delisting is temporary in general: a competitor can be delisted for some versions and come back, possibly with identical content.
- There is no listing-of-ids endpoint; the source's data can change, so ids are unknown in advance.
- The source decodes the path segment (`decodeURIComponent`) and matches `^/listings/([^/]+)$` — ids are user input that ends up in an outbound URL.

What a product manager cares about: *"Is this competitor currently live? When did it disappear/reappear? Was my input a typo?"*

## Decision Drivers

- **Must** handle unknown ids deterministically and explain the state in the UI.
- **Must not** reject a valid competitor just because it happens to be delisted at the moment it is added.
- **Must** treat disappearance and reappearance as meaningful events in the timeline.
- **Must** validate and safely encode ids before using them in URLs.
- **Should** avoid wasting rate-limit budget on ids that never exist.
- **Should** let users remove and re-add competitors without losing history accidentally.
- **Should** keep `POST /api/competitors` fast and independent of the source's availability (it is slow, flaky and rate-limited).

## Considered Options

### Option A — what to do with an unknown id on add

#### A1: Validate synchronously against the source; reject with `404`/`422` if the source returns 404

- **Pros:** Immediate feedback for typos.
- **Cons:** **Wrong for delisted-at-add-time competitors** — a real competitor in a delisted period would be rejected; couples the API latency to a source that takes up to 8 s and hangs for 60 s; a `429`/`5xx` at add time gives no answer at all; the probe consumes rate-limit budget outside the scheduler's control. Rejected.

#### A2: Accept every syntactically valid id; poll immediately; derive status from what the source says over time (chosen)

- **Pros:** API is fast and deterministic (`201` always for valid new ids); the scheduler — the only component that talks to the source — owns the probe and respects the rate limit; correct for delisted-at-add-time; the UI explains the state (`pending` → `active` / `not_found`).
- **Cons:** Typos are not rejected at input; they show up as `not_found` after the first poll (seconds later).

#### A3: Accept, but auto-remove ids that are `not_found` for N days

- **Pros:** Self-cleaning.
- **Cons:** Surprising for users; a competitor that was delisted at add time and relaunches later would be silently dropped. Rejected; instead we back off polling for such ids.

### Option B — what removal means

#### B1: Hard delete (cascade polls and versions)

- **Pros:** Simple; frees storage.
- **Cons:** An accidental click destroys up to 90 days of history; a remove/re-add cycle loses everything. Rejected.

#### B2: Soft delete (`removed_at`), stop polling, keep history until retention (chosen)

- **Pros:** Safe; re-adding restores tracking and history; retention ([ADR-006](adr-006-history-storage-and-retention.md)) eventually reclaims storage anyway.
- **Cons:** Removed competitors still occupy storage for up to the retention window.

## Decision

### Availability and status are separate

The first draft used a single `status` column both for display and as the input of delist/relist detection. Review showed this breaks: `unreachable` overwrites the status, so a competitor that is delisted, then fails five times, then returns 200 would not be reported as `relisted`, and the next 404 would emit a second `delisted`. We therefore persist **two** things (`architecture.md` §5.2):

**`availability`** — what we know about the competitor at the source. Changed **only** by definitive answers (200/404); failed polls never touch it.

| `availability` | Meaning | → on `ok`/`partial` | → on `not_found` |
|---|---|---|---|
| `never_seen` | The source never returned a listing for this id | `listed` (`baseline`) | stays (`unknown`) |
| `listed` | The last definitive answer was a listing | stays (`none`/`content`) | `delisted` (`delisted` change) |
| `delisted` | Seen before, the last definitive answer was 404 | `listed` (`relisted` change) | stays (`none`) |

**`status`** — the displayed state, **derived** by one pure function after every poll and stored denormalized:

| Rule (first match wins) | `status` |
|---|---|
| `consecutive_failures ≥ UNREACHABLE_AFTER_FAILURES` (5) | `unreachable` |
| `availability = listed` | `active` |
| `availability = delisted` | `delisted` |
| `availability = never_seen` and `consecutive_not_found ≥ 1` | `not_found` |
| otherwise (never polled, or only < 5 failures so far) | `pending` |

- `consecutive_failures` is reset by **any** non-failed poll (`ok`, `partial` **or** `not_found` — a 404 is a definitive answer), which also clears `unreachable`.
- `consecutive_not_found` counts consecutive 404s (reset by `ok`/`partial`) and drives the back-off below.

`not_found` is explained in the UI with the canonical reason from [PRD-004 §5.6](../prds/prd-004-ai-change-summaries.md) (illustrative: *"The source does not list this competitor. We keep checking, less often."*).

### Change kinds tied to the lifecycle

- First 404 while `listed` ⇒ poll `change_kind=delisted`, `changed=true`, **templated** plain-text summary using the title, falling back to the id (*"Acme CRM is no longer listed at the source."*), no LLM call.
- First 200 while `delisted` ⇒ compare with the last known complete state from **before** delisting:
  - identical ⇒ `change_kind=relisted`, templated summary *"Acme CRM is listed at the source again."*;
  - different ⇒ `change_kind=relisted` with `changes` populated and an LLM summary job (the summary covers both the return and the content change).
- Further 404s while already `delisted` ⇒ `change_kind=none` (`not_found` outcome), `changed=false`, `summaryStatus=not_needed`.
- 404s while `never_seen` ⇒ `change_kind=unknown`, `summaryStatus=not_needed` with the "not listed at the source" reason.
- Failed polls ⇒ `change_kind=unknown`, `summaryStatus=poll_failed`; availability unchanged.

### Polling cadence

- On add/re-add: `next_poll_at = now()` (immediate probe through the normal rate limiter, served oldest-due first).
- `listed`/`delisted` availability (incl. `unreachable` status): normal interval (`POLL_INTERVAL_SECONDS` ± jitter). `delisted` stays on the normal cadence so a relisting is caught quickly.
- `never_seen` with `consecutive_not_found = n ≥ 1`: `min(POLL_INTERVAL_SECONDS × 2^(n−1), NOT_FOUND_MAX_INTERVAL_SECONDS)` (6 h). Saves rate budget on typos.

### API semantics

| Request | Result |
|---|---|
| `POST /api/competitors {"id": "acme-crm"}` (new) | `201`, body = competitor with `status: "pending"` |
| `POST` with an id currently tracked | `409 {"error":{"code":"already_tracked",…}}` |
| `POST` with an id that was removed | `201`, `removed_at = NULL`, `next_poll_at = now()`; **`availability` and counters kept, so the last known status is shown**; history preserved |
| `POST` with invalid id | `422 {"error":{"code":"invalid_id",…}}` |
| `DELETE /api/competitors/acme-crm` (tracked) | `204`, `removed_at = now()`, excluded from list and scheduler |
| `DELETE` never-added or already removed id | `404 {"error":{"code":"not_found",…}}` |
| `GET /api/competitors/acme-crm` (removed) | `404 {"error":{"code":"not_found",…}}` — the history is kept in the DB and reappears when the id is re-added |
| `GET /api/competitors/{id}/snapshots` (removed) | `404 not_found`; rows stay stored until retention |
| `GET` for a never-added id | `404 not_found` |

### Id validation and encoding

- Regex: `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` (1–100 chars, starts alphanumeric; allows the slug style the source uses plus dots/underscores in case other data uses them). Leading/trailing whitespace is trimmed before validation; case is preserved (ids are opaque to us).
- `..` and `/` are impossible by construction; in addition the id is percent-encoded with `urllib.parse.quote(id, safe="")` when building the URL — defense in depth.

## Rationale

- The 404 ambiguity can only be resolved **over time** ("have we ever seen it?"). Making that explicit with a persisted `availability` turns the ambiguity into two honest statuses instead of a wrong guess at add time — and keeping it separate from the displayed status keeps delist/relist detection correct through failure streaks and remove/re-add cycles.
- Keeping all source traffic in the scheduler is what makes the global rate limit enforceable ([ADR-004](adr-004-scheduler-and-rate-limiting.md)).
- Delisting/relisting are among the most important events for a PM, yet carry no prose to summarize — templates give them first-class timeline entries at zero LLM cost.
- Soft delete is the safer default for a single internal user with no undo.

## Consequences

### Positive

- `POST` is fast, never depends on the source being up, and never wrongly rejects a delisted competitor.
- The timeline tells the full story: baseline → changes → "no longer listed" → "listed again".
- Typos cost little after back-off (≤ 4 requests/day per typo at the 6 h cap).

### Negative

- Users learn about typos a few seconds *after* adding, not on submit.
- A competitor that is delisted at add time and relaunched hours later may be detected up to 6 h late (back-off cap).
- Removed competitors' history occupies storage until retention; after `RETENTION_DAYS` with no remaining polls the competitor row and its versions are hard-deleted by maintenance ([ADR-006](adr-006-history-storage-and-retention.md)).
- Re-adding after a long removal compares the next listing with the pre-removal state, so one `content` change may summarize months of edits — accepted and documented.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Relaunch detection delayed by `not_found` back-off | Cap is configurable (`NOT_FOUND_MAX_INTERVAL_SECONDS`); *open question:* a manual "check now" button (resets `next_poll_at`) — cheap to add, left out of v1. |
| Flapping 404/200 due to source glitches (not real delisting) | 404 is only produced by the source for unknown/delisted ids, not as a random error (random errors are 5xx); if flapping appears in practice, a confirmation poll for `delisted` can be added (see [ADR-003](adr-003-normalization-and-change-detection.md) Option 5). |
| Unbounded growth of tracked ids (abuse) | Single internal user, no auth (brief); production would add auth and a quota. |
| Id with unexpected characters | Regex covers common slug styles; anything else gets a clear `422` with the allowed pattern in the message. |

## Implementation Notes

```
app/competitors/
  schemas.py     CompetitorIn(id: CompetitorId)  # Annotated[str, StringConstraints(pattern=..., strip_whitespace=True)]
                 CompetitorOut(id, status, addedAt, firstSeenAt, lastPolledAt,
                               lastChangeAt, changedInLast24h, consecutiveFailures)
  service.py     add(id) -> Competitor   # insert or restore; raises AlreadyTracked
                 remove(id) -> None      # raises NotTracked
                 get(id) -> Competitor   # raises NotFound for never-added AND removed ids
  router.py      maps AlreadyTracked → 409 already_tracked, NotTracked/NotFound → 404 not_found,
                 invalid id → 422 invalid_id (global handler covers other validation → 422 validation_error)
app/diff/
  lifecycle.py   next_availability(availability, outcome) -> Availability                          # pure
                 derive_status(availability, consecutive_failures,
                               consecutive_not_found, has_any_poll) -> CompetitorStatus            # pure
app/polling/
  schedule.py    next_interval(availability, consecutive_not_found, base, cap) -> timedelta        # pure
```

`changedInLast24h = last_change_at IS NOT NULL AND last_change_at > now() - interval '24 hours'` (computed in the query). `last_change_at` is updated for every `changed=true` poll, including `delisted`/`relisted`.

Config: `UNREACHABLE_AFTER_FAILURES` (5), `NOT_FOUND_MAX_INTERVAL_SECONDS` (21600), `POLL_INTERVAL_SECONDS`.

## Verification

- Unit: `next_availability` for every (availability × outcome) pair; `derive_status` table including the `unreachable` overlay; `next_interval` doubling and cap.
- Unit (regression for the review finding): `listed → 404 (delisted) → 5 × failed (unreachable) → 200` yields `relisted`; `delisted → 5 × failed → 404` yields `none`, not a second `delisted`.
- API tests: new → 201 `pending`; duplicate → 409; removed then re-added → 201 with the last known status and old snapshots still returned; `GET` of a removed competitor and of its snapshots → 404 `not_found`, and after re-adding both return 200 with the old history; invalid ids (`""`, `"../x"`, `"a/b"`, 101 chars) → 422 `invalid_id`; delete never-added → 404.
- Live source: add an id that does not exist → `pending` → `not_found` within one dispatcher tick; add a competitor that becomes delisted later (`POST /control/advance` until its delisted version) → `delisted` snapshot with templated summary → advance again → `relisted` snapshot; mock LLM `callCount` unchanged for those two events when content is identical.
- Back-off: `GET /control/stats` → `byCompetitor["typo-id"].requests` grows logarithmically, not linearly.

## Related Decisions

- [ADR-003](adr-003-normalization-and-change-detection.md) — comparison with the last known complete state.
- [ADR-004](adr-004-scheduler-and-rate-limiting.md) — immediate probe through the limiter; back-off.
- [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) — templated summaries.
- [ADR-006](adr-006-history-storage-and-retention.md) — retention reclaims removed competitors' history.

## References

- `files/listing-source/README.md` — "`404`: the source does not know the id, or the competitor is not listed at the moment."
- `files/listing-source/listing-source-server.mjs` — `handleListing` (`version.delisted`), URL matching and `decodeURIComponent`.

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Availability vs status:** delist/relist detection moved from the displayed `status` to a persisted `availability` (`never_seen | listed | delisted`); status is derived with `unreachable` as an overlay; `unreachable` is cleared by any non-failed poll; re-adding keeps the last known status (was reset to `pending`).
- **Summary status for 404s:** never-seen 404s are `not_needed` (was `poll_failed`).
- **Removed competitors:** `GET /api/competitors/{id}` returns them with `removedAt`, so the history is reachable; long-removed competitors are purged after retention.
- **Templates and fields:** plain-text templates using title-or-id; `CompetitorOut` gains `removedAt`, `firstSeenAt`, `consecutiveFailures`; `consecutive_not_found` named as the back-off counter.

## Revision 1.3 (2026-11-17)

Decision (changes the 1.1 resolution): a removed competitor is **not** exposed by the API — `GET /api/competitors/{id}` and `GET /api/competitors/{id}/snapshots` return `404 not_found`. The soft delete is unchanged: history stays stored until retention and becomes visible again when the id is re-added (`POST` restores it). `CompetitorOut` drops `removedAt` (it would always be `null`). Reason: simpler API and UI (no "No longer tracked" banner / "Track again" state); the history is still never lost by an accidental delete.
