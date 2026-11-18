import type { FieldChange, ListingField, Snapshot, SummarySource } from "../types/api";
import { unhandled } from "../types/api";
import { Time } from "./common";

const FIELD_LABELS: Record<ListingField, string> = {
  title: "Title",
  tagline: "Tagline",
  price: "Price",
  description: "Description",
};

function sourceLabel(source: SummarySource | null): string {
  switch (source) {
    case "llm":
      return "AI";
    case "cache":
      return "AI · cached";
    case "template":
      return "Automatic";
    case null:
      return "";
    default:
      return unhandled(source);
  }
}

function ChangeBadge({ snapshot }: { snapshot: Snapshot }) {
  switch (snapshot.changeKind) {
    case "content":
      return <span className="badge changed">Changed</span>;
    case "delisted":
      return <span className="badge changed">Delisted</span>;
    case "relisted":
      return <span className="badge changed">Relisted</span>;
    case "baseline":
      return <span className="badge">First snapshot</span>;
    case "none":
      return <span className="muted">No change</span>;
    case "unknown":
      return null;
    default:
      return <span className="badge">{unhandled(snapshot.changeKind)}</span>;
  }
}

function OutcomeLabel({ snapshot }: { snapshot: Snapshot }) {
  switch (snapshot.outcome) {
    case "ok":
      return null;
    case "partial":
      return <span className="badge">Partial response</span>;
    case "not_found":
      return <span className="badge">Not listed</span>;
    case "failed":
      return <span className="badge outcome-failed">Check failed ({snapshot.error?.kind ?? "error"})</span>;
    default:
      return <span className="badge">{unhandled(snapshot.outcome)}</span>;
  }
}

function ChangeLine({ change }: { change: FieldChange }) {
  const label = FIELD_LABELS[change.field];
  if (change.after === null) {
    return (
      <li>
        {label} removed (was <del>{change.before}</del>)
      </li>
    );
  }
  if (change.before === null) {
    return (
      <li>
        {label} added: <strong>{change.after}</strong>
      </li>
    );
  }
  return (
    <li>
      {label}: <del>{change.before}</del> → <strong>{change.after}</strong>
    </li>
  );
}

function Fields({ snapshot }: { snapshot: Snapshot }) {
  const values: Record<ListingField, string | null> = {
    title: snapshot.title,
    tagline: snapshot.tagline,
    price: snapshot.price,
    description: snapshot.description,
  };
  return (
    <dl className="fields">
      {(Object.keys(FIELD_LABELS) as ListingField[]).map((field) => {
        const missing = snapshot.missingFields.includes(field);
        return (
          <div key={field}>
            <dt>{FIELD_LABELS[field]}</dt>
            <dd>
              {values[field] ?? <span className="muted">(missing)</span>}
              {missing && values[field] !== null && (
                <span className="muted"> (not returned this time — showing last known value)</span>
              )}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

function SummaryArea({ snapshot }: { snapshot: Snapshot }) {
  const s = snapshot;
  switch (s.summaryStatus) {
    case "ready":
      return (
        <p className="summary">
          {s.summary} <span className="tag">{sourceLabel(s.summarySource)}</span>
        </p>
      );
    case "pending":
      return (
        <p className="summary pending">
          <span aria-hidden="true">⏳ </span>
          {s.summaryReason}
        </p>
      );
    case "cap_reached":
    case "failed":
    case "unusable":
      return (
        <div className={`summary ${s.summaryStatus === "cap_reached" ? "warning" : "error"}`}>
          <p>{s.summaryReason}</p>
          {s.fallbackSummary && (
            <p>
              {s.fallbackSummary} <span className="tag">Automatic</span>
            </p>
          )}
        </div>
      );
    case "not_needed":
    case "baseline":
    case "poll_failed":
      return <p className="summary muted">{s.summaryReason}</p>;
    default:
      return <p className="summary muted">{s.summaryReason ?? unhandled(s.summaryStatus)}</p>;
  }
}

export function SnapshotRow({ snapshot }: { snapshot: Snapshot }) {
  const s = snapshot;
  const compact = s.changeKind === "none" && s.outcome !== "partial";
  const hasListing = s.outcome === "ok" || s.outcome === "partial";
  return (
    <li className={`snapshot ${compact ? "compact" : ""} outcome-${s.outcome}`}>
      <header>
        <Time iso={s.fetchedAt} /> <OutcomeLabel snapshot={s} /> <ChangeBadge snapshot={s} />
      </header>
      {hasListing && <Fields snapshot={s} />}
      <div aria-live="polite">
        <SummaryArea snapshot={s} />
      </div>
      {s.changes.length > 0 && (
        <ul className="changes" aria-label="Changes">
          {s.changes.map((c) => (
            <ChangeLine key={c.field} change={c} />
          ))}
        </ul>
      )}
    </li>
  );
}
