# Architecture Decision Records

This directory holds the Architecture Decision Records (ADRs) for **CompetitorPulse**. Each ADR captures one significant technical decision: the context that forced it, the options we considered, what we chose, and the consequences we accept.

ADRs complement the other project documents:

| Document | Answers |
|---|---|
| [`docs/prds/`](../prds/) | *What* must the system do, for whom, and how do we know it is done? |
| [`docs/architecture/architecture.md`](../architecture/architecture.md) | *How* do the pieces fit together right now? (single source of truth) |
| **`docs/adrs/`** | *Why* is it built this way, and what did we reject? |

If an ADR and `architecture.md` disagree, `architecture.md` wins until one of them is updated. Disagreements found while writing an ADR are recorded in that ADR under **Risks** or **Open Questions** rather than silently "fixed".

---

## Index

| # | Title | Status | Date |
|---|---|---|---|
| [ADR-001](adr-001-python-fastapi-backend.md) | Python 3.13 + FastAPI backend with strict typing | Accepted | 2026-11-17 |
| [ADR-002](adr-002-postgresql-sqlalchemy-alembic.md) | PostgreSQL 17 + SQLAlchemy 2 (async) + Alembic | Accepted | 2026-11-17 |
| [ADR-003](adr-003-normalization-and-change-detection.md) | Normalization and meaningful-change detection | Accepted | 2026-11-17 |
| [ADR-004](adr-004-scheduler-and-rate-limiting.md) | DB-driven scheduler and global token-bucket rate limiting | Accepted | 2026-11-17 |
| [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) | LLM summaries via transactional outbox, daily budget and explicit failure states | Accepted | 2026-11-17 |
| [ADR-006](adr-006-history-storage-and-retention.md) | History storage: narrow poll log, deduplicated versions, partitioned retention | Accepted | 2026-11-17 |
| [ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md) | Competitor lifecycle: unknown ids, delisting, soft delete | Accepted | 2026-11-17 |
| [ADR-008](adr-008-production-capacity-tradeoffs.md) | Production capacity trade-offs (rate limit, LLM cap, retention) | Accepted | 2026-11-17 |
| [ADR-009](adr-009-react-vite-frontend.md) | React 18 + Vite + TanStack Query frontend | Accepted | 2026-11-17 |
| [ADR-010](adr-010-docker-compose-runtime.md) | Docker Compose runtime with swappable external services | Accepted, partially superseded by ADR-011 | 2026-11-17 |
| [ADR-011](adr-011-self-contained-startup.md) | Self-contained startup: bundled simulators baked into images, migrations on service start | Accepted | 2026-11-17 |

### Decision map

```
                 ADR-001 (Python/FastAPI) ──┬── ADR-002 (Postgres/SQLAlchemy/Alembic)
                                            │          │
                                            │          └── ADR-006 (history storage & retention)
                                            │
  listing source ── ADR-004 (scheduler, rate limit) ── ADR-003 (normalize & diff) ── ADR-005 (LLM outbox & cap)
                         │                                   │
                         └── ADR-007 (lifecycle, unknown ids, delisting) ──┘
                                            │
                       ADR-008 (production capacity) ← ties 004 + 005 + 006 together
                                            │
                    ADR-009 (frontend)   ADR-010 (compose runtime) ◄── ADR-011 (self-contained startup)
```

---

## ADR lifecycle

```
Proposed ──► Accepted ──► Deprecated
    │            │
    │            └──────► Superseded by ADR-NNN
    └──► Rejected
```

| Status | Meaning |
|---|---|
| **Proposed** | Written, under discussion. Code must not depend on it yet. |
| **Accepted** | Binding. Code and other docs must follow it. |
| **Rejected** | Considered and declined. Kept so the discussion is not repeated. |
| **Deprecated** | No longer recommended, but not replaced (e.g. the feature was removed). |
| **Superseded** | Replaced by a newer ADR. The old one links forward (`Superseded by ADR-NNN`), the new one links back (`Supersedes ADR-MMM`). |

ADRs are **immutable once accepted**, except for: fixing typos, adding links, and changing the status line. A change of decision is a *new* ADR that supersedes the old one — the history of *why we changed our mind* is the point.

**Pre-implementation exception (Revision 1.1, 2026-11-17).** Before any code existed, an independent cross-review of the PRDs, ADRs and `architecture.md` found conflicts and gaps. Because no implementation depended on the affected details yet, they were fixed **in place** rather than through superseding ADRs. Every ADR changed this way ends with a **"Revision 1.1 (2026-11-17)"** section that lists what changed and why. The owner's review of the open decisions produced two further in-place revisions the same day: **1.2** (template-first summaries + `fallbackSummary`, decision) and **1.3** (field-removal detection after 3 consecutive absences; removed competitors return `404`). From the first line of implementation onwards, the normal supersede rule applies.

---

## How to add a new ADR

1. Pick the next free number (`adr-011-…`). Numbers are never reused, even for rejected ADRs.
2. Copy the template below into `docs/adrs/adr-NNN-short-kebab-title.md`.
3. Fill in every section. "Considered Options" must contain **at least two** real options, each with pros and cons — an ADR with one option is a description, not a decision.
4. Put concrete numbers in the Context (rates, sizes, budgets) — this project's decisions are mostly driven by numbers.
5. Add a **Verification** section: how a reviewer can prove the decision works (test names, `curl` against `/control/*`, metrics).
6. Add the ADR to the index above and link related ADRs both ways.
7. If the decision changes the system shape, update [`architecture.md`](../architecture/architecture.md) in the same change.

### Template (MADR)

```markdown
# ADR-NNN: <decision title>

- **Status:** Proposed | Accepted | Rejected | Deprecated | Superseded by ADR-XXX
- **Date:** YYYY-MM-DD
- **Deciders:** <names / roles>

## Context
What forces are at play? Numbers, constraints, observed behaviour.

## Decision Drivers
- Must …
- Should …

## Considered Options
### Option 1: …
- **Pros:** …
- **Cons:** …

## Decision
We will …

## Rationale
Why this option beats the others for *our* drivers.

## Consequences
### Positive
### Negative
### Risks (with mitigations)

## Implementation Notes
Modules, config variables, pseudo-code.

## Verification
How we prove it works.

## Related Decisions
## References
```

### When to write an ADR

| Write an ADR | Do not write an ADR |
|---|---|
| Choosing a language, framework, database | Bumping a minor dependency version |
| A data model or retention policy | Renaming a variable |
| An integration pattern (outbox, retries, rate limiting) | A bug fix that doesn't change design |
| Anything a reviewer would ask "why not X?" about | A configuration value change within an existing decision |
