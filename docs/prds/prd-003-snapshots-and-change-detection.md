# PRD-003: Snapshots, Normalization & Change Detection

## Document Info

| Field | Value |
|---|---|
| ID | PRD-003 |
| Title | Snapshots, Normalization & Change Detection |
| Status | Accepted |
| Version | 1.3 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): change kinds driven by the availability flag, all-four-missing → `invalid_body`,, price grammar, canonical JSON with explicit nulls, `prev_version_id`/`summary_attempts`, opaque `(fetched_at, id)` cursor + `X-Next-Cursor` + `changedOnly`, OQ-1/OQ-2 closed and AC-22 firm, tiers, unified p95 target.<br>1.2 — Decision: initial summary status follows the template/LLM routing of PRD-004 FR-30 (FR-23, AC-10, AC-14); Snapshot contract gains `fallbackSummary`.<br>1.3 — decisions: a field absent in 3 consecutive non-failed observations is reported as removed (FR-35, AC-26–AC-29, OQ-5 resolved); snapshots of a removed competitor return `404` (FR-28, AC-18). |
| Related ADRs | [ADR-003](../adrs/adr-003-normalization-and-change-detection.md), [ADR-006](../adrs/adr-006-history-storage-and-retention.md), [ADR-002](../adrs/adr-002-postgresql-sqlalchemy-alembic.md), [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md) |
| Depends on | [PRD-002](prd-002-scheduled-polling.md) |
| Architecture | [§5 Domain model](../architecture/architecture.md#5-domain-model), [§6 Data model](../architecture/architecture.md#6-data-model-postgresql), [§7.2 Normalization](../architecture/architecture.md#72-normalization-pure-appnormalize), [§7.3 Change detection](../architecture/architecture.md#73-change-detection-pure-appdiff), [§10 REST API](../architecture/architecture.md#10-rest-api) |

---

## 1. Summary

Every poll becomes a persisted **snapshot**. A successful response is normalized into a **canonical listing** of exactly four fields (`title`, `tagline`, `price`, `description`). Noise fields are discarded, formatting variants are collapsed, and the price is parsed into a structured value. The canonical listing is compared with the competitor's **last known complete state** to classify the poll (`baseline`, `none`, `content`, `delisted`, `relisted`, `unknown`) and to produce a field-level diff. Distinct canonical listings are stored once (`listing_versions`, content-addressed). Each poll is a narrow row in a monthly-partitioned `polls` table, kept ≥ 90 days (90–120 days in practice, because whole monthly partitions are dropped). The timeline API returns snapshots newest first with cursor pagination.

This PRD is the core of "what counts as a change": most differences in the raw response are not changes that matter, so the rules for what does are a deliberate design decision.

## 2. Background & Problem

What the source does to an unchanged listing (from `listing-source-server.mjs`):

| Variation | Examples | Must be treated as |
|---|---|---|
| Noise fields | `renderedAt`, `requestId`, `viewerCount`, `cache.{hit,ageSeconds}`, `id` | ignored |
| Rotating promo | `promoBanner` cycles every request (incl. `null`) | ignored — it looks like content but is per-request noise |
| Key order | shuffled | irrelevant |
| Price formats | `$39/mo`, `$39 / month`, `USD 39 per month`, `$39.00/mo` | identical: `{amount 3900, USD, month}` |
| Free formats | `Free`, `Free forever`, `$0/mo` (even for EUR listings) | identical: `free` |
| Unknown currency | `CHF 39/mo` (no symbol → code + space) | `{3900, CHF, month}` |
| Periods | `/mo`, ` / month`, `per month`; `/yr`, ` / year`, `per year`; `/seat/mo`, ` / seat / month`, `per seat per month` | `month`, `year`, `seat_month` |
| Text formats | `  text `, double spaces, `&amp;`, a literal `&nbsp;` replacing one space, trailing `\n` | identical after canonicalization |
| Partial | one of the four fields missing / `""` / `null` (3%) | **not** a change |

What *is* meaningful to a PM: any change to the canonical title, tagline, price (amount, currency, period, free ↔ paid) or description, and a competitor disappearing or reappearing. Whitespace and entity encoding are not meaningful. Capitalization **is** meaningful (it is a copy change a PM would notice).

Comparing with the *previous poll* would be wrong: the previous poll may have failed, been a 404, or been partial. The comparison baseline is the last **complete** canonical state (`competitors.current_version_id`).

Retention: users must see **every** poll for 90 days, including unchanged and failed ones. In production that is ≈ 380k polls/day (6,000 competitors at the ≈ 22 min effective cycle of 4.5 rps) → ≈ 35M rows. Storing full listing text per poll would multiply storage for no benefit, which is why the content-addressed versions + narrow polls design is used ([ADR-006](../adrs/adr-006-history-storage-and-retention.md)).

## 3. Goals / Non-goals

**Goals**
- Zero false changes from noise, formatting and partial responses.
- Detect every real change to the four fields, with a precise field-level diff.
- Detect delisting and relisting as changes.
- Persist every poll, whatever its outcome, for ≥ `RETENTION_DAYS`.
- Serve the timeline efficiently, newest first, with pagination.
- Keep normalization and diffing as pure, exhaustively unit-tested functions.

**Non-goals**
- Semantic equivalence ("Track leads and deals" vs "Track deals and leads" counts as a change).
- Fuzzy or threshold-based diffing (e.g. ignoring a 1-character typo fix).
- Currency conversion between currencies.
- Storing raw response bodies long-term. A raw body MAY be logged at debug level only.

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a PM, I want to see every check of a competitor, including "no change" and "failed", so that I know how fresh and reliable the data is. |
| US-2 | As a PM, I want a change flagged only when the price, tagline, title or description really changed. |
| US-3 | As a PM, I want to see exactly which fields changed and their before/after values. |
| US-4 | As a PM, I want prices displayed consistently (`$29/mo`), whatever format the site used that time. |
| US-5 | As a PM, I want to know when a competitor disappeared and when it came back. |
| US-6 | As a PM, I want to scroll back 90 days of history without the page becoming slow. |

## 5. Functional Requirements

**Tiers** ([PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers)): all FRs are **P0** except — **P1:** FR-14 (availability-driven delist/relist), FR-27 (opaque cursor), FR-34 (all-four-missing classification), FR-35 (field-removal detection). **P2:** FR-24 (partition maintenance loop — the table itself is created partitioned in P0 with three months of partitions and a default partition), FR-25 (partition-drop retention and purge), FR-33 (`changedOnly` filter).

### 5.1 Normalization (pure)

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | The normalizer MUST take the parsed JSON object and output a `CanonicalListing` with only `title`, `tagline`, `price`, `description`. All other keys MUST be ignored, explicitly including `promoBanner`, `id`, `renderedAt`, `requestId`, `viewerCount`, `cache`. | MUST |
| FR-2 | Text canonicalization MUST, in order: (1) require a string, otherwise the field is *missing*; (2) HTML-unescape (`html.unescape`, covering `&amp;`, `&nbsp;`, numeric entities); (3) replace ` ` and other Unicode whitespace with a space, and remove zero-width characters (`​`, `‌`, `‍`, `﻿`); (4) collapse whitespace runs to one space; (5) trim. An empty result means *missing*. Case MUST be preserved. | MUST |
| FR-3 | Price parsing MUST produce `Price{kind: amount|free|unparsed, amount_minor: int|None, currency: str|None, period: str|None, display: str}`. | MUST |
| FR-4 | The parser MUST recognise: currency symbols `$`→USD, `€`→EUR, `£`→GBP; a 3-letter uppercase currency code **before or after** the amount (`USD 39`, `CHF 39`, `39 USD`); amounts with or without decimals (`39`, `39.00`, `39.5`) and with **thousands separators** — a comma followed by exactly three digits is a thousands separator (`1,299.00` → 129900, `12,000` → 1200000), while a comma followed by one or two digits at the end of the number is a decimal comma (`39,50` → 3950); optional whitespace between symbol/code and amount (`$ 39`); the period suffixes `/mo`, `/ month`, `per month`, `/yr`, `/ year`, `per year`, `/seat/mo`, `/ seat / month`, `per seat per month` (case-insensitive, flexible whitespace). A recognised amount with an **unknown period** (`$39/week`, `$39 per user`) MUST be `kind = unparsed` — it is never stored with a guessed or verbatim period. | MUST |
| FR-5 | `Free`, `Free forever` (case-insensitive) and any parsed amount equal to 0 MUST become `kind = free` with currency and period `None`. | MUST |
| FR-6 | Unrecognised price strings MUST become `kind = unparsed` with `display` = the text-canonicalized string. The parser MUST NOT raise for any input. | MUST |
| FR-7 | A price that is missing / `null` / `""` MUST be reported as a *missing* field, not as `unparsed`. A non-string price (e.g. an object `{amount, currency, period}`) SHOULD be accepted if it has that shape, otherwise *missing*. | MUST / SHOULD |
| FR-8 | `display` MUST be rendered canonically: `{symbol or "CODE "}{amount without trailing .00}{/mo|/yr|/seat/mo}` (e.g. `$29/mo`, `€8/seat/mo`, `CHF 39/mo`, `$19.50/mo`), or `Free`. | MUST |
| FR-9 | The normalizer MUST return the list of missing fields alongside the canonical values. | MUST |

### 5.2 Change detection (pure)

| ID | Requirement | Priority |
|---|---|---|
| FR-10 | Content equality MUST use `content_hash = sha256(canonical JSON)`. The canonical JSON **always contains all four keys**; a field that has never been observed (incomplete baseline) is `null`. The price is one of `{"kind":"amount","amount_minor":3900,"currency":"USD","period":"month"}`, `{"kind":"free"}` or `{"kind":"unparsed","display":"<canonicalized string>"}` (no other keys). Serialization: sorted keys, separators `(",", ":")`, UTF-8 (`ensure_ascii=False`), then SHA-256 hex. Integers only (minor units), never floats. | MUST |
| FR-11 | The comparison baseline MUST be the competitor's last known complete state (`current_version_id`), never simply the previous poll. | MUST |
| FR-12 | **Partial carry-forward:** if fields are missing and a baseline exists, the missing fields MUST be filled from the baseline. The merged listing is what gets compared and stored, and `missing_fields` is recorded. A partial poll whose present fields equal the baseline MUST be `change_kind = none`. **Incomplete baseline:** if the *first* successful observation is partial, it is still `baseline`; the missing fields are stored as `NULL` in `listing_versions`. A later response that only fills a `NULL` field **silently completes** the state: a new version is stored, `change_kind = none`, no summary job, and `last_change_at` is not touched. Only differences in fields that were previously known count as changes. Carry-forward stops for a field once it is reported as removed (FR-35). | MUST |
| FR-13 | If a partial poll's present fields differ from the baseline, it MUST be a `content` change limited to those fields. The merged state becomes the new `current_version_id`. | MUST |
| FR-14 | `change_kind` MUST be computed from the competitor's persisted **availability** (`never_seen` / `listed` / `delisted`, PRD-001 FR-18) — never from the displayed status, which `unreachable` can overwrite. Rules: (a) listing while `availability = never_seen` → `baseline`; (b) listing while `listed` → `none` if the merged hash equals the baseline (or only fills `NULL` fields), else `content`; (c) listing while `delisted` → `relisted` (with a field diff against the pre-delisting state if the content differs); (d) 404 while `listed` → `delisted`; (e) 404 while `delisted` → `none`; (f) 404 while `never_seen` → `unknown`; (g) `failed` → `unknown`, and availability is unchanged. Because availability survives a run of failures, `delisted → failed×N → listing` is `relisted` and `delisted → failed×N → 404` is `none`. | MUST |
| FR-15 | `changed` MUST be `true` exactly for `content`, `delisted` and `relisted`. | MUST |
| FR-16 | For `content` and `relisted`, `changed_fields` and the API `changes` array MUST list each differing field with `before` and `after` display values (price uses `display`). For `relisted`, the diff is against the last state **before** delisting. A `relisted` poll with an identical state has an empty `changes` array. | MUST |
| FR-17 | A price change from `month` to `year` or `seat_month` (with or without an amount change), currency changes, and free ↔ paid transitions MUST all be `content` changes on the `price` field. | MUST |
| FR-18 | Capitalization or punctuation changes in text fields MUST be `content` changes. Whitespace or entity-only changes MUST NOT. | MUST |

### 5.3 Persistence

| ID | Requirement | Priority |
|---|---|---|
| FR-19 | Every poll MUST insert exactly one `polls` row with `outcome`, `change_kind`, `changed`, `summary_status`, `prev_version_id` (the competitor's `current_version_id` **before** this poll — the source of `changes[].before`), `summary_attempts` (0 initially; updated by the summary worker, PRD-004) and the fields from PRD-002 FR-18. | MUST |
| FR-20 | For `ok` and `partial` outcomes, the (merged) canonical listing MUST be upserted into `listing_versions` keyed by `(competitor_id, content_hash)` and referenced by `polls.version_id`. `title`, `tagline`, `description`, `price_kind` and `price_display` are nullable — `NULL` only for fields never observed (incomplete baseline). | MUST |
| FR-21 | On `baseline`, `content`, `relisted` and a silent completion (FR-12), `competitors.current_version_id` MUST be updated. On `changed = true` (only), `competitors.last_change_at = fetched_at`. On a first successful observation, `first_seen_at` MUST be set. Availability MUST be updated per PRD-001 FR-18 in the same transaction. | MUST |
| FR-22 | The poll row, version upsert, competitor update and (when applicable) the `summary_jobs` row (PRD-004) MUST be committed in a single transaction. | MUST |
| FR-23 | The initial `summary_status` MUST be: `baseline` for baseline; `not_needed` for `none`; `poll_failed` for `failed`; `not_needed` for `not_found` while never seen or already delisted (the reason text explains it, PRD-004); `ready` with `summary_source = template` for `delisted` and for `relisted` with no content diff, and — with `SUMMARY_TEMPLATES_ENABLED=true` (default) — for `content` / `relisted` changes whose changed fields are a subset of `{price, title}` (PRD-004 FR-30); `pending` for every other `content` and `relisted` change with a diff (i.e. any change involving `tagline` or `description`). | MUST |
| FR-24 | `polls` MUST be range-partitioned by `fetched_at` per calendar month (UTC), with a **default partition** as a safety net. The initial migration creates the current month and the next three. The maintenance loop MUST ensure partitions exist for the current month and the next three months, **at startup and hourly**. If any rows are found in the default partition, maintenance MUST log at ERROR level (moving them is out of scope; PostgreSQL refuses to create an overlapping partition while such rows exist, so the operator must move them manually). | MUST |
| FR-25 | Retention MUST drop a whole partition when its **newest possible row** (its upper bound) is older than `now() − RETENTION_DAYS`. This guarantees ≥ `RETENTION_DAYS` of history; in practice data lives 90–120 days. The same job MUST: delete `summary_cache` rows older than `RETENTION_DAYS`; delete `listing_versions` no longer referenced by any poll or by `competitors.current_version_id`; and physically delete competitors whose `removed_at` is older than `RETENTION_DAYS` and that have no polls left (together with their versions). | MUST |
| FR-34 | A `200` response in which **none** of the four fields is usable MUST be classified `invalid_body` (retryable, PRD-002 FR-17) and, once attempts are exhausted, stored as `outcome = failed`, `error_kind = invalid_body` — whether or not a baseline exists (architecture §7.1). It is never `partial`. | MUST |
| FR-35 | **Field removal:** a field missing/empty/null in **`FIELD_REMOVAL_AFTER_POLLS` (default 3, min 2) consecutive non-failed observations** (`ok`/`partial`; `failed` and `not_found` polls neither count nor reset the streak) MUST be reported as removed. Per-field streaks are persisted in `competitors.missing_streaks` (jsonb). The 1st…(N−1)th absence is an ordinary partial (FR-12). On the Nth, the poll is a `content` change with `changes = [{field, before: <old display>, after: null}]`; the new version stores the field as `NULL`; carry-forward stops for it. A removed field that later reappears is a normal `content` change (`before: null`). Any observation in which the field is present resets its streak. Summary routing follows PRD-004 FR-30 (removal of `price`/`title` → template, of `tagline`/`description` → LLM). | MUST |

### 5.4 Snapshots API

| ID | Requirement | Priority |
|---|---|---|
| FR-26 | `GET /api/competitors/{id}/snapshots` MUST return `[Snapshot]` ordered by `(fetched_at, id)` descending. The response body stays a plain JSON array, as the brief's contract requires. | MUST |
| FR-27 | Query parameters: `limit` (default 100, max 500, min 1; out of range → `422 validation_error`) and `before` — an **opaque cursor** (URL-safe base64 of `(fetched_at, id)`), returning snapshots strictly older in `(fetched_at, id)` order, so rows with identical timestamps are neither skipped nor duplicated. When more rows exist, the response MUST carry the next cursor in the `X-Next-Cursor` header (absent on the last page). A malformed cursor → `422 validation_error`. The default `limit=100` is an additive deviation from the bare contract and MUST be stated in the README. | MUST |
| FR-28 | An id that was never added, was purged, **or is currently removed** → `404 not_found` (consistent with PRD-001 FR-12). A removed competitor's rows stay stored; after the id is re-added its full history is returned again. | MUST |
| FR-29 | For `ok` / `partial`, the four fields MUST be the canonical (merged) values from the referenced version. For `failed` and `not_found` they MUST be `null`. | MUST |
| FR-30 | `missingFields` MUST list fields that were absent in the raw response (and therefore carried forward). | MUST |
| FR-31 | `error` MUST be `{"kind": error_kind, "attempts": n, "httpStatus": n|null}` for `failed`, otherwise `null`. | MUST |
| FR-32 | The query MUST use the `(competitor_id, fetched_at DESC)` index and stay within the partitions needed (no full scan). | MUST |
| FR-33 | `changedOnly=true` SHOULD restrict the result to snapshots with `changed = true` (same ordering, same cursor semantics). At ~6–8k snapshots per competitor per 90 days this makes "find the last changes" practical. | SHOULD |

## 6. Acceptance Criteria

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** raw `{"title":"  Acme&nbsp;CRM \n", "tagline":"Simple  CRM", "price":"USD 39 per month", "description":"Leads &amp; deals", "promoBanner":"Sale", "requestId":"…"}`, **then** canonical = `{title:"Acme CRM", tagline:"Simple CRM", price:{amount,3900,USD,month,"$39/mo"}, description:"Leads & deals"}` and no missing fields. | FR-1, FR-2, FR-4, FR-8 |
| AC-2 | **Given** price strings `$39/mo`, `$39 / month`, `USD 39 per month`, `$39.00/mo`, **then** all four produce the same hash contribution. | FR-4, FR-10 |
| AC-3 | **Given** `Free`, `Free forever`, `$0/mo`, `EUR 0 per month`, **then** all are `kind=free`, display `Free`. | FR-5 |
| AC-4 | **Given** `€8/seat/mo`, `EUR 8 per seat per month`, `€8 / seat / month`, `€8.00/seat/mo`, **then** all are `{800, EUR, seat_month}`. | FR-4 |
| AC-5 | **Given** `£96 / year` and `GBP 96 per year`, **then** both are `{9600, GBP, year}`. **Given** `CHF 39/mo`, **then** `{3900, CHF, month}`, display `CHF 39/mo`. | FR-4, FR-8 |
| AC-6 | **Given** `Contact sales`, `¥3000/mo`, `39`, `""`, `null`, `{}`, **then** the first three are `unparsed` (display preserved, canonicalized), `""` and `null` are missing, `{}` is missing, and nothing raises. | FR-6, FR-7 |
| AC-6a | **Given** `$1,299.00/mo`, `USD 1,299 per month` and `1,299 USD/mo`, **then** all are `{129900, USD, month}`. **Given** `€39,50/mo`, **then** `{3950, EUR, month}`. **Given** `$ 39/mo`, **then** `{3900, USD, month}`. **Given** `$39/week` and `$39 per user`, **then** `kind = unparsed` with the canonicalized display. | FR-4 |
| AC-7 | **Given** a frozen source (`/control/configure {"versionIntervalSeconds": 0}`) with `noise` and `formatVariants` on, **when** a competitor is polled 20 times, **then** poll 1 is `baseline` and polls 2–20 are `none`, and `listing_versions` has 1 row for it. | FR-1–FR-10, FR-14 |
| AC-8 | **Given** a baseline and a partial response missing `description` with other fields equal (`/control/configure {"partialNext": 1}`), **then** `outcome=partial`, `missingFields=["description"]`, `changeKind=none`, the snapshot shows the carried-forward description, and no summary job is created. | FR-12, FR-23 |
| AC-9 | **Given** a baseline and a partial response with `tagline: null` **and** a different price, **then** `changeKind=content` with `changes=[{field:"price",…}]` only. | FR-13, FR-16 |
| AC-10 | **Given** a baseline, **when** the source advances to a version with a new price (`/control/advance`), **then** `changed=true`, `changeKind=content`, `changes=[{field:"price", before:"$39/mo", after:"$29/mo"}]` *(illustrative values)*, `summaryStatus=ready`, `summarySource=template`, and no `summary_jobs` row exists. **When** it advances to a version with a new tagline or description, **then** `summaryStatus=pending` and one `summary_jobs` row exists. | FR-14, FR-16, FR-22, FR-23 |
| AC-11 | **Given** a price change from `€10/seat/mo` to `€96/yr` *(illustrative)*, **then** a `content` change on `price`. **Given** `€0` ↔ paid, **then** a `content` change. | FR-17 |
| AC-12 | **Given** a tagline that differs only by case (`simple crm` → `Simple CRM`), **then** `content`. **Given** a difference only in double spaces or `&amp;`, **then** `none`. | FR-18 |
| AC-13 | **Given** an active competitor, **when** the source returns 404, **then** `outcome=not_found`, `changeKind=delisted`, `changed=true`, `summaryStatus=ready`, `summarySource=template`, and the competitor's `lastChangeAt` updates. A further 404 → `changeKind=none`, `changed=false`. | FR-14, FR-21, FR-23 |
| AC-14 | **Given** a delisted competitor, **when** it returns with the same content as before delisting, **then** `changeKind=relisted`, `changed=true`, `changes=[]`, templated summary. **When** it returns with a different price, **then** `relisted` with a price diff and a templated price summary (`ready`). **When** it returns with a different description, **then** `relisted` with a description diff and `summaryStatus=pending`. | FR-14, FR-16, FR-23 |
| AC-15 | **Given** a never-seen id, **when** polled with 404, **then** `outcome=not_found`, `changeKind=unknown`, `changed=false`, `summaryStatus=not_needed`, fields null. | FR-14, FR-23, FR-29 |
| AC-16 | **Given** exactly one tracked competitor (the source's `failNext` is global) and a failed poll (`failNext: 3`), **then** a snapshot with `outcome=failed`, fields null, `changeKind=unknown`, `summaryStatus=poll_failed`, `error={kind:"http_5xx", attempts:3, httpStatus:<the last 5xx status, e.g. 502>}`. The next successful poll compares against the pre-failure baseline (no spurious change). | FR-11, FR-23, FR-31 |
| AC-17 | **Given** 250 snapshots, **when** `GET …/snapshots`, **then** the 100 newest are returned in descending order and an `X-Next-Cursor` header is present. **When** `?before=<that cursor>&limit=200`, **then** the remaining 150 and no `X-Next-Cursor` header. `?limit=0`, `?limit=501` and `?before=garbage` → `422 validation_error`. | FR-26, FR-27 |
| AC-17a | **Given** 3 snapshots with an identical `fetched_at` straddling a page boundary (`limit=2`), **when** paging with the cursor, **then** every snapshot appears exactly once. | FR-27 |
| AC-17b | **Given** 250 snapshots of which 4 are `changed`, **when** `?changedOnly=true`, **then** exactly those 4 are returned, newest first. | FR-33 |
| AC-18 | **Given** an id that was never added, **then** snapshots → `404 not_found`. **Given** a removed competitor with history, **then** snapshots → `404 not_found`; **when** it is re-added, **then** the old history is returned again together with new polls. | FR-28 |
| AC-19 | **Given** the poll transaction fails after the insert (simulated), **then** no poll row, no version and no summary job are visible (atomicity). | FR-22 |
| AC-20 | **Given** a fake clock, `RETENTION_DAYS=90`, and partitions for every month from M−5 to M+1, **when** maintenance runs, **then** partitions up to M+3 exist, and every partition whose upper bound is older than `now − 90 days` is dropped while every partition containing any instant newer than `now − 90 days` is kept (so the oldest kept row is between 90 and ~120 days old). **Given** rows in the default partition, **then** an ERROR log line is emitted and nothing is dropped from it. | FR-24, FR-25 |
| AC-21 | **Given** an `EXPLAIN` of the snapshots query, **then** it uses the competitor/fetched_at index with partition pruning when `before` is supplied. | FR-32 |
| AC-22 | **Given** the first-ever successful response is partial (description missing), **then** `outcome=partial`, `changeKind=baseline`, `missingFields=["description"]`, `description` is `null` in the snapshot, and the stored version has `description = NULL`. **When** a later complete response only fills the previously missing field, **then** the state is completed silently: a new version, `changeKind=none`, `changed=false`, no summary job, and `lastChangeAt` unchanged. **When** the first-ever response lacks the price, **then** the same applies with `price_kind`/`price_display` `NULL`. | FR-10, FR-12, FR-14, FR-21 |
| AC-23 | **Given** a 200 response with all four fields missing/empty/null, **then** it is retried as `invalid_body`, and after exhausting attempts stored as `outcome=failed`, `error.kind="invalid_body"` — both with and without an existing baseline. | FR-34 |
| AC-24 | **Given** a `delisted` competitor, **when** 5 polls fail and then a listing arrives, **then** the snapshot is `changeKind=relisted` (availability-driven). **When** instead a 404 arrives after the failures, **then** `changeKind=none` and no second `delisted` change. | FR-14 |
| AC-25 | **Given** a `content` change, **then** `changes[].before` is computed from `polls.prev_version_id` (no scan of earlier polls), and remains correct after the related `summary_jobs` row is gone. | FR-16, FR-19 |
| AC-26 | **Given** a listed competitor with a known tagline, **when** 1 or 2 consecutive responses lack the tagline, **then** each is `outcome=partial`, `changed=false`, tagline carried forward, `missing_streaks.tagline` = 1, 2. | FR-12, FR-35 |
| AC-27 | **Given** the tagline is absent for the 3rd consecutive non-failed observation, **then** `changeKind=content`, `changes=[{field:"tagline", before:"<old>", after:null}]`, the stored version has `tagline = NULL`, and the next response without tagline is `none` (no repeated removal). | FR-35 |
| AC-28 | **Given** a removed tagline, **when** a response contains a tagline again, **then** `changeKind=content`, `changes=[{field:"tagline", before:null, after:"<new>"}]`, and the streak is reset. | FR-35 |
| AC-29 | **Given** absence, `failed` poll, `not_found` poll, absence, absence, **then** the 3rd absence (5th poll) is the removal — failed/404 polls neither counted nor reset the streak. **Given** absence, present, absence, absence, **then** no removal (the streak was reset). | FR-35 |

## 7. API / Data contracts

### `Snapshot` (architecture §10 — must match exactly)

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
  "summarySource": "template",     // llm | cache | template
  "summaryReason": null,           // human-readable explanation when summary is null
  "fallbackSummary": null,         // deterministic diff text when the LLM summary is failed | unusable | cap_reached (PRD-004 FR-31)
  "error": null                    // e.g. { "kind": "timeout", "attempts": 3, "httpStatus": null }
}
```

### Endpoint

`GET /api/competitors/{id}/snapshots?limit=100&before=<opaque cursor>&changedOnly=false` → `200 [Snapshot]` (+ `X-Next-Cursor` header when more rows exist) | `404 not_found` | `422 validation_error`.

### Canonical JSON for hashing

```json
{"description":"…","price":{"amount_minor":2900,"currency":"USD","kind":"amount","period":"month"},"tagline":"…","title":"…"}
{"description":null,"price":{"kind":"free"},"tagline":"…","title":"…"}
{"description":"…","price":{"display":"Contact sales","kind":"unparsed"},"tagline":"…","title":"…"}
```

All four keys always present (`null` for never-observed fields), sorted keys, separators `(",", ":")`, UTF-8, then SHA-256 hex.

### Storage

`listing_versions` (text and price columns nullable for incomplete baselines), `polls` (monthly partitions + default partition; new columns `prev_version_id`, `summary_attempts`) and `competitors.current_version_id` / `availability` as in architecture §6.

## 8. Edge Cases & Error Handling

| Case | Handling |
|---|---|
| All four fields missing on a 200 | `invalid_body`, retried, then `failed` with `error_kind=invalid_body` — with or without a baseline (FR-34). |
| A field the competitor really removed for good | The first two absences look like partial responses (carry-forward); the 3rd consecutive absence is reported as a removal (FR-35, decision). |
| The source randomly damages the same field 3 times in a row (very high `partialRate`) | Reported as a removal, then as "field returned" on the next complete response — the history self-corrects. Probability at the default 3 % rate ≈ 4·10⁻⁷ per poll. |
| A `failed` or `not_found` poll between two absences | Neither counts nor resets the streak (FR-35). |
| Field present but non-string (number, array) | Treated as missing (price: object shape allowed, FR-7). |
| Very long text (> 10k chars) | Stored as is. The UI truncates with "show more". |
| Unicode lookalikes / zero-width chars | Zero-width spaces are stripped as whitespace. Other characters are preserved. |
| Hash collision | Practically impossible (SHA-256). The unique constraint protects integrity. |
| Same content reappears after a change (A/B flip) | `content` change each time (it **is** a visible change). The summary is reused from cache (PRD-004). |
| Source returns a different `id` in the body | Ignored (noise field). Logged. |
| Clock skew between API and worker | Both use DB/UTC time. `fetchedAt` is set by the worker only. |
| Partition missing at insert time (maintenance delayed) | The default partition catches the rows; the insert never fails. Maintenance logs an ERROR while rows sit there; moving them is a manual operation (out of scope). Partitions are created three months ahead, so this needs a months-long maintenance outage. |
| Retention while the UI pages through old data | The page may end early. The UI shows "no older snapshots". |

## 9. Non-functional requirements

- `normalize/` and `diff/` are pure: no I/O, no clock, no randomness. 100% branch coverage target on the price parser.
- Snapshots endpoint **< 200 ms p95** locally for `limit=100` (the single target used in every PRD). Production design: index-only access per competitor, monthly partition pruning.
- Storage at production scale: ≈ 380k polls/day → ≈ 35M poll rows per 90 days at ~100 B/row plus index ≈ 5–9 GB. Versions are negligible.
- Types: `CanonicalListing`, `Price`, `ChangeKind`, `Outcome`, `SummaryStatus` are typed (`Literal`/`Enum`, frozen dataclasses or Pydantic models). mypy `--strict`.

## 10. Out of Scope

Semantic or fuzzy diffing, currency conversion, raw body archive, per-field ignore lists configurable by users, run-length compression of unchanged polls (considered in ADR-006, rejected for the MVP).

## 11. Dependencies

PRD-002 (classified responses), PRD-004 (summary jobs consume `content`/`relisted` changes), Alembic migration with partitioned `polls`.

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | What happens when the *first* successful observation is partial? | **Closed:** architecture §7.3 now defines the incomplete baseline and its silent completion; implemented by FR-12 and the firm AC-22. |
| OQ-2 | Which summary status for a never-seen `not_found` poll or a repeated 404 while delisted? | **Closed:** `not_needed`, with the canonical reason texts in PRD-004 §5.6 (architecture §5.5). |
| OQ-3 | Is the default `limit=100` a deviation from the brief's "returns [Snapshot…]"? | **Decided:** additive improvement; the body is still an array. Must be stated in the README (FR-27). |
| OQ-4 | Should whitespace inside prices (`$ 39`) be accepted? | **Decided:** yes (FR-4, AC-6a). |
| OQ-5 | Should a field missing in N consecutive polls be treated as removed? | **Resolved:** yes, after `FIELD_REMOVAL_AFTER_POLLS` = 3 consecutive non-failed observations (FR-35). |

## 13. Verification plan

- **Unit (table-driven):** ≥ 40 price-string cases (every format variant × currency × period, free variants, decimals, thousands separators, decimal comma, trailing currency code, unknown periods → `unparsed`, garbage); text canonicalization cases (entities, NBSP, literal `&nbsp;`, zero-width characters, double spaces, `\n`, case preservation); change classification for every rule (a)–(g) of FR-14, including the availability sequences of AC-24; partial carry-forward and incomplete-baseline completion (FR-12/FR-13); hashing stability (key order, explicit nulls, float vs int); cursor encode/decode round-trip.
- **Field removal (FR-35):** the live source damages a *random* field, so three consecutive absences of the same field cannot be forced there — AC-26…AC-29 are verified with unit tests on `detect_change` and a respx integration test (listing without `tagline` ×3, then with it).
- **Property-based (optional, hypothesis):** `canonicalize(format_variant(x)) == canonicalize(x)` for generated text.
- **Integration:** poll pipeline with respx sequences (complete → partial → advanced → 404 → 200) verifying rows, `current_version_id`, `last_change_at` and the transaction rollback (AC-19). Snapshots API pagination (AC-17/18). Maintenance partition creation and drop with a fake clock (AC-20).
- **Chaos (real source):** `partialNext` and `failNext` are global on the source, so their scenarios run with exactly one tracked competitor. `/control/configure {"versionIntervalSeconds":0}` + 20 polls → AC-7. `{"partialNext":5}` → AC-8. `/control/advance {"id":…}` → AC-10. Step through delisted versions → AC-13/14. Check that the mock LLM `/control/stats` `callCount` grows only on `content` changes.
- **E2E:** the timeline shows field diffs and `missingFields` markers.
