import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { expect, type Page, type Request, type Route } from "@playwright/test";
import {
  loadRuntimeContractFixture,
  matchRuntimeContractFixture,
  matchesFixtureQuery,
} from "../../src/test/contracts/runtimeContractFixtures";

const currentDir = path.dirname(fileURLToPath(import.meta.url));
const dashboardRoot = path.resolve(currentDir, "../..");
const policyEngineRoot = path.resolve(dashboardRoot, "../..");
const fixtureMetadataPath = path.resolve(
  policyEngineRoot,
  "_build/apps/runtime-dashboard/.tmp/fixture-runtime.json",
);

const LIVE_STORAGE_KEY = "polisyos.runtime.disableLive";
const THEME_STORAGE_KEY = "polisyos.runtime.theme";
const INTERFACE_MODE_STORAGE_KEY = "polisyos.runtime.interface-mode";
const ROUTE_PATTERN = "**/api/v1/**";
const DEFAULT_TIMEOUT = 30_000;

let cachedFixtureMetadata: RuntimeFixtureMetadata | null = null;

export type RuntimeFixtureMetadata = {
  core_run_id: string;
  core_run_id_secondary: string;
  data_snapshot_artifact_id: string;
  promotion_candidate_id: string;
  root_artifact_id: string;
  run_paper_bound_run_id: string;
  run_paper_empty_run_id?: string;
  run_paper_growth_run_id?: string;
  [key: string]: string | undefined;
};

export type RunPaperFixtureMetadata = RuntimeFixtureMetadata & {
  run_paper_empty_run_id: string;
  run_paper_growth_run_id: string;
};

export type RuntimeApiScenario =
  | "ok"
  | "empty"
  | "401"
  | "5xx"
  | "network-fail";

type SurfaceReadyKey =
  | "welcome"
  | "login"
  | "dashboard"
  | "composer"
  | "runs-list"
  | "run-compare"
  | "cycle-board"
  | "run-deck"
  | "public-decision-viewer"
  | "case-workspace"
  | "run-report"
  | "run-overview"
  | "run-causal"
  | "run-governance"
  | "run-evidence"
  | "run-workflow"
  | "run-artifacts"
  | "run-agents"
  | "run-debug"
  | "artifact"
  | "evidence"
  | "knowledge"
  | "platform"
  | "trust";

type RuntimeApiOverride = {
  body?:
    | unknown
    | ((_input: {
        metadata: RuntimeFixtureMetadata;
        payload: unknown;
        request: Request;
        url: URL;
      }) => Promise<unknown> | unknown);
  headers?: Record<string, string>;
  matcher: RegExp | string;
  method?: string;
  status?: number;
};

export type DashboardRouteSurface = {
  name: string;
  routePattern: string;
  routeId?: string;
  path: (_metadata: RuntimeFixtureMetadata) => string;
  ready: SurfaceReadyKey;
};

const SURFACE_TEST_IDS: Record<SurfaceReadyKey, string[]> = {
  welcome: [],
  login: ["login-page"],
  dashboard: ["dashboard-page"],
  composer: ["composer-page"],
  "runs-list": ["runs-list-page"],
  "run-compare": ["policy-diff-view"],
  "cycle-board": [],
  "run-deck": ["run-deck-root"],
  "public-decision-viewer": ["public-decision-unavailable"],
  "case-workspace": [],
  "run-report": ["run-report-page"],
  "run-overview": ["run-detail-page", "run-tab-overview"],
  "run-causal": ["run-detail-page", "run-tab-nav", "run-tab-link-causal"],
  "run-governance": ["run-detail-page", "run-tab-governance"],
  "run-evidence": ["run-detail-page", "run-tab-evidence"],
  "run-workflow": ["run-detail-page", "run-tab-workflow"],
  "run-artifacts": ["run-detail-page", "run-tab-artifacts"],
  "run-agents": ["run-detail-page", "run-tab-agents"],
  "run-debug": ["run-detail-page", "run-tab-debug"],
  artifact: ["artifact-page"],
  evidence: ["evidence-page"],
  knowledge: ["lex-page"],
  platform: ["platform-page"],
  trust: ["trust-posture-page"],
};

const SURFACE_TEST_ID_ALTERNATIVES: Partial<Record<SurfaceReadyKey, string[]>> =
  {
    "case-workspace": [
      "case-workspace-page",
      "case-inspection-unavailable",
      "case-inspection-authority-abstaining",
      "case-inspection-available",
      "case-inspection-access-unsettled",
      "case-inspection-access-denied",
    ],
    "cycle-board": [
      "cycle-board",
      "cycle-board-access-unsettled",
      "cycle-board-access-denied",
    ],
  };

const SURFACE_SELECTORS: Partial<Record<SurfaceReadyKey, string[]>> = {
  welcome: ["main > section h1"],
};

export const DASHBOARD_ROUTE_SURFACES: DashboardRouteSurface[] = [
  {
    name: "login",
    routePattern: "/login",
    routeId: "auth.login",
    path: () => "/login",
    ready: "login",
  },
  {
    name: "dashboard",
    routePattern: "/",
    routeId: "dashboard.home",
    path: () => "/",
    ready: "dashboard",
  },
  {
    name: "composer",
    routePattern: "/compose",
    routeId: "composer.launch",
    path: () => "/compose",
    ready: "composer",
  },
  {
    name: "runs-list",
    routePattern: "/runs",
    routeId: "runs.list",
    path: () => "/runs",
    ready: "runs-list",
  },
  {
    name: "run-compare",
    routePattern: "/runs/compare",
    routeId: "runs.compare",
    path: (metadata) =>
      `/runs/compare?base=${metadata.core_run_id}&target=${metadata.core_run_id_secondary}`,
    ready: "run-compare",
  },
  {
    name: "legacy-run-compare",
    routePattern: "/compare/:runA/:runB",
    routeId: "runs.compare",
    path: (metadata) =>
      `/compare/${metadata.core_run_id}/${metadata.core_run_id_secondary}`,
    ready: "run-compare",
  },
  {
    name: "cycle-board",
    routePattern: "/runs/cycle-board",
    routeId: "runs.cycleBoard",
    path: () => "/runs/cycle-board",
    ready: "cycle-board",
  },
  {
    name: "run-report",
    routePattern: "/runs/:runId/report",
    routeId: "runs.report",
    path: (metadata) => `/runs/${metadata.run_paper_bound_run_id}/report`,
    ready: "run-report",
  },
  {
    name: "run-deck",
    routePattern: "/runs/:runId/deck",
    routeId: "runs.deck",
    path: (metadata) => `/runs/${metadata.core_run_id}/deck`,
    ready: "run-deck",
  },
  {
    name: "run-overview",
    routePattern: "/runs/:runId/overview",
    routeId: "runs.tab.overview",
    path: (metadata) => `/runs/${metadata.core_run_id}/overview`,
    ready: "run-overview",
  },
  {
    name: "run-causal",
    routePattern: "/runs/:runId/causal",
    routeId: "runs.tab.causal",
    path: (metadata) => `/runs/${metadata.core_run_id}/causal`,
    ready: "run-causal",
  },
  {
    name: "run-governance",
    routePattern: "/runs/:runId/governance",
    routeId: "runs.tab.governance",
    path: (metadata) => `/runs/${metadata.core_run_id}/governance`,
    ready: "run-governance",
  },
  {
    name: "run-evidence",
    routePattern: "/runs/:runId/evidence",
    routeId: "runs.tab.evidence",
    path: (metadata) => `/runs/${metadata.core_run_id}/evidence`,
    ready: "run-evidence",
  },
  {
    name: "run-workflow",
    routePattern: "/runs/:runId/workflow",
    routeId: "runs.tab.workflow",
    path: (metadata) => `/runs/${metadata.core_run_id}/workflow`,
    ready: "run-workflow",
  },
  {
    name: "run-artifacts",
    routePattern: "/runs/:runId/artifacts",
    routeId: "runs.tab.artifacts",
    path: (metadata) => `/runs/${metadata.core_run_id}/artifacts`,
    ready: "run-artifacts",
  },
  {
    name: "run-agents",
    routePattern: "/runs/:runId/agents",
    routeId: "runs.tab.agents",
    path: (metadata) => `/runs/${metadata.core_run_id}/agents`,
    ready: "run-agents",
  },
  {
    name: "run-debug",
    routePattern: "/runs/:runId/debug",
    routeId: "runs.tab.debug",
    path: (metadata) => `/runs/${metadata.core_run_id}/debug`,
    ready: "run-debug",
  },
  {
    name: "artifact",
    routePattern: "/artifacts/:artifactId",
    routeId: "artifacts.inspector",
    path: (metadata) => `/artifacts/${metadata.root_artifact_id}`,
    ready: "artifact",
  },
  {
    name: "evidence",
    routePattern: "/evidence",
    routeId: "evidence.fabric",
    path: (metadata) =>
      `/evidence?runId=${metadata.core_run_id}&focus=promotion&promotionId=${metadata.promotion_candidate_id}`,
    ready: "evidence",
  },
  {
    name: "knowledge",
    routePattern: "/knowledge",
    routeId: "lex.knowledge",
    path: () => "/knowledge",
    ready: "knowledge",
  },
  {
    name: "platform",
    routePattern: "/platform",
    routeId: "platform.health",
    path: () => "/platform",
    ready: "platform",
  },
  {
    name: "trust",
    routePattern: "/trust",
    routeId: "trust.posture",
    path: () => "/trust",
    ready: "trust",
  },
  {
    name: "welcome",
    routePattern: "/welcome",
    path: () => "/welcome",
    ready: "welcome",
  },
  {
    name: "public-decision-viewer",
    routePattern: "/public/decisions/:signedId",
    routeId: "runs.publicDecisionViewer",
    path: () => "/public/decisions/a11y-unknown-signed-id",
    ready: "public-decision-viewer",
  },
  {
    name: "case-workspace",
    routePattern: "/runs/:runId/case",
    routeId: "runs.caseWorkspace",
    path: (metadata) => `/runs/${metadata.run_paper_bound_run_id}/case`,
    ready: "case-workspace",
  },
];

export type DashboardRouteRedirect = {
  name: string;
  routePattern: string;
  path: (_metadata: RuntimeFixtureMetadata) => string;
  targetPattern: string;
  targetPath: (_metadata: RuntimeFixtureMetadata) => string;
  targetReady: SurfaceReadyKey;
};

/**
 * Redirect route leaves registered in APP_ROUTES, counted separately from
 * rendered page leaves. The wildcard is one finite route object, not an
 * unbounded set of pages.
 */
export const DASHBOARD_ROUTE_REDIRECTS: DashboardRouteRedirect[] = [
  {
    name: "run-detail-index",
    routePattern: "/runs/:runId",
    path: (metadata) => `/runs/${metadata.core_run_id}`,
    targetPattern: "/runs/:runId/overview",
    targetPath: (metadata) => `/runs/${metadata.core_run_id}/overview`,
    targetReady: "run-overview",
  },
  {
    name: "legacy-launch-alias",
    routePattern: "/launch",
    path: () => "/launch",
    targetPattern: "/compose",
    targetPath: () => "/compose",
    targetReady: "composer",
  },
  {
    name: "legacy-sources-alias",
    routePattern: "/sources",
    path: () => "/sources",
    targetPattern: "/evidence",
    targetPath: () => "/evidence",
    targetReady: "evidence",
  },
  {
    name: "legacy-data-alias",
    routePattern: "/data",
    path: () => "/data",
    targetPattern: "/evidence",
    targetPath: () => "/evidence",
    targetReady: "evidence",
  },
  {
    name: "legacy-lex-alias",
    routePattern: "/lex",
    path: () => "/lex",
    targetPattern: "/knowledge",
    targetPath: () => "/knowledge",
    targetReady: "knowledge",
  },
  {
    name: "legacy-health-alias",
    routePattern: "/health",
    path: () => "/health",
    targetPattern: "/platform",
    targetPath: () => "/platform",
    targetReady: "platform",
  },
  {
    name: "wildcard-to-home",
    routePattern: "*",
    path: () => "/__a11y_unknown_route__",
    targetPattern: "/",
    targetPath: () => "/",
    targetReady: "dashboard",
  },
];

/**
 * The identity-provider destination is configured per deployment and is not
 * an APP_ROUTES leaf. It is an explicit external boundary for this local SPA
 * route census; no external origin is followed or counted as a dashboard page.
 */
export const DASHBOARD_EXTERNAL_ROUTE_BOUNDARIES = [
  {
    sourcePath: "/login",
    setting: "VITE_LOGIN_URL",
    reason:
      "Deployment-configured identity-provider navigation is outside the mounted APP_ROUTES tree.",
  },
] as const;

export function readFixtureMetadata() {
  if (!cachedFixtureMetadata) {
    cachedFixtureMetadata = JSON.parse(
      fs.readFileSync(fixtureMetadataPath, "utf-8"),
    ) as RuntimeFixtureMetadata;
  }
  return cachedFixtureMetadata;
}

export function requireRunPaperFixtureMetadata(
  metadata: RuntimeFixtureMetadata,
): asserts metadata is RunPaperFixtureMetadata {
  for (const key of [
    "run_paper_empty_run_id",
    "run_paper_growth_run_id",
  ] as const) {
    if (typeof metadata[key] !== "string" || metadata[key].length === 0) {
      throw new Error(
        `Run paper visual fixture metadata is unavailable: ${key}`,
      );
    }
  }
}

export async function installDashboardTestState(
  page: Page,
  options?: {
    interfaceMode?: "analyst" | "clerk";
    theme?: "dark" | "light";
  },
) {
  // Headless Chromium may report offline in an isolated runner even though the
  // local fixture API is reachable. Normal journeys start online; offline cases
  // opt in explicitly with BrowserContext.setOffline(true).
  const context = page.context();
  await context.setOffline(false);
  if (
    page.url() === "about:blank" &&
    context.pages().length === 1 &&
    !(await page.evaluate(() => navigator.onLine))
  ) {
    // Chromium can ignore the initial no-op when only loopback is available.
    // Apply a real transition before navigation and check the browser's signal.
    await context.setOffline(true);
    await context.setOffline(false);
    await expect.poll(() => page.evaluate(() => navigator.onLine)).toBe(true);
  }
  await page.addInitScript(
    ({
      interfaceModeStorageKey,
      liveStorageKey,
      testInterfaceMode,
      testTheme,
      themeStorageKey,
    }) => {
      window.localStorage.setItem(liveStorageKey, "true");
      if (testTheme) {
        window.localStorage.setItem(themeStorageKey, testTheme);
      }
      if (testInterfaceMode) {
        window.localStorage.setItem(interfaceModeStorageKey, testInterfaceMode);
      }
      (
        window as Window & {
          __RUNTIME_DASHBOARD_TEST__?: boolean;
        }
      ).__RUNTIME_DASHBOARD_TEST__ = true;
    },
    {
      interfaceModeStorageKey: INTERFACE_MODE_STORAGE_KEY,
      liveStorageKey: LIVE_STORAGE_KEY,
      testInterfaceMode: options?.interfaceMode ?? null,
      testTheme: options?.theme ?? null,
      themeStorageKey: THEME_STORAGE_KEY,
    },
  );
}

/** Select an exact enabled model profile before a journey launches analysis. */
export async function selectExactModelRecipient(page: Page, profileId: string) {
  const profileSelect = page.getByLabel("Choose one model recipient");
  const exactOption = profileSelect.locator(`option[value="${profileId}"]`);
  await expect(profileSelect).toBeEnabled();
  await expect(exactOption).toHaveCount(1);
  await profileSelect.selectOption(profileId);
  await expect(profileSelect).toHaveValue(profileId);
}

export async function waitForDashboardSurface(
  page: Page,
  surface: SurfaceReadyKey,
) {
  await page.waitForLoadState("domcontentloaded");
  for (const testId of SURFACE_TEST_IDS[surface]) {
    await expect(page.getByTestId(testId)).toBeVisible({
      timeout: DEFAULT_TIMEOUT,
    });
  }
  const alternatives = SURFACE_TEST_ID_ALTERNATIVES[surface] ?? [];
  if (alternatives.length > 0) {
    await expect
      .poll(
        async () => {
          for (const candidate of alternatives) {
            if (
              await page
                .getByTestId(candidate)
                .first()
                .isVisible()
                .catch(() => false)
            ) {
              return candidate;
            }
          }
          return null;
        },
        { timeout: DEFAULT_TIMEOUT },
      )
      .not.toBeNull();
  }
  for (const selector of SURFACE_SELECTORS[surface] ?? []) {
    await expect(page.locator(selector)).toBeVisible({
      timeout: DEFAULT_TIMEOUT,
    });
  }
  if (surface === "run-causal") {
    await expect(page.getByTestId("run-tab-link-causal")).toHaveAttribute(
      "aria-current",
      "page",
      { timeout: DEFAULT_TIMEOUT },
    );
  }
}

export async function applyRuntimeApiScenario(
  page: Page,
  scenario: RuntimeApiScenario,
  overrides: RuntimeApiOverride[] = [],
) {
  const metadata = readFixtureMetadata();

  await page.route(ROUTE_PATTERN, async (route, request) => {
    try {
      const url = new URL(request.url());
      const override = overrides.find((candidate) =>
        runtimeApiOverrideMatches(candidate, request, url),
      );
      const contractFixtureDefinition = matchRuntimeContractFixture(
        request.method(),
        url.pathname,
      );
      const candidate = contractFixtureDefinition
        ? loadRuntimeContractFixture(contractFixtureDefinition)
        : null;
      const contractFixture =
        candidate && matchesFixtureQuery(candidate, url.searchParams)
          ? candidate
          : null;

      if (scenario === "network-fail") {
        await route.abort("failed");
        return;
      }

      if (scenario === "401" || scenario === "5xx") {
        await fulfillRuntimeProblem(
          route,
          scenario === "401" ? 401 : 503,
          url,
          override,
        );
        return;
      }

      if (
        scenario === "empty" &&
        request.method() !== "GET" &&
        !override &&
        !contractFixture
      ) {
        await route.continue();
        return;
      }

      const staticOverrideBody =
        override &&
        typeof override.body !== "function" &&
        typeof override.body !== "undefined";
      const upstreamResponse =
        contractFixture || staticOverrideBody ? null : await route.fetch();
      const upstreamResponseBody = upstreamResponse
        ? await upstreamResponse.text()
        : "";
      const upstreamPayload = contractFixture
        ? contractFixture.payload
        : upstreamResponse
          ? readJsonPayload(
              upstreamResponseBody,
              upstreamResponse.headers()["content-type"],
            )
          : undefined;

      let nextPayload =
        scenario === "empty"
          ? buildEmptyRuntimePayload(url, upstreamPayload)
          : upstreamPayload;

      if (override) {
        nextPayload = await resolveOverridePayload({
          metadata,
          override,
          payload: nextPayload,
          request,
          url,
        });
      }

      await route.fulfill({
        body:
          nextPayload === null || typeof nextPayload === "undefined"
            ? upstreamResponseBody
            : JSON.stringify(nextPayload),
        headers: {
          ...(upstreamResponse?.headers() ?? {}),
          "access-control-allow-origin": "*",
          "content-type": "application/json",
          ...override?.headers,
        },
        status: override?.status ?? upstreamResponse?.status() ?? 200,
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      if (
        message.includes("Target page, context or browser has been closed") ||
        message.includes("Response has been disposed")
      ) {
        return;
      }
      throw error;
    }
  });
}

export async function clearRuntimeApiScenarios(page: Page) {
  await page.unroute(ROUTE_PATTERN);
}

function runtimeApiOverrideMatches(
  override: RuntimeApiOverride,
  request: Request,
  url: URL,
) {
  if (
    override.method &&
    override.method.toUpperCase() !== request.method().toUpperCase()
  ) {
    return false;
  }

  if (typeof override.matcher === "string") {
    return url.pathname === override.matcher;
  }

  return override.matcher.test(url.pathname);
}

async function resolveOverridePayload(input: {
  metadata: RuntimeFixtureMetadata;
  override: RuntimeApiOverride;
  payload: unknown;
  request: Request;
  url: URL;
}) {
  if (typeof input.override.body === "function") {
    return input.override.body({
      metadata: input.metadata,
      payload: input.payload,
      request: input.request,
      url: input.url,
    });
  }

  if (typeof input.override.body !== "undefined") {
    return input.override.body;
  }

  return input.payload;
}

async function fulfillRuntimeProblem(
  route: Route,
  status: number,
  url: URL,
  override?: RuntimeApiOverride,
) {
  const code = status === 401 ? "runtime_unauthorized" : "runtime_unavailable";
  const detail =
    status === 401
      ? "Runtime API rejected the request"
      : "Runtime API is temporarily unavailable";

  await route.fulfill({
    body: JSON.stringify({
      code,
      detail,
      request_id: `playwright-${status}`,
      status,
      title: status === 401 ? "Unauthorized" : "Service Unavailable",
      type: "about:blank",
    }),
    headers: {
      "access-control-allow-origin": "*",
      "content-type": "application/json",
      "x-playwright-scenario": String(status),
      ...override?.headers,
    },
    status: override?.status ?? status,
  });
}

function readJsonPayload(
  responseBody: string,
  contentType: string | undefined,
): unknown {
  const normalizedContentType = contentType ?? "";

  if (!normalizedContentType.includes("application/json")) {
    return null;
  }

  try {
    return JSON.parse(responseBody) as unknown;
  } catch {
    return null;
  }
}

function buildEmptyRuntimePayload(url: URL, payload: unknown) {
  if (!payload || typeof payload !== "object") {
    return payload;
  }

  const record = structuredClone(payload as Record<string, unknown>);
  const pathname = url.pathname;

  if (pathname === "/api/v1/runs") {
    return {
      ...record,
      page: {
        ...(asRecord(record.page) ?? {}),
        count: 0,
        cursor: null,
        next_cursor: null,
        total: 0,
      },
      runs: [],
    };
  }

  if (pathname === "/api/v1/control/data/connectors") {
    return {
      ...record,
      connectors: [],
    };
  }

  if (pathname === "/api/v1/control/data/profiles") {
    return {
      ...record,
      profiles: [],
    };
  }

  if (pathname === "/api/v1/control/data/index/stats") {
    const stats = asRecord(record.stats);
    return {
      ...record,
      stats: stats ? zeroNumericFields(stats) : {},
    };
  }

  if (pathname === "/api/v1/control/data/promotion/candidates") {
    return {
      ...record,
      candidates: [],
    };
  }

  if (pathname === "/api/v1/control/lex/graph/stats") {
    return {
      ...record,
      db_exists: false,
      top_entity_types: [],
      top_predicates: [],
      total_entities: 0,
      total_facts: 0,
      total_provisions: 0,
    };
  }

  if (pathname.endsWith("/evidence-context")) {
    const context = asRecord(record.context) ?? {};
    return {
      ...record,
      context: {
        ...context,
        data_needs: [],
        data_snapshot_ref: null,
        evidence_bundle_ref: null,
        execution_plan_ref: null,
        fetch_plans: [],
        input_bindings_ref: null,
        promotion_candidates: [],
        related_artifacts: [],
        warnings: [],
      },
    };
  }

  if (pathname.endsWith("/timeline")) {
    const timeline = asRecord(record.timeline) ?? {};
    const summary = asRecord(timeline.summary);
    return {
      ...record,
      timeline: {
        ...timeline,
        events: [],
        notes: [],
        summary: summary ? zeroNumericFields(summary) : {},
      },
    };
  }

  if (pathname.endsWith("/lineage")) {
    const lineage = asRecord(record.lineage) ?? {};
    return {
      ...record,
      lineage: {
        ...lineage,
        corrupted_artifact_ids: [],
        edges: [],
        missing_artifact_ids: [],
        nodes: [],
        root_artifact_ids: [],
        total_edges: 0,
        total_nodes: 0,
        total_size_bytes: 0,
      },
    };
  }

  return record;
}

function zeroNumericFields(record: Record<string, unknown>) {
  return Object.fromEntries(
    Object.entries(record).map(([key, value]) => [
      key,
      typeof value === "number" ? 0 : value,
    ]),
  );
}

function asRecord(value: unknown) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }

  return value as Record<string, unknown>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export async function installHumanDecisionIdentity(page: Page, runId: string) {
  const VISUAL_CLOCK_TIME = "2026-01-01T00:00:00.000Z";
  await page.route("**/api/v1/auth/me", async (route) => {
    const requestUrl = new URL(route.request().url());
    if (
      route.request().method() !== "GET" ||
      requestUrl.pathname !== "/api/v1/auth/me"
    ) {
      await route.fallback();
      return;
    }
    const response = await route.fetch();
    const payload: unknown = await response.json();
    if (!isRecord(payload) || !Array.isArray(payload.permissions)) {
      throw new TypeError("DS9 visual fixture expected auth permissions");
    }
    const permissions = payload.permissions.filter(
      (permission): permission is string => typeof permission === "string",
    );
    const authority = isRecord(payload.organization_authority)
      ? payload.organization_authority
      : {};
    const actionStatus = isRecord(authority.action_status)
      ? authority.action_status
      : {};
    const appointments = Array.isArray(authority.appointments)
      ? authority.appointments
      : [];
    const userId = payload.user_id;
    const tenantId = payload.tenant_id;
    const cellId = payload.cell_id;
    if (
      typeof userId !== "string" ||
      typeof tenantId !== "string" ||
      typeof cellId !== "string"
    ) {
      throw new TypeError("DS9 visual fixture expected a scoped user identity");
    }
    const decisionCreatePermission = "runs.human_decisions.create";
    const fixtureAuthSessionRevision = `sha256:${createHash("sha256")
      .update(
        JSON.stringify([
          "policyos.visual-fixture.auth-me.v1",
          userId,
          tenantId,
          cellId,
          runId,
          decisionCreatePermission,
        ]),
      )
      .digest("hex")}`;
    // Give this synthetic visual identity a matching exact fixture grant so
    // the test exercises the available form and exact approval checks.
    const visualAppointment = {
      appointment_id: `visual-human-decision-create:${runId}`,
      revision: 1,
      subject: userId,
      issuer: "policyos.visual-fixture",
      tenant_id: tenantId,
      cell_id: cellId,
      document_sha256: `sha256:${"0".repeat(64)}`,
      source_id: "policyos.visual-fixture",
      selected_fragment: null,
      actions: [
        {
          permission: decisionCreatePermission,
          resource_kind: "run",
          resource_id: runId,
          effect: "allow",
          status: "allowed",
          reason: "visual fixture control state",
        },
      ],
      effective_at: VISUAL_CLOCK_TIME,
      expires_at: "2026-12-31T00:00:00.000Z",
      recorded_at: VISUAL_CLOCK_TIME,
      reason: "visual fixture control state",
      verifier: "policyos.visual-fixture",
      status: "verified",
    };
    const membershipRevision = authority.membership_revision;
    const sourceRevision = authority.source_revision;
    await route.fulfill({
      response,
      json: {
        ...payload,
        auth_session_revision: fixtureAuthSessionRevision,
        organization_authority: {
          ...authority,
          membership_revision:
            typeof membershipRevision === "number" &&
            Number.isInteger(membershipRevision) &&
            membershipRevision > 0
              ? membershipRevision
              : 1,
          source_revision:
            typeof sourceRevision === "number" &&
            Number.isInteger(sourceRevision) &&
            sourceRevision >= 0
              ? sourceRevision
              : 1,
          membership_source:
            typeof authority.membership_source === "string"
              ? authority.membership_source
              : "policyos.visual-fixture",
          group_ids: Array.isArray(authority.group_ids)
            ? authority.group_ids.filter(
                (groupId): groupId is string => typeof groupId === "string",
              )
            : [],
          action_status: {
            ...actionStatus,
            [decisionCreatePermission]: "organization_appointment_verified",
          },
          appointments: [...appointments, visualAppointment],
        },
        permissions: [...new Set([...permissions, decisionCreatePermission])],
      },
    });
  });
}
