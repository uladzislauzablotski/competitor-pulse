import { defineConfig, devices } from "@playwright/test";

// E2E runs against the full stack started with `make up` (docker compose). The suite drives the
// bundled listing-source simulator and mock LLM through their /control endpoints and resets the database
// in global setup — it is destructive for local data, like `make live-test`.
export default defineConfig({
  testDir: "./tests/e2e",
  globalSetup: "./tests/e2e/global-setup.ts",
  fullyParallel: false,
  workers: 1, // one shared source/LLM/DB: scenarios must not interleave
  retries: 0,
  timeout: 90_000,
  expect: { timeout: 20_000 },
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report" }]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:5173",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
