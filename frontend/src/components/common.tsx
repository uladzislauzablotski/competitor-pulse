import { useEffect, useState } from "react";

import type { Competitor } from "../types/api";
import { unhandled } from "../types/api";

const absolute = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

function relativeText(iso: string, now: number): string {
  const seconds = Math.round((new Date(iso).getTime() - now) / 1000);
  const abs = Math.abs(seconds);
  if (abs < 60) return relative.format(seconds, "second");
  if (abs < 3600) return relative.format(Math.round(seconds / 60), "minute");
  if (abs < 86400) return relative.format(Math.round(seconds / 3600), "hour");
  return relative.format(Math.round(seconds / 86400), "day");
}

export function Time({ iso, fallback = "—" }: { iso: string | null; fallback?: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  if (!iso) return <span className="muted">{fallback}</span>;
  return (
    <time dateTime={iso} title={iso}>
      {absolute.format(new Date(iso))} <span className="muted">({relativeText(iso, now)})</span>
    </time>
  );
}

function statusLabel(c: Competitor): { label: string; tip: string } {
  switch (c.status) {
    case "pending":
      return {
        label: "Pending",
        tip:
          "Waiting for first check" +
          (c.consecutiveFailures > 0 ? ` — ${c.consecutiveFailures} failed attempts so far` : ""),
      };
    case "active":
      return { label: "Listed", tip: "Listed" };
    case "delisted":
      return { label: "Delisted", tip: "No longer listed at the source" };
    case "not_found":
      return { label: "Not found", tip: "Not found at the source — check the id" };
    case "unreachable":
      return { label: "Unreachable", tip: `Source failed ${c.consecutiveFailures} times in a row` };
    default:
      return { label: unhandled(c.status), tip: "" };
  }
}

export function StatusBadge({ competitor }: { competitor: Competitor }) {
  const { label, tip } = statusLabel(competitor);
  return (
    <span className={`badge status-${competitor.status}`} title={tip}>
      {label}
    </span>
  );
}

export function ErrorState({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <div role="alert" className="error">
      {error.message}{" "}
      <button type="button" onClick={onRetry}>
        Retry
      </button>
    </div>
  );
}
