# Product Requirements Documents

PRDs describe **what** CompetitorPulse must do and how we verify it. The **how** lives in [architecture.md](../architecture/architecture.md); the **why** lives in the [ADRs](../adrs/).

Requirement ids are global within a PRD: `FR-n` (functional requirement), `AC-n` (acceptance criterion), `US-n` (user story). Cross-references use the form `PRD-003/FR-7`.

| ID | Title | Status | Version | Depends on |
|---|---|---|---|---|
| [PRD-000](prd-000-product-overview.md) | Product Overview | Accepted | 1.1 | — |
| [PRD-001](prd-001-competitor-tracking.md) | Competitor Tracking (add / list / remove) | Accepted | 1.1 | PRD-000 |
| [PRD-002](prd-002-scheduled-polling.md) | Scheduled Polling & Rate Limiting | Accepted | 1.1 | PRD-001 |
| [PRD-003](prd-003-snapshots-and-change-detection.md) | Snapshots, Normalization & Change Detection | Accepted | 1.1 | PRD-002 |
| [PRD-004](prd-004-ai-change-summaries.md) | AI Change Summaries | Accepted | 1.1 | PRD-003 |
| [PRD-005](prd-005-frontend.md) | Frontend (List & Timeline Views) | Accepted | 1.1 | PRD-001, PRD-003, PRD-004 |
| [PRD-006](prd-006-runtime-and-operations.md) | Runtime, Configuration & Operations | Accepted | 1.1 | PRD-001 … PRD-005 |

Version 1.1 of every PRD applies the resolutions of the pre-implementation design review.

## Implementation order

```
PRD-006 (compose skeleton, DB, migrations)
   └─▶ PRD-001 (tracking API)
          └─▶ PRD-002 (poller)
                 └─▶ PRD-003 (normalization, diff, snapshots API)
                        └─▶ PRD-004 (LLM summaries)
                               └─▶ PRD-005 (UI)
                                      └─▶ PRD-006 (README, chaos verification)
```

Within that order, build **P0** requirements of every PRD first, then **P1**, then **P2** (tiers are defined in [PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers); each PRD's §5 starts with a "Tiers" line).

## Conventions

- **MUST / SHOULD / MAY** follow RFC 2119 and describe the target behaviour. **Tiers** (P0 / P1 / P2) describe build order for the first version (MVP); an FR not named in a PRD's "Tiers" line is P0.
- Performance: one target everywhere — list and snapshot-page endpoints < 200 ms p95 locally.
- Chaos scenarios that use the source's `failNext` / `timeoutNext` / `partialNext` run with exactly one tracked competitor (those counters are global).
- Acceptance criteria use **Given / When / Then** and name the FRs they verify.
- Fixture names from `files/listing-source/listings.json` (`acme-crm`, `ferry-pay`, …) appear **only as illustrative test scenarios**. The system must not depend on them, because the source can be pointed at different data and settings.
