import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import { ApiError } from "../api/client";
import { ErrorState, StatusBadge, Time } from "../components/common";
import { useAddCompetitor, useCompetitors, useRemoveCompetitor, useStats } from "../hooks/queries";

const ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;

function AddCompetitorForm() {
  const [value, setValue] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const add = useAddCompetitor();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const id = value.trim();
    if (!ID_PATTERN.test(id)) {
      setMessage("Use 1–100 letters, digits, '.', '_' or '-', starting with a letter or digit.");
      return;
    }
    setMessage(null);
    add.mutate(id, {
      onSuccess: () => setValue(""),
      onError: (error) =>
        setMessage(error instanceof ApiError && error.status === 409 ? "Already tracked" : error.message),
    });
  };

  return (
    <form onSubmit={submit} className="add-form" noValidate>
      <label htmlFor="competitor-id">Competitor id</label>
      <input
        id="competitor-id"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="e.g. acme-crm"
        aria-invalid={message !== null}
        aria-describedby="add-message"
      />
      <button type="submit" disabled={add.isPending}>
        {add.isPending ? "Adding…" : "Add"}
      </button>
      <span id="add-message" role="status" className="form-message">
        {message}
      </span>
    </form>
  );
}

function StatsFooter() {
  const stats = useStats();
  if (!stats.data) return null;
  return (
    <footer className="muted">
      AI summaries today: {stats.data.llm.callsToday} / {stats.data.llm.dailyCap}
    </footer>
  );
}

export function CompetitorListPage() {
  const competitors = useCompetitors();
  const remove = useRemoveCompetitor();

  const onRemove = (id: string) => {
    if (window.confirm(`Stop tracking ${id}? Its history is kept and comes back if you add it again.`)) {
      remove.mutate(id, {
        onError: (error) => window.alert(`Could not remove ${id}: ${error.message}`),
      });
    }
  };

  return (
    <main>
      <h1>CompetitorPulse</h1>
      <AddCompetitorForm />
      {competitors.isPending && <p>Loading…</p>}
      {competitors.isError && (
        <ErrorState error={competitors.error} onRetry={() => void competitors.refetch()} />
      )}
      {competitors.data?.length === 0 && <p className="muted">No competitors tracked yet. Add one above.</p>}
      {competitors.data && competitors.data.length > 0 && (
        <table>
          <thead>
            <tr>
              <th scope="col">Competitor</th>
              <th scope="col">Status</th>
              <th scope="col">Last checked</th>
              <th scope="col">Last change</th>
              <th scope="col">Changed (24h)</th>
              <th scope="col">Actions</th>
            </tr>
          </thead>
          <tbody>
            {competitors.data.map((c) => (
              <tr key={c.id} className={c.changedInLast24h ? "changed-recently" : undefined}>
                <td>
                  <Link to={`/competitors/${encodeURIComponent(c.id)}`}>{c.id}</Link>
                </td>
                <td>
                  <StatusBadge competitor={c} />
                </td>
                <td>
                  <Time iso={c.lastPolledAt} fallback="Not yet" />
                </td>
                <td>
                  <Time iso={c.lastChangeAt} fallback="Never" />
                </td>
                <td>
                  {c.changedInLast24h ? (
                    <strong>Changed in last 24h</strong>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </td>
                <td>
                  <button
                    type="button"
                    onClick={() => onRemove(c.id)}
                    disabled={remove.isPending}
                    aria-label={`Remove ${c.id}`}
                  >
                    Remove
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <StatsFooter />
    </main>
  );
}
