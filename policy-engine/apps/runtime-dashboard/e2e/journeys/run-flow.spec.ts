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

  test("@smoke launches an NL run, exports the audit report, and refuses an unbound deck", async ({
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
          effective_execution_profile: "dev",
          job_id: "playwright-launch-nl-job",
          run_id: metadata.core_run_id,
          status: "accepted",
        },
      },
    ]);

    const authSessionResponsePromise = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return (
        url.pathname === "/api/v1/auth/me" &&
        response.request().method() === "GET"
      );
    });
    await page.goto("/compose");
    const authSessionResponse = await authSessionResponsePromise;
    expect(authSessionResponse.ok()).toBe(true);
    const authSession = (await authSessionResponse.json()) as {
      control_actor_ref?: string;
      auth_session_revision?: string;
    };
    expect(authSession.control_actor_ref).toMatch(/^sha256:[a-f0-9]{64}$/u);
    expect(authSession.auth_session_revision).toMatch(/^sha256:[a-f0-9]{64}$/u);
    await waitForDashboardSurface(page, "composer");
    const discardDraft = page.getByRole("button", {
      name: "Discard draft",
      exact: true,
    });
    if (await discardDraft.isVisible().catch(() => false)) {
      await discardDraft.click();
      await expect(discardDraft).toHaveCount(0);
    }

    await page.getByTestId("composer-mode-nl").click();
    await page
      .getByTestId("composer-nl-brief")
      .fill(
        "Assess the macro outlook, show blockers first, and replan if evidence quality is low.",
      );

    const selectedProfile = page.getByTestId(/llm-profile-/).first();
    await selectedProfile.click();
    await expect(selectedProfile).toHaveAttribute("aria-pressed", "true");
    await page
      .getByTestId("composer-nl-data-snapshot")
      .fill(metadata.data_snapshot_artifact_id);
    await expect(selectedProfile).toHaveAttribute("aria-pressed", "true");
    await page.getByTestId("composer-launch-nl").click();

    await expect(page).toHaveURL(/\/runs\/.+\/overview/, {
      timeout: 30_000,
    });
    await waitForDashboardSurface(page, "run-overview");

    const launchedRunId = /\/runs\/([^/]+)\//.exec(page.url())?.[1];
    if (!launchedRunId) {
      throw new Error(`Could not determine launched run id from ${page.url()}`);
    }
    expect(launchedRunId).toBe(metadata.core_run_id);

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
    const deckPaperResponsePromise = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return (
        response.request().method() === "GET" &&
        decodeURIComponent(url.pathname) ===
          `/api/v1/runs/${launchedRunId}/paper`
      );
    });
    await openDeckLink.click();
    await expect(page).toHaveURL(new RegExp(`/runs/${launchedRunId}/deck`));
    const deckPaperResponse = await deckPaperResponsePromise;
    expect(deckPaperResponse.status()).toBe(200);
    const deckPaper = (await deckPaperResponse.json()) as {
      basis_binding?: {
        binding_status?: string;
        decision_validity_status?: string;
        issues?: string[];
        predicate_class?: string;
      };
      run?: { run_id?: string };
    };
    expect(deckPaper.run?.run_id).toBe(launchedRunId);
    expect(deckPaper.basis_binding).toMatchObject({
      binding_status: "limited",
      decision_validity_status: "not_established",
      predicate_class: "not_established",
    });
    expect(deckPaper.basis_binding?.issues).toContain(
      "decision_packet_not_registered",
    );
    const unavailableDeck = page.getByTestId("run-deck-basis-unestablished");
    await expect(unavailableDeck).toBeVisible();
    await expect(unavailableDeck).toHaveAttribute(
      "data-run-deck-basis-reason",
      "run_paper_basis_not_current",
    );
    await expect(unavailableDeck).toHaveAttribute(
      "data-run-deck-basis-may-authorize",
      "false",
    );
    await expect(unavailableDeck).toContainText("Run deck is unavailable.");
    await expect(unavailableDeck).toContainText("limited");
    await expect(unavailableDeck).toContainText("No");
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
