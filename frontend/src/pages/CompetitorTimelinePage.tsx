import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { ApiError } from "../api/client";
import { ErrorState, StatusBadge, Time } from "../components/common";
import { SnapshotRow } from "../components/SnapshotRow";
import { useCompetitor, useSnapshots } from "../hooks/queries";

export function CompetitorTimelinePage() {
  const { id = "" } = useParams();
  const [changedOnly, setChangedOnly] = useState(false);
  const competitor = useCompetitor(id);
  const notFound = competitor.error instanceof ApiError && competitor.error.status === 404;
  const snapshots = useSnapshots(id, changedOnly, !notFound);

  if (notFound) {
    return (
      <main>
        <p>
          <Link to="/">← All competitors</Link>
        </p>
        <h1>Competitor not found</h1>
        <p className="muted">"{id}" is not tracked. Add it from the list to start (or resume) tracking.</p>
      </main>
    );
  }

  const items = snapshots.data?.pages.flatMap((page) => page.items) ?? [];

  return (
    <main>
      <p>
        <Link to="/">← All competitors</Link>
      </p>
      <h1>{id}</h1>
      {competitor.isPending && <p>Loading…</p>}
      {competitor.isError && (
        <ErrorState error={competitor.error} onRetry={() => void competitor.refetch()} />
      )}
      {competitor.data && (
        <p className="meta">
          <StatusBadge competitor={competitor.data} /> Added <Time iso={competitor.data.addedAt} /> · Last
          checked <Time iso={competitor.data.lastPolledAt} fallback="Not yet" /> · Last change{" "}
          <Time iso={competitor.data.lastChangeAt} fallback="Never" />
        </p>
      )}

      <label className="toggle">
        <input type="checkbox" checked={changedOnly} onChange={(e) => setChangedOnly(e.target.checked)} />{" "}
        Show changes only
      </label>

      {snapshots.isError && <ErrorState error={snapshots.error} onRetry={() => void snapshots.refetch()} />}
      {snapshots.isPending && !notFound && <p>Loading…</p>}
      {snapshots.isSuccess && items.length === 0 && (
        <p className="muted">
          {changedOnly ? "No changes recorded yet." : "No snapshots yet — the first check is scheduled."}
        </p>
      )}
      <ol className="timeline">
        {items.map((s) => (
          <SnapshotRow key={s.id} snapshot={s} />
        ))}
      </ol>
      {snapshots.hasNextPage ? (
        <button
          type="button"
          onClick={() => void snapshots.fetchNextPage()}
          disabled={snapshots.isFetchingNextPage}
        >
          {snapshots.isFetchingNextPage ? "Loading…" : "Load older"}
        </button>
      ) : (
        items.length > 0 && <p className="muted">No older snapshots</p>
      )}
    </main>
  );
}
