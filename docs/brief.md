# Product Brief — CompetitorPulse

> **Status:** Accepted · **Date:** 2026-11-17 · **Next step:** [PRD-000 Product Overview](prds/prd-000-product-overview.md)
> **Technical baseline:** [Architecture](architecture/architecture.md)

## Problem

Product managers watch competitor product pages to see what changed: prices, positioning (taglines) and feature claims (descriptions). Today they do this by hand. It is slow and easy to forget, and they usually find out late, often from a customer or a sales call. When someone does check, raw page differences are mostly noise. Timestamps, request ids, rotating promo banners, cache metadata and formatting jitter (`$39/mo` vs `USD 39 per month`, `&amp;` vs `&`, extra whitespace) all show up as "changes" even though nothing a PM cares about moved.

The data source makes this harder. It behaves like a real third-party website, not a clean API:

- it is sometimes slow, sometimes fails (including HTML error pages), and sometimes never answers;
- it sometimes returns an incomplete listing with one field missing, empty or `null`;
- it rate-limits globally (5 requests/second across all ids) and answers `429` with `Retry-After` above the limit;
- competitors disappear (404) and come back;
- it never says which ids exist.

A PM needs a trustworthy, low-noise history. "Trustworthy" means every poll is recorded, failures included, and a change is shown only when something meaningful changed. Each meaningful change should come with a short plain-English explanation.

## Users

| User | Need |
|---|---|
| **Product manager** (primary) | "What did competitor X change, and when?" in one glance, without reading diffs or JSON. |
| **Product/Marketing lead** | A list view showing which competitors moved in the last 24 hours. |
| **Engineer / operator** (secondary) | Confidence that the system respects the source's rate limit and the LLM budget, and survives source and LLM failures without losing data. |

There is a single internal user and no authentication.

## Proposed solution

A small system, CompetitorPulse, with three parts:

1. **Tracking:** add or remove competitor ids from a list. Adding an id the source does not know is allowed. The system shows clearly that the id was never found, because a 404 can also mean "temporarily delisted".
2. **Polling and history:** a background worker polls every tracked competitor on a configurable interval and stays strictly within the source's global rate limit, lowering its own rate automatically (AIMD) if the source turns out to be stricter than configured. Every poll is persisted with its outcome (`ok`, `partial`, `not_found`, `failed`) for at least 90 days (90–120 days in practice). Responses are normalized to four PM-relevant fields (title, tagline, price, description), and noise is ignored. A change counts only if the canonical listing differs from the last known complete state, or if the competitor was delisted or relisted.
3. **Change summaries:** on a meaningful change, structural changes (price, title, delist/relist) get an exact deterministic template, and changes to free text (tagline, description) get a short LLM summary through a durable outbox. An LLM problem never loses a poll; when the LLM summary is unavailable, a deterministic fallback sentence still describes the change. The UI always explains why a summary is missing: no change, first snapshot, poll failed, generating, LLM failed, unusable answer, or daily budget reached. In every case the structured field diff is still shown.

## Production context

The system runs locally, but it is designed for this production load:

- **6,000 tracked competitors**, each polled **every 15 minutes**;
- the source allows **at most 5 requests per second** in total;
- a hard cap of **2,000 LLM calls per day** across all competitors;
- each competitor's full history — including polls where nothing changed and polls that failed — visible for **at least 90 days**.

These numbers do not all fit together; the trade-offs are in [ADR-008](adrs/adr-008-production-capacity-tradeoffs.md).

## User interface

A minimal React UI offers two views: the **competitor list** (with "changed in the last 24h") and the **competitor timeline** (newest first).

## In scope

- A small REST API (list/add/remove competitors, paginated snapshot timeline) with status, outcome, change kind, field diff, summary status and reason on every snapshot.
- PostgreSQL with Alembic migrations, set up with one command.
- Configurable source URL, LLM URL/model/key, poll interval, rate limit and LLM cap.
- `docker compose up` starts everything, including the bundled listing-source simulator and mock LLM (`files/`) — always, with no profile and no `.env` required.
- A README that explains decisions, trade-offs, deliberate omissions, known limitations and the AI tools used — with concrete AI proposals that were changed, taken from `docs/ai-usage-log.md`.

## Out of scope

Authentication, multi-tenancy, notifications (email/Slack/webhooks), multiple listing sources, HTML scraping, multi-leader horizontal scaling of the poller, a styled design system, and cloud deployment.

## Success criteria

| # | Criterion | How we know |
|---|---|---|
| S1 | **Zero false changes** from noise or format variants | With the source's `noise` and `formatVariants` enabled and the source frozen (`versionIntervalSeconds: 0`), N polls of an unchanged competitor produce only `changeKind: none`. The mock LLM `callCount` does not grow. |
| S2 | **Every real change is detected** | After `/control/advance`, the next poll records `changeKind: content` with the correct field diff. |
| S3 | **No poll is ever lost** | With the mock LLM failing or slow (`failNext`, `latencyMs`), every poll is still visible in the timeline with an explanatory `summaryStatus`. |
| S4 | **Rate limit respected** | Source `/control/stats` shows no sustained 429s in normal operation. After the limit is lowered at runtime, the worker pauses per `Retry-After`, halves its rate per 429 pause window (AIMD), and the 429 count stops growing within 2 minutes — without crashing. |
| S5 | **LLM budget never exceeded** | `llm_usage.calls` ≤ `LLM_DAILY_CAP` under any concurrency, including `LLM_DAILY_CAP=0`. Over-cap changes show `cap_reached` and are summarized after the UTC-day reset. |
| S6 | **One-command startup** | `docker compose up` on a clean machine with no `.env` starts all six services (including the bundled source simulator and mock LLM) and leads to a working UI, with migrations applied automatically. |
| S7 | **Explainability** | For every snapshot without a summary, the UI shows a human-readable reason. |

## Risks and open questions

| Risk | Mitigation |
|---|---|
| The source is pointed at other data and settings (other currencies, periods, ids, rate limits). | Fixture-agnostic normalizer. The price parser never raises and falls back to `unparsed` string comparison. The rate is configurable and also adapts to 429. |
| Production numbers don't fit together (6.67 rps needed vs 5 rps; ~380k polls/day vs 2,000 LLM calls/day). | Documented trade-offs in [ADR-008](adrs/adr-008-production-capacity-tradeoffs.md): stretched intervals and tiered polling; templates by default for structural changes (LLM only for free text), summary cache and deferral. |
| An A/B-tested tagline flips back and forth and burns the LLM budget. | Summary cache keyed by `(competitor, from_hash, to_hash, PROMPT_VERSION)`: repeated transitions cost no LLM calls. |
| Partial responses look like content removal. | Missing fields are carried forward from the last complete state. A partial response alone never produces a change. A field absent in 3 consecutive responses is reported as really removed (the source's random damage practically never hits the same field 3 times in a row). |
| A 404 for a new id is ambiguous (typo vs. temporarily delisted). | Accept the id and show `not_found`. Keep polling with exponential back-off up to 6 h. |
| A run of failed polls hides whether a competitor was listed or delisted. | Availability (`never_seen` / `listed` / `delisted`) is persisted separately from the displayed status, so `unreachable` never breaks delist/relist detection. |
| A deliberately small first version vs. a long list of requirements. | Every requirement is tiered P0 / P1 / P2 ([PRD-000 §5.1](prds/prd-000-product-overview.md#51-priority-tiers)); P2 items are designed and documented but built only if time remains. |
| The mock LLM cannot produce JSON. | Validate output as plain text, not structured JSON. |
| Listing text is untrusted and could carry a prompt injection. | Delimit it as data in the prompt and validate the output length and shape. |

## Next steps

1. PRDs [000–006](prds/README.md) define behaviour and acceptance criteria.
2. ADRs [001–011](adrs/) record the decisions and the rejected alternatives.
3. Implementation is spec-driven: read context, set a baseline, scope, plan, implement, verify, reconcile.
4. The README summarizes the decisions and links back here.
