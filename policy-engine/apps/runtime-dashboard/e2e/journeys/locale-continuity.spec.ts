import { mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

import { expect, test, type Page } from "@playwright/test";

import {
  applyRuntimeApiScenario,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

type RunPaperRuntimeFacts = {
  run: {
    duration_ms?: number | null;
    finished_at?: string | null;
    run_id: string;
    started_at?: string | null;
    status: string;
  };
};

test.use({ locale: "en-US" });

function observeRunLaunchPosts(page: Page) {
  const posts: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (
      request.method() === "POST" &&
      /^\/api\/v1\/control\/runs(?:\/|$)/.test(pathname)
    ) {
      posts.push(pathname);
    }
  });
  return posts;
}

test.describe("runtime-dashboard locale continuity", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page);
    await applyRuntimeApiScenario(page, "ok", []);
  });

  test("keeps an in-progress Composer draft and validation across EN→UK→EN", async ({
    page,
  }) => {
    const launchPosts = observeRunLaunchPosts(page);
    const longBrief = [
      "Compare the quoted input “keep this evidence unchanged” for 12,345.67 USD on 2026-12-02.",
      "Preserve the original value, unit, date, and quoted wording while assessing the evidence.",
      ...Array.from(
        { length: 18 },
        (_, index) =>
          `Long review context ${index + 1}: keep the observed 12,345.67 USD distinct from the unestablished total, and preserve the source quotation exactly.`,
      ),
    ].join(" ");

    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");
    await expect(page.locator("html")).toHaveAttribute("lang", "en");

    await page.getByTestId("composer-mode-nl").click();
    await page.getByTestId("composer-nl-brief").fill(longBrief);
    await page.locator("#nl-per-model-budget").fill("17.25");
    await page
      .locator("#nl-run-budget-scope")
      .selectOption("metered_paid_producers_and_bounded_candidate");

    const budgetError = page.locator("#nl-run-budget-error");
    await expect(budgetError).toHaveText(
      "Enter an explicit finite, non-negative run budget in USD for this scope.",
    );
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(longBrief);
    await expect(page.locator("#nl-per-model-budget")).toHaveValue("17.25");
    await expect(page.locator("#nl-run-budget")).toHaveValue("");

    await page.getByTestId("locale-switch-uk").click();
    await expect(page.locator("html")).toHaveAttribute("lang", "uk");
    await expect(budgetError).toHaveText(
      "Вкажіть явний скінченний невід’ємний бюджет запуску в USD для цієї області.",
    );
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(longBrief);
    await expect(page.locator("#nl-per-model-budget")).toHaveValue("17.25");
    await expect(page.locator("#nl-run-budget-scope")).toHaveValue(
      "metered_paid_producers_and_bounded_candidate",
    );
    await expect(page).toHaveURL(/\/compose(?:\?.*)?$/);

    await expect(
      page.getByText("Чернетку збережено на цьому пристрої"),
    ).toBeVisible();
    await page.reload();
    await waitForDashboardSurface(page, "composer");
    await expect(page.locator("html")).toHaveAttribute("lang", "uk");
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(longBrief);
    await expect(page.locator("#nl-per-model-budget")).toHaveValue("17.25");
    await expect(page.locator("#nl-run-budget-scope")).toHaveValue(
      "metered_paid_producers_and_bounded_candidate",
    );
    await expect(page.locator("#nl-run-budget-error")).toHaveText(
      "Вкажіть явний скінченний невід’ємний бюджет запуску в USD для цієї області.",
    );

    await page.getByTestId("locale-switch-en").click();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(longBrief);
    await expect(page.locator("#nl-per-model-budget")).toHaveValue("17.25");
    await expect(page.locator("#nl-run-budget-error")).toHaveText(
      "Enter an explicit finite, non-negative run budget in USD for this scope.",
    );
    expect(launchPosts).toEqual([]);
  });

  test("reopens the existing run-paper output in the selected language without changing its source bytes", async ({
    page,
  }, testInfo) => {
    const metadata = readFixtureMetadata();
    const runId = metadata.run_paper_bound_run_id;
    test.skip(
      !runId && process.env.PLAYWRIGHT_INCLUDE_BOUND_RUN_PAPER_FIXTURE !== "1",
      "The selected Runtime fixture was not started with the bound run paper.",
    );
    expect(
      runId,
      "The selected fixture must publish a bound run ID",
    ).toBeTruthy();
    // The generic runtime scenario supplies a canned run-details response,
    // whose ID does not match this real, fixture-created run. Let the exact
    // selected run resolve through the local API so its bound paper can load.
    await page.route(
      (url) =>
        new URL(url).pathname === `/api/v1/runs/${encodeURIComponent(runId)}`,
      async (route) => {
        if (route.request().method() === "GET") {
          await route.continue();
          return;
        }
        await route.fallback();
      },
    );
    const paperResponsePromise = page.waitForResponse((response) => {
      const { pathname } = new URL(response.url());
      return (
        pathname === `/api/v1/runs/${encodeURIComponent(runId)}/paper` &&
        response.status() === 200
      );
    });

    await page.goto(`/runs/${encodeURIComponent(runId)}/report`);
    await waitForDashboardSurface(page, "run-report");
    const paperResponse = await paperResponsePromise;
    const sourceBytes = await paperResponse.body();
    const packet = (await paperResponse.json()) as RunPaperRuntimeFacts;
    const reportUrl = page.url();
    const paper = page.getByTestId("run-paper-document");
    const statusFact = paper.locator('[data-run-paper-field="run.status"]');

    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(statusFact.locator("dt")).toHaveText("Status");
    expect(packet.run.status).toBe("ok");
    await expect(statusFact.locator("dd")).toHaveText("Succeeded");
    await expect(paper.getByTestId("run-paper-identity")).toContainText(
      packet.run.run_id,
    );

    const startValue = packet.run.started_at
      ? paper.locator('[data-run-paper-field="run.started_at"] dd')
      : null;
    const startedAt = packet.run.started_at
      ? await page.evaluate(
          ({ timestamp, locale }) =>
            new Intl.DateTimeFormat(locale, {
              day: "numeric",
              hour: "numeric",
              minute: "2-digit",
              month: "short",
              second: "2-digit",
              timeZone: "UTC",
              timeZoneName: "short",
              year: "numeric",
            }).format(new Date(timestamp)),
          { timestamp: packet.run.started_at, locale: "en-US" },
        )
      : null;
    const durationValue =
      packet.run.duration_ms !== null && packet.run.duration_ms !== undefined
        ? paper.locator('[data-run-paper-field="run.duration_ms"] dd')
        : null;
    const duration =
      packet.run.duration_ms !== null && packet.run.duration_ms !== undefined
        ? await page.evaluate(
            ({ value, locale }) =>
              new Intl.NumberFormat(locale, {
                maximumFractionDigits: 0,
              }).format(value),
            { value: packet.run.duration_ms, locale: "en-US" },
          )
        : null;
    const startedAtRaw = packet.run.started_at
      ? paper.locator('[data-run-paper-path="/run/started_at"]')
      : null;
    if (startedAtRaw) {
      await expect(startedAtRaw).toHaveAttribute(
        "data-run-paper-raw",
        JSON.stringify({
          kind: "string",
          path: "/run/started_at",
          value: packet.run.started_at,
        }),
      );
    }
    if (startValue) {
      expect(await startValue.textContent()).toBe(startedAt ?? "");
    }
    if (durationValue) {
      await expect(
        paper.locator('[data-run-paper-field="run.duration_ms"] dt'),
      ).toHaveText("Duration (ms)");
      expect(await durationValue.textContent()).toBe(duration ?? "");
    }

    await page.getByTestId("locale-switch-uk").click();
    await expect(page.locator("html")).toHaveAttribute("lang", "uk");
    await expect(statusFact.locator("dt")).toHaveText("Статус");
    await expect(statusFact.locator("dd")).toHaveText("Виконано успішно");
    await expect(paper.getByTestId("run-paper-identity")).toContainText(
      packet.run.run_id,
    );
    expect(page.url()).toBe(reportUrl);
    if (startValue) {
      const ukStartedAt = await page.evaluate(
        ({ timestamp, locale }) =>
          new Intl.DateTimeFormat(locale, {
            day: "numeric",
            hour: "numeric",
            minute: "2-digit",
            month: "short",
            second: "2-digit",
            timeZone: "UTC",
            timeZoneName: "short",
            year: "numeric",
          }).format(new Date(timestamp)),
        { timestamp: packet.run.started_at ?? "", locale: "uk-UA" },
      );
      expect(await startValue.textContent()).toBe(ukStartedAt);
      if (startedAt) {
        expect(ukStartedAt).not.toBe(startedAt);
      }
    }
    if (durationValue) {
      const ukDuration = await page.evaluate(
        ({ value, locale }) =>
          new Intl.NumberFormat(locale, {
            maximumFractionDigits: 0,
          }).format(value),
        { value: packet.run.duration_ms ?? 0, locale: "uk-UA" },
      );
      await expect(
        paper.locator('[data-run-paper-field="run.duration_ms"] dt'),
      ).toHaveText("Тривалість (мс)");
      expect(await durationValue.textContent()).toBe(ukDuration);
    }
    if (startedAtRaw) {
      await expect(startedAtRaw).toHaveAttribute(
        "data-run-paper-raw",
        JSON.stringify({
          kind: "string",
          path: "/run/started_at",
          value: packet.run.started_at,
        }),
      );
    }

    await page.evaluate(() => {
      const requestPrint = window.print.bind(window);
      window.print = () => {
        document.documentElement.dataset.runPaperPrintRequested = "true";
        requestPrint();
      };
    });
    await page
      .getByRole("button", { name: "Друк / Зберегти PDF", exact: true })
      .click();
    await expect(page.locator("html")).toHaveAttribute(
      "data-run-paper-print-requested",
      "true",
    );
    await page.emulateMedia({ media: "print" });
    const pdfBytes = await page.pdf({
      preferCSSPageSize: true,
      printBackground: true,
    });
    expect(Buffer.from(pdfBytes).subarray(0, 5).toString("ascii")).toBe(
      "%PDF-",
    );
    const pdfPath = testInfo.outputPath("run-paper-uk.pdf");
    await mkdir(dirname(pdfPath), { recursive: true });
    await writeFile(pdfPath, pdfBytes);
    await testInfo.attach("run-paper-uk.pdf", {
      body: pdfBytes,
      contentType: "application/pdf",
    });

    await page.emulateMedia({ media: "screen" });
    const downloadPromise = page.waitForEvent("download");
    await page
      .getByRole("button", { name: "Експортувати MACHINE packet" })
      .click();
    const download = await downloadPromise;
    const downloadPath = await download.path();
    if (!downloadPath) {
      throw new Error("MACHINE packet download did not produce a local file");
    }
    expect(await readFile(downloadPath)).toEqual(sourceBytes);
  });
});
