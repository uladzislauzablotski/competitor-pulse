import { execFileSync } from "node:child_process";
import { resolve } from "node:path";

import { expect } from "@playwright/test";

const ROOT = resolve(__dirname, "../..");
export const API = process.env.E2E_API_URL ?? "http://localhost:8000";
export const SOURCE = process.env.E2E_SOURCE_URL ?? "http://localhost:4002";
export const LLM = process.env.E2E_LLM_URL ?? "http://localhost:4001";

const TABLES = "polls, summary_jobs, summary_cache, llm_usage, listing_versions, competitors";

/** Run SQL in the compose database (test harness only — the app never needs this). */
export function sql(statement: string): string {
  return execFileSync(
    "docker",
    ["compose", "exec", "-T", "postgres", "psql", "-U", "pulse", "-d", "pulse", "-tAc", statement],
    { cwd: ROOT, encoding: "utf8" },
  ).trim();
}

export function resetDatabase(): void {
  sql(`TRUNCATE ${TABLES} RESTART IDENTITY CASCADE`);
}

async function post(url: string, body: unknown): Promise<unknown> {
  const response = await fetch(url, { method: "POST", body: JSON.stringify(body) });
  return response.json();
}

/** Deterministic source: versions frozen, noise and format variants ON, random failures OFF. */
export async function resetSource(): Promise<void> {
  await post(`${SOURCE}/control/reset`, {});
  await post(`${SOURCE}/control/configure`, {
    versionIntervalSeconds: 0,
    errorRate: 0,
    partialRate: 0,
    slowRate: 0,
    timeoutRate: 0,
  });
}

export async function advance(id: string, steps = 1): Promise<void> {
  await post(`${SOURCE}/control/advance`, { id, steps });
}

export async function resetLlm(): Promise<void> {
  await post(`${LLM}/control/reset`, {});
}

export async function configureLlm(settings: { failNext?: number; latencyMs?: number }): Promise<void> {
  await post(`${LLM}/control/configure`, settings);
}

function pollCount(id: string): number {
  return Number(sql(`select count(*) from polls where competitor_id = '${id}'`) || 0);
}

/** Make a competitor due now and wait until the worker has stored one more poll. */
export async function forcePoll(id: string): Promise<void> {
  const before = pollCount(id);
  sql(`update competitors set next_poll_at = now() where id = '${id}'`);
  await expect.poll(() => pollCount(id), { timeout: 45_000, intervals: [250] }).toBeGreaterThan(before);
}

/** Wait until the competitor has at least one stored poll (the first poll right after adding). */
export async function waitForFirstPoll(id: string): Promise<void> {
  await expect.poll(() => pollCount(id), { timeout: 45_000, intervals: [250] }).toBeGreaterThan(0);
}

/** Skip LLM retry backoff (30 s / 2 min) so failure paths finish within a test. */
export function runQueuedSummaryJobsNow(): void {
  sql("update summary_jobs set next_attempt_at = now() where status in ('queued', 'deferred')");
}

export async function configureSource(settings: Record<string, number | boolean>): Promise<void> {
  await post(`${SOURCE}/control/configure`, settings);
}

export async function llmCallCount(): Promise<number> {
  const stats = (await (await fetch(`${LLM}/control/stats`)).json()) as { callCount: number };
  return stats.callCount;
}

/** Pretend today's LLM budget is already spent (the worker reads llm_usage before every attempt). */
export function exhaustLlmBudget(calls = 2000): void {
  sql(
    `insert into llm_usage (day, calls) values ((now() at time zone 'utc')::date, ${calls}) ` +
      `on conflict (day) do update set calls = excluded.calls`,
  );
}

/** Clone a competitor's latest poll `count` times into the recent past (fast way to get a long timeline). */
export function seedUnchangedPolls(id: string, count: number): void {
  sql(
    `insert into polls (competitor_id, fetched_at, outcome, attempts, version_id, prev_version_id, ` +
      `change_kind, changed, summary_status) ` +
      `select p.competitor_id, p.fetched_at - make_interval(secs => g * 30), 'ok', 1, p.version_id, p.version_id, ` +
      `'none', false, 'not_needed' ` +
      `from (select * from polls where competitor_id = '${id}' order by fetched_at limit 1) p, ` +
      `generate_series(1, ${count}) g`,
  );
}
