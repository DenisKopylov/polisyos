import { expect, test } from "@playwright/test";

import {
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

test.use({ locale: "en-US" });

test("run panel selections follow their registered route and owner", async ({
  page,
}) => {
  const runId = readFixtureMetadata().core_run_id;
  const runOverviewPath = `/runs/${encodeURIComponent(runId)}/overview`;

  await page.setViewportSize({ width: 1440, height: 900 });
  await installDashboardTestState(page, { theme: "light" });
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });
  await page.goto(runOverviewPath);
  await waitForDashboardSurface(page, "run-overview");

  const argumentMap = page.getByTestId("argument-map-panel");
  await expect(argumentMap).not.toBeInViewport();
  await page.getByRole("button", { name: "Find work" }).click();
  const runSurfaces = page
    .getByRole("dialog")
    .getByRole("group", { name: "Run surfaces" });
  await runSurfaces.getByRole("option", { name: /Argument map/i }).click();

  await expect
    .poll(() => new URL(page.url()).searchParams.get("surface"))
    .toBe("argument-map");
  expect(new URL(page.url()).pathname).toBe(runOverviewPath);
  await expect(argumentMap).toBeInViewport();

  await page.reload();
  await waitForDashboardSurface(page, "run-overview");
  await expect
    .poll(() => new URL(page.url()).searchParams.get("surface"))
    .toBe("argument-map");
  await expect(page.getByTestId("argument-map-panel")).toBeInViewport();

  await page.goBack();
  await waitForDashboardSurface(page, "run-overview");
  await expect
    .poll(() => new URL(page.url()).searchParams.has("surface"))
    .toBe(false);

  // A valid child slug on its parent's wrong tab must not jump to another panel.
  await page.goto(`${runOverviewPath}?surface=causal-atlas`);
  await waitForDashboardSurface(page, "run-overview");
  await expect
    .poll(() => new URL(page.url()).searchParams.get("surface"))
    .toBe("causal-atlas");
  await expect(page.getByTestId("causal-atlas-editor")).toHaveCount(0);
  await expect(page.getByTestId("argument-map-panel")).not.toBeInViewport();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeLessThan(8);
});

test("Evidence links preserve run context and targetless entries stay put", async ({
  page,
}) => {
  const runId = readFixtureMetadata().core_run_id;
  const runOverviewPath = `/runs/${encodeURIComponent(runId)}/overview`;

  await page.setViewportSize({ width: 1440, height: 900 });
  await installDashboardTestState(page, { theme: "light" });
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });

  await page.goto(runOverviewPath);
  await waitForDashboardSurface(page, "run-overview");
  await page.getByRole("button", { name: "Find work" }).click();
  await page
    .getByRole("dialog")
    .getByRole("group", { name: "Workspace surfaces" })
    .getByRole("option", { name: "Freshness braid" })
    .click();

  await waitForDashboardSurface(page, "evidence");
  await expect(page.getByTestId("freshness-braid-panel")).toBeVisible();
  expect(new URL(page.url()).pathname).toBe("/evidence");
  expect(new URL(page.url()).searchParams.get("runId")).toBe(runId);
  expect(new URL(page.url()).searchParams.get("surface")).toBe(
    "freshness-braid",
  );

  await page.goto(runOverviewPath);
  await waitForDashboardSurface(page, "run-overview");
  await page.getByRole("button", { name: "Find work" }).click();
  await page
    .getByRole("dialog")
    .getByRole("group", { name: "Workspace surfaces" })
    .getByRole("option", { name: "Connector cards" })
    .click();

  await waitForDashboardSurface(page, "evidence");
  await expect(page.getByTestId("connector-character-cards")).toBeVisible();
  expect(new URL(page.url()).pathname).toBe("/evidence");
  expect(new URL(page.url()).searchParams.get("runId")).toBe(runId);
  expect(new URL(page.url()).searchParams.get("surface")).toBe(
    "connector-cards",
  );

  await page.goto(runOverviewPath);
  await waitForDashboardSurface(page, "run-overview");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.getByRole("button", { name: "Find work" }).click();
  await page
    .getByRole("dialog")
    .getByRole("group", { name: "Run surfaces" })
    .getByRole("option", { name: "Cohort time traveler" })
    .click();

  await expect
    .poll(() => new URL(page.url()).searchParams.get("surface"))
    .toBe("cohort-time-traveler");
  expect(new URL(page.url()).pathname).toBe(runOverviewPath);
  await expect(page.getByTestId("cohort-time-traveler-panel")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeLessThan(8);
});
