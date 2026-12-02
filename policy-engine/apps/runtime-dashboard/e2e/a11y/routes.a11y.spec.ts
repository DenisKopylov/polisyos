import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

import { WCAG_AA_TAGS } from "@/test/a11yTags";
import {
  DASHBOARD_ROUTE_SURFACES,
  DASHBOARD_ROUTE_REDIRECTS,
  DASHBOARD_EXTERNAL_ROUTE_BOUNDARIES,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const EXPECTED_RENDERED_APP_LEAVES = 25;
const EXPECTED_REDIRECT_APP_LEAVES = 7;

type AppRouteNode = {
  children?: AppRouteNode[];
  element?: {
    props?: { to?: unknown };
    type?: unknown;
  };
  handle?: { routeId?: unknown };
  index?: boolean;
  path?: string;
};

type AppRouteLeaf = {
  kind: "page" | "redirect";
  path: string;
  routeId: string;
  target: string;
};

async function readMountedAppRouteLeaves(page: Page): Promise<AppRouteLeaf[]> {
  return page.evaluate(async () => {
    const routeModuleUrl = new URL(
      "/src/app/routes/routes.tsx",
      window.location.origin,
    ).href;
    const { APP_ROUTES } = (await import(
      /* @vite-ignore */ routeModuleUrl
    )) as unknown as { APP_ROUTES: AppRouteNode[] };

    function normalizePath(value: string) {
      if (value === "*") {
        return value;
      }
      const segments = value.split("/").filter(Boolean);
      return segments.length === 0 ? "/" : `/${segments.join("/")}`;
    }

    function childPath(parentPath: string, segment: string) {
      if (segment === "*") {
        return "*";
      }
      if (segment.startsWith("/")) {
        return normalizePath(segment);
      }
      return normalizePath(`${parentPath}/${segment}`);
    }

    function collect(routes: AppRouteNode[], parentPath = ""): AppRouteLeaf[] {
      return routes.flatMap((route) => {
        const routePath = route.index
          ? parentPath || "/"
          : route.path
            ? childPath(parentPath, route.path)
            : parentPath || "/";
        if (route.children?.length) {
          return collect(route.children, routePath);
        }

        const routeElementType = route.element?.type;
        const routeElementName =
          typeof routeElementType === "function"
            ? routeElementType.name
            : typeof routeElementType === "object" && routeElementType
              ? String(
                  (routeElementType as { displayName?: unknown }).displayName ??
                    "",
                )
              : "";
        const kind = routeElementName === "Navigate" ? "redirect" : "page";
        const redirectTarget = route.element?.props?.to;
        const target =
          kind === "redirect" && typeof redirectTarget === "string"
            ? redirectTarget.startsWith("/")
              ? normalizePath(redirectTarget)
              : childPath(routePath, redirectTarget)
            : "";
        return [
          {
            kind,
            path: routePath,
            routeId:
              typeof route.handle?.routeId === "string"
                ? route.handle.routeId
                : "",
            target,
          },
        ];
      });
    }

    return collect(APP_ROUTES);
  });
}

async function analyzeWithRetry(
  page: Parameters<typeof AxeBuilder>[0]["page"],
) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      await page.waitForLoadState("domcontentloaded");
      await page.waitForLoadState("networkidle").catch(() => undefined);
      return await new AxeBuilder({ page })
        .withTags([...WCAG_AA_TAGS])
        .analyze();
    } catch (error) {
      if (
        error instanceof Error &&
        error.message.includes("Execution context was destroyed") &&
        attempt === 0
      ) {
        await page.waitForLoadState("domcontentloaded");
        continue;
      }
      throw error;
    }
  }

  throw new Error("axe analysis did not complete");
}

test.describe("runtime-dashboard route accessibility", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page);
  });

  for (const surface of DASHBOARD_ROUTE_SURFACES) {
    test(`${surface.name} passes axe`, async ({ page }) => {
      if (surface.ready === "trust") {
        test.setTimeout(120_000);
      }
      if (surface.ready === "cycle-board") {
        test.setTimeout(90_000);
      }

      const metadata = readFixtureMetadata();
      const expectedPath = new URL(
        surface.path(metadata),
        "http://runtime-dashboard.test",
      ).pathname;

      if (surface.ready === "cycle-board") {
        const [projection] = await Promise.all([
          page.waitForResponse(
            (response) =>
              response.request().method() === "GET" &&
              new URL(response.url()).pathname ===
                "/api/v1/exports/governed-projections/depth-n-cycle-board",
            { timeout: 45_000 },
          ),
          page.goto(surface.path(metadata)),
        ]);
        expect(projection.status()).toBe(200);
        await expect(page.getByTestId("cycle-board")).toBeVisible({
          timeout: 45_000,
        });
      } else {
        await page.goto(surface.path(metadata));
        await waitForDashboardSurface(page, surface.ready);
      }
      await expect.poll(() => new URL(page.url()).pathname).toBe(expectedPath);

      const results = await analyzeWithRetry(page);
      expect(results.violations).toEqual([]);
    });
  }

  for (const redirect of DASHBOARD_ROUTE_REDIRECTS) {
    test(`${redirect.name} resolves to its declared page`, async ({ page }) => {
      const metadata = readFixtureMetadata();
      const expectedPath = new URL(
        redirect.targetPath(metadata),
        "http://runtime-dashboard.test",
      ).pathname;

      await page.goto(redirect.path(metadata));
      await expect.poll(() => new URL(page.url()).pathname).toBe(expectedPath);
      await waitForDashboardSurface(page, redirect.targetReady);

      const results = await analyzeWithRetry(page);
      expect(results.violations).toEqual([]);
    });
  }

  test("the finite census matches every mounted APP_ROUTES leaf", async ({
    page,
  }) => {
    await page.goto("/login");
    await waitForDashboardSurface(page, "login");

    const actualLeaves = await readMountedAppRouteLeaves(page);
    const expectedPages = DASHBOARD_ROUTE_SURFACES.map((surface) => ({
      kind: "page" as const,
      path: surface.routePattern,
      routeId: surface.routeId ?? "",
      target: "",
    }));
    const expectedRedirects = DASHBOARD_ROUTE_REDIRECTS.map((redirect) => ({
      kind: "redirect" as const,
      path: redirect.routePattern,
      routeId: "",
      target: redirect.targetPattern,
    }));
    const sortLeaves = (leaves: AppRouteLeaf[]) =>
      leaves
        .map(
          (leaf) => `${leaf.kind}|${leaf.path}|${leaf.routeId}|${leaf.target}`,
        )
        .sort();

    expect(DASHBOARD_ROUTE_SURFACES).toHaveLength(EXPECTED_RENDERED_APP_LEAVES);
    expect(DASHBOARD_ROUTE_REDIRECTS).toHaveLength(
      EXPECTED_REDIRECT_APP_LEAVES,
    );
    expect(new Set(DASHBOARD_ROUTE_SURFACES.map(({ name }) => name)).size).toBe(
      EXPECTED_RENDERED_APP_LEAVES,
    );
    expect(DASHBOARD_EXTERNAL_ROUTE_BOUNDARIES).toHaveLength(1);
    expect(DASHBOARD_EXTERNAL_ROUTE_BOUNDARIES[0].reason).not.toBe("");
    expect(sortLeaves(actualLeaves)).toEqual(
      sortLeaves([...expectedPages, ...expectedRedirects]),
    );
  });

  test("nested run navigation retains the selected run through Back and reload", async ({
    page,
  }) => {
    test.setTimeout(120_000);
    const metadata = readFixtureMetadata();
    const runPath = `/runs/${metadata.core_run_id}`;
    const tabs = DASHBOARD_ROUTE_SURFACES.filter((surface) =>
      surface.routeId?.startsWith("runs.tab."),
    );
    expect(tabs).toHaveLength(8);

    await page.goto(runPath);
    await waitForDashboardSurface(page, "run-overview");
    await expect(page).toHaveURL(`${runPath}/overview`);

    for (const tab of tabs) {
      const link = page.getByTestId(`run-tab-link-${tab.name.slice(4)}`);
      const target = tab.path(metadata);
      await expect(link).toHaveAttribute("href", target);
      await link.press("Enter");
      await expect
        .poll(
          () =>
            page.evaluate(
              (routeId) => ({
                path: window.location.pathname,
                loaderMarks: performance
                  .getEntriesByType("mark")
                  .filter((entry) =>
                    entry.name.startsWith(`${routeId}:loader:`),
                  )
                  .map((entry) => entry.name),
              }),
              tab.routeId,
            ),
          {
            message: `Navigate to the mounted ${tab.routeId} route`,
            timeout: 15_000,
          },
        )
        .toMatchObject({ path: target });
      await waitForDashboardSurface(page, tab.ready);
      await expect(link).toHaveAttribute("aria-current", "page");
    }

    await page.goBack();
    await expect(page).toHaveURL(`${runPath}/agents`);
    await waitForDashboardSurface(page, "run-agents");
    await page.reload();
    await waitForDashboardSurface(page, "run-agents");
    await expect(page.getByTestId("run-tab-link-agents")).toHaveAttribute(
      "aria-current",
      "page",
    );

    await page.getByTestId("run-tab-link-overview").click();
    await waitForDashboardSurface(page, "run-overview");
    const globalCohort = page.getByRole("link", {
      name: "Open Cycle Board global cohort — not this run",
    });
    await expect(globalCohort).toHaveAttribute("href", "/runs/cycle-board");
    const board = page.waitForResponse(
      (response) =>
        response.request().method() === "GET" &&
        new URL(response.url()).pathname ===
          "/api/v1/exports/governed-projections/depth-n-cycle-board",
    );
    await globalCohort.click();
    expect((await board).status()).toBe(200);
    await expect(page.getByTestId("cycle-board")).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL(`${runPath}/overview`);
    await waitForDashboardSurface(page, "run-overview");
  });

  test("an explicitly disabled Runs workspace refuses its nested entry points", async ({
    page,
  }) => {
    await page.addInitScript(() => {
      window.__RUNTIME_DASHBOARD_FLAGS__ = {
        schemaVersion: 1,
        ttlMs: 60_000,
        updatedAt: Date.now(),
        flags: { enableRunsWorkspace: false },
      };
    });
    const metadata = readFixtureMetadata();
    const disabled = page.getByText(
      "This workspace is disabled by feature flags for the current deployment.",
      { exact: true },
    );
    const boardRequests: string[] = [];
    page.on("request", (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.endsWith("/depth-n-cycle-board")) {
        boardRequests.push(pathname);
      }
    });

    await page.goto(`/runs/${metadata.core_run_id}/overview`);
    await expect(disabled).toBeVisible();
    await expect(page.getByTestId("run-tab-link-overview")).toHaveCount(0);

    await page.goto("/runs/cycle-board");
    await expect(disabled).toBeVisible();
    await expect(page.getByTestId("cycle-board")).toHaveCount(0);
    expect(boardRequests).toEqual([]);
  });

  test("axe detects a mounted known unlabeled button in the scoped WCAG rules", async ({
    page,
  }) => {
    await page.goto("/login");
    await waitForDashboardSurface(page, "login");

    expect([...WCAG_AA_TAGS]).toEqual([
      "wcag2a",
      "wcag2aa",
      "wcag21a",
      "wcag21aa",
      "wcag22a",
      "wcag22aa",
    ]);
    const baseline = await analyzeWithRetry(page);
    expect(baseline.violations).toEqual([]);

    await page.locator("body").evaluate((body) => {
      const button = document.createElement("button");
      button.id = "a11y-known-unlabeled-button";
      button.type = "button";
      button.style.cssText = "position: fixed; bottom: 0; left: 0";
      body.append(button);
    });

    const calibrated = await analyzeWithRetry(page);
    const buttonNameViolation = calibrated.violations.find(
      (violation) => violation.id === "button-name",
    );
    expect(buttonNameViolation).toBeDefined();
    expect(
      buttonNameViolation?.nodes.some((node) =>
        node.target.some((selector) =>
          selector.includes("#a11y-known-unlabeled-button"),
        ),
      ),
    ).toBe(true);
  });
});
