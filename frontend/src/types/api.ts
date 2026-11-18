// Mirror of the backend contract (architecture §10). Adding a backend enum value must break the build
// until the UI handles it (exhaustive switches with `never`).

export type CompetitorStatus = "pending" | "active" | "delisted" | "not_found" | "unreachable";
export type PollOutcome = "ok" | "partial" | "not_found" | "failed";
export type ChangeKind = "baseline" | "none" | "content" | "delisted" | "relisted" | "unknown";
export type SummaryStatus =
  | "ready"
  | "pending"
  | "not_needed"
  | "baseline"
  | "poll_failed"
  | "failed"
  | "unusable"
  | "cap_reached";
export type SummarySource = "llm" | "cache" | "template";
export type ListingField = "title" | "tagline" | "price" | "description";

export interface Competitor {
  id: string;
  status: CompetitorStatus;
  addedAt: string;
  firstSeenAt: string | null;
  lastPolledAt: string | null;
  lastChangeAt: string | null;
  changedInLast24h: boolean;
  consecutiveFailures: number;
}

export interface FieldChange {
  field: ListingField;
  before: string | null;
  after: string | null;
}

export interface Snapshot {
  id: number;
  fetchedAt: string;
  outcome: PollOutcome;
  title: string | null;
  tagline: string | null;
  price: string | null;
  description: string | null;
  missingFields: ListingField[];
  changed: boolean;
  changeKind: ChangeKind;
  changes: FieldChange[];
  summary: string | null;
  summaryStatus: SummaryStatus;
  summarySource: SummarySource | null;
  summaryReason: string | null;
  fallbackSummary: string | null;
  error: { kind: string; attempts: number; httpStatus: number | null } | null;
}

export interface ApiErrorBody {
  error: { code: string; message: string; details?: unknown[] };
}

/**
 * Exhaustiveness helper: a new backend enum value is a compile error (the argument is `never`),
 * but at runtime the UI degrades to showing the raw value instead of crashing.
 */
export function unhandled(value: never): string {
  console.warn("Unhandled API value", value);
  return String(value);
}
