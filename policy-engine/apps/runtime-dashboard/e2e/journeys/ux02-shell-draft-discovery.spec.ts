import { expect, test } from "@playwright/test";

import {
  applyRuntimeApiScenario,
  installDashboardTestState,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

test.use({ locale: "en-US" });

test.describe("runtime-dashboard verified shell discovery", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page, { theme: "light" });
    await applyRuntimeApiScenario(page, "ok", []);
  });

  test("finds a saved Composer draft and opens visible keyboard help", async ({
    page,
  }) => {
    const launchPosts: string[] = [];
    page.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (
        request.method() === "POST" &&
        /^\/api\/v1\/control\/runs(?:\/|$)/.test(pathname)
      ) {
        launchPosts.push(pathname);
      }
    });

    const brief = "Assess regional energy affordability from saved evidence.";
    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");
    await page.getByTestId("composer-mode-nl").click();
    await page.getByTestId("composer-nl-brief").fill(brief);
    await expect(page.getByText("Draft saved on this device")).toBeVisible();

    await page.goto("/");
    await waitForDashboardSurface(page, "dashboard");
    await expect(page.getByTestId("header-verified-roles")).toHaveAttribute(
      "data-role-state",
      "verified",
    );
    await expect(page.getByTestId("shell-sidebar")).toBeVisible();
    await expect(page.getByRole("button", { name: "Find work" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Help" })).toBeVisible();

    const documentRoot = page.locator("html");
    await expect(documentRoot).toHaveAttribute("data-theme", "light");
    await page.getByRole("button", { name: "Theme" }).click();
    await expect(documentRoot).toHaveAttribute("data-theme", "dark");
    await page.getByRole("button", { name: "Theme" }).click();
    await expect(documentRoot).toHaveAttribute("data-theme", "light");

    await page.getByRole("button", { name: "Find work" }).click();
    const palette = page.getByRole("dialog");
    const savedDrafts = palette.getByRole("group", { name: "Saved drafts" });
    await expect(savedDrafts).toBeVisible();
    const savedDraft = savedDrafts
      .getByRole("option")
      .filter({ hasText: brief });
    await expect(savedDraft).toBeVisible();
    await savedDraft.click();

    await waitForDashboardSurface(page, "composer");
    await expect(page).toHaveURL(/\/compose\?mode=nl$/);
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(brief);

    await page.getByRole("button", { name: "Help" }).click();
    const help = page.getByRole("dialog", { name: "Keyboard shortcuts" });
    await expect(help).toBeVisible();
    await expect(help).toContainText("Scenario Composer");
    await help.getByRole("button", { name: "Close" }).click();
    await expect(help).toHaveCount(0);
    expect(launchPosts).toEqual([]);
  });

  test("returns to the same entry context after a deep-linked saved draft", async ({
    page,
  }) => {
    const launchPosts: string[] = [];
    page.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (
        request.method() === "POST" &&
        /^\/api\/v1\/control\/runs(?:\/|$)/.test(pathname)
      ) {
        launchPosts.push(pathname);
      }
    });

    await page.goto("/");
    await waitForDashboardSurface(page, "dashboard");
    const homeUrl = page.url();
    await expect(page.getByTestId("header-verified-roles")).toHaveAttribute(
      "data-role-state",
      "verified",
    );
    await expect(page.getByRole("button", { name: "Find work" })).toBeVisible();

    const brief = "Continue the saved regional affordability review.";
    await page.goto("/compose?mode=nl");
    await waitForDashboardSurface(page, "composer");
    await expect(page).toHaveURL(/\/compose\?mode=nl$/);
    await page.getByTestId("composer-nl-brief").fill(brief);
    await expect(page.getByText("Draft saved on this device")).toBeVisible();

    await page.goBack();
    await waitForDashboardSurface(page, "dashboard");
    await expect(page).toHaveURL(homeUrl);

    await page.getByRole("button", { name: "Find work" }).click();
    const palette = page.getByRole("dialog");
    const savedDrafts = palette.getByRole("group", { name: "Saved drafts" });
    const savedDraft = savedDrafts
      .getByRole("option")
      .filter({ hasText: brief });
    await expect(savedDraft).toBeVisible();
    await savedDraft.click();
    await waitForDashboardSurface(page, "composer");
    await expect(page).toHaveURL(/\/compose\?mode=nl$/);
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(brief);

    await page.goBack();
    await waitForDashboardSurface(page, "dashboard");
    await expect(page).toHaveURL(homeUrl);
    await page.goForward();
    await waitForDashboardSurface(page, "composer");
    await expect(page.getByTestId("composer-nl-brief")).toHaveValue(brief);
    expect(launchPosts).toEqual([]);
  });
});
