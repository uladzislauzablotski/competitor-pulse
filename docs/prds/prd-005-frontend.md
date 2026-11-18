# PRD-005: Frontend — Competitor List & Timeline

## Document Info

| Field | Value |
|---|---|
| ID | PRD-005 |
| Title | Frontend (List & Timeline Views) |
| Status | Accepted |
| Version | 1.3 |
| Date | 2026-11-17 |
| Changelog | 1.1 — review resolutions (pre-implementation design review): explicit list of the information the brief requires on both views (FR-28), single message for failed/not-found rows, removed-competitor banner + "Track again", cursor-based "Load older", `changedOnly` toggle, AC-1 "≤ 20 s", AC-14 covers summaries, tiers, screenshots-missing open question.<br>1.2 — Decision: `fallbackSummary` rendered under the reason for `failed` / `unusable` / `cap_reached` (FR-21, AC-10, AC-19); price/title changes now arrive as `Automatic` template summaries (AC-8).<br>1.3 — Decision (changes 1.1): no "No longer tracked" banner / "Track again" — a removed competitor's page shows "Competitor not found" (API `404`); FR-29 withdrawn, FR-16, AC-15, AC-16, types and edge cases updated; field removals (PRD-003 FR-35) render as "removed" in the diff (FR-30). |
| Related ADRs | [ADR-009](../adrs/adr-009-react-vite-frontend.md), [ADR-005](../adrs/adr-005-llm-outbox-budget-and-failure-states.md), [ADR-007](../adrs/adr-007-competitor-lifecycle-unknown-ids-delisting.md) |
| Depends on | [PRD-001](prd-001-competitor-tracking.md), [PRD-003](prd-003-snapshots-and-change-detection.md), [PRD-004](prd-004-ai-change-summaries.md) |
| Architecture | [§11 Frontend](../architecture/architecture.md#11-frontend), [§10 REST API](../architecture/architecture.md#10-rest-api), [§5.5 Summary status](../architecture/architecture.md#55-summary-status) |

---

## 1. Summary

A small React 18 + TypeScript (strict) + Vite application with two views wired to the backend API:

1. **Competitor list** (`/`): add, list and remove competitors. Shows status, last poll, last change, and a highlight for competitors that **changed in the last 24 hours**.
2. **Competitor timeline** (`/competitors/:id`): every snapshot newest first, with fetched time, outcome, the four listing fields, the field diff, and the summary, or a clear explanation of why there is no summary.

Styling is minimal by design, but every state must be **explicit and understandable**: loading, empty, errors, every `outcome`, `changeKind` and `summaryStatus`. FR-28 lists every piece of information each view must show (including changes in the last 24 hours and why a summary is not available); that list is the checkable contract.

## 2. Background & Problem

The backend's value (noise filtering, failure handling, budget states) is invisible unless the UI explains it. A PM looking at a timeline must be able to tell, row by row:

- Was the competitor checked successfully, partially, not found, or did the check fail?
- Did anything meaningful change? Which fields, from what to what?
- Is there a summary? If not, is that because nothing changed, it's the first snapshot, the fetch failed, the AI is still working, the AI failed, its answer was unusable, or the daily budget ran out?

The API already returns all of this (`outcome`, `changeKind`, `changes`, `summaryStatus`, `summaryReason`, `fallbackSummary`, `error`, `missingFields`). The frontend's job is to render it faithfully, without re-deriving business rules.

## 3. Goals / Non-goals

**Goals**
- Two views implementing the contract API end to end.
- Every backend state has a visible, unambiguous rendering.
- Fresh data without manual reload (light polling).
- Typed API client matching the backend schemas. No `any`.
- Basic accessibility: semantic markup, labels, keyboard operable.

**Non-goals**
- Visual design, theming, a component library, responsive polish beyond "usable".
- Client-side business logic (diffing, status derivation). The backend is authoritative.
- Real-time push (WebSocket/SSE).
- Auth, settings UI, editing summaries.

## 4. User Stories

| ID | Story |
|---|---|
| US-1 | As a PM, I want to add a competitor id from the list page and see it appear immediately. |
| US-2 | As a PM, I want malformed ids rejected with a helpful message before I submit. |
| US-3 | As a PM, I want to see at a glance which competitors changed in the last 24 hours. |
| US-4 | As a PM, I want to see each competitor's status (pending, active, delisted, not found, unreachable). |
| US-5 | As a PM, I want to remove a competitor with a confirmation, so that I don't remove one by accident. |
| US-6 | As a PM, I want to open a competitor and read its history newest first. |
| US-7 | As a PM, I want changed snapshots to stand out, showing which fields changed and the before/after values. |
| US-8 | As a PM, I want a clear sentence explaining why a summary is missing. |
| US-9 | As a PM, I want to load older history on demand. |
| US-10 | As a PM, I want new polls to appear without reloading the page. |

## 5. Functional Requirements

**Tiers** ([PRD-000 §5.1](prd-000-product-overview.md#51-priority-tiers)): all FRs are **P0** except — **P1:** FR-23 (compact unchanged rows). **P2:** FR-15 (`/api/stats` footer), FR-27 (`changedOnly` toggle), and the Playwright E2E suite (§13).

### 5.0 Information parity with the brief

| ID | Requirement | Priority |
|---|---|---|
| FR-28 | The views MUST show at least the following information, taken from the brief and the `Snapshot` contract. **List view:** the add form (id input + submit); every tracked competitor's **id**, linking to its timeline; a **remove** action per competitor; whether the competitor **had a change in the last 24 hours**. **Timeline view:** for every snapshot, newest first: the **fetched time**, the **title**, **tagline**, **price** and **description** (the listing fields), whether it **changed** from the previous one, and the **summary** — or, when there is none, a clear statement of **why** it is not available. Polls where nothing changed and polls that failed MUST be visible (production context: "including polls where nothing changed and polls that failed"). Everything else in this PRD (status badges, diffs, outcome labels) is additive. | MUST |

### 5.1 General

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | The app MUST be React 18 with TypeScript `strict: true`, built with Vite, routing via React Router (`/`, `/competitors/:id`, and a 404 route). | MUST |
| FR-2 | Data fetching MUST use TanStack Query with typed API functions in `src/api/`. Types mirror the backend schemas (`Competitor`, `Snapshot`, enums as string-literal unions). | MUST |
| FR-3 | The API base URL MUST be relative (`/api`), served by an nginx reverse proxy in compose and the Vite dev proxy locally. | MUST |
| FR-4 | All times MUST be shown in the user's local timezone with a relative hint ("5 min ago") and the ISO time in a `title` tooltip. | MUST |
| FR-5 | All API errors MUST be shown inline with the backend's `error.message` (or a generic message for network failures) and a retry action. | MUST |
| FR-6 | All third-party text (listing fields, summaries) MUST be rendered as plain text. `dangerouslySetInnerHTML` is forbidden. | MUST |

### 5.2 Competitor list view (`/`)

| ID | Requirement | Priority |
|---|---|---|
| FR-7 | An "Add competitor" form with a labelled text input and a submit button. Client-side validation MUST mirror the API regex `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` after trimming, and show an inline message when invalid. | MUST |
| FR-8 | On submit: disable the button while pending. On `201`, clear the input and refresh the list. On `409`, show "Already tracked". On `422`, show the API message. | MUST |
| FR-9 | A table of competitors with columns: **Competitor** (id, links to the timeline), **Status** (badge), **Last checked** (relative time or "Not yet"), **Last change** (relative time or "Never"), **Changed (24h)** (highlight), **Actions** (Remove). | MUST |
| FR-10 | Rows with `changedInLast24h = true` MUST be visually highlighted and carry a text label "Changed in last 24h" (not colour alone). | MUST |
| FR-11 | Status badges MUST show a label and a tooltip: `pending` "Waiting for first check" (plus "— {n} failed attempts so far" when `consecutiveFailures > 0`); `active` "Listed"; `delisted` "No longer listed at the source"; `not_found` "Not found at the source — check the id"; `unreachable` "Source failed {consecutiveFailures} times in a row". | MUST |
| FR-12 | Remove MUST ask for confirmation (`window.confirm` is acceptable), call `DELETE`, and remove the row on `204`. On `404`, refresh the list. | MUST |
| FR-13 | Empty state: "No competitors tracked yet. Add one above." Loading state: a skeleton or "Loading…". Error state: message plus Retry. | MUST |
| FR-14 | The list MUST auto-refresh every 15 s (`refetchInterval`) and on window focus. | MUST |
| FR-15 | A small footer MAY show `/api/stats` LLM usage ("AI summaries today: 12 / 2000"). | MAY |

### 5.3 Competitor timeline view (`/competitors/:id`)

| ID | Requirement | Priority |
|---|---|---|
| FR-16 | Header: competitor id, status badge, added time, last checked, last change, and a back link to the list. An id that was never added **or a removed competitor** (both `404`, decision) → "Competitor not found" with a back link. Re-adding the id from the list brings its history back. | MUST |
| FR-30 | A field removal (PRD-003 FR-35, `after: null`) MUST render in the change list as "{Field} removed (was …)"; a field returning (`before: null`) as "{Field} added: …". | MUST |
| FR-17 | The list of snapshots MUST be newest first, one card or row per snapshot. | MUST |
| FR-18 | Each snapshot MUST show: fetched time, an outcome label, the four fields (title, tagline, price, description), a change badge, and the summary area. | MUST |
| FR-19 | **Outcome rendering:** `ok` → fields shown. `partial` → fields shown, and each field in `missingFields` is marked "(not returned this time — showing last known value)" or, without a previous value, "(missing)". `not_found` → no fields and only the short label "Not listed". `failed` → no fields and only the short label "Check failed" with the error code in parentheses, e.g. "Check failed (http_5xx)". The explanatory **sentence** for both comes exclusively from `summaryReason` (`not_needed` / `poll_failed`), so each row shows **one** message — the UI never repeats it in its own words. | MUST |
| FR-20 | **Change rendering:** `content` → badge "Changed" plus a diff list `field: before → after` (strike-through before, bold after). `delisted` → badge "Delisted". `relisted` → badge "Relisted" plus diff if any. `baseline` → badge "First snapshot". `none` → subdued "No change". `unknown` → no badge. | MUST |
| FR-21 | **Summary rendering by `summaryStatus`:** `ready` → summary text with a small source tag — exactly `AI` (`summarySource = llm`), `AI · cached` (`cache`), `Automatic` (`template`). `pending` → a spinner and `summaryReason` (which says when the AI is retrying, PRD-004 FR-29). `cap_reached` → a warning style and `summaryReason`. `failed` / `unusable` → an error style and `summaryReason`. For `failed`, `unusable` and `cap_reached`, when `fallbackSummary` is non-null it MUST be shown directly under the reason as plain text with the `Automatic` tag (it is the deterministic description of the change, PRD-004 FR-31). `not_needed` / `baseline` / `poll_failed` → muted `summaryReason`. The UI MUST display `summaryReason` verbatim (canonical table: PRD-004 §5.6) and MUST NOT invent its own reason texts. | MUST |
| FR-22 | When `summary` is null but `changes` is non-empty, the diff MUST remain visible (the user never loses the change). | MUST |
| FR-23 | Unchanged consecutive snapshots SHOULD be visually compact (smaller rows) so changes stand out. They MUST still be present (the brief requires showing polls where nothing changed). | MUST / SHOULD |
| FR-24 | "Load older" MUST fetch `?before=<cursor>&limit=100`, where the cursor is the opaque value of the previous response's `X-Next-Cursor` header (PRD-003 FR-27), and append. When a response has no `X-Next-Cursor` header, hide the button and show "No older snapshots". The client never builds cursors itself. | MUST |
| FR-25 | The timeline MUST auto-refresh the first page every 15 s, so that `pending` summaries turn into `ready` without a reload, while keeping already-loaded older pages (TanStack `useInfiniteQuery`). | MUST |
| FR-26 | Empty state (no snapshots yet): "No snapshots yet — the first check is scheduled." | MUST |
| FR-27 | A "Show changes only" toggle SHOULD switch the timeline to `?changedOnly=true` (PRD-003 FR-33), with the same paging and refresh behaviour, so a PM can jump between changes in 90 days of ~6–8k snapshots. | SHOULD |
| FR-29 | *Withdrawn in 1.3:* no special view for removed competitors — FR-16 applies. | — |

## 6. Acceptance Criteria

| ID | Given / When / Then | FRs |
|---|---|---|
| AC-1 | **Given** the list page, **when** I type `acme-crm` and submit, **then** the row appears with status "Waiting for first check", and within **≤ 20 s** it becomes "Listed" with "Last checked" set. | FR-7, FR-8, FR-9, FR-14 |
| AC-2 | **Given** I type `bad id!`, **then** an inline error appears, and the submit button does nothing / makes no request. | FR-7 |
| AC-3 | **Given** `acme-crm` is tracked, **when** I add it again, **then** "Already tracked" is shown. | FR-8 |
| AC-4 | **Given** a competitor changed 2 h ago, **then** its row is highlighted and labelled "Changed in last 24h". **Given** 30 h ago, **then** it is not. | FR-10 |
| AC-5 | **Given** an unknown id was added and polled, **then** its badge reads "Not found at the source — check the id". | FR-11 |
| AC-6 | **Given** I click Remove and cancel the confirmation, **then** nothing changes. **Given** I confirm, **then** the row disappears. | FR-12 |
| AC-7 | **Given** no competitors, **then** the empty state is shown. **Given** the API is down, **then** an error with Retry is shown. | FR-13, FR-5 |
| AC-8 | **Given** a timeline with a baseline, 3 unchanged polls, a price change with a ready templated summary, a tagline change with a ready LLM summary, a failed poll and a partial poll, **then** each renders as specified (First snapshot / No change ×3 / Changed with diff and summary tagged `Automatic` / Changed with diff and summary tagged `AI` / "Check failed (http_5xx)" label plus the `poll_failed` reason as the only sentence / partial field markers). Order is newest first. | FR-17–FR-21, FR-23 |
| AC-9 | **Given** a change whose summary is `pending`, **when** the worker finishes, **then** within 15 s the row shows the summary without a reload. | FR-21, FR-25 |
| AC-10 | **Given** summaries in each of `failed`, `unusable` and `cap_reached`, **then** each shows the backend `summaryReason` verbatim with the error/warning style, the `fallbackSummary` under it tagged `Automatic`, and the field diff is visible. | FR-21, FR-22 |
| AC-11 | **Given** a delisting and a relisting, **then** the badges "Delisted" and "Relisted" are shown, with the templated summary tagged "Automatic". | FR-20, FR-21 |
| AC-12 | **Given** 250 snapshots — seeded either by a mocked API in a component test (MSW / a stubbed `fetch` returning 100 + 100 + 50 items and `X-Next-Cursor` headers) or by an integration seed script inserting poll rows directly into Postgres — **then** 100 load initially. "Load older" adds 100 more, then 50, then shows "No older snapshots" (no `X-Next-Cursor` header). | FR-24 |
| AC-13 | **Given** `/competitors/never-added`, **then** "Competitor not found" with a back link. | FR-16 |
| AC-14 | **Given** a listing description **and** a summary (the mock LLM echoes listing text) containing `<script>alert(1)</script>`, **then** both are rendered as literal text and no script runs. | FR-6 |
| AC-15 | **Given** keyboard-only navigation, **then** the form, links, Remove, Load older and "Show changes only" are reachable and operable. | FR-7, FR-9, FR-24, FR-27 |
| AC-16 | **Given** a removed competitor with history, **when** I open `/competitors/{id}`, **then** "Competitor not found" is shown with a back link; **when** I add the id again from the list and reopen it, **then** the old history is shown. | FR-16 |
| AC-20 | **Given** a snapshot with `changes=[{field:"tagline", before:"Simple CRM", after:null}]`, **then** the change list shows "Tagline removed (was "Simple CRM")". | FR-30 |
| AC-17 | **Given** a timeline with 4 changes among 250 snapshots, **when** I enable "Show changes only", **then** only the 4 changed snapshots are listed, newest first. | FR-27 |
| AC-18 | **Given** the two views compared with FR-28, **then** every listed item is visible (covered by the Playwright journeys in `tests/e2e`). | FR-28 |
| AC-19 | **Given** a `failed` snapshot whose `fallbackSummary` is null (e.g. an older row), **then** only the reason and the diff are shown — no empty `Automatic` block. | FR-21 |

## 7. API / Data contracts

The UI consumes, unchanged:

- `GET /api/competitors` → `Competitor[]` (PRD-001 §7)
- `POST /api/competitors`, `DELETE /api/competitors/{id}`, `GET /api/competitors/{id}`
- `GET /api/competitors/{id}/snapshots?limit=&before=&changedOnly=` → `Snapshot[]` (PRD-003 §7), next cursor in the `X-Next-Cursor` response header (the nginx proxy and CORS settings must not strip it; same-origin `/api` keeps it readable)
- `GET /api/stats` (optional footer)
- Errors: `{"error": {"code", "message", "details"?}}` (PRD-001 FR-8)

TypeScript types (in `src/types/api.ts`):

```ts
export type CompetitorStatus = 'pending' | 'active' | 'delisted' | 'not_found' | 'unreachable';
export type Outcome = 'ok' | 'partial' | 'not_found' | 'failed';
export type ChangeKind = 'baseline' | 'none' | 'content' | 'delisted' | 'relisted' | 'unknown';
export type SummaryStatus =
  | 'ready' | 'pending' | 'not_needed' | 'baseline'
  | 'poll_failed' | 'failed' | 'unusable' | 'cap_reached';
export type SummarySource = 'llm' | 'cache' | 'template';
export type ListingField = 'title' | 'tagline' | 'price' | 'description';

export interface Competitor {
  id: string; status: CompetitorStatus; addedAt: string; firstSeenAt: string | null;
  lastPolledAt: string | null; lastChangeAt: string | null;
  changedInLast24h: boolean; consecutiveFailures: number;
}
export interface ApiError { error: { code: 'validation_error' | 'invalid_id' | 'already_tracked' | 'not_found' | 'internal'; message: string; details?: unknown[] } }
export interface FieldChange { field: ListingField; before: string | null; after: string | null; }
export interface Snapshot {
  fetchedAt: string; outcome: Outcome;
  title: string | null; tagline: string | null; price: string | null; description: string | null;
  missingFields: ListingField[]; changed: boolean; changeKind: ChangeKind; changes: FieldChange[];
  summary: string | null; summaryStatus: SummaryStatus; summarySource: SummarySource | null;
  summaryReason: string | null; fallbackSummary: string | null; error: { kind: string; attempts: number; httpStatus?: number | null } | null;
}
```

## 8. Edge Cases & Error Handling

| Case | Handling |
|---|---|
| Unknown enum value from a newer backend | Render a neutral badge with the raw value (exhaustive `switch` with a typed fallback). Never crash. |
| Very long description | Clamp to 4 lines with "Show more". |
| Competitor removed in another tab while its timeline is open | The next refresh gets `404` → the page switches to "Competitor not found" (FR-16). |
| Slow API | Keep the previous data visible (`placeholderData`) and show a subtle "Updating…" indicator. |
| Clock difference between browser and server | Use server timestamps. Relative times may be slightly off, which is acceptable. |
| Duplicate submissions (double click) | The button is disabled while the mutation is pending. |

## 9. Non-functional requirements

- TypeScript `strict`, ESLint with `@typescript-eslint` recommended rules, Prettier. No `any`.
- First load < 1 s locally. The bundle has no UI library.
- Accessibility: `<table>` with `<th scope>`, `<label for>`, `aria-live="polite"` on the summary area for pending → ready updates, visible focus states, and colour never the only signal.
- Polling stops when the tab is hidden (TanStack default `refetchIntervalInBackground: false`).

## 10. Out of Scope

Design system, dark mode, i18n, charts, free-text search and filters other than "Show changes only", settings page, SSE/WebSocket.

## 11. Dependencies

Backend API (PRD-001, PRD-003, PRD-004), nginx proxy in compose (PRD-006), [ADR-009](../adrs/adr-009-react-vite-frontend.md).

## 12. Open Questions

| # | Question | Status / decision |
|---|---|---|
| OQ-1 | Collapse runs of unchanged snapshots into "N unchanged checks"? | **Decided:** no — compact rows (all polls stay visible) plus the "Show changes only" toggle (FR-27). |
| OQ-2 | Show the raw `error.kind` codes or friendly text? | **Decided:** the backend's friendly `summaryReason` sentence, with the code in parentheses on the short outcome label (FR-19). |

## 13. Verification plan

- **Component tests (Vitest + React Testing Library):** snapshot card rendering for each `outcome` × `changeKind` × `summaryStatus` combination using fixtures. Form validation. Badge mapping.
- **E2E (Playwright, against `docker compose up`, P2):** add → list → timeline shows a baseline. Remove flow → the timeline shows "Competitor not found"; re-add → history is back (AC-16). FR-28 parity checklist (AC-18). Use source `/control/advance` to create a change and assert the "Changed" badge and summary appear (mock text). Use mock LLM `/control/configure {"failNext": 10}` and assert the failed reason and the diff are visible.
- **Manual:** keyboard navigation pass. Check the 24 h highlight with a seeded DB row.
