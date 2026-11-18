/**
 * Edge cases through the real UI: hostile source behaviour, LLM budget, auto-refresh, pagination,
 * and how the UI behaves when the API itself misbehaves (network mocking).
 */
import { expect, test, type Page } from "@playwright/test";

import {
  advance,
  configureLlm,
  configureSource,
  exhaustLlmBudget,
  forcePoll,
  llmCallCount,
  resetDatabase,
  resetLlm,
  resetSource,
  seedUnchangedPolls,
  waitForFirstPoll,
} from "./helpers";

test.beforeEach(async () => {
  resetDatabase();
  await resetSource();
  await resetLlm();
});

async function track(page: Page, id: string): Promise<void> {
  await page.goto("/");
  await page.getByLabel("Competitor id").fill(id);
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("link", { name: id, exact: true })).toBeVisible();
  await waitForFirstPoll(id);
}

const rows = (page: Page) => page.locator("ol.timeline > li");
const latest = (page: Page) => rows(page).first();
const statusOf = (page: Page, id: string) => page.getByRole("row", { name: new RegExp(id) }).locator(".badge");

test("a partial response keeps the last known value and says so", { tag: "@prd-003" }, async ({ page }) => {
  await track(page, "lumen-docs");
  await configureSource({ partialNext: 1 });
  await forcePoll("lumen-docs");

  await page.goto("/competitors/lumen-docs");
  const row = latest(page);
  await expect(row.getByText("Partial response")).toBeVisible();
  await expect(row.getByText("(not returned this time — showing last known value)")).toBeVisible();
  await expect(row).toContainText("No meaningful change since the previous snapshot.");
});

test("a failed check is shown with its reason", { tag: "@prd-002" }, async ({ page }) => {
  await track(page, "lumen-docs");
  await configureSource({ failNext: 3 }); // all 3 attempts of the next poll
  await forcePoll("lumen-docs");

  await page.goto("/competitors/lumen-docs");
  const row = latest(page);
  await expect(row.getByText("Check failed (http_5xx)")).toBeVisible();
  await expect(row).toContainText("The listing could not be fetched (http_5xx after 3 attempts).");
  await expect(row.locator("dl.fields")).toHaveCount(0); // no stale fields on a failed poll
});

test("five failed polls make a competitor unreachable; one success recovers it", { tag: "@prd-001" }, async ({ page }) => {
  test.setTimeout(150_000);
  await track(page, "lumen-docs");
  await configureSource({ failNext: 15 }); // 5 polls × 3 attempts (failNext is global: one competitor only)
  for (let i = 0; i < 5; i++) await forcePoll("lumen-docs");

  await page.goto("/");
  await expect(statusOf(page, "lumen-docs")).toHaveText("Unreachable");
  await expect(statusOf(page, "lumen-docs")).toHaveAttribute("title", "Source failed 5 times in a row");

  await forcePoll("lumen-docs");
  await page.reload();
  await expect(statusOf(page, "lumen-docs")).toHaveText("Listed");
  await page.goto("/competitors/lumen-docs");
  await expect(latest(page)).toContainText("No meaningful change since the previous snapshot."); // no false change
});

test("delisting and relisting are shown with automatic summaries", { tag: "@prd-003" }, async ({ page }) => {
  await track(page, "ferry-pay");
  await advance("ferry-pay", 2); // delisted
  await forcePoll("ferry-pay");

  await page.goto("/");
  await expect(statusOf(page, "ferry-pay")).toHaveText("Delisted");
  await page.goto("/competitors/ferry-pay");
  await expect(latest(page).getByText("Delisted", { exact: true })).toBeVisible();
  await expect(latest(page)).toContainText("FerryPay is no longer listed at the source.");
  await expect(latest(page).getByText("Not listed")).toBeVisible();

  await forcePoll("ferry-pay"); // still delisted
  await page.reload();
  await expect(latest(page)).toContainText("Still not listed at the source.");

  await advance("ferry-pay", 2); // back, same content
  await forcePoll("ferry-pay");
  await page.reload();
  await expect(latest(page).getByText("Relisted", { exact: true })).toBeVisible();
  await expect(latest(page)).toContainText("FerryPay is listed at the source again.");
  await expect(latest(page).getByText("Automatic", { exact: true })).toBeVisible();
});

test("a repeated A/B tagline flip is served from the cache", { tag: "@prd-004" }, async ({ page }) => {
  await track(page, "north-analytics");
  const before = await llmCallCount();
  for (let flip = 0; flip < 3; flip++) {
    await advance("north-analytics", 1);
    await forcePoll("north-analytics");
    await page.goto("/competitors/north-analytics");
    await expect(async () => {
      await page.reload();
      await expect(latest(page).locator(".tag")).toBeVisible({ timeout: 1_000 });
    }).toPass({ timeout: 30_000 });
  }
  await expect(latest(page).getByText("AI · cached", { exact: true })).toBeVisible();
  expect(await llmCallCount()).toBe(before + 2);
});

test("an exhausted daily AI budget is explained and nothing calls the LLM", { tag: "@prd-004" }, async ({ page }) => {
  await track(page, "acme-crm");
  exhaustLlmBudget();
  const before = await llmCallCount();
  await advance("acme-crm", 3); // price + tagline → needs the LLM
  await forcePoll("acme-crm");

  await page.goto("/competitors/acme-crm");
  await expect(async () => {
    await page.reload();
    await expect(latest(page)).toContainText("Daily AI budget (2000 calls) reached", { timeout: 1_000 });
  }).toPass({ timeout: 30_000 });
  await expect(latest(page)).toContainText("Price dropped from $39/mo to $29/mo (−26%).");
  await expect(latest(page).locator(".summary.warning .tag")).toHaveText("Automatic");
  expect(await llmCallCount()).toBe(before);
});

test("a pending summary turns into the AI summary without reloading", { tag: "@prd-005" }, async ({ page }) => {
  await track(page, "acme-crm");
  await configureLlm({ latencyMs: 4_000 });
  await advance("acme-crm", 3);
  await forcePoll("acme-crm");

  await page.goto("/competitors/acme-crm");
  await expect(latest(page)).toContainText("Summary is being generated.");
  // no reload: the 15 s auto-refresh must pick up the result
  await expect(latest(page).getByText("AI", { exact: true })).toBeVisible({ timeout: 35_000 });
});

test("'Load older' pages through a long history without gaps", { tag: "@prd-005" }, async ({ page }) => {
  await track(page, "lumen-docs");
  seedUnchangedPolls("lumen-docs", 130);

  await page.goto("/competitors/lumen-docs");
  await expect(rows(page)).toHaveCount(100);
  await page.getByRole("button", { name: "Load older" }).click();
  await expect(rows(page)).toHaveCount(131);
  await expect(page.getByText("No older snapshots")).toBeVisible();
  await expect(page.getByRole("button", { name: "Load older" })).toHaveCount(0);

  const stamps = await rows(page).locator("header time").evaluateAll((els) =>
    els.map((el) => el.getAttribute("datetime") ?? ""),
  );
  expect(stamps).toEqual([...stamps].sort().reverse()); // newest first across both pages
});

test("when the API is down the list shows an error and recovers on Retry", { tag: "@prd-005" }, async ({ page }) => {
  let fail = true;
  await page.route("**/api/competitors", (route) =>
    fail
      ? route.fulfill({ status: 503, json: { error: { code: "internal", message: "Database unavailable." } } })
      : route.fallback(),
  );
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("Database unavailable.", { timeout: 30_000 });

  fail = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText("No competitors tracked yet. Add one above.")).toBeVisible();
});

test("third-party listing text is rendered as text, never as HTML", { tag: "@prd-005" }, async ({ page }) => {
  const evil = '<img src=x onerror="window.__xss=1"><b>bold</b>';
  await page.route("**/api/competitors/xss-crm", (route) =>
    route.fulfill({
      json: {
        id: "xss-crm",
        status: "active",
        addedAt: "2026-11-17T10:00:00Z",
        firstSeenAt: "2026-11-17T10:00:00Z",
        lastPolledAt: "2026-11-17T10:00:00Z",
        lastChangeAt: null,
        changedInLast24h: false,
        consecutiveFailures: 0,
      },
    }),
  );
  await page.route("**/api/competitors/xss-crm/snapshots*", (route) =>
    route.fulfill({
      json: [
        {
          id: 1,
          fetchedAt: "2026-11-17T10:00:00Z",
          outcome: "ok",
          title: evil,
          tagline: "t",
          price: "$1/mo",
          description: "d",
          missingFields: [],
          changed: true,
          changeKind: "content",
          changes: [{ field: "title", before: "old", after: evil }],
          summary: evil,
          summaryStatus: "ready",
          summarySource: "llm",
          summaryReason: null,
          fallbackSummary: null,
          error: null,
        },
      ],
    }),
  );
  await page.goto("/competitors/xss-crm");
  await expect(latest(page).getByText(evil).first()).toBeVisible();
  await expect(page.locator("ol.timeline img")).toHaveCount(0);
  expect(await page.evaluate(() => (window as unknown as { __xss?: number }).__xss)).toBeUndefined();
});

test("a failed removal is reported and the competitor stays", { tag: "@prd-005" }, async ({ page }) => {
  await track(page, "lumen-docs");
  await page.route("**/api/competitors/lumen-docs", (route) =>
    route.request().method() === "DELETE"
      ? route.fulfill({ status: 500, json: { error: { code: "internal", message: "Internal server error." } } })
      : route.fallback(),
  );
  await page.goto("/");
  const messages: string[] = [];
  page.on("dialog", (dialog) => {
    messages.push(dialog.message());
    void dialog.accept();
  });
  await page.getByRole("button", { name: "Remove lumen-docs" }).click();
  await expect.poll(() => messages.length).toBe(2); // confirm + error alert
  expect(messages[1]).toBe("Could not remove lumen-docs: Internal server error.");
  await expect(page.getByRole("link", { name: "lumen-docs", exact: true })).toBeVisible();
});
