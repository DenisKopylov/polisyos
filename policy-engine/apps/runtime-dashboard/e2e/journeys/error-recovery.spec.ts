import { setTimeout as delay } from "node:timers/promises";
import type { components } from "@polisyos/runtime-api-client/types";
import {
  expect,
  test,
  type Page,
  type Request,
  type Route,
} from "@playwright/test";

import {
  applyRuntimeApiScenario,
  clearRuntimeApiScenarios,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

async function readOfflineRows(
  page: Page,
  storeName: string,
): Promise<unknown[]> {
  return page.evaluate(async (name) => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open("runtime-dashboard-offline");
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    try {
      return await new Promise<unknown[]>((resolve, reject) => {
        const request = database
          .transaction(name, "readonly")
          .objectStore(name)
          .getAll();
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
    } finally {
      database.close();
    }
  }, storeName);
}

async function prepareNlLaunch(page: Page) {
  const metadata = readFixtureMetadata();

  await page.goto("/compose");
  await waitForDashboardSurface(page, "composer");
  await page.getByTestId("composer-mode-nl").click();
  await page
    .getByTestId("composer-nl-brief")
    .fill("Trigger runtime recovery flow for dashboard coverage.");
  await page
    .getByTestId(/llm-profile-/)
    .first()
    .click();
  await page
    .getByTestId("composer-nl-data-snapshot")
    .fill(metadata.data_snapshot_artifact_id);

  return metadata;
}

async function recoverAcceptedNlRun(
  page: Page,
  interruption: "reload-404" | "same-tab-503",
) {
  const metadata = await prepareNlLaunch(page);
  const documentTimeOrigin = await page.evaluate(() => performance.timeOrigin);
  const openA = page.getByRole("link", { name: "Open recovered run" });
  const attemptPath = "/api/v1/control/admission-attempts/by-idempotency-key";
  const sameTabStatuses: number[] = [];
  let injected503 = false;
  let releaseSameTabReadback!: () => void;
  const sameTabReadback = new Promise<void>((resolve) => {
    releaseSameTabReadback = resolve;
  });
  if (interruption === "same-tab-503") {
    page.on("response", (response) => {
      if (
        response.request().method() === "GET" &&
        new URL(response.url()).pathname === attemptPath
      ) {
        sameTabStatuses.push(response.status());
      }
    });
  }
  let postCount = 0;
  type AcceptedLaunch = {
    attemptId: string | null;
    jobId: string | null;
    key: string | null;
    runId: string | null;
    status: number;
    launchStatus: unknown;
  };
  let accepted: AcceptedLaunch | null = null;
  const requireAccepted = (): AcceptedLaunch => {
    if (accepted === null)
      throw new Error("Initial launch response not captured");
    return accepted;
  };
  let afterReload = false;
  let postReloadLookups = 0;
  let serverAttempt: Record<string, unknown> | null = null;
  let serverJob: Record<string, unknown> | null = null;
  let readableRun: Record<string, unknown> | null = null;

  await page.route("**" + attemptPath, async (route) => {
    if (interruption === "same-tab-503") {
      expect(route.request().headers()["idempotency-key"]).toBe(
        requireAccepted().key,
      );
      if (!injected503) {
        injected503 = true;
        await route.fulfill({
          status: 503,
          json: {
            code: "temporary_unavailable",
            detail: "Attempt readback is temporarily unavailable",
            status: 503,
          },
        });
        return;
      }
      // Keep A unreadable until B is saved and the unavailable state is checked.
      await sameTabReadback;
    } else if (!afterReload || postReloadLookups++ === 0) {
      // Keep A undiscovered until after reload and an early absent lookup.
      await route.fulfill({
        status: 404,
        contentType: "application/json",
        body: JSON.stringify({
          code: "control_pre_admission_attempt_not_found",
          detail: "Attempt readback has not appeared yet",
          status: 404,
        }),
      });
      return;
    }
    const response = await route.fetch();
    if (response.status() === 200) {
      serverAttempt = (await response.json()) as Record<string, unknown>;
    }
    await route.fulfill({ response });
  });
  await page.route("**/api/v1/control/runs/nl", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    postCount += 1;
    const response = await route.fetch();
    const body = (await response.json()) as Record<string, unknown>;
    accepted = {
      attemptId: response.headers()["x-control-admission-attempt-id"] ?? null,
      jobId: typeof body.job_id === "string" ? body.job_id : null,
      key: route.request().headers()["idempotency-key"] ?? null,
      runId: typeof body.run_id === "string" ? body.run_id : null,
      status: response.status(),
      launchStatus: body.status,
    };
    // The server has accepted A; only its response to this tab is lost.
    await route.abort("failed");
  });
  await page.route("**/api/v1/control/jobs/*", async (route) => {
    const launch = accepted;
    const url = new URL(route.request().url());
    if (
      route.request().method() !== "GET" ||
      !launch?.jobId ||
      url.pathname !==
        `/api/v1/control/jobs/${encodeURIComponent(launch.jobId)}`
    ) {
      await route.continue();
      return;
    }
    const live = await route.fetch();
    if (live.status() === 200) {
      serverJob = (await live.json()) as Record<string, unknown>;
    }
    await route.fulfill({ response: live });
  });
  await page.route("**/api/v1/runs/*", async (route) => {
    const launch = accepted;
    const url = new URL(route.request().url());
    if (
      route.request().method() !== "GET" ||
      !launch?.runId ||
      url.pathname !== `/api/v1/runs/${encodeURIComponent(launch.runId)}`
    ) {
      await route.continue();
      return;
    }
    const live = await route.fetch();
    expect(live.status()).toBe(200);
    const payload = (await live.json()) as { run?: Record<string, unknown> };
    readableRun = payload.run ?? null;
    await route.fulfill({ response: live });
  });

  try {
    await page.getByTestId("composer-launch-nl").click();
    if (interruption === "same-tab-503") {
      await expect.poll(() => sameTabStatuses).toEqual([503]);
      await expect(openA).toHaveCount(0);
    } else {
      await expect(
        page.getByTestId("control-pre-admission-recovery"),
      ).toBeVisible();
    }
    const launch = requireAccepted();
    expect(launch).toMatchObject({ status: 200, launchStatus: "accepted" });
    expect(launch.attemptId).toMatch(/^[a-f0-9]{32}$/u);
    expect(launch.key).toBeTruthy();
    expect(launch.runId).toBeTruthy();
    expect(launch.jobId).toBeTruthy();
    expect(postCount).toBe(1);
    await expect
      .poll(async () =>
        (await readOfflineRows(page, "control-pre-admission-recovery")).some(
          (row) =>
            typeof row === "object" &&
            row !== null &&
            "idempotencyKey" in row &&
            row.idempotencyKey === launch.key,
        ),
      )
      .toBe(true);

    await page.getByTestId("composer-nl-brief").fill("Working draft B");
    await expect
      .poll(async () =>
        JSON.stringify(await readOfflineRows(page, "composer-drafts")).includes(
          "Working draft B",
        ),
      )
      .toBe(true);
    expect(postCount).toBe(1);
  } finally {
    releaseSameTabReadback();
  }

  const launch = requireAccepted();
  if (interruption === "reload-404") {
    await page.reload();
    await waitForDashboardSurface(page, "composer");
    afterReload = true;
    await expect(openA).toHaveCount(0);
  }
  await expect(page.getByTestId("composer-nl-brief")).toHaveValue(
    "Working draft B",
  );
  if (interruption === "same-tab-503") {
    await expect.poll(() => sameTabStatuses).toEqual([503, 200]);
    expect(await page.evaluate(() => performance.timeOrigin)).toBe(
      documentTimeOrigin,
    );
    await expect(page).toHaveURL(/\/compose(?:[?#]|$)/u);
  }
  await expect
    .poll(() => serverAttempt?.status, { timeout: 15_000 })
    .toBe("admitted");
  if (interruption === "reload-404") {
    expect(postReloadLookups).toBeGreaterThanOrEqual(2);
  }
  const observed = serverAttempt as Record<string, unknown> | null;
  if (observed === null) throw new Error("Server attempt was not read back");
  expect(observed.attempt_id).toBe(launch.attemptId);
  expect(observed.run_id).toBe(launch.runId);
  expect(observed.job_id).toBe(launch.jobId);
  expect(observed.status).toBe("admitted");
  expect(observed.owner_binding).toMatchObject({
    tenant_id: metadata.tenant_a,
    cell_id: metadata.cell_a,
    run_id: launch.runId,
  });
  await expect(openA).toBeVisible({ timeout: 20_000 });
  expect(serverJob).toMatchObject({
    job_id: launch.jobId,
    run_id: launch.runId,
    kind: "natural_language_run",
    state: "completed",
  });
  expect(readableRun).toMatchObject({
    source_kind: "core_run",
    control_job_id: launch.jobId,
    tenant_id: metadata.tenant_a,
    cell_id: metadata.cell_a,
  });
  const selectedRun = readableRun as Record<string, unknown> | null;
  const coreRunId = selectedRun?.run_id;
  if (typeof coreRunId !== "string" || !coreRunId) {
    throw new Error("The authorized Core run has no concrete ID");
  }
  expect(coreRunId).not.toBe(launch.runId);
  await expect(openA).toHaveAttribute(
    "href",
    `/runs/${encodeURIComponent(coreRunId)}/overview`,
  );
  expect(postCount).toBe(1);
  await openA.click();
  await expect(page).toHaveURL(
    new RegExp(`/runs/${encodeURIComponent(coreRunId)}/overview`),
  );
  await waitForDashboardSurface(page, "run-overview");
  expect(postCount).toBe(1);
  expect(
    JSON.stringify(await readOfflineRows(page, "composer-drafts")),
  ).toContain("Working draft B");
}

test.describe("runtime-dashboard error recovery", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page);
  });

  test("redirects to login when runtime requests return 401", async ({
    page,
  }) => {
    await prepareNlLaunch(page);
    await applyRuntimeApiScenario(page, "401");

    await page.getByTestId("composer-launch-nl").click();
    await waitForDashboardSurface(page, "login");
    await expect(page).toHaveURL(/\/login\?next=%2Fcompose/);
  });

  test("surfaces API outages with a runtime incident banner and accepts an explicit retry", async ({
    page,
  }) => {
    const metadata = await prepareNlLaunch(page);
    await applyRuntimeApiScenario(page, "5xx");

    await page.getByTestId("composer-launch-nl").click();
    await expect(page.getByTestId("runtime-banner")).toBeVisible();
    await waitForDashboardSurface(page, "composer");

    await clearRuntimeApiScenarios(page);
    await applyRuntimeApiScenario(page, "ok", [
      {
        matcher: "/api/v1/control/runs/nl",
        method: "POST",
        body: {
          message: "Fixture launch accepted",
          meta: {
            generated_at: new Date().toISOString(),
            request_id: "playwright-launch-recovery",
            source_kinds: ["core_run"],
          },
          run_id: metadata.core_run_id,
          status: "accepted",
        },
      },
    ]);

    await page.getByTestId("composer-launch-nl").click();
    await expect(page).toHaveURL(
      new RegExp(`/runs/${metadata.core_run_id}/overview`),
    );
    await waitForDashboardSurface(page, "run-overview");
  });

  test("opens the actual recovered Core run after reload without sending draft B", async ({
    page,
  }) => {
    await recoverAcceptedNlRun(page, "reload-404");
  });

  test("opens the actual recovered Core run in the same tab after a 503 without sending draft B", async ({
    page,
  }) => {
    await recoverAcceptedNlRun(page, "same-tab-503");
  });

  test("restores the same Composer draft after verified access changes", async ({
    context,
    page,
  }) => {
    type AuthReply = components["schemas"]["AuthMeResponse"];
    type StoredDraft = {
      key: string;
      envelope: {
        family: string;
        slot: string;
        tenantId: string;
        userId: string;
        version: number;
        encodedPayload: {
          fromRunId: string | null;
          key: string;
          mode: string;
          values: Record<string, unknown>;
        };
      };
    };
    const draftText =
      "FG67 working draft B with the selected population and outcome.";
    const authUrl = "**/api/v1/auth/me";
    const isAuthRead = (request: Request) =>
      new URL(request.url()).pathname === "/api/v1/auth/me" &&
      request.method() === "GET";
    const checking = page.getByText("Checking workspace access…", {
      exact: true,
    });
    const denied = page.getByText(
      "Your account does not have access to this workspace.",
      { exact: true },
    );
    const brief = page.getByTestId("composer-nl-brief");
    const launch = page.getByTestId("composer-launch-nl");
    let postCount = 0;
    await page.route(
      /\/api\/v1\/control\/runs(?:\/nl)?(?:\?.*)?$/,
      async (route) => {
        if (route.request().method() === "POST") {
          postCount += 1;
          await route.abort("blockedbyclient");
          return;
        }
        await route.continue();
      },
    );

    const firstRead = page.waitForResponse((response) =>
      isAuthRead(response.request()),
    );
    const metadata = await prepareNlLaunch(page);
    const initialResponse = await firstRead;
    expect(initialResponse.ok()).toBe(true);
    const initialIdentity = (await initialResponse.json()) as AuthReply;
    const owner = {
      tenant_id: metadata.tenant_a,
      cell_id: metadata.cell_a,
      user_id: "fixture-analyst",
    };
    expect(initialIdentity).toMatchObject(owner);
    expect(initialIdentity.permissions).toContain("runs.launch");

    async function readDraftB() {
      const rows = (await readOfflineRows(
        page,
        "composer-drafts",
      )) as StoredDraft[];
      const selected = rows.find(
        ({ envelope }) =>
          envelope?.slot === "nl:new" &&
          envelope.encodedPayload?.values?.nlRequest === draftText,
      );
      if (!selected) return null;
      const { family, slot, tenantId, userId, version, encodedPayload } =
        selected.envelope;
      // Retiring the form can flush the same values with a new save timestamp.
      const { fromRunId, key, mode, values } = encodedPayload;
      return {
        physicalKey: selected.key,
        family,
        slot,
        tenantId,
        userId,
        version,
        draft: { fromRunId, key, mode, values },
      };
    }

    await brief.fill(draftText);
    await expect.poll(readDraftB).toMatchObject({
      family: "composer-draft",
      slot: "nl:new",
      tenantId: owner.tenant_id,
      userId: owner.user_id,
      version: 1,
      draft: {
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: {
          nlRequest: draftText,
          nlDataSourceRef: metadata.data_snapshot_artifact_id,
        },
      },
    });
    const savedDraft = await readDraftB();
    if (!savedDraft)
      throw new Error("Composer draft B is unavailable in IndexedDB");

    let withdrawLaunch = false;
    let pendingAuthReply = Promise.resolve();
    const controlAuthReply = async (route: Route) => {
      if (!isAuthRead(route.request())) {
        await route.continue();
        return;
      }
      const withdrawAtRead = withdrawLaunch;
      await pendingAuthReply;
      if (!withdrawAtRead) {
        await route.continue();
        return;
      }
      const response = await route.fetch({ maxRedirects: 0 });
      if (!response.ok()) {
        await route.fulfill({ response });
        return;
      }
      const identity = (await response.json()) as AuthReply;
      await route.fulfill({
        status: response.status(),
        json: {
          ...identity,
          roles: ["viewer"],
          permissions: ["dashboard.view", "runs.view"],
        },
      });
    };
    await page.route(authUrl, controlAuthReply);

    async function reconnect(withdraw: boolean) {
      withdrawLaunch = withdraw;
      let releaseAuthReply!: () => void;
      pendingAuthReply = new Promise<void>((resolve) => {
        releaseAuthReply = resolve;
      });
      try {
        const nextRead = page.waitForRequest(isAuthRead);
        await context.setOffline(false);
        const request = await nextRead;
        await expect(checking).toBeVisible();
        await expect(denied).toHaveCount(0);
        await expect(brief).toHaveCount(0);
        await expect(launch).toHaveCount(0);

        const reply = page.waitForResponse(
          (response) => response.request() === request,
        );
        releaseAuthReply();
        const response = await reply;
        expect(response.ok()).toBe(true);
        const identity = (await response.json()) as AuthReply;
        expect(identity).toMatchObject(owner);
        return identity;
      } finally {
        releaseAuthReply();
      }
    }

    try {
      await context.setOffline(true);
      await expect
        .poll(() => page.evaluate(() => navigator.onLine))
        .toBe(false);
      await expect(denied).toHaveCount(0);
      const viewer = await reconnect(true);
      expect(viewer.roles).toEqual(["viewer"]);
      expect(viewer.permissions).toContain("runs.view");
      expect(viewer.permissions).not.toContain("runs.launch");
      await expect(denied).toBeVisible();
      await expect(brief).toHaveCount(0);
      await expect(launch).toHaveCount(0);
      expect(await readDraftB()).toEqual(savedDraft);
      expect(postCount).toBe(0);

      await context.setOffline(true);
      await expect
        .poll(() => page.evaluate(() => navigator.onLine))
        .toBe(false);
      const regranted = await reconnect(false);
      expect(regranted.roles).toEqual(initialIdentity.roles);
      expect(regranted.permissions).toContain("runs.launch");
      await expect(page).toHaveURL(/\/compose(?:[?#]|$)/u);
      await expect(brief).toHaveValue(draftText);
      await expect(brief).toBeEditable();
      await expect(page.getByTestId("composer-nl-data-snapshot")).toHaveValue(
        metadata.data_snapshot_artifact_id,
      );
      await expect(
        page.getByText("Restored offline draft", { exact: true }),
      ).toBeVisible();
      expect(await readDraftB()).toEqual(savedDraft);
      expect(postCount).toBe(0);
    } finally {
      await page.unroute(authUrl, controlAuthReply);
      await context.setOffline(false);
    }
  });

  test("resolves same-account Composer conflicts in two tabs and reopens the saved draft", async ({
    context,
    page,
  }) => {
    type DraftRow = {
      key: string;
      envelope: {
        family: string;
        slot: string;
        tenantId: string;
        userId: string;
        version: number;
        encodedPayload: {
          fromRunId: string | null;
          key: string;
          mode: string;
          updatedAt: number;
          values: {
            domainHint: string;
            nlDataSourceRef: string;
            nlRequest: string;
          };
        };
      };
    };
    const metadata = readFixtureMetadata();
    const owner = {
      tenant_id: metadata.tenant_a,
      cell_id: metadata.cell_a,
      user_id: "fixture-analyst",
    };
    const launchPosts: string[] = [];
    context.on("request", (request) => {
      const path = new URL(request.url()).pathname;
      if (
        request.method() === "POST" &&
        /^\/api\/v1\/control\/runs(?:\/nl)?$/.test(path)
      ) {
        launchPosts.push(path);
      }
    });

    async function openComposer(tab: Page) {
      const identity = tab.waitForResponse(
        (response) =>
          response.request().method() === "GET" &&
          new URL(response.url()).pathname === "/api/v1/auth/me",
      );
      await tab.goto("/compose");
      await waitForDashboardSurface(tab, "composer");
      const response = await identity;
      expect(response.ok()).toBe(true);
      expect(await response.json()).toMatchObject(owner);
      return tab.getByTestId("composer-nl-brief");
    }

    async function readDraft(tab: Page) {
      const rows = (await readOfflineRows(
        tab,
        "composer-drafts",
      )) as DraftRow[];
      return (
        rows.find(
          ({ envelope }) =>
            envelope?.family === "composer-draft" &&
            envelope.slot === "nl:new" &&
            envelope.tenantId === owner.tenant_id &&
            envelope.userId === owner.user_id,
        ) ?? null
      );
    }

    const firstBrief = await openComposer(page);
    await firstBrief.fill("Shared Composer draft");
    await expect(
      page.getByText("Draft saved on this device", { exact: true }),
    ).toBeVisible();
    const base = await readDraft(page);
    expect(base).toMatchObject({
      envelope: {
        version: 1,
        encodedPayload: {
          fromRunId: null,
          key: "nl:new",
          mode: "nl",
          values: {
            domainHint: "custom",
            nlRequest: "Shared Composer draft",
            nlDataSourceRef: "",
          },
        },
      },
    });

    const second = await context.newPage();
    await installDashboardTestState(second);
    const secondBrief = await openComposer(second);
    await expect(secondBrief).toHaveValue("Shared Composer draft");
    expect(await readDraft(second)).toEqual(base);

    await page.bringToFront();
    await page
      .getByRole("combobox", { name: "Domain hint" })
      .selectOption("energy");
    await firstBrief.fill("First tab revision one");
    await expect
      .poll(async () => (await readDraft(page))?.envelope.encodedPayload.values)
      .toMatchObject({
        nlRequest: "First tab revision one",
        domainHint: "energy",
      });
    const firstRevision = await readDraft(page);
    await second.bringToFront();
    await secondBrief.fill("Second tab proposal");
    await second
      .getByTestId("composer-nl-data-snapshot")
      .fill(metadata.data_snapshot_artifact_id);

    const field = second.getByTestId("composer-draft-conflict-field-nlRequest");
    const keep = field.getByRole("radio", { name: /^Keep my edit/ });
    const latest = field.getByRole("radio", {
      name: /^Use the latest saved value/,
    });
    const apply = second.getByRole("button", {
      name: "Apply choices",
      exact: true,
    });
    await expect(
      field.getByText("First tab revision one", { exact: true }),
    ).toBeVisible();
    await expect(
      field.getByText("Second tab proposal", { exact: true }),
    ).toBeVisible();
    await expect(latest).toBeVisible();
    await expect(apply).toBeDisabled();
    expect(await readDraft(second)).toEqual(firstRevision);
    await keep.check();
    await expect(apply).toBeEnabled();

    await page.bringToFront();
    await firstBrief.fill("First tab revision two");
    await expect
      .poll(
        async () =>
          (await readDraft(page))?.envelope.encodedPayload.values.nlRequest,
      )
      .toBe("First tab revision two");
    const secondRevision = await readDraft(page);
    await second.bringToFront();
    await apply.click();
    await expect(
      field.getByText("First tab revision two", { exact: true }),
    ).toBeVisible();
    await expect(apply).toBeDisabled();
    await expect(keep).not.toBeChecked();
    expect(await readDraft(second)).toEqual(secondRevision);

    await keep.check();
    await apply.click();
    await expect(second.getByTestId("composer-draft-conflict")).toHaveCount(0);
    await expect(
      second.getByText("Draft saved on this device", { exact: true }),
    ).toBeVisible();
    const chosenValues = {
      nlRequest: "Second tab proposal",
      nlDataSourceRef: metadata.data_snapshot_artifact_id,
      domainHint: "energy",
    };
    const saved = await readDraft(second);
    expect(saved).toMatchObject({
      key: base?.key,
      envelope: { version: 1, encodedPayload: { values: chosenValues } },
    });
    expect(saved?.envelope.encodedPayload.updatedAt).toBeGreaterThan(
      secondRevision?.envelope.encodedPayload.updatedAt ?? 0,
    );

    await page.close();
    await second.close();
    const reopened = await context.newPage();
    await installDashboardTestState(reopened);
    await expect(await openComposer(reopened)).toHaveValue(
      chosenValues.nlRequest,
    );
    await expect(
      reopened.getByRole("combobox", { name: "Domain hint" }),
    ).toHaveValue(chosenValues.domainHint);
    await expect(reopened.getByTestId("composer-nl-data-snapshot")).toHaveValue(
      chosenValues.nlDataSourceRef,
    );
    expect(await readDraft(reopened)).toEqual(saved);
    expect(launchPosts).toEqual([]);
  });

  test("keeps the saved Composer draft on native quota refusal and hands off the recovered revision", async ({
    context,
    page,
  }) => {
    test.setTimeout(90_000);
    type DraftRow = {
      key: string;
      envelope: {
        family: string;
        slot: string;
        tenantId: string;
        userId: string;
        encodedPayload: {
          updatedAt: number;
          values: { nlRequest: string; nlDataSourceRef: string };
        };
      };
    };
    const metadata = readFixtureMetadata();
    const seed = "Saved draft before the device quota changes.";
    const unsaved = "Local draft text edited during the quota refusal. ".repeat(
      64,
    );
    const handoff = "Recovered draft revised before leaving Composer.";
    const brief = page.getByTestId("composer-nl-brief");
    const snapshot = page.getByTestId("composer-nl-data-snapshot");
    const savedStatus = page.getByText("Draft saved on this device", {
      exact: true,
    });
    const pendingStatus = page.getByText("Unsaved changes", { exact: true });
    const launchPosts: string[] = [];
    context.on("request", (request) => {
      const path = new URL(request.url()).pathname;
      if (
        request.method() === "POST" &&
        /^\/api\/v1\/control\/runs(?:\/nl)?$/.test(path)
      ) {
        launchPosts.push(path);
      }
    });

    async function readDraft() {
      const rows = (await readOfflineRows(
        page,
        "composer-drafts",
      )) as DraftRow[];
      return (
        rows.find(
          ({ envelope }) =>
            envelope?.family === "composer-draft" &&
            envelope.slot === "nl:new" &&
            envelope.tenantId === metadata.tenant_a &&
            envelope.userId === "fixture-analyst",
        ) ?? null
      );
    }

    await installDashboardTestState(page, { interfaceMode: "analyst" });
    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");
    await brief.fill(seed);
    await expect(savedStatus).toBeVisible();
    const before = await readDraft();
    if (!before) {
      throw new Error("The initial Composer draft did not commit.");
    }
    expect(before.envelope.encodedPayload.values.nlRequest).toBe(seed);

    // Constrain only this temporary Chromium context's loopback origin.
    const origin = new URL(page.url()).origin;
    const devTools = await context.newCDPSession(page);
    try {
      await devTools.send("Storage.overrideQuotaForOrigin", {
        origin,
        quotaSize: 1,
      });
      const quota = await devTools.send("Storage.getUsageAndQuota", { origin });
      expect(quota).toMatchObject({ overrideActive: true, quota: 1 });
      // Chromium's IndexedDB bucket can use cached capacity for 30 seconds
      // after the seed write, even while DevTools reports the new quota.
      await delay(31_000);
      await brief.fill(unsaved);
      await expect(page.getByText(/^Draft save failed\./)).toHaveAttribute(
        "role",
        "status",
      );
      await expect(pendingStatus).toBeVisible();
      await expect(brief).toHaveValue(unsaved);
      await expect(savedStatus).toHaveCount(0);
      expect(await readDraft()).toEqual(before);
    } finally {
      await devTools.send("Storage.overrideQuotaForOrigin", { origin });
      const quota = await devTools.send("Storage.getUsageAndQuota", { origin });
      expect(quota.overrideActive).toBe(false);
      await devTools.detach();
    }

    await snapshot.fill(metadata.data_snapshot_artifact_id);
    await expect(savedStatus).toBeVisible();
    const recovered = await readDraft();
    if (!recovered) {
      throw new Error("The recovered Composer draft did not commit.");
    }
    expect(recovered.key).toBe(before.key);
    expect(recovered.envelope.encodedPayload.updatedAt).toBeGreaterThan(
      before.envelope.encodedPayload.updatedAt,
    );
    expect(recovered.envelope.encodedPayload.values).toMatchObject({
      nlDataSourceRef: metadata.data_snapshot_artifact_id,
      nlRequest: unsaved,
    });

    const documentTimeOrigin = await page.evaluate(
      () => performance.timeOrigin,
    );
    const runs = page
      .getByRole("link")
      .and(page.locator('a[href="/runs"]'))
      .first();
    await expect(runs).toBeVisible();
    await brief.fill(handoff);
    await expect(pendingStatus).toBeVisible();
    expect(await readDraft()).toEqual(recovered);
    await runs.click();
    await expect(page).toHaveURL(/\/runs(?:[?#]|$)/u);
    expect(await page.evaluate(() => performance.timeOrigin)).toBe(
      documentTimeOrigin,
    );
    await expect
      .poll(
        async () =>
          (await readDraft())?.envelope.encodedPayload.values.nlRequest,
      )
      .toBe(handoff);
    const carried = await readDraft();
    if (!carried) {
      throw new Error("Leaving Composer did not commit the working revision.");
    }
    expect(carried.key).toBe(before.key);
    expect(carried.envelope.encodedPayload.updatedAt).toBeGreaterThan(
      recovered.envelope.encodedPayload.updatedAt,
    );

    await page.goto("/compose");
    await expect(brief).toHaveValue(handoff);
    expect(await readDraft()).toEqual(carried);
    const reloadedFrom = await page.evaluate(() => performance.timeOrigin);
    await page.reload();
    await expect(brief).toHaveValue(handoff);
    await expect(snapshot).toHaveValue(metadata.data_snapshot_artifact_id);
    expect(await page.evaluate(() => performance.timeOrigin)).toBeGreaterThan(
      reloadedFrom,
    );
    expect(await readDraft()).toEqual(carried);
    expect(launchPosts).toEqual([]);
  });

  test("keeps empty workspace responses stable on routes that depend on catalog data", async ({
    page,
  }) => {
    await applyRuntimeApiScenario(page, "empty");

    await page.goto("/runs");
    await waitForDashboardSurface(page, "runs-list");
    await expect(page.getByText(/No runs matched/i)).toBeVisible();

    await page.goto("/evidence");
    await waitForDashboardSurface(page, "evidence");
    await expect(
      page.getByText(/No promotion candidates/i).first(),
    ).toBeVisible();

    await page.goto("/knowledge");
    await waitForDashboardSurface(page, "knowledge");
    await expect(page.getByText(/No knowledge graph found/i)).toBeVisible();
  });

  test("treats network failures as runtime incidents without leaving the shell", async ({
    page,
  }) => {
    await prepareNlLaunch(page);
    await applyRuntimeApiScenario(page, "network-fail");

    await page.getByTestId("composer-launch-nl").click();
    await expect(page.getByTestId("app-shell")).toBeVisible();
    await expect(page.getByTestId("runtime-banner")).toBeVisible();
  });
});
