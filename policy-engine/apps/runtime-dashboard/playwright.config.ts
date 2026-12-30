import path from "node:path";
import { fileURLToPath } from "node:url";

import { defineConfig, devices } from "@playwright/test";

const dashboardRoot = path.dirname(fileURLToPath(import.meta.url));
const policyEngineRoot = path.resolve(dashboardRoot, "../..");
const dashboardBuildRoot = path.resolve(
  policyEngineRoot,
  "_build/apps/runtime-dashboard",
);
const fixtureMetadataPath = path.resolve(
  dashboardBuildRoot,
  ".tmp/fixture-runtime.json",
);
const includeQuarantine = process.env.PLAYWRIGHT_INCLUDE_QUARANTINE === "1";
const sourceBoundProfileFixture =
  process.env.POLISYOS_DASHBOARD_SOURCE_BOUND_PROFILE_FIXTURE === "1";
const configuredWebServerTimeoutMs = Number.parseInt(
  process.env.PLAYWRIGHT_WEB_SERVER_TIMEOUT_MS ?? "120000",
  10,
);
const webServerTimeoutMs =
  Number.isSafeInteger(configuredWebServerTimeoutMs) &&
  configuredWebServerTimeoutMs > 0
    ? configuredWebServerTimeoutMs
    : 120_000;
const verifiedClerkFixtureArg = sourceBoundProfileFixture
  ? ""
  : " --include-verified-clerk-session";
const configuredRetries = Number.parseInt(
  process.env.PLAYWRIGHT_RETRIES ?? "0",
  10,
);
const includeRunPaperFixtures =
  process.env.PLAYWRIGHT_INCLUDE_RUN_PAPER_FIXTURES === "1";
const runPaperFixtureArg = includeRunPaperFixtures
  ? " --include-run-paper-fixtures"
  : "";
const includeBoundRunPaperFixture =
  process.env.PLAYWRIGHT_INCLUDE_BOUND_RUN_PAPER_FIXTURE === "1";
const boundRunPaperFixtureArg = includeBoundRunPaperFixture
  ? " --include-bound-run-paper-fixture"
  : "";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  timeout: 60_000,
  workers: 1,
  grepInvert: includeQuarantine ? undefined : /@quarantine/,
  outputDir: path.resolve(dashboardBuildRoot, "test-results"),
  reporter: process.env.CI
    ? [
        ["github"],
        [
          "html",
          {
            open: "never",
            outputFolder: path.resolve(dashboardBuildRoot, "playwright-report"),
          },
        ],
      ]
    : [["list"]],
  retries: Number.isNaN(configuredRetries) ? 0 : configuredRetries,
  use: {
    baseURL: "http://127.0.0.1:5173",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
    testIdAttribute: "data-testid",
  },
  projects: [
    {
      name: "chromium",
      use: {
        ...devices["Desktop Chrome"],
      },
    },
    {
      name: "mobile-chromium",
      testIgnore: /runtime-dashboard\.visual\.spec\.ts/,
      use: {
        ...devices["Pixel 7"],
      },
    },
  ],
  webServer: [
    {
      command: `uv run --extra runtime-http --extra test python apps/runtime-dashboard/scripts/serve_fixture_runtime_api.py --port 8000 --metadata-file ${fixtureMetadataPath}${runPaperFixtureArg}${boundRunPaperFixtureArg}${verifiedClerkFixtureArg}`,
      url: "http://127.0.0.1:8000/health",
      cwd: policyEngineRoot,
      // A healthy process may belong to a different fixture session.
      reuseExistingServer: sourceBoundProfileFixture && !process.env.CI,
      timeout: sourceBoundProfileFixture ? 600_000 : webServerTimeoutMs,
      env: {
        POLISYOS_LLM_SIMULATION_MODE: "1",
      },
    },
    {
      command: "corepack pnpm exec vite --host 127.0.0.1",
      url: "http://127.0.0.1:5173",
      cwd: dashboardRoot,
      reuseExistingServer: !process.env.CI,
      timeout: webServerTimeoutMs,
      env: {
        RUNTIME_API_URL: "http://127.0.0.1:8000",
        VITE_DISABLE_RUNS_LIVE: "true",
      },
    },
  ],
});
