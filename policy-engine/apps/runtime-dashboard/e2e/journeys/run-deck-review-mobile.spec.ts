import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

import {
  expect,
  test,
  type Locator,
  type Page,
  type TestInfo,
} from "@playwright/test";

import { runDetailsSchema } from "../../src/api/validators";
import {
  classifyVisualRunDiagnostic,
  createVisualRunDiagnosticFacts,
  type VisualRunDiagnosticFacts,
} from "../../src/test/visualRunDiagnostic";

import {
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

function asRecord(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value as Record<string, unknown>;
}

function asString(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} must be a non-empty string`);
  }
  return value;
}

const RUN_DECK_TEST_TITLE =
  "keeps the run deck keyboard and print route accessible on a narrow screen";
const runDeckDiagnosticByPage = new WeakMap<Page, VisualRunDiagnosticFacts>();

async function attachRunDeckDiagnostic(page: Page, testInfo: TestInfo) {
  const facts = runDeckDiagnosticByPage.get(page);
  if (!facts) {
    return;
  }
  await testInfo.attach("visual-check-diagnostic.json", {
    body: JSON.stringify(
      {
        schema_version: "policyos.visual-check-diagnostic.v1",
        route: "run-deck",
        endpoint: "GET /api/v1/runs/{run_id}",
        surface_selector: '[data-testid="run-deck-root"]',
        test_status: testInfo.status,
        facts,
        result: classifyVisualRunDiagnostic(facts),
      },
      null,
      2,
    ),
    contentType: "application/json",
  });
}

async function tabUntilFocused(page: Page, target: Locator, maxTabs: number) {
  await expect(target).toBeVisible();
  for (let index = 0; index < maxTabs; index += 1) {
    await page.keyboard.press("Tab");
    if (
      await target.evaluate((element) => element === document.activeElement)
    ) {
      return;
    }
  }
  throw new Error(`Could not reach the target with Tab in ${maxTabs} steps.`);
}

async function expectNoHorizontalPageOverflow(page: Page) {
  await expect
    .poll(() =>
      page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
      ),
    )
    .toBeLessThanOrEqual(0);
}

test.describe("bound run-paper review and mobile run deck", () => {
  test.beforeEach(async ({ page }, testInfo) => {
    const diagnostic =
      testInfo.title === RUN_DECK_TEST_TITLE
        ? createVisualRunDiagnosticFacts()
        : undefined;
    if (diagnostic) {
      runDeckDiagnosticByPage.set(page, diagnostic);
      diagnostic.browser = "ready";
      page.on("pageerror", () => {
        diagnostic.client_error_count += 1;
      });
    }
    try {
      if (diagnostic) {
        const metadata = readFixtureMetadata();
        if (!metadata.run_paper_bound_run_id) {
          throw new Error("the bound run-deck fixture is unavailable");
        }
        diagnostic.fixture = "ready";
      }
      await installDashboardTestState(page);
      await page.addInitScript(() => {
        window.localStorage.setItem("polisyos.runtime.locale", "en");
      });
    } catch (error) {
      if (diagnostic) {
        if (diagnostic.fixture !== "ready") {
          diagnostic.fixture = "unavailable";
        } else {
          diagnostic.browser = "unavailable";
        }
      }
      throw error;
    }
  });

  test.afterEach(async ({ page }, testInfo) => {
    await attachRunDeckDiagnostic(page, testInfo);
  });

  test("renders the observed packet authority abstention and exports exact bytes", async ({
    page,
  }) => {
    const runId = readFixtureMetadata().run_paper_bound_run_id;
    if (!runId) {
      throw new Error("the bound S2 run-paper fixture is unavailable");
    }

    const paperPath = `/api/v1/runs/${encodeURIComponent(runId)}/paper`;
    const responsePromise = page.waitForResponse((response) => {
      const request = response.request();
      return (
        request.method() === "GET" &&
        decodeURIComponent(new URL(response.url()).pathname) === paperPath
      );
    });
    await page.goto(`/runs/${encodeURIComponent(runId)}/report`);
    await waitForDashboardSurface(page, "run-report");

    const response = await responsePromise;
    expect(response.status()).toBe(200);
    const packetBytes = await response.body();
    const packet = asRecord(
      JSON.parse(packetBytes.toString("utf8")) as unknown,
      "run-paper packet",
    );
    const run = asRecord(packet.run, "run-paper run");
    const caseRecord = asRecord(packet.case_record, "run-paper case record");
    const projectionHash = asString(
      packet.projection_hash,
      "run-paper projection hash",
    );

    expect(run.run_id).toBe(runId);
    expect(projectionHash).toMatch(/^sha256:[0-9a-f]{64}$/u);
    expect(caseRecord.availability).toBe(
      "record_available_authority_abstaining",
    );
    expect(caseRecord.authority_projection).toBe("abstained");
    await expect(
      page.getByTestId("run-paper-case-authority-abstaining"),
    ).toBeVisible();
    await expect(
      page.locator('[data-run-paper-field="packet.projection_hash"]'),
    ).toContainText(projectionHash);

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export MACHINE packet" }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe(
      `policyos-run-${runId}-paper.json`,
    );
    const downloadPath = await download.path();
    if (!downloadPath) {
      throw new Error("browser did not provide the run-paper download bytes");
    }
    const exportedBytes = await readFile(downloadPath);
    const responseDigest = createHash("sha256")
      .update(packetBytes)
      .digest("hex");
    const exportDigest = createHash("sha256")
      .update(exportedBytes)
      .digest("hex");
    expect(exportDigest).toBe(responseDigest);
    expect(exportedBytes).toEqual(packetBytes);
  });

  test("keeps the long growth report readable at narrow mobile widths", async ({
    page,
  }) => {
    const runId = readFixtureMetadata().run_paper_growth_run_id;
    if (!runId) {
      throw new Error("the opt-in run-paper growth fixture is unavailable");
    }

    await page.setViewportSize({ width: 320, height: 780 });
    const paperPath = `/api/v1/runs/${encodeURIComponent(runId)}/paper`;
    const responsePromise = page.waitForResponse((response) => {
      const request = response.request();
      return (
        request.method() === "GET" &&
        decodeURIComponent(new URL(response.url()).pathname) === paperPath
      );
    });
    await page.goto(`/runs/${encodeURIComponent(runId)}/report`);
    await waitForDashboardSurface(page, "run-report");

    const response = await responsePromise;
    expect(response.status()).toBe(200);
    const packet = asRecord(await response.json(), "growth run-paper packet");
    const artifactLinks = packet.artifact_links;
    if (!Array.isArray(artifactLinks)) {
      throw new TypeError("growth run-paper artifact_links must be an array");
    }
    const growthLinks = artifactLinks.filter((value) => {
      const link = asRecord(value, "run-paper artifact link");
      const artifact = asRecord(link.artifact_ref, "run-paper artifact ref");
      return artifact.kind === "test.run_paper_growth_output";
    });
    expect(growthLinks).toHaveLength(64);
    await expect(page.locator("[data-run-paper-artifact-link]")).toHaveCount(
      artifactLinks.length,
    );

    const renderedLinks = page.locator("[data-run-paper-artifact-link]");
    await expect(renderedLinks.first()).toBeVisible();
    await expect(renderedLinks.last()).toBeVisible();
    for (const viewport of [
      { width: 320, height: 780 },
      { width: 360, height: 780 },
      { width: 400, height: 320 },
    ]) {
      await page.setViewportSize(viewport);
      await expectNoHorizontalPageOverflow(page);
      await expect(renderedLinks.first()).toBeVisible();
      await expect(renderedLinks.last()).toBeVisible();
    }
  });

  test(RUN_DECK_TEST_TITLE, async ({ page }) => {
    const diagnostic = runDeckDiagnosticByPage.get(page);
    if (!diagnostic) {
      throw new Error("run-deck diagnostic setup was not initialized");
    }
    const runId = readFixtureMetadata().run_paper_bound_run_id;
    if (!runId) {
      throw new Error("the bound S2 run-paper fixture is unavailable");
    }

    await page.setViewportSize({ width: 320, height: 780 });
    const runDetailsPath = `/api/v1/runs/${encodeURIComponent(runId)}`;
    const runDetailsResponse = page
      .waitForResponse(
        (response) => {
          const request = response.request();
          return (
            request.method() === "GET" &&
            decodeURIComponent(new URL(response.url()).pathname) ===
              runDetailsPath
          );
        },
        { timeout: 15_000 },
      )
      .catch(() => null);
    try {
      const navigationResponse = await page.goto(
        `/runs/${encodeURIComponent(runId)}/deck`,
      );
      diagnostic.dashboard =
        navigationResponse?.ok() === true ? "ready" : "unavailable";
      if (diagnostic.dashboard !== "ready") {
        throw new Error("dashboard route did not return a successful response");
      }
    } catch (error) {
      diagnostic.dashboard = "unavailable";
      throw error;
    }

    const response = await runDetailsResponse;
    if (response) {
      let contractValid = false;
      try {
        contractValid = runDetailsSchema.safeParse(
          await response.json(),
        ).success;
      } catch {
        contractValid = false;
      }
      diagnostic.data = {
        state: "response",
        http_status: response.status(),
        contract_valid: contractValid,
      };
    } else {
      diagnostic.data = { state: "no_response" };
    }

    try {
      await waitForDashboardSurface(page, "run-deck");
      diagnostic.render = (await page.getByTestId("run-deck-root").isVisible())
        ? "visible"
        : "missing";
    } catch (error) {
      diagnostic.render = "missing";
      throw error;
    }
    await page.evaluate(() => {
      document.documentElement.dataset.runDeckPrints = "0";
      window.print = function captureRunDeckPrint() {
        document.documentElement.dataset.runDeckPrints = String(
          Number(document.documentElement.dataset.runDeckPrints ?? 0) + 1,
        );
      };
    });

    const deck = page.getByTestId("run-deck-page");
    await expect(deck).toBeVisible();
    await expect(
      page
        .getByRole("heading", {
          name: `Atlas decision deck for ${runId}`,
          exact: true,
        })
        .first(),
    ).toBeVisible();
    const slides = deck.locator(".atlas-deck-slide");
    await expect(slides).toHaveCount(6);
    for (const viewport of [
      { width: 320, height: 780 },
      { width: 360, height: 780 },
      { width: 400, height: 320 },
    ]) {
      await page.setViewportSize(viewport);
      await expectNoHorizontalPageOverflow(page);
      await expect(slides.first()).toBeVisible();
      await expect(slides.last()).toBeVisible();
    }

    const snapshot = await deck.ariaSnapshot();
    const unnamedControls = snapshot
      .split("\n")
      .map((line) => line.trim())
      .filter((line) =>
        /\b(button|link|textbox|checkbox|radio|tab)\b/u.test(line),
      )
      .filter((line) => !line.includes('"'));
    expect(unnamedControls).toEqual([]);

    const printButton = page.getByRole("button", {
      name: "Print / Save PDF",
    });
    await expect(printButton).toBeVisible();
    await tabUntilFocused(page, printButton, 80);
    await page.keyboard.press("Enter");
    await expect
      .poll(() =>
        page.evaluate(() =>
          Number(document.documentElement.dataset.runDeckPrints ?? 0),
        ),
      )
      .toBe(1);

    await page.emulateMedia({ media: "print" });
    await expect(printButton).toBeHidden();
    const slidePrintStyles = await slides.evaluateAll((elements) =>
      elements.map((element) => {
        const style = window.getComputedStyle(element);
        return {
          breakAfter: style.breakAfter,
          breakInside: style.breakInside,
        };
      }),
    );
    expect(slidePrintStyles.slice(0, -1)).toEqual(
      Array.from({ length: 5 }, () => ({
        breakAfter: "page",
        breakInside: "avoid",
      })),
    );
    expect(slidePrintStyles.at(-1)).toEqual({
      breakAfter: "auto",
      breakInside: "avoid",
    });
  });
});
