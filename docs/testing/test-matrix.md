# Test matrix

Every behaviour the brief and the PRDs require, with its edge cases and **where** it is verified:

- **U** — unit test (`backend/tests/unit`, pure, no I/O)
- **I** — integration test (`backend/tests/integration`, real PostgreSQL, respx-mocked source/LLM)
- **L** — live scenario against the running stack (`make live-test`, `scripts/live_test.py`; ids below)
- **E** — Playwright E2E through the real UI (`make e2e`, `tests/e2e/competitor-pulse.spec.ts`)
- **M** — manual check in the browser

Results of the latest live run: see the bottom of this file.

## 1. Tracking API (PRD-001)

| # | Case | Edge cases | Verified by |
|---|---|---|---|
| 1.1 | Add competitor | trimmed id; returns `pending`; 201 | I `test_add_list_get_remove_cycle` · L A-01 |
| 1.2 | Duplicate add | tracked id → 409 `already_tracked` | I · L A-02 |
| 1.3 | Invalid id | empty, whitespace-only, leading `-`/`.`, space, `/`, non-ASCII, 101 chars, `%`, `?`; 100 chars accepted | I · L A-03 |
| 1.4 | Malformed body | non-string id, missing id, array, string, invalid JSON → 422 `validation_error` envelope | I · L A-04 |
| 1.5 | Unknown id | GET / DELETE / snapshots → 404 `not_found` envelope | I · L A-05 |
| 1.6 | Wrong method | 405 still uses the error envelope | L A-06 |
| 1.7 | Remove | 204; gone from list; GET + snapshots 404; second DELETE 404; never polled again | I · L M-02 |
| 1.8 | Re-add removed | 201; history and last status restored | I `test_readd_restores_history_and_last_status` · L M-01 |
| 1.9 | Concurrent add of the same id | exactly one 201, the other 409 (row lock) | by design (row lock) |
| 1.10 | `changedInLast24h` | true only after a `changed` poll; not for silent baseline completion | I · L L-12 |

## 2. Normalization and change detection (PRD-003)

| # | Case | Edge cases | Verified by |
|---|---|---|---|
| 2.1 | Noise is not change | `promoBanner`, `renderedAt`, `requestId`, `viewerCount`, `cache`, `id`, key order | U `test_normalize_listing_drops_noise…` · L L-02 |
| 2.2 | Text canonicalization | `&amp;`, literal `&nbsp;`, U+00A0, zero-width, double spaces, trailing `\n`, case preserved | U `test_canonicalize_text_*` · L L-01 |
| 2.3 | Price formats | `$39/mo`, `$39 / month`, `USD 39 per month`, `$39.00/mo`, `/yr`, `/seat/mo`, `per seat per month`, `CHF 39/mo`, `39 USD/mo`, `$ 39`, `$1,299.00`, `€39,50`, upper case | U `test_parse_price_amount_formats` (24 cases) |
| 2.4 | Free variants | `Free`, `Free forever`, `$0/mo` for a EUR listing | U `test_parse_price_free_variants` |
| 2.5 | Unparseable price | unknown period `$39/week`, `per user`, text → `unparsed`, never raises | U `test_parse_price_unparsed_*` |
| 2.6 | Baseline | first listing → `baseline`, no summary | U · I · L L-01 |
| 2.7 | Partial listing | missing/empty/null field carried forward, `partial`, no change | U · I · L S-01 |
| 2.8 | Partial + real change | change limited to the present fields | U |
| 2.9 | Incomplete baseline | first observation partial → later fill is silent (no change, no 24h flag) | U |
| 2.10 | Field really removed | 1–2 absences no change, 3rd → `content` change `after: null`, reported once, reappearance → change | U `test_field_removed_after_three…` |
| 2.11 | Empty 200 | no usable field → `invalid_body`, retried, `failed` | U · I |
| 2.12 | Delisted | 404 after listed → `delisted` template; repeated 404 → `none` "Still not listed" | U · I · L L-09 |
| 2.13 | Relisted | same content → template, no diff; different content → diff vs pre-delisting state | U · I · L L-10 |
| 2.14 | Relisted after a failure streak | `delisted → failed ×6 → 200` → `relisted` (availability survives `unreachable`) | U `test_relisted_after_failures_is_detected` |
| 2.15 | Unknown id | `not_found`, reason text, back-off 1×, 2×, 4× … ≤ 6 h | U · I · L L-11 |
| 2.16 | Capitalization change | counts as a change | U |

## 3. Scheduler and source failures (PRD-002)

| # | Case | Edge cases | Verified by |
|---|---|---|---|
| 3.1 | Rate limit spacing | 4.5 rps, capacity 1, no bursts | U `test_bucket_spaces_requests…` |
| 3.2 | 429 handling | global pause for `Retry-After` (seconds or HTTP date); AIMD ×0.5 per 429 pause window, floor 0.2, +0.1/10 s; 429 is never an attempt or a failed poll | U · L S-06 |
| 3.3 | 5xx recovered | 2 × 5xx (incl. HTML 502) then 200 → `ok`, attempts 3 | U · L S-02 |
| 3.4 | 5xx exhausted | 3 attempts → `failed`, 5 failed polls → `unreachable`; next success clears it, no false change | I · L S-03 |
| 3.5 | Hang (60 s) | aborted at 15 s, retried | U (timeout) · L S-04 |
| 3.6 | Slow (8 s) | succeeds in one attempt | L S-05 |
| 3.7 | Source down | connection refused → `failed`/`network`, worker survives and recovers | U · L S-07 |
| 3.8 | Other 4xx | `failed`/`http_other`, not retried | U |
| 3.9 | Removed competitor | never claimed by the dispatcher | I · L M-02 |
| 3.10 | No double polls | in-flight set + lease; crash → re-polled after the lease | by design (lease + in-flight set) |
| 3.11 | Worker restart | leader lock re-acquired, polling continues | L O-01 |

## 4. LLM summaries (PRD-004)

| # | Case | Edge cases | Verified by |
|---|---|---|---|
| 4.1 | Routing | price/title only → template (no call); tagline/description → LLM; mixed → one LLM job | U · I · L L-03…L-08 |
| 4.2 | Templates | −26 %, +25 %, period change, became free, stopped being free, unparsed, rename, removed price/title, delist/relist | U `test_price_sentence` · L L-03, L-07, L-09, L-10 |
| 4.3 | Prompt | diff first (mock echoes 160 chars); delimiter escaping; untrusted text | U · L L-04 |
| 4.4 | Success | `ready`/`llm`, budget +1, cache written | I · L L-04 |
| 4.5 | Cache | repeated A→B transition costs no call | I · L L-06 |
| 4.6 | 5xx | pending "Retrying (attempt 2 of 3) after http_5xx" → `failed` + `fallbackSummary` | I · L M-03 |
| 4.7 | Timeout | slower than 20 s → retry reason "timeout" → recovers | I · L M-04 |
| 4.8 | Non-retryable | 401/403/invalid shape → `failed` after 1 attempt | I |
| 4.9 | Unusable | empty / truncated / too long → retried → `unusable` + fallback | U · I |
| 4.10 | Daily cap | at cap → `cap_reached`, deferred to next UTC midnight, never over the cap; `cap=0` disables | I |
| 4.11 | Budget accounting | attempts counted, `callsToday ≥ mock callCount` | I · L M-05 |
| 4.12 | Stuck jobs | expired `running` lease → re-queued by the reaper | I |
| 4.13 | Poll never lost | poll committed before the job; LLM down never affects polling | I · L M-03/M-04 |

## 5. Operations (PRD-006)

| # | Case | Verified by |
|---|---|---|
| 5.1 | `docker compose up` on a clean copy (no `.env`, no volumes) starts all 6 services healthy (≈ 11 s with cached images) | L (manual run, ADR-011) |
| 5.1a | A repeated `up` on a running stack returns in seconds; no service waits on a one-shot container | L (manual run: ≈ 3 s) |
| 5.1b | `api` and `worker` started at the same moment both migrate safely (advisory lock; the second is a no-op) | L (manual: `docker compose restart api worker`) |
| 5.2 | Migrations idempotent (`alembic upgrade head` inside the running api) | L O-03 |
| 5.3 | Invalid configuration aborts startup with the field name | U `test_settings_invalid_values_rejected` · L O-02 |
| 5.4 | Partitions created ahead; retention drops only partitions entirely older than 90 days | I `test_partitions_and_retention…` |
| 5.5 | `/api/stats` shows worker state from `worker_state` | I `test_heartbeat_feeds_stats` |
| 5.6 | UI proxy (`/api` through nginx) and SPA fallback | L A-08 |

## 6. Frontend (PRD-005)

| # | Case | Verified by |
|---|---|---|
| 6.1 | List: add form validation, 409 "Already tracked", status badges + tooltips, 24h highlight with text, remove with confirmation (dismiss keeps the row), empty state | E |
| 6.2 | Timeline: newest first, fields on every snapshot, "Not listed", diff, `Automatic`/`AI` tags, retry and failed reasons, fallback "Automatic", changes-only toggle, "Competitor not found", re-add restores history, 404 route | E |
| 6.3 | Auto-refresh (15 s) turns `pending` into `ready` without reload | E |
| 6.4 | Third-party text rendered as plain text (no `dangerouslySetInnerHTML`) | E · code review |

## Latest live run (`make live-test`, 2026-11-17) — 35/35 passed

Source noise and format variants ON; random failures OFF so each scenario injects its own (`failNext`, `timeoutNext`, `partialNext`, `rateLimitPerSecond`, mock `failNext`/`latencyMs`).

| ID | Scenario | Result | Detail | s |
| A-01 | add valid id → 201 pending, id trimmed | PASS | status=pending | 0 |
| A-02 | duplicate add → 409 already_tracked | PASS |  | 0 |
| A-03 | invalid ids → 422 invalid_id (boundaries) | PASS | 10 rejected, 100-char id accepted | 0 |
| A-04 | malformed bodies → 422 validation_error envelope | PASS |  | 0 |
| A-05 | unknown id: GET / DELETE / snapshots → 404 not_found | PASS |  | 0 |
| A-06 | wrong method → error envelope (405) | PASS |  | 0 |
| A-07 | snapshot query validation: limit 0/501, bad cursor → 422 | PASS |  | 0 |
| A-08 | UI proxy serves the API (nginx /api → api) | PASS |  | 0 |
| L-01 | first poll → baseline with canonical fields | PASS | 5 baselines; '&amp;' decoded, price canonical | 2 |
| L-02 | noise only (format variants, promoBanner, key order): 5 polls → no change, no LLM call | PASS | 10 polls, 0 changes | 10 |
| L-03 | price drop → template summary, no LLM call | PASS | Price dropped from $39/mo to $29/mo (−26%). | 2 |
| L-04 | tagline change → LLM summary, diff first in the prompt | PASS | callCount +1 | 3 |
| L-05 | description change → LLM summary | PASS |  | 2 |
| L-06 | A/B tagline flips: A→B (LLM), B→A (LLM), A→B again → cache, no call | PASS | ['llm', 'llm', 'cache'] | 6 |
| L-07 | description (LLM), then price +25% and period change month→year → templates | PASS | Price increased from €8/seat/mo to €10/seat/mo (+25%). / Pricing changed from €10/seat/mo to €96/yr. | 6 |
| L-08 | mixed change (tagline + description + became free) → one LLM job; diff has 3 fields | PASS |  | 2 |
| L-09 | delisted → template; still delisted → none 'Still not listed' | PASS |  | 4 |
| L-10 | relisted (same content) → template; then price +20% → template | PASS |  | 3 |
| L-11 | unknown id → not_found, reason, exponential back-off | PASS | next poll in 108s | 3 |
| L-12 | changedInLast24h + timeline pagination without gaps/dupes + changedOnly | PASS | 10 snapshots paged by 3, 3 changes | 0 |
| S-01 | partial listing → outcome partial, carried forward, no change | PASS | missing price, carried forward | 2 |
| S-02 | 2 × 5xx then success → one ok poll with attempts=3 | PASS | recovered on attempt 3 | 8 |
| S-03 | 5 failed polls → unreachable; recovery → active, no false change | PASS |  | 41 |
| S-04 | hanging request (60 s) → aborted at ~15 s, retried, poll ok | PASS | 19s, attempts=2 | 20 |
| S-05 | slow responses (8 s) succeed without timeouts | PASS | 9s, 1 attempt | 9 |
| S-06 | source at 1 rps: 429s → global pause + AIMD, never a failed poll | PASS | 429s: 3, currentRps=0.86, 26 polls, 0 failed | 46 |
| M-01 | re-add removed competitor → 201, history and last status restored | PASS | 10 snapshots back | 0 |
| M-02 | removed competitor: GET and snapshots → 404, not polled | PASS |  | 4 |
| M-03 | LLM 500s → pending 'Retrying…' → failed + fallbackSummary, change visible | PASS | failed after 3 attempts, fallback shown | 9 |
| M-04 | LLM slower than its 20 s timeout → retry reason 'timeout', then recovers | PASS | ready after timeout retry (llm) | 23 |
| M-05 | stats: llm.callsToday ≥ mock callCount (attempts are counted) | PASS | ours=11 (incl. failed attempts) | 0 |
| S-07 | source down (container stopped) → failed/network, worker survives, recovers | PASS | error.kind=network | 20 |
| O-01 | worker restart → leader lock re-acquired, polling continues | PASS |  | 3 |
| O-02 | invalid configuration → worker refuses to start with a clear error | PASS | exit code != 0, field named | 1 |
| O-03 | migrations are idempotent (alembic upgrade head twice) | PASS |  | 1 |

Automated suite at the same commit: 216 backend tests (unit + integration), mypy `--strict`, ruff, eslint, tsc — all green.

## Playwright E2E (`make e2e`) — 20/20 passed, 3 consecutive runs (≈ 2.3 min each)

| Journey | Covers |
|---|---|
| add form validates ids and reports duplicates | 1.1, 1.2, 1.3, 6.1 |
| a new competitor gets its first snapshot with the listing fields | 2.2, 2.6, 6.2 |
| a price change shows the diff and an automatic summary | 1.10, 4.1, 4.2, 6.2 |
| a tagline change is summarized by the LLM | 4.1, 4.3, 4.4 |
| when the LLM fails the user sees why, plus an automatic fallback | 4.6, 4.13, 6.2 |
| 'Show changes only' hides unchanged snapshots | 2.1, 6.2 |
| remove asks for confirmation; re-adding restores the history | 1.7, 1.8, 6.1, 6.2 |
| an id the source does not know is tracked as 'Not found' | 2.15, 6.1 |
| unknown routes show a not-found page | 6.2 |
| a partial response keeps the last known value and says so | 2.7, 6.2 |
| a failed check is shown with its reason | 3.4, 6.2 |
| five failed polls make a competitor unreachable; one success recovers it | 3.4, 6.1 |
| delisting and relisting are shown with automatic summaries | 2.12, 2.13, 4.2 |
| a repeated A/B tagline flip is served from the cache (`AI · cached`, 2 LLM calls for 3 flips) | 4.5 |
| an exhausted daily AI budget is explained and nothing calls the LLM | 4.10, 4.13 |
| a pending summary turns into the AI summary without reloading (15 s auto-refresh) | 6.3 |
| 'Load older' pages through a long history without gaps (131 snapshots, 2 pages) | 1.x pagination, 6.2 |
| when the API is down the list shows an error and recovers on Retry (network mock) | 6.1 |
| third-party listing text is rendered as text, never as HTML (XSS payload via network mock) | 6.4 |
| a failed removal is reported and the competitor stays (network mock) | 6.1 |
