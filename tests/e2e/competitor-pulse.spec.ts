/**
 * End-to-end journeys through the real UI (PRD-005), against the running stack.
 * Each test starts from an empty competitor list; the shared source/LLM state is reset per test.
 * Tags link to PRD acceptance criteria.
 */
import { expect, test, type Page } from "@playwright/test";

import {
  advance,
  configureLlm,
  forcePoll,
  resetDatabase,
  resetLlm,
  resetSource,
  runQueuedSummaryJobsNow,
  waitForFirstPoll,
} from "./helpers";

// Every test starts from an empty database: soft-deleted competitors would otherwise bring back
// history (and availability) from a previous test when re-added.
test.beforeEach(async () => {
  resetDatabase();
  await resetSource();
  await resetLlm();
});

async function addCompetitor(page: Page, id: string): Promise<void> {
  await page.goto("/");
  await page.getByLabel("Competitor id").fill(id);
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("link", { name: id, exact: true })).toBeVisible();
}

function snapshot(page: Page, index = 0) {
  return page.locator("ol.timeline > li").nth(index);
}

test("add form validates ids and reports duplicates", { tag: ["@prd-005", "@prd-001"] }, async ({ page }) => {
  await page.goto("/");
  const input = page.getByLabel("Competitor id");

  await input.fill("bad id/x");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("Use 1–100 letters");
  await expect(page.getByText("No competitors tracked yet. Add one above.")).toBeVisible();

  await input.fill("  lumen-docs  ");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("link", { name: "lumen-docs", exact: true })).toBeVisible();
  await expect(input).toHaveValue("");

  await input.fill("lumen-docs");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("status")).toHaveText("Already tracked");
});

test("a new competitor gets its first snapshot with the listing fields", { tag: "@prd-005" }, async ({ page }) => {
  await addCompetitor(page, "acme-crm");
  await waitForFirstPoll("acme-crm");
  await page.reload();
  const row = page.getByRole("row", { name: /acme-crm/ });
  await expect(row.getByText("Listed")).toBeVisible();

  await page.getByRole("link", { name: "acme-crm", exact: true }).click();
  await expect(page.getByRole("heading", { name: "acme-crm" })).toBeVisible();
  const first = snapshot(page);
  await expect(first.getByText("First snapshot", { exact: true })).toBeVisible();
  await expect(first.getByText("Acme CRM")).toBeVisible();
  await expect(first.getByText("$39/mo")).toBeVisible();
  // the source sends "&amp;" variants: the UI shows the decoded text
  await expect(first.getByText("Track leads & deals in one place.")).toBeVisible();
  await expect(first.getByText("First snapshot of this competitor — nothing to compare yet.")).toBeVisible();
});

test("a price change shows the diff and an automatic summary", { tag: "@prd-005" }, async ({ page }) => {
  await addCompetitor(page, "acme-crm");
  await waitForFirstPoll("acme-crm");
  await advance("acme-crm", 2); // $39 → $29
  await forcePoll("acme-crm");

  await page.goto("/");
  const row = page.getByRole("row", { name: /acme-crm/ });
  await expect(row.getByText("Changed in last 24h")).toBeVisible();

  await page.goto("/competitors/acme-crm");
  const latest = snapshot(page);
  await expect(latest.getByText("Changed", { exact: true })).toBeVisible();
  await expect(latest.getByRole("list", { name: "Changes" })).toContainText("Price: $39/mo → $29/mo");
  await expect(latest.getByText("Price dropped from $39/mo to $29/mo (−26%).")).toBeVisible();
  await expect(latest.getByText("Automatic", { exact: true })).toBeVisible();
});

test("a tagline change is summarized by the LLM", { tag: "@prd-004" }, async ({ page }) => {
  await addCompetitor(page, "acme-crm");
  await waitForFirstPoll("acme-crm");
  await advance("acme-crm", 3); // price + tagline: mixed change → one LLM job
  await forcePoll("acme-crm");

  await page.goto("/competitors/acme-crm");
  const latest = snapshot(page);
  await expect(async () => {
    await page.reload();
    await expect(snapshot(page).getByText("AI", { exact: true })).toBeVisible({ timeout: 2_000 });
  }).toPass({ timeout: 30_000 });
  await expect(latest).toContainText("Mock AI summary");
  await expect(latest.getByRole("list", { name: "Changes" })).toContainText(
    "Tagline: Simple CRM for small teams → The CRM small teams love",
  );
});

test("when the LLM fails the user sees why, plus an automatic fallback", { tag: "@prd-004" }, async ({ page }) => {
  await addCompetitor(page, "orbit-hr");
  await waitForFirstPoll("orbit-hr");
  await configureLlm({ failNext: 10 });
  await advance("orbit-hr", 2); // description change → LLM
  await forcePoll("orbit-hr");

  await page.goto("/competitors/orbit-hr");
  await expect(async () => {
    await page.reload();
    await expect(snapshot(page)).toContainText("Retrying the AI summary (attempt 2 of 3) after http_5xx", {
      timeout: 2_000,
    });
  }).toPass({ timeout: 30_000 });

  await expect(async () => {
    runQueuedSummaryJobsNow();
    await page.reload();
    await expect(snapshot(page)).toContainText("The AI summary failed after 3 attempts (http_5xx).", {
      timeout: 2_000,
    });
  }).toPass({ timeout: 45_000 });
  const latest = snapshot(page);
  await expect(latest).toContainText('Description changed from "Onboarding, time off and reviews in one place."');
  await expect(latest.getByText("Automatic", { exact: true })).toBeVisible();
  await expect(latest.getByRole("list", { name: "Changes" })).toBeVisible();
});

test("'Show changes only' hides unchanged snapshots", { tag: "@prd-005" }, async ({ page }) => {
  await addCompetitor(page, "acme-crm");
  await waitForFirstPoll("acme-crm");
  await forcePoll("acme-crm");
  await forcePoll("acme-crm");
  await advance("acme-crm", 2);
  await forcePoll("acme-crm");

  await page.goto("/competitors/acme-crm");
  await expect(page.locator("ol.timeline > li")).toHaveCount(4);
  await expect(page.getByText("No meaningful change since the previous snapshot.")).toHaveCount(2);

  await page.getByLabel("Show changes only").check();
  await expect(page.locator("ol.timeline > li")).toHaveCount(1);
  await expect(snapshot(page).getByText("Changed", { exact: true })).toBeVisible();
});

test("remove asks for confirmation; re-adding restores the history", { tag: ["@prd-001", "@prd-005"] }, async ({ page }) => {
  await addCompetitor(page, "lumen-docs");
  await waitForFirstPoll("lumen-docs");
  await forcePoll("lumen-docs");

  await page.goto("/");
  page.once("dialog", (dialog) => void dialog.dismiss());
  await page.getByRole("button", { name: "Remove lumen-docs" }).click();
  await expect(page.getByRole("link", { name: "lumen-docs", exact: true })).toBeVisible();

  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Remove lumen-docs" }).click();
  await expect(page.getByRole("link", { name: "lumen-docs", exact: true })).toHaveCount(0);

  await page.goto("/competitors/lumen-docs");
  await expect(page.getByRole("heading", { name: "Competitor not found" })).toBeVisible();

  await addCompetitor(page, "lumen-docs");
  await page.getByRole("link", { name: "lumen-docs", exact: true }).click();
  await expect(page.locator("ol.timeline > li")).toHaveCount(2); // history is back
});

test("an id the source does not know is tracked as 'Not found'", { tag: "@prd-001" }, async ({ page }) => {
  await addCompetitor(page, "does-not-exist");
  await waitForFirstPoll("does-not-exist");
  await page.reload();
  const badge = page.getByRole("row", { name: /does-not-exist/ }).getByText("Not found");
  await expect(badge).toBeVisible();
  await expect(badge).toHaveAttribute("title", "Not found at the source — check the id");

  await page.getByRole("link", { name: "does-not-exist", exact: true }).click();
  await expect(snapshot(page)).toContainText("Not listed");
  await expect(snapshot(page)).toContainText("This competitor was not found at the source.");
});

test("unknown routes show a not-found page", async ({ page }) => {
  await page.goto("/nope/nothing");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await page.getByRole("link", { name: "← All competitors" }).click();
  await expect(page.getByRole("heading", { name: "CompetitorPulse" })).toBeVisible();
});
