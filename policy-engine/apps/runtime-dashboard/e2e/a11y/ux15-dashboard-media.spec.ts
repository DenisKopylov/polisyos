import { expect, test, type Locator } from "@playwright/test";

import {
  applyRuntimeApiScenario,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const WCAG_258_TARGET_MINIMUM_CSS_PX = 24;
// The existing coarse-pointer rule in src/styles.css sets a stricter 44px target.
const PRODUCT_COARSE_TARGET_MINIMUM_CSS_PX = 44;

function durationToMilliseconds(value: string): number {
  return Math.max(
    ...value.split(",").map((part) => {
      const duration = part.trim();
      const numericValue = Number.parseFloat(duration);
      return duration.endsWith("ms") ? numericValue : numericValue * 1_000;
    }),
  );
}

async function expectProductTargetSize(locator: Locator) {
  await expect(locator).toBeVisible();
  const box = await locator.boundingBox();
  if (!box) {
    throw new Error("The visible control must have a measurable target box.");
  }

  expect(box.width).toBeGreaterThanOrEqual(WCAG_258_TARGET_MINIMUM_CSS_PX);
  expect(box.height).toBeGreaterThanOrEqual(WCAG_258_TARGET_MINIMUM_CSS_PX);
  expect(box.width).toBeGreaterThanOrEqual(
    PRODUCT_COARSE_TARGET_MINIMUM_CSS_PX,
  );
  expect(box.height).toBeGreaterThanOrEqual(
    PRODUCT_COARSE_TARGET_MINIMUM_CSS_PX,
  );
}

async function dashboardWidgetOrder(grid: Locator): Promise<string[]> {
  return grid
    .getByRole("region")
    .evaluateAll((regions) =>
      regions.map((region) => region.getAttribute("aria-label") ?? ""),
    );
}

test.describe("UX15 dashboard media behavior", () => {
  test.use({
    hasTouch: true,
    isMobile: true,
    locale: "en-US",
    viewport: { width: 390, height: 844 },
  });

  test("keeps dashboard controls and launch feedback usable without hover or motion", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();
    await installDashboardTestState(page, {
      interfaceMode: "analyst",
      theme: "light",
    });
    await applyRuntimeApiScenario(page, "ok", [
      {
        matcher: "/api/v1/control/runs/nl",
        method: "POST",
        body: {
          message: "Fixture launch accepted",
          meta: {
            generated_at: new Date().toISOString(),
            request_id: "ux15-dashboard-media-launch",
            source_kinds: ["core_run"],
          },
          run_id: metadata.core_run_id,
          status: "accepted",
        },
      },
    ]);
    await page.emulateMedia({
      forcedColors: "active",
      reducedMotion: "reduce",
    });

    const media = await page.evaluate(() => ({
      coarsePointer: window.matchMedia("(pointer: coarse)").matches,
      forcedColors: window.matchMedia("(forced-colors: active)").matches,
      noHover: window.matchMedia("(hover: none)").matches,
      reducedMotion: window.matchMedia("(prefers-reduced-motion: reduce)")
        .matches,
    }));
    expect(media).toEqual({
      coarsePointer: true,
      forcedColors: true,
      noHover: true,
      reducedMotion: true,
    });

    await page.goto("/");
    await waitForDashboardSurface(page, "dashboard");
    const customize = page.getByRole("button", {
      exact: true,
      name: "Customize",
    });
    await expectProductTargetSize(customize);
    const motionDuration = await customize.evaluate(
      (element) => getComputedStyle(element).transitionDuration,
    );
    expect(durationToMilliseconds(motionDuration)).toBeLessThanOrEqual(0.01);
    await customize.tap();

    const grid = page.getByTestId("dashboard-widget-grid");
    const initialOrder = await dashboardWidgetOrder(grid);
    expect(initialOrder).toHaveLength(7);
    const [firstWidget, secondWidget, ...remainingWidgets] = initialOrder;
    if (firstWidget === undefined || secondWidget === undefined) {
      throw new Error("The dashboard grid must expose its first two widgets.");
    }
    expect(firstWidget).not.toBe("");

    const reorderHandle = grid
      .getByRole("button", { name: /^Drag to reorder /u })
      .first();
    await expectProductTargetSize(reorderHandle);
    await reorderHandle.focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(reorderHandle).toBeFocused();

    const focusStyle = await reorderHandle.evaluate((element) => {
      const style = getComputedStyle(element);
      return {
        boxShadow: style.boxShadow,
        focusRing: getComputedStyle(document.documentElement)
          .getPropertyValue("--focus-ring")
          .trim(),
        focusVisible: element.matches(":focus-visible"),
        outlineColor: style.outlineColor,
        outlineStyle: style.outlineStyle,
        outlineWidth: Number.parseFloat(style.outlineWidth),
      };
    });
    expect(focusStyle.focusVisible).toBe(true);
    expect(focusStyle.focusRing).not.toBe("");
    const visibleOutline =
      focusStyle.outlineStyle !== "none" &&
      focusStyle.outlineWidth >= 2 &&
      focusStyle.outlineColor !== "rgba(0, 0, 0, 0)";
    const visibleShadow =
      focusStyle.boxShadow !== "none" &&
      !focusStyle.boxShadow.includes("rgba(0, 0, 0, 0)");
    expect(visibleOutline || visibleShadow).toBe(true);

    const moveEarlier = grid.getByRole("button", {
      exact: true,
      name: `Move ${firstWidget} earlier`,
    });
    const moveLater = grid.getByRole("button", {
      exact: true,
      name: `Move ${firstWidget} later`,
    });
    await expect(moveEarlier).toHaveAttribute("aria-disabled", "true");
    await expect(moveLater).toHaveAttribute("aria-disabled", "false");
    await expectProductTargetSize(moveLater);
    await moveLater.tap();
    const reordered = [secondWidget, firstWidget, ...remainingWidgets];
    await expect.poll(() => dashboardWidgetOrder(grid)).toEqual(reordered);
    await expect(page.getByTestId("live-announcer-polite")).toContainText(
      `${firstWidget} moved later to position 2`,
    );

    await moveEarlier.focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Enter");
    await expect.poll(() => dashboardWidgetOrder(grid)).toEqual(initialOrder);
    await expect(moveEarlier).toBeFocused();
    await expect(moveEarlier).toHaveAttribute("aria-disabled", "true");
    await expect(page.getByTestId("live-announcer-polite")).toContainText(
      `${firstWidget} moved earlier to position 1`,
    );

    const hideWidget = grid
      .getByRole("button", { name: /^Hide .* widget$/u })
      .first();
    await expectProductTargetSize(hideWidget);
    await hideWidget.tap();
    await expect(grid.getByRole("region")).toHaveCount(6);

    const addWidget = page.getByRole("button", { name: /Add widget/u });
    await expectProductTargetSize(addWidget);
    await addWidget.tap();
    await expect.poll(() => dashboardWidgetOrder(grid)).toEqual(initialOrder);

    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");
    await page.getByTestId("composer-mode-nl").tap();
    await page
      .getByTestId("composer-nl-brief")
      .fill("Check the bounded fixture scenario and report its status.");
    await page
      .getByTestId(/^llm-profile-/u)
      .first()
      .tap();
    await page
      .getByTestId("composer-nl-data-snapshot")
      .fill(metadata.data_snapshot_artifact_id);

    const launch = page.getByTestId("composer-launch-nl");
    await expectProductTargetSize(launch);
    await launch.tap();
    const notifications = page.getByRole("region", { name: "Notifications" });
    const toastTitle = notifications.getByText("Scenario launch accepted", {
      exact: true,
    });
    await expect(toastTitle).toBeVisible();
    const toastObservedAt = Date.now();
    await expect(page.getByTestId("live-announcer-polite")).toContainText(
      "Scenario launch accepted",
    );

    const closeToast = notifications.getByRole("button", { name: "Close" });
    await expectProductTargetSize(closeToast);
    await expect(toastTitle).toBeHidden({ timeout: 6_000 });
    const observedToastLifetime = Date.now() - toastObservedAt;
    expect(observedToastLifetime).toBeGreaterThanOrEqual(4_000);
    expect(observedToastLifetime).toBeLessThan(6_000);

    await expect(page).toHaveURL(/\/runs\/.+\/overview/u, {
      timeout: 30_000,
    });
    await waitForDashboardSurface(page, "run-overview");
    await expect(page.getByTestId("run-detail-page")).toContainText(
      metadata.core_run_id,
    );
  });
});
