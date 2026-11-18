# ADR-003: Normalization and meaningful-change detection

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer

## Context

The LLM should be called only when a listing changes in a way that matters to a product manager — and most differences in the raw response do not. Deciding what counts as a change is the core design question. The source also behaves like a real third-party website, not like a clean API ([brief](../brief.md)).

Reading the bundled `listing-source-server.mjs` (the *behaviour*, not its fixtures) shows exactly which differences are noise. Every one of them would produce a false "change" — and therefore a wasted LLM call out of a budget of 2,000/day — if the raw response were compared naively:

| # | Source behaviour | Example | Frequency |
|---|---|---|---|
| N1 | **Volatile noise fields** added to every response: `renderedAt` (ISO now), `requestId` (UUID), `viewerCount` (random), `cache: {hit, ageSeconds}` (random) | `"requestId": "6f1c…"` | Every request (when `noise=true`) |
| N2 | **`promoBanner` rotates per request**: `PROMO_BANNERS[stats.requests % 5]`, one of which is `null` | `"Spring sale: 20% off annual plans"` → `"New: integrations marketplace"` | Every request. It *looks* like marketing content, which makes it the most dangerous noise field. |
| N3 | **Key order shuffled** (`shuffleKeys`) | `{"price":…, "title":…}` vs `{"title":…, "price":…}` | Every request |
| N4 | `id` echoed in the body | `"id": "acme-crm"` | Every request |
| N5 | **Price rendered in 4 formats** for the same value | `$39/mo` · `$39 / month` · `USD 39 per month` · `$39.00/mo` | Random per request (`formatVariants=true`) |
| N6 | **Free price in 3 forms, with a hard-coded `$`** regardless of currency | `Free` · `Free forever` · `$0/mo` (even for a EUR listing) | Random per request |
| N7 | Unknown currencies rendered as `CODE ` prefix | `CHF 39/mo` | Depends on data |
| N8 | Periods in several spellings | `/mo`, ` / month`, `per month`; `/yr`, ` / year`, `per year`; `/seat/mo`, ` / seat / month`, `per seat per month` | Random |
| N9 | **Text whitespace noise**: leading/trailing spaces, random double spaces, trailing `\n` | `"  Simple CRM for small teams "` | Random per request |
| N10 | **HTML entities**: `&` → `&amp;`; the *first* space → the literal string `&nbsp;` | `Track leads &amp; deals`, `Simple&nbsp;CRM…` | Random per request |
| N11 | **Partial responses**: one of the four listing fields is *missing*, `""` or `null` | `"price": null` | 3 % of responses (`partialRate`), or forced via `partialNext` |

And the differences that **do** matter:

| # | Real change | PM relevance |
|---|---|---|
| R1 | Price amount changes (`$39/mo` → `$29/mo`) | High — pricing strategy |
| R2 | Price period/model changes (`€10/seat/mo` → `€96/yr`) | High — packaging change, even if the "number" looks comparable |
| R3 | Move to/from a free plan | High |
| R4 | Tagline / title / description copy changes | Medium–high — positioning, new features ("Now with AI follow-up reminders") |
| R5 | Competitor disappears (404) or reappears | High — handled with competitor status, see [ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md) |
| R6 | A tagline flipping back and forth (A/B test) | Real but repetitive — must be detected each time, but should not cost an LLM call each time ([ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) summary cache) |

The source can be pointed at **different data and settings**, so rules must be derived from the *behaviour classes* above, never from specific strings.

## Decision Drivers

- **Must** produce zero false-positive changes from N1–N11 (each false positive burns LLM budget and erodes user trust).
- **Must** detect R1–R4 reliably, including period/model changes and changes in currencies we haven't seen.
- **Must** never lose a poll result and never crash on an unexpected format (the parser must be total).
- **Must** not treat a partial response as "the description was deleted".
- **Should** be pure and deterministic → exhaustively unit-testable, explainable to a reviewer.
- **Should** compute a structured field diff, usable both as LLM input and as the UI fallback when no summary is available.
- **Should** keep LLM usage to genuinely changed listings only.

## Considered Options

### Option 1: Compare the raw JSON (or its hash)

- **Pros:** Trivial.
- **Cons:** Every poll differs (N1–N4) → 100 % false positives; burns the whole daily LLM budget in minutes. Rejected outright.

### Option 2: Deep-equal on the four listing fields, values as received

- **Pros:** Removes N1–N4.
- **Cons:** Still flags N5–N10 (format variants change on most requests) and N11 (partial → "field removed"). Practically every poll would be a change.

### Option 3: Let the LLM decide whether the change matters

- **Pros:** Handles arbitrary phrasing; "semantic" comparison.
- **Cons:** Requires an LLM call **per poll** (≈ 380k/day at the 4.5 rps ceiling vs a 2,000/day cap — off by more than two orders of magnitude); non-deterministic; untestable; the mock LLM only echoes input and cannot answer the question at all. Rejected.

### Option 4: Allow-list + deterministic canonicalization + compare against last known complete state (chosen)

- **Pros:** Deterministic, cheap, testable; directly targets each documented noise class; structured diff falls out naturally; partial handling is explicit.
- **Cons:** Rules must be maintained if the source invents a new format; a genuinely new formatting variant could produce a false change until a rule is added (mitigated by the `unparsed` price fallback and monitoring of change rate).

### Option 5: Option 4 + "confirmation" (debounce): only accept a change after it is seen in N consecutive polls

- **Pros:** Filters one-off glitches, including unknown future noise.
- **Cons:** Delays every real change by one interval (15–22 min in production); complicates the state machine (a "candidate" state per competitor); with Option 4 in place the known glitches are already filtered. A/B flips (R6) would still be confirmed each time. Kept as a **documented production lever**, not implemented.

### Option 6: Fuzzy text similarity threshold (e.g. Levenshtein ratio > 0.98 ⇒ "same")

- **Pros:** Tolerates small unknown noise.
- **Cons:** Hides real small changes that matter (`$29` → `$39` is a one-character edit; "Free for teams under 10" is a short addition); thresholds are arbitrary and hard to justify; not needed once whitespace/entities are canonicalized. Rejected.

## Decision

We will detect meaningful change with a **pure, deterministic pipeline** in `app/normalize` and `app/diff`:

1. **Allow-list** exactly four listing fields — `title`, `tagline`, `price`, `description`. Every other key (`id`, `renderedAt`, `requestId`, `viewerCount`, `cache`, `promoBanner`, and anything the source adds in the future) is discarded. `promoBanner` is *explicitly* documented as not meaningful.
2. **Canonicalize text** (title, tagline, description):
   1. `html.unescape` (handles `&amp;`, `&nbsp;`, numeric entities);
   2. replace NBSP ` ` (produced by unescaping `&nbsp;`) and other Unicode whitespace with a regular space;
   3. strip zero-width characters (`​`, `‌`, `‍`, `﻿`);
   4. collapse every run of whitespace (including `\n`) to one space;
   5. trim.
   Case and punctuation are **preserved** — a capitalization or wording change is a real copy change.
3. **Parse price** into a canonical value object `Price(kind, amount_minor, currency, period)`:
   - `kind=free` for `Free`, `Free forever`, or any amount equal to `0` — currency and period are ignored for free prices (the source prints `$0/mo` even for EUR listings);
   - symbol formats (`$`, `€`, `£`) and ISO-code formats map to an ISO currency; the code may come **before** (`USD 39 per month`, `CHF 39/mo`) or **after** the amount (`39 USD/mo`); whitespace between tokens is tolerated (`$ 39`);
   - amounts parsed with `Decimal`, stored as integer **minor units** (`39`, `39.00` → `3900`); a decimal part has 1–2 digits; a comma followed by exactly three digits is a **thousands separator** (`1,299.00` → `129900`);
   - periods mapped to `month`, `year`, `seat_month` from all known spellings; an amount with **no** period at all means `month`;
   - anything else — including an **unknown period word** such as `$39/week` — → `kind=unparsed` with the **normalized raw string** as identity (`{"kind":"unparsed","display":…}`). **The parser never raises.**
   - A canonical `price_display` string is rendered from the value object (e.g. `$29/mo`, `€8/seat/mo`, `Free`) so the UI and the LLM always see one stable format.
4. **Missing, empty-string or `null` fields** are reported as *missing* — never as an empty value. A `200` in which **none** of the four fields is usable is not normalized at all: the poll executor classifies it as `invalid_body` (retryable, finally `failed`), whether or not a baseline exists (`architecture.md` §7.1).
5. **Compare against the competitor's last known complete state** (`competitors.current_version_id`), not against the previous poll (which may have failed, been a 404, or been partial).
6. **Partial responses carry forward:** missing fields are filled from the last known state; the merged state is what gets compared and stored; `missing_fields` is recorded on the poll. A partial response *alone* never creates a change. If a field that **is** present differs, it is a normal `content` change limited to the present fields.
7. **Identity by hash:** `content_hash = sha256(canonical_json)` (hex). `canonical_json` always contains all four keys; a field never observed is `null`; the price is the canonical object (`{"kind":"amount","amount_minor":3900,"currency":"USD","period":"month"}`, `{"kind":"free"}` or `{"kind":"unparsed","display":"…"}`), never the display string; keys sorted, separators `(",", ":")`, UTF-8. Equal hash ⇒ `change_kind=none`.
8. **Field diff:** for a change, compute `changes = [FieldChange(field, before_display, after_display)]` for the fields whose canonical values differ. This list feeds the LLM prompt *and* the UI fallback.
9. **First observation** of a competitor is `change_kind=baseline`, `changed=false` (nothing to compare).
10. Listed/unlisted transitions (`delisted`, `relisted`) are decided from the competitor's persisted **`availability`** (`never_seen | listed | delisted`), passed into the pure `diff/` module as an input — **never** from the displayed `status`, which the `unreachable` overlay can hide ([ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md), `architecture.md` §5.4).
11. The compared state is stored on the poll as `prev_version_id`, so `changes[].before` can be rendered later without searching earlier polls.
12. **Genuine field removal:** a field missing/empty/null in **`FIELD_REMOVAL_AFTER_POLLS` (default 3, min 2) consecutive non-failed observations** (`ok`/`partial`; `failed` and `not_found` polls neither count nor reset) is treated as really removed. Per-field streaks are persisted in `competitors.missing_streaks` (jsonb, e.g. `{"tagline": 2}`) and passed into `detect_change` as input, keeping `diff/` pure. Absences 1 and 2 are ordinary partials (carry-forward, no change). On the 3rd the result is a `content` change with `FieldChange(field, before=<old display>, after=None)`; the new version stores the field as `NULL` and carry-forward stops for it. A field that later comes back is a normal `content` change (`None → value`). Any observation in which the field is present resets its streak. Removal of `tagline`/`description` is summarized by the LLM; removal of `price`/`title` is templated ([ADR-005](adr-005-llm-outbox-budget-and-failure-states.md)).

## Rationale

- Each noise class N1–N11 maps to one explicit rule, so a reviewer can trace "why didn't this trigger a change?" to a line of code and a test case.
- Comparing to the **last known complete state** makes the system robust to failed/partial polls in between: `ok(A) → failed → partial(A minus price) → ok(A)` produces **no** change, as it should.
- Hashing the canonical object (not the display string) means a later improvement to display formatting doesn't create a wave of fake changes.
- Determinism keeps the LLM out of the decision path entirely; the LLM only *describes* a change we have already proven exists — which is also what makes the 2,000/day cap feasible ([ADR-008](adr-008-production-capacity-tradeoffs.md)).

## Consequences

### Positive

- Zero false positives from the documented noise classes; LLM budget spent only on real changes.
- Structured diffs available for every change, even when the LLM is down or the cap is reached.
- Pure modules → fast, exhaustive table-driven tests (dozens of cases run in milliseconds).

### Negative

- A previously unseen format variant could create one false `content` change until a rule is added. (Two consecutive variants of the *same* unseen format would not — only the first transition into it.)
- Case-sensitive text comparison means a pure capitalization edit is a "change" — accepted, since copy edits are what PMs want to see.
- A genuine field removal is reported with a delay of `FIELD_REMOVAL_AFTER_POLLS − 1` intervals (≈ 2 intervals by default), because the first absences are indistinguishable from the source's random partial responses.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| New price format in other source data (e.g. a new currency, `per user per month`) | Total parser with `unparsed` fallback compared by normalized string; table-driven tests include unknown currencies/periods; `kind=unparsed` is logged at WARN so it is visible. |
| The source runs with a very high `partialRate` (e.g. 0.5) so the same field is randomly missing 3 times in a row | Probability per poll ≈ (rate/4)³ — negligible at the default 0.03 (~4·10⁻⁷); at 0.5 still ≈ 0.2 %. The "removal" is then followed by a normal "field returned" change on the next complete response, so the history self-corrects. `FIELD_REMOVAL_AFTER_POLLS` can be raised. |
| Thousands separators vs decimal commas (`1,299` vs `39,5`) | A comma followed by **exactly three** digits is a thousands separator; a comma followed by 1–2 digits is treated as a decimal separator; anything ambiguous falls back to `unparsed` (compared by string, so at worst one extra change, never a crash). |
| Source starts emitting a new volatile field | Allow-list ignores it by construction. |
| Entity decoding changes text that legitimately contains `&amp;` | Accepted: real listings render `&` and the source encodes it; decoding to `&` is the correct canonical form. |
| Floating-point errors in prices | `Decimal` + integer minor units; never `float`. |

## Implementation Notes

```
app/normalize/
  text.py      canonical_text(value: object) -> str | None   # None == missing
  price.py     parse_price(value: object) -> Price | None     # total; None == missing
  listing.py   normalize(raw: Mapping[str, object]) -> ObservedListing
               # ObservedListing(fields: dict[Field, str | Price], missing: frozenset[Field])
app/diff/
  detect.py    detect_change(availability: Availability,
                             previous: CanonicalListing | None,
                             observed: ObservedListing | NotFound | Failed) -> ChangeResult
               # ChangeResult(kind: ChangeKind, merged: CanonicalListing,
               #              changes: tuple[FieldChange, ...], missing: frozenset[Field])
  hashing.py   content_hash(listing: CanonicalListing) -> str
```

Price grammar (sketch, case-insensitive, after text canonicalization):

```
AMT       := \d{1,3}(?:,\d{3})+(?:\.\d{1,2})?      # 1,299 / 1,299.00   (thousands separators)
           | \d+(?:[.,]\d{1,2})?                    # 39 / 39.00 / 39,5
FREE      := ^free( forever)?$
SYMBOL    := ^(?P<sym>[$€£])\s*(?P<amt>AMT)\s*(?P<per>.*)$
CODE_PRE  := ^(?P<cur>[A-Z]{3})\s*(?P<amt>AMT)\s*(?P<per>.*)$
CODE_POST := ^(?P<amt>AMT)\s*(?P<cur>[A-Z]{3})\s*(?P<per>.*)$
PERIOD    := "/mo" | "/ month" | "per month"                          -> month
           | "/yr" | "/ year"  | "per year"                           -> year
           | "/seat/mo" | "/ seat / month" | "per seat per month"     -> seat_month
           | ""  (no period at all)                                   -> month
           | other                                                    -> whole price UNPARSED
amount == 0                                                          -> FREE
no match                                                             -> UNPARSED(normalized string)
```

Decision table for `detect_change` (previous = last known complete state):

| previous | observed | result |
|---|---|---|
| none | complete | `baseline`, merged = observed |
| none | partial | `baseline` with `missing_fields`; merged keeps missing fields `NULL` (all `price_*` columns `NULL` if price is missing); a later poll that only fills them is a **silent completion** (`none`, no summary, `last_change_at` untouched) |
| X | complete, hash == X | `none` |
| X | complete, hash != X | `content`, diff of differing fields |
| X | partial, present fields equal X | `none`, `missing_fields` recorded |
| X | partial, a present field differs | `content` on present fields only; missing carried forward |
| X | field F missing for the `FIELD_REMOVAL_AFTER_POLLS`-th consecutive non-failed observation | `content` with `FieldChange(F, before=X.F, after=None)`; merged stores F as `NULL`; carry-forward for F stops |
| X with F = `NULL` (removed) | F present again | `content` with `FieldChange(F, before=None, after=value)` |

> Note on the second row: a competitor whose *first* observation is partial has no value to carry forward. We store the version with the missing field marked, and the first complete observation that only *adds* the missing field is treated as completing the baseline, not as a change.

## Verification

- **Unit tests** (`tests/unit/test_price.py`, `test_text.py`, `test_detect.py`): every N-class has at least one case; all four price variants of the same value parse to identical `Price`; `Free`/`Free forever`/`$0/mo` (EUR listing) are equal; `CHF 39/mo` and `USD 39 per month` parse; unknown strings return `unparsed` and never raise; the partial decision table above is covered row by row.
- **Integration (live source):** run the full stack with defaults (`noise=true`, `formatVariants=true`) and `versionIntervalSeconds=0` (versions frozen) for 10+ minutes:
  ```bash
  curl -X POST localhost:4002/control/configure -d '{"versionIntervalSeconds": 0}'
  curl localhost:4001/control/stats      # callCount must stay 0 after baselines
  ```
  Expected: every competitor has exactly one `baseline` and then only `none` snapshots; mock LLM `callCount` does not grow.
- **Partial handling:** `curl -X POST localhost:4002/control/configure -d '{"partialNext": 10}'` → snapshots show `outcome=partial`, `missingFields` populated, `changed=false`, no LLM calls.
- **Real change:** `curl -X POST localhost:4002/control/advance -d '{"id":"<id>"}'` on a competitor whose next version differs → exactly one `content` snapshot with the correct `changes` list.
- **Field removal:** the live source damages a *random* field, so three consecutive absences of the same field cannot be forced there. Verified with unit tests on `detect_change` (streaks 1, 2 → no change; 3 → removal; return → change; a `failed`/`not_found` poll in between neither counts nor resets) and an integration test with respx returning the listing without `tagline` three times, then with it.

## Related Decisions

- [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) — consumes `ChangeResult` and `changes`.
- [ADR-006](adr-006-history-storage-and-retention.md) — `listing_versions` deduplicated by `content_hash`.
- [ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md) — delisted/relisted transitions.
- [ADR-008](adr-008-production-capacity-tradeoffs.md) — why false positives are unaffordable.

## References

- `files/listing-source/listing-source-server.mjs` — `renderListing`, `formatPrice`, `formatText`, `damageListing`, `shuffleKeys`.
- `files/listing-source/README.md` — `noise`, `formatVariants`, `partialRate`, `partialNext` settings.
- Python `html.unescape`: <https://docs.python.org/3/library/html.html#html.unescape>

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Price grammar:** unknown period words now make the whole price `unparsed` (previously kept verbatim as a period — contradicted `architecture.md` §7.2); thousands separators (`1,299.00`), trailing ISO codes (`39 USD/mo`) and whitespace between tokens are accepted.
- **Canonical JSON:** exact serialization specified, including `null` for never-observed fields and the `unparsed` object shape.
- **Empty 200:** a response with none of the four fields usable is `invalid_body`, never `partial`.
- **Delist/relist input:** decided from persisted `availability`, not from `status`; `prev_version_id` stored on the poll.
- **Text:** zero-width characters stripped. **Genuine field removal** left as a documented limitation pending Decision.

## Revision 1.3 (2026-11-17)

Decision (changed from "known limitation"): a field absent in `FIELD_REMOVAL_AFTER_POLLS` (default 3) consecutive non-failed observations is reported as removed (Decision 12, decision-table rows, verification). Per-field streaks are persisted in `competitors.missing_streaks`. The former risk "field genuinely removed stays missing forever" is replaced by the high-`partialRate` risk.
