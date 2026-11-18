# ADR-009: React 18 + Vite + TanStack Query frontend

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Developer

## Context

The brief calls for a **React** frontend with two views. Visual design is not the point, but the frontend must be real: typed, tested and handling every state explicitly.

Required views:

1. **Competitor list** — add, list, remove competitors; show which had a change in the last 24 h.
2. **Competitor timeline** — snapshots newest first with fetched time, listing fields and the summary, *or a clear state that explains why there is no summary*.

The backend is a separate service ([ADR-001](adr-001-python-fastapi-backend.md)); the frontend talks to it only through the REST contract (`/api/competitors`, `/api/competitors/:id/snapshots`). Data on the timeline changes in the background (polls every minute locally, summaries arrive asynchronously — `pending` → `ready`), so the UI must refresh without manual reloads.

## Decision Drivers

- **Must** be React (brief).
- **Must** show server state that changes asynchronously (summaries going from `pending` to `ready`, new polls).
- **Must** render every `summaryStatus` with its reason, and the structured `changes` diff.
- **Should** be typed strictly (consistent with the backend's typing discipline).
- **Should** be small, quick to build, and trivially servable as static files in compose.
- **Should not** spend time on design systems.

## Considered Options

### Option 1: Next.js (App Router)

- **Pros:** Popular, routing and data fetching built in, SSR.
- **Cons:** SSR/server components bring a Node server we don't need (the backend is Python); more concepts than two client-side views justify; static export works but fights some defaults. Rejected.

### Option 2: Create React App

- **Pros:** Familiar.
- **Cons:** Deprecated/unmaintained; slow tooling. Rejected.

### Option 3: Vite + React + plain `fetch` + `useEffect`/`useState`

- **Pros:** Minimal dependencies.
- **Cons:** Re-implements caching, refetching, loading/error states, polling intervals and mutation invalidation by hand — the typical source of bugs (race conditions, stale data after add/remove).

### Option 4: Vite + React + Redux Toolkit (RTK Query)

- **Pros:** Powerful, RTK Query handles server state.
- **Cons:** Store setup boilerplate for an app with no client-side state worth a store.

### Option 5: Vite + React 18 + TypeScript (strict) + TanStack Query + React Router (chosen)

- **Pros:** Vite: instant dev server, static build served by nginx. TanStack Query: server-state caching, `refetchInterval` for live timelines, mutation → `invalidateQueries` for add/remove, built-in loading/error states. React Router: two routes (`/`, `/competitors/:id`) with shareable URLs. Strict TS types mirror the API schemas.
- **Cons:** One more dependency (TanStack Query) to learn for a reviewer unfamiliar with it — it is widely known.

## Decision

We will build the frontend with **React 18 + TypeScript (`strict: true`) + Vite**, **TanStack Query** for all server state, and **React Router** for the two views. Styling is **minimal hand-written CSS** (one stylesheet, semantic HTML tables, status badges); no component library.

## Rationale

- TanStack Query directly solves the asynchronous parts of the UX: the timeline auto-refreshes every 15 s, so a `pending` summary turns into text without a reload; adding/removing a competitor invalidates the list.
- Vite produces static assets that nginx serves and reverse-proxies `/api` to the backend → no CORS configuration and a single origin in compose ([ADR-010](adr-010-docker-compose-runtime.md)).
- No component library: styling is minimal by design; semantic HTML is accessible and fast to write.

## Consequences

### Positive

- Small codebase: `api/` (typed client), `pages/` (2 views), `components/` (status badge, snapshot row, add form), `types/` (API types).
- Every summary state is rendered from `summaryStatus` + `summaryReason` — the backend owns the wording, the UI owns the presentation.
- Same-origin `/api` both in dev (Vite proxy) and in compose (nginx proxy).

### Negative

- API types are duplicated by hand from the Pydantic models (two languages).
- Polling-based refresh (15 s) rather than push (SSE/WebSocket) — adequate for minute-level data.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Type drift between backend and frontend | Single `src/types/api.ts` mirroring architecture §10; optional generation with `openapi-typescript` from `/openapi.json`; Playwright smoke test exercises the real API. |
| Timeline with thousands of rows renders slowly | Keyset pagination ("Load older" via the `X-Next-Cursor` header), default page of 100 rows, and a "changes only" toggle (`changedOnly=true`) so a PM can jump between changes in ~6–8 thousand rows. |
| LLM output rendered unsafely | Summaries rendered as text nodes (React escapes); never `dangerouslySetInnerHTML`. |

## Implementation Notes

```
frontend/
  vite.config.ts            # dev proxy: /api → http://localhost:8000
  src/
    api/client.ts           # fetchJson<T>(), typed error from {"error":{code,message}}
    api/competitors.ts      # useCompetitors(), useAddCompetitor(), useRemoveCompetitor()
    api/snapshots.ts        # useSnapshots(id, changedOnly) — useInfiniteQuery; next page param = X-Next-Cursor header; refetchInterval 15 s
    types/api.ts            # Competitor (incl. firstSeenAt, consecutiveFailures), Snapshot, SummaryStatus, ChangeKind, PollOutcome
    pages/CompetitorList.tsx
    pages/CompetitorTimeline.tsx
    components/StatusBadge.tsx, SnapshotRow.tsx, SummaryCell.tsx, ChangesList.tsx, AddCompetitorForm.tsx
    styles.css
```

- `SummaryCell` renders: summary text as plain text (+ source label `AI` / `AI · cached` / `Automatic` for `llm` / `cache` / `template`) when `ready`; otherwise an explanatory, visually distinct state with `summaryReason` (canonical texts from PRD-004 §5.6, shown verbatim) and, when present, `fallbackSummary` underneath labelled `Automatic`; plus `ChangesList` whenever `changes` is non-empty.
- List view highlights rows with `changedInLast24h` and shows `status`, `lastPolledAt`, `lastChangeAt`.
- Timeline of a removed or never-added competitor: the API answers `404`, the page shows the regular "Competitor not found" state with a back link.
- Add form validates with the same regex as the API ([ADR-007](adr-007-competitor-lifecycle-unknown-ids-delisting.md)) and surfaces `409`/`422` messages.
- `tsconfig.json`: `strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`.

## Verification

- `pnpm build` with zero TS errors; ESLint clean.
- Playwright smoke (`tests/e2e`, stretch tier): add a competitor → appears with `pending` → timeline shows a `baseline` snapshot with reason text; remove → disappears from the list, its timeline shows "Competitor not found".
- Manual: with the mock LLM at `latencyMs: 30000`, a changed snapshot shows "Summary is being generated." and later the failure reason, without reloading.

## Related Decisions

- [ADR-005](adr-005-llm-outbox-budget-and-failure-states.md) — `summaryStatus` and reasons.
- [ADR-006](adr-006-history-storage-and-retention.md) — pagination contract.
- [ADR-010](adr-010-docker-compose-runtime.md) — nginx serving and `/api` proxy.

## References

- TanStack Query: <https://tanstack.com/query/latest>
- Vite: <https://vite.dev/>
- React Router: <https://reactrouter.com/>

## Revision 1.1 (2026-11-17)

Pre-implementation review: summary source labels aligned with PRD-005 (`AI` / `AI · cached` / `Automatic`); pagination follows the opaque `X-Next-Cursor` cursor and gains a `changedOnly` toggle; removed competitors keep a reachable timeline with "Track again"; `Competitor` type extended with `removedAt`, `firstSeenAt`, `consecutiveFailures`; Playwright marked as stretch.

## Revision 1.2 (2026-11-17)

Decision: snapshots may carry `fallbackSummary` (deterministic diff text when the LLM summary is `failed` / `unusable` / `cap_reached`); `SummaryCell` shows it under the reason, labelled `Automatic`. Price/title changes now arrive as `template` summaries (label `Automatic`) by default.

## Revision 1.3 (2026-11-17)

Decision: no "No longer tracked" banner and no "Track again" button — a removed competitor's page shows the regular "Competitor not found" state (API `404`); `removedAt` removed from the `Competitor` type. Re-adding the id from the list restores its history.
