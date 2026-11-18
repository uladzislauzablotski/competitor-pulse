import type { ApiErrorBody, Competitor, Snapshot } from "../types/api";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
  }
}

async function request(path: string, init?: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      ...init,
      headers: { "content-type": "application/json", ...init?.headers },
    });
  } catch {
    throw new ApiError(0, "network", "Cannot reach the server. Check your connection and retry.");
  }
  if (!response.ok) {
    let body: Partial<ApiErrorBody> = {};
    try {
      body = (await response.json()) as Partial<ApiErrorBody>;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(
      response.status,
      body.error?.code ?? "http_error",
      body.error?.message ?? `Request failed (HTTP ${response.status}).`,
    );
  }
  return response;
}

export async function listCompetitors(): Promise<Competitor[]> {
  return (await request("/competitors")).json() as Promise<Competitor[]>;
}

export async function getCompetitor(id: string): Promise<Competitor> {
  return (await request(`/competitors/${encodeURIComponent(id)}`)).json() as Promise<Competitor>;
}

export async function addCompetitor(id: string): Promise<Competitor> {
  const response = await request("/competitors", { method: "POST", body: JSON.stringify({ id }) });
  return response.json() as Promise<Competitor>;
}

export async function removeCompetitor(id: string): Promise<void> {
  await request(`/competitors/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export interface SnapshotPage {
  items: Snapshot[];
  nextCursor: string | null;
}

export async function listSnapshots(
  id: string,
  opts: { before?: string | null; changedOnly?: boolean },
): Promise<SnapshotPage> {
  const params = new URLSearchParams({ limit: "100" });
  if (opts.before) params.set("before", opts.before);
  if (opts.changedOnly) params.set("changedOnly", "true");
  const response = await request(`/competitors/${encodeURIComponent(id)}/snapshots?${params.toString()}`);
  return {
    items: (await response.json()) as Snapshot[],
    nextCursor: response.headers.get("X-Next-Cursor"),
  };
}

export interface Stats {
  llm: { callsToday: number; dailyCap: number };
}

export async function getStats(): Promise<Stats> {
  return (await request("/stats")).json() as Promise<Stats>;
}
