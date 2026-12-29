import { readFile } from "node:fs/promises";

import { expect, test, type Locator, type Page } from "@playwright/test";

import {
  applyRuntimeApiScenario,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

async function tabTo(page: Page, target: Locator, limit: number) {
  for (let step = 0; step < limit; step += 1) {
    await page.keyboard.press("Tab");
    if (
      await target.evaluate((element) => element === document.activeElement)
    ) {
      return;
    }
  }
  await expect(target).toBeFocused();
}

function observeLaunchRequests(page: Page): string[] {
  const launchRequests: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (
      request.method() === "POST" &&
      /^\/api\/v1\/control\/runs(?:\/|$)/.test(pathname)
    ) {
      launchRequests.push(pathname);
    }
  });
  return launchRequests;
}

test.describe("runtime-dashboard run flow", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page);
  });

  test("@smoke launches an NL run, monitors tabs, and opens the audit report plus deck", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();

    await applyRuntimeApiScenario(page, "ok", [
      {
        matcher: "/api/v1/control/runs/nl",
        method: "POST",
        body: {
          message: "Fixture launch accepted",
          meta: {
            generated_at: new Date().toISOString(),
            request_id: "playwright-launch-nl",
            source_kinds: ["core_run"],
          },
          run_id: metadata.core_run_id,
          status: "accepted",
        },
      },
    ]);

    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");

    await page.getByTestId("composer-mode-nl").click();
    await page
      .getByTestId("composer-nl-brief")
      .fill(
        "Assess the macro outlook, show blockers first, and replan if evidence quality is low.",
      );

    await page
      .getByTestId(/llm-profile-/)
      .first()
      .click();
    await page
      .getByTestId("composer-nl-data-snapshot")
      .fill(metadata.data_snapshot_artifact_id);
    await page.getByTestId("composer-launch-nl").click();

    await expect(page).toHaveURL(/\/runs\/.+\/overview/, {
      timeout: 30_000,
    });
    await waitForDashboardSurface(page, "run-overview");

    const launchedRunId = /\/runs\/([^/]+)\//.exec(page.url())?.[1];
    if (!launchedRunId) {
      throw new Error(`Could not determine launched run id from ${page.url()}`);
    }

    await page.getByTestId("run-tab-link-governance").click();
    await waitForDashboardSurface(page, "run-governance");

    await page.getByTestId("run-tab-link-workflow").click();
    await waitForDashboardSurface(page, "run-workflow");

    await page.getByTestId("run-tab-link-agents").click();
    await waitForDashboardSurface(page, "run-agents");

    await page.getByTestId("run-tab-link-debug").click();
    await waitForDashboardSurface(page, "run-debug");

    await page.getByTestId("run-tab-link-artifacts").click();
    await waitForDashboardSurface(page, "run-artifacts");

    // Read the selected artifact from the fixture API with its original kind and manifest profile.
    const artifactCard = page.getByTestId(/^artifact-card-/).first();
    await expect(artifactCard).toBeVisible();
    await artifactCard.click();

    const openArtifactLink = page
      .getByRole("link", { name: /Open artifact/i })
      .first();
    await expect(openArtifactLink).toBeVisible();
    await openArtifactLink.click();
    await waitForDashboardSurface(page, "artifact");

    await page.goBack();
    await waitForDashboardSurface(page, "run-artifacts");

    const [report] = await Promise.all([
      page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname ===
          `/api/v1/runs/${launchedRunId}/paper`,
      ),
      page.goto(`/runs/${launchedRunId}/report`),
    ]);
    expect(report.status()).toBe(200);
    await waitForDashboardSurface(page, "run-report");
    await expect(page.getByTestId("run-paper-identity")).toContainText(
      launchedRunId,
    );
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export MACHINE packet" }).click();
    const packetPath = await (await download).path();
    if (!packetPath) throw new Error("Missing downloaded run packet");
    expect(await readFile(packetPath)).toEqual(await report.body());

    // The deck is a sibling of the report in the run inspector.
    await page.goBack();
    await waitForDashboardSurface(page, "run-artifacts");
    const openDeckLink = page.getByRole("link", { name: /Open deck/i });
    await expect(openDeckLink).toBeVisible();
    await openDeckLink.evaluate((element) => {
      element.scrollIntoView({ block: "center", inline: "nearest" });
    });
    await openDeckLink.click();
    await expect(page).toHaveURL(new RegExp(`/runs/${launchedRunId}/deck`));
    await expect(page.getByTestId("run-deck-page")).toBeVisible();
    await expect(page.getByTestId("run-deck-slide-evidence")).toBeVisible();
  });

  test("keeps the focused run through virtualization and pointer movement", async ({
    page,
  }) => {
    const { core_run_id: target } = readFixtureMetadata();
    await page.route(/\/api\/v1\/runs\?/, async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as {
        runs: { run_id: string }[];
        page: { limit: number };
      };
      const sample = body.runs.find((row) => row.run_id === target);
      if (!sample) throw new Error("Core run absent from fixture");
      const runs = Array.from({ length: 50 }, (_, index) => ({
        ...sample,
        run_id: index === 23 ? target : `focus-row-${index}`,
      }));
      await route.fulfill({
        response,
        json: {
          ...body,
          page: { ...body.page, count: runs.length, total: runs.length },
          runs,
        },
      });
    });
    await page.goto("/runs");
    await waitForDashboardSurface(page, "runs-list");
    const row = (index: number) =>
      page.locator(`[data-run-row-id][data-index="${index}"]`);
    await row(0).focus();
    for (let index = 1; index <= 23; index += 1) {
      await page.keyboard.press("ArrowDown");
      await expect(row(index)).toBeFocused();
    }
    await expect(row(0)).toHaveCount(0);
    await expect(row(23)).toHaveAttribute("data-run-row-id", target);
    await row(22).hover();
    await expect(row(23)).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(
      (url) => url.pathname === `/runs/${target}/overview`,
    );
  });

  test("supports blocked-run replan and explorer-driven comparison", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();

    await page.goto("/runs");
    await waitForDashboardSurface(page, "runs-list");
    await expect(
      page.getByRole("link", { name: metadata.core_run_id }),
    ).toBeVisible();

    await page.getByRole("link", { name: metadata.core_run_id }).click();

    await expect(page).toHaveURL(
      new RegExp(`/runs/${metadata.core_run_id}/overview`),
    );
    await waitForDashboardSurface(page, "run-overview");
    await expect(page.getByTestId("run-replan-link")).toBeVisible();

    await page.getByTestId("run-replan-link").click();
    await expect(page).toHaveURL(
      new RegExp(`/compose\\?fromRun=${metadata.core_run_id}`),
    );
    await waitForDashboardSurface(page, "composer");
    await expect(page.getByTestId("composer-operator-brief")).toBeVisible();

    await page.goto(
      `/runs/compare?base=${metadata.core_run_id}&target=${metadata.core_run_id_secondary}`,
    );
    await waitForDashboardSurface(page, "run-compare");
    await expect(page.locator("main table").first()).toBeVisible();
  });

  test("quick analysis opens Clerk without launching a run", async ({
    page,
  }) => {
    const launchRequests = observeLaunchRequests(page);
    await page.goto("/welcome");

    const quickAnalysis = page.getByRole("link", { name: "Quick Analysis" });
    await expect(quickAnalysis).toHaveAttribute("href", "/?mode=clerk");
    await tabTo(page, quickAnalysis, 12);
    await page.keyboard.press("Enter");

    await expect(page).toHaveURL("/");
    await expect(page.getByRole("log")).toBeVisible();
    await expect(page.getByRole("main")).toBeFocused();
    expect(launchRequests).toEqual([]);
  });

  for (const viewport of [
    { width: 390, height: 844 },
    { width: 1440, height: 900 },
  ]) {
    test(`blocked-run replan keeps keyboard context at ${viewport.width}px`, async ({
      page,
    }) => {
      const { core_run_id: runId } = readFixtureMetadata();
      const launchRequests = observeLaunchRequests(page);
      await page.setViewportSize(viewport);
      await page.goto(`/runs/${runId}/overview`);
      await waitForDashboardSurface(page, "run-overview");

      const replan = page.getByRole("link", { name: /^replan$/i });
      await expect(replan).toHaveAttribute("href", `/compose?fromRun=${runId}`);
      await tabTo(page, replan, 50);
      await page.keyboard.press("Enter");
      await expect(page).toHaveURL(`/compose?fromRun=${runId}`);
      await waitForDashboardSurface(page, "composer");

      await expect(page.getByRole("main")).toBeFocused();
      const brief = page.getByTestId("composer-operator-brief");
      await expect(brief).toBeVisible();
      await tabTo(page, brief, 20);
      expect(launchRequests).toEqual([]);
    });
  }
});
