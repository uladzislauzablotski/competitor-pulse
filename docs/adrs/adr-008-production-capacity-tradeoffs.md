# ADR-008: Production capacity trade-offs (rate limit, LLM cap, retention)

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer (recommendation to product/finance owners)

## Context

The product brief's production context — the system runs locally but is designed for:

| # | Requirement | Value |
|---|---|---|
| P1 | Tracked competitors | **6,000** |
| P2 | Poll interval per competitor | **15 minutes** |
| P3 | Source rate limit (global) | **≤ 5 requests/second** |
| P4 | LLM budget (global, set by Finance) | **2,000 calls/day** |
| P5 | Visible history incl. unchanged and failed polls | **≥ 90 days** |

And then: *"These numbers do not all fit together. Tell us what you would do about that."* This ADR does the arithmetic, states what does not fit, and records what we built versus what we recommend.

## The arithmetic

### 1. Polling demand vs the rate limit (P1 × P2 vs P3)

```
demand   = 6,000 competitors / 900 s                = 6.67 requests/s
supply   = 5 requests/s (hard), 4.5 configured        (10 % headroom for jitter, clock drift, other clients)

shortfall at 5.0 rps: 6.67 / 5.0 = 1.33×   → 25 % of demand cannot be served
shortfall at 4.5 rps: 6.67 / 4.5 = 1.48×   → 32 % of demand cannot be served
```

Effective full cycle if everyone is polled round-robin:

| Rate used | Cycle for 6,000 | Equivalent interval |
|---|---|---|
| 5.0 rps (no headroom, no retries) | 1,200 s | **20.0 min** |
| 4.5 rps (configured) | 1,333 s | **≈ 22 min** |
| 4.5 rps incl. ~4–5 % retry overhead (3 % 5xx + 1 % hangs, up to 2 retries) | ~1,395 s | **≈ 23 min** |

Maximum competitors that *can* be polled every 15 min at 4.5 rps: 4.5 × 900 = **4,050**.

### 2. LLM demand vs the LLM budget (P4)

```
requests/day at 4.5 rps      = 4.5 × 86,400               ≈ 389,000
polls/day at ≈22 min cycle   ≈ 389,000 − ~2–3 % retries   ≈ 380,000
polls/day at 15 min target   = 6,000 × 96                 = 576,000   (not achievable)
LLM budget                   = 2,000 calls/day

budget / polls               ≈ 0.35 % – 0.53 % of polls may trigger an LLM call
budget / competitors         = 0.33 calls per competitor per day
                             ≈ one summary per competitor every 3 days
```

The real driver is not polls but **meaningful changes**. If, on average, each competitor changes once per day, demand is 6,000 summaries/day — **3× the budget**. The budget only works if (a) false changes are ~zero and (b) a large share of changes need no LLM call.

### 3. Storage for 90 days (P5)

```
rows over 90 d  = 380,000 × 90 ≈ 35 M   (≈22 min)    …   576,000 × 90 ≈ 52 M   (15 min, not achievable)
≈ 180 B per poll incl. indexes (narrow poll row, text deduplicated — ADR-006)
storage         ≈ 6.3 GB at the real cycle (the "5–9 GB" range used elsewhere) … 9.4 GB at the theoretical 15-min target
```

Storage **fits** comfortably with the right model ([ADR-006](adr-006-history-storage-and-retention.md)); with a naive "full snapshot per poll" it would be ~20–30 GB — still possible but wasteful. P5 is not the conflict; P2 vs P3 and P1 vs P4 are.

## Decision Drivers

- **Must** never violate the hard limits: 5 rps (source) and 2,000 calls/day (Finance).
- **Must** degrade *gracefully and fairly* rather than fail or starve some competitors.
- **Must** keep every poll result even when summaries cannot be afforded.
- **Should** give the business clear, quantified options instead of silently shipping something that "mostly" meets P2.
- **Should** keep the v1 implementation simple, with levers that can be switched on later.

## Considered Options

### For the rate-limit conflict (P2 vs P3)

#### R1: Ignore the limit / burst above it
- **Cons:** Violates an explicit external constraint; `429`s with a capacity-1 bucket make it self-defeating anyway. Rejected.

#### R2: Poll a subset (≤ 4,050) every 15 min, drop the rest
- **Pros:** Meets P2 for those who are polled.
- **Cons:** Silently abandons ~1,950 competitors — a product decision engineering must not make alone. Rejected as a default.

#### R3: Uniform stretching — everyone polled every ≈ 22 min (chosen as v1 behaviour)
- **Pros:** Fair; zero configuration; falls out of the `next_poll_at` design ([ADR-004](adr-004-scheduler-and-rate-limiting.md)); freshness is visible (`lastPolledAt`).
- **Cons:** Misses P2 for everyone by ~7 minutes.

#### R4: Tiered / adaptive polling (recommended for production)
- Competitors get an interval from their observed **change frequency** (and optionally a PM-assigned priority): e.g. **hot** (changed in the last 7 days) every 15 min, **warm** every 30 min, **cold** (no change in 30 days) every 60 min.
- Example budget: 2,000 hot @ 15 min = 2.22 rps; 4,000 warm/cold @ 30 min = 2.22 rps → **4.44 rps total**, under the 4.5 rps budget, with the competitors most likely to change meeting P2.
- **Pros:** Spends requests where change probability is highest; meets P2 for what matters.
- **Cons:** A cold competitor's change is detected up to 60 min late; tier assignment logic and tuning.

#### R5: Negotiate a higher limit / alternative source (business option)
- 6.67 rps + retries + headroom ⇒ ask for **8 rps**. Or obtain a change feed/webhook (ETag/If-None-Match, `Last-Modified`) — conditional requests would not reduce request count against a per-request limit, but a feed would remove polling entirely.

### For the LLM conflict (P1 vs P4)

| Lever | Effect | Status |
|---|---|---|
| L1 Noise-proof change detection ([ADR-003](adr-003-normalization-and-change-detection.md)) | Removes 100 % of false changes from format/noise/partials — without it the budget is gone within the first minutes | **Implemented** |
| L2 Summary cache by `(competitor, from_hash, to_hash, prompt_version)` | A/B flips and oscillations cost one call per direction, ever | **Implemented** (P2 / stretch tier — first to be dropped under time pressure) |
| L3 Templated delist/relist summaries | Zero calls for availability events | **Implemented** |
| L4 Budget reservation + deferral to next UTC day | Cap is never exceeded; no change is dropped, only delayed | **Implemented** |
| L5 Templated summaries for structural changes (price and/or title: "Price dropped from $39/mo to $29/mo (−26%).", "Renamed from …") | Price changes often dominate; deterministic text is exact — better than an LLM paraphrase — free and instant; the LLM is reserved for tagline/description | **Implemented, ON by default** (`SUMMARY_TEMPLATES_ENABLED=true`, Decision). LLM usage stays observable: every tagline/description change still calls the LLM (mock `callCount` grows); the README explains the split. |
| L6 Priority when budget is scarce (price/plan changes > copy edits; hot competitors first) | Spend the last calls of the day on what matters most | Production lever |
| L7 Batching N changes per call (e.g. 10) | Up to 10× more summaries per budget | Production lever; fragile parsing, not possible with the echo mock |
| L8 Cheaper/local model for copy edits (Ollama) | Moves volume off the capped provider | Business option (cap may apply to all LLM calls) |
| L9 Raise the cap | Simplest, costs money | Business option |

### For storage (P5)
- Narrow poll log + deduplicated versions + monthly partitions ([ADR-006](adr-006-history-storage-and-retention.md)) — **implemented**. Run-length "observation ranges" or TimescaleDB compression are later levers if retention grows to years.

## Decision

1. **v1 behaviour (implemented):** uniform fair stretching (R3) at `SOURCE_RATE_LIMIT_RPS=4.5`, i.e. an effective **≈ 22 min** interval at 6,000 competitors; LLM levers L1–L5 (L5 on by default); storage as in ADR-006. All limits are configuration, not code.
2. **Production recommendation:** adopt **tiered polling (R4)** and switch on **L6** (L5 is already on) once real change-frequency data exists (two weeks of history is enough to assign tiers); escalate R5/L9 to the business with the numbers below.
3. **What we tell the business** (verbatim summary for the README):

> With a 5 req/s source limit, 6,000 competitors cannot all be checked every 15 minutes — the best possible is every 20 minutes, ≈ 22 in practice. Choose one:
> **(a)** accept ≈ 22-minute freshness for everyone (what is built now);
> **(b)** keep 15 minutes for the ~2,000 most active competitors and check the rest every 30–60 minutes (recommended);
> **(c)** get the source limit raised to ~8 req/s.
> With 2,000 AI summaries per day, we can describe about one change per competitor every three days. We avoid wasting summaries on noise, reuse them for repeated changes, and describe price, name and availability changes with exact templates — AI is used only for wording changes (tagline, description). When the daily budget runs out, changes are still recorded and shown immediately with an automatic description; their AI summary arrives the next day. If competitors change more often than that, we prioritize or raise the budget.

## Rationale

- Uniform stretching is the only option that is fair, safe and correct without product input; it is also free given the `next_poll_at` design.
- Tiering requires data we don't have on day one (change frequency) and a product decision (what "important" means); recommending it with concrete numbers is the right division of responsibility.
- The LLM levers we implemented are those that remove *pure waste* (noise, repeats, availability events) or where a deterministic text is strictly better than a model's (price, title — Decision). Levers that trade quality for budget (priorities, batching) are left as explicit production switches; templates remain reversible via `SUMMARY_TEMPLATES_ENABLED=false`.

## Consequences

### Positive

- Hard limits are always respected; overload shows up as measurable staleness, not errors.
- The system's behaviour at 6,000 competitors is predictable and explained.
- Clear upgrade path without redesign: tiers = a per-competitor interval column; L6 = a flag in the summary worker (L5 is a flag that is already on).

### Negative

- v1 does not meet the 15-minute target at 6,000 competitors.
- During change storms, summaries may lag by up to a day.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Real change rate is much higher than 1 per competitor per 3 days | `/api/stats` shows deferred backlog and daily usage; enable L6; escalate L9; deferred snapshots still show `fallbackSummary`. The deferred backlog is unbounded by design in v1 (nothing is dropped) — a documented limitation; an expiry policy is Decision. |
| The source runs a lower rate limit | AIMD on 429 ([ADR-004](adr-004-scheduler-and-rate-limiting.md)) converges just below their limit; staleness grows, correctness holds. |
| Tiering starves cold competitors' changes | Cold tier still polled hourly; any detected change promotes the competitor to hot immediately. |

## Implementation Notes

- **Now:** `POLL_INTERVAL_SECONDS` (900 in production), `SOURCE_RATE_LIMIT_RPS` (4.5), `LLM_DAILY_CAP` (2000), `RETENTION_DAYS` (90). Staleness = `now() - last_polled_at`, exposed per competitor (`lastPolledAt`) and in aggregate as `scheduler.overdue` (number of competitors past their `next_poll_at`) in `/api/stats`. A p95 lag metric belongs to the production Prometheus setup (out of scope, `architecture.md` §14).
- **Production tiers (sketch):** add `competitors.poll_interval_seconds` computed by maintenance from `last_change_at`; scheduler uses it instead of the global value. The dispatcher's oldest-`next_poll_at`-first ordering is unchanged.
- **L5 flag:** `SUMMARY_TEMPLATES_ENABLED` (default `true`); when true and `changed_fields ⊆ {"price", "title"}`, write a templated plain-text summary instead of enqueuing a job; `false` routes every content change to the LLM ([ADR-005](adr-005-llm-outbox-budget-and-failure-states.md)).

## Verification

- Load reasoning check: with `rateLimitPerSecond=1` on the source and 120 competitors at `POLL_INTERVAL_SECONDS=60`, AIMD settles the effective rate just below 1 rps (≈ 0.8–1.0, visible as `currentRps` in `/api/stats`), so the effective interval stabilizes at ≈ 120–150 s for *every* competitor (fair stretching). `/control/stats` shows a burst of 429s in the first seconds, then only occasional ones while AIMD probes upwards — no 429 storm, and no poll recorded as failed because of 429.
- Budget check: `LLM_DAILY_CAP=3`, advance several competitors → exactly 3 attempts in `llm_usage`, remaining snapshots `cap_reached`, all polls present.
- Storage check: row-size estimate validated with `pg_total_relation_size('polls')` after N polls in an integration run.

## Related Decisions

- [ADR-003](adr-003-normalization-and-change-detection.md) · [ADR-004](adr-004-scheduler-and-rate-limiting.md) · [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) · [ADR-006](adr-006-history-storage-and-retention.md)

## References

- Product brief, "Production context" ([`docs/brief.md`](../brief.md)).
- `files/listing-source/README.md` — rate limit, error and timeout rates used in the retry-overhead estimate.

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Numbers:** separated requests (≈ 389k/day) from polls (≈ 380k/day); storage stated against the shared 5–9 GB range.
- **Rate adaptation:** verification rewritten for AIMD — the previous claim (stable at a 1 rps source with "no 429 storm") was not achievable with the old one-off 0.8× slow-down.
- **Scope drift:** staleness is exposed as `scheduler.overdue`, not a p95 (p95 is production-only); L5 marked as an implemented, default-off flag (superseded in 1.2); L2 cache key includes `prompt_version` and is a stretch item; unbounded deferral backlog recorded as a limitation.

## Revision 1.2 (2026-11-17)

Decision: lever **L5 is now on by default** and broadened from price-only to all structural changes (`price` and/or `title`; delist/relist were already templated). The flag is renamed `SUMMARY_TEMPLATE_PRICE_ONLY` (default false) → `SUMMARY_TEMPLATES_ENABLED` (default true). The LLM is reserved for tagline/description changes, which keeps LLM usage observable while stretching the 2,000/day budget; a deterministic `fallbackSummary` covers `failed` / `unusable` / `cap_reached` snapshots ([ADR-005](adr-005-llm-outbox-budget-and-failure-states.md)). The business summary above is updated accordingly.
