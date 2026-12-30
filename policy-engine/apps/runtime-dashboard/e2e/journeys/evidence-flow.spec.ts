import { expect, test } from "@playwright/test";

import type { DataPreviewResponse } from "../../src/api/hooks/usePreviewFetchPlan";

import {
  applyRuntimeApiScenario,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const LOCAL_PREVIEW_RESPONSE: DataPreviewResponse = {
  meta: {
    generated_at: "2026-12-17T00:00:00Z",
    request_id: "req_evidence_flow_preview_fixture",
    source_kinds: [],
  },
  preview: {
    connector_id: "world-bank",
    dataset_id: "inflation",
    completeness: 0.9,
    coverage_ok: true,
    quality_min: 0.75,
    row_count: 12,
    status: "ok",
  },
};

test.describe("runtime-dashboard evidence flow", () => {
  test.beforeEach(async ({ page }) => {
    await installDashboardTestState(page);
  });

  test("keeps run evidence visible when optional capability discovery is throttled", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();
    let limited = 0;
    await page.route("**/api/v1/control/capabilities/search", async (route) => {
      const body = route.request().postDataJSON();
      if (body.search.request_id !== "evidence-capability-discovery") {
        await route.continue();
        return;
      }
      limited += 1;
      await route.fulfill({
        status: 429,
        headers: { "Retry-After": "60" },
        json: {
          code: "rate_limit_exceeded",
          detail: "Runtime request rate limit exceeded",
        },
      });
    });
    await page.goto(`/evidence?runId=${metadata.core_run_id}`);
    await waitForDashboardSurface(page, "evidence");
    const panel = page.getByTestId("capability-discovery-panel");
    await expect(panel.getByRole("status")).toHaveText(
      "Capability discovery is unavailable.",
    );
    await expect(panel.getByRole("button")).toHaveCount(0);
    await expect(page.getByTestId(/^evidence-need-/).first()).toBeVisible();
    expect(limited).toBeGreaterThan(0);
  });

  test("@smoke renders evidence preview and lineage, and preserves pending decisions when Runtime requires step-up", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();
    const promotionId = metadata.promotion_candidate_id;
    const approvePath = `/api/v1/control/data/promotion/${promotionId}/approve`;
    const rejectPath = `/api/v1/control/data/promotion/${promotionId}/reject`;
    const previewRequests: Array<{
      allow_fallback?: boolean;
      fetch_plan?: { plan_id?: string };
    }> = [];
    const blockedExternalRequests: string[] = [];
    await applyRuntimeApiScenario(page, "ok", [
      {
        matcher: approvePath,
        method: "POST",
        status: 403,
        body: {
          code: "step_up_required",
          detail: "A fresh step-up assertion is required.",
        },
      },
      {
        matcher: rejectPath,
        method: "POST",
        status: 403,
        body: {
          code: "step_up_required",
          detail: "A fresh step-up assertion is required.",
        },
      },
    ]);
    // Preview is answered locally so the journey exercises the dashboard
    // mutation/UI without contacting a live data connector.
    await page.route("**/*", async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const isHttp = url.protocol === "http:" || url.protocol === "https:";
      const isLoopback = ["127.0.0.1", "localhost", "::1", "[::1]"].includes(
        url.hostname,
      );
      if (isHttp && !isLoopback) {
        blockedExternalRequests.push(url.origin);
        await route.abort("blockedbyclient");
        return;
      }

      if (url.pathname.replace(/\/+$/, "") === "/api/v1/control/data/preview") {
        expect(request.method()).toBe("POST");
        previewRequests.push(
          request.postDataJSON() as {
            allow_fallback?: boolean;
            fetch_plan?: { plan_id?: string };
          },
        );
        await route.fulfill({
          status: 200,
          json: LOCAL_PREVIEW_RESPONSE,
        });
        return;
      }

      await route.fallback();
    });

    await page.goto(
      `/evidence?runId=${metadata.core_run_id}&focus=promotion&promotionId=${metadata.promotion_candidate_id}`,
    );
    await waitForDashboardSurface(page, "evidence");

    const needButton = page.getByTestId(/^evidence-need-/).first();
    await expect(needButton).toBeVisible();
    await needButton.click();
    await expect(page).toHaveURL(/focus=need/);

    const planButton = page.getByTestId(/^evidence-plan-/).first();
    await expect(planButton).toBeVisible();
    await planButton.click();
    await expect(page).toHaveURL(/focus=plan/);
    const preview = page.getByTestId("fetch-plan-preview");
    await expect(preview).toBeVisible();
    await expect(preview).toContainText(/rows=12/, { timeout: 20_000 });
    const selectedPlanId = new URL(page.url()).searchParams.get("planId");
    expect(selectedPlanId).toBeTruthy();
    expect(previewRequests).toHaveLength(1);
    expect(previewRequests[0]).toMatchObject({
      allow_fallback: true,
      fetch_plan: expect.objectContaining({ plan_id: selectedPlanId }),
    });
    const promotionButton = page.getByTestId(
      `evidence-promotion-${metadata.promotion_candidate_id}`,
    );
    await expect(promotionButton).toBeVisible();
    await promotionButton.click();
    await expect(page).toHaveURL(/focus=promotion/);

    const decisionRequests: string[] = [];
    page.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (
        request.method() === "POST" &&
        (pathname === approvePath || pathname === rejectPath)
      ) {
        decisionRequests.push(pathname);
      }
    });

    const approveButton = page.getByTestId(`promotion-approve-${promotionId}`);
    const rejectButton = page.getByTestId(`promotion-reject-${promotionId}`);

    await approveButton.click();
    const approvalDialog = page.getByRole("alertdialog");
    await expect(approvalDialog).toBeVisible();
    await approvalDialog.getByRole("button", { name: /^Cancel$/i }).click();
    await expect(approvalDialog).toHaveCount(0);
    expect(decisionRequests).toEqual([]);

    // The dialog confirms intent only. Runtime still needs a fresh,
    // resource-bound step-up assertion, which this local fixture does not issue.
    const approvalResponsePromise = page.waitForResponse((response) => {
      const request = response.request();
      return (
        request.method() === "POST" &&
        new URL(response.url()).pathname === approvePath
      );
    });
    await approveButton.click();
    await page
      .getByRole("alertdialog")
      .getByRole("button", { name: /^Approve$/i })
      .click();
    const approvalResponse = await approvalResponsePromise;
    expect(approvalResponse.status()).toBe(403);
    expect(await approvalResponse.json()).toMatchObject({
      code: "step_up_required",
    });
    await expect(
      page.getByTestId("api-error-technical-details").filter({
        hasText: "step_up_required",
      }),
    ).toHaveCount(1);
    await expect(page.getByText(/status=pending/i)).toBeVisible();

    const rejectionResponsePromise = page.waitForResponse((response) => {
      const request = response.request();
      return (
        request.method() === "POST" &&
        new URL(response.url()).pathname === rejectPath
      );
    });
    await rejectButton.click();
    await page
      .getByRole("alertdialog")
      .getByRole("button", { name: /^Reject$/i })
      .click();
    const rejectionResponse = await rejectionResponsePromise;
    expect(rejectionResponse.status()).toBe(403);
    expect(await rejectionResponse.json()).toMatchObject({
      code: "step_up_required",
    });
    await expect(
      page.getByTestId("api-error-technical-details").filter({
        hasText: "step_up_required",
      }),
    ).toHaveCount(2);
    await expect(page.getByText(/status=pending/i)).toBeVisible();
    expect(decisionRequests).toEqual([approvePath, rejectPath]);

    await page
      .getByTestId(/^evidence-artifact-/)
      .first()
      .click();
    await expect(page).toHaveURL(/focus=artifact/);

    await page
      .getByRole("link", { name: /^Open evidence /i })
      .first()
      .click();
    await expect(page).toHaveURL(/focus=artifact/);
    await waitForDashboardSurface(page, "evidence");

    // Evidence links retain the run context. Open the fixture artifact route
    // directly to verify its lineage surface separately.
    await page.goto(`/artifacts/${metadata.root_artifact_id}`);
    await waitForDashboardSurface(page, "artifact");
    await page.getByRole("button", { name: /Lineage/i }).click();
    await expect(page.getByText(/lineage/i).first()).toBeVisible();
    expect(blockedExternalRequests).toEqual([]);
  });

  test("does not send or queue promotion decisions while offline", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();
    const promotionId = metadata.promotion_candidate_id;
    const decisionPaths = new Set([
      `/api/v1/control/data/promotion/${promotionId}/approve`,
      `/api/v1/control/data/promotion/${promotionId}/reject`,
    ]);
    const decisionRequests: string[] = [];

    await page.goto(
      `/evidence?runId=${metadata.core_run_id}&focus=promotion&promotionId=${promotionId}`,
    );
    await waitForDashboardSurface(page, "evidence");

    page.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (request.method() === "POST" && decisionPaths.has(pathname)) {
        decisionRequests.push(pathname);
      }
    });

    try {
      await page.context().setOffline(true);
      await expect
        .poll(() => page.evaluate(() => navigator.onLine))
        .toBe(false);

      const offlineFeedback = page.getByTestId("promotion-offline-feedback");
      await expect(offlineFeedback).toBeVisible();
      await expect(offlineFeedback).toContainText(
        /Connection is unavailable\./i,
      );
      await expect(offlineFeedback).toContainText(
        /Reconnect, then check the current state before trying again\./i,
      );

      await page.getByTestId(`promotion-approve-${promotionId}`).click();
      await page.getByTestId(`promotion-reject-${promotionId}`).click();

      expect(decisionRequests).toEqual([]);
      await expect(page.getByRole("alertdialog")).toHaveCount(0);
      await expect(page.getByText(/status=pending/i)).toBeVisible();
    } finally {
      await page.context().setOffline(false);
    }
  });
  test("does not send a decision if connectivity drops while confirmation is open", async ({
    page,
  }) => {
    const metadata = readFixtureMetadata();
    const promotionId = metadata.promotion_candidate_id;
    const approvePath = `/api/v1/control/data/promotion/${promotionId}/approve`;
    const decisionRequests: string[] = [];

    await page.goto(
      `/evidence?runId=${metadata.core_run_id}&focus=promotion&promotionId=${promotionId}`,
    );
    await waitForDashboardSurface(page, "evidence");

    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        new URL(request.url()).pathname === approvePath
      ) {
        decisionRequests.push(approvePath);
      }
    });

    const approvalButton = page.getByTestId(`promotion-approve-${promotionId}`);
    await approvalButton.click();
    const approvalDialog = page.getByRole("alertdialog");
    await expect(approvalDialog).toBeVisible();

    try {
      await page.context().setOffline(true);
      await expect
        .poll(() => page.evaluate(() => navigator.onLine))
        .toBe(false);

      const offlineFeedback = page.getByTestId("promotion-offline-feedback");
      await expect(offlineFeedback).toBeVisible();
      await expect(offlineFeedback).toContainText(
        /Connection is unavailable\./i,
      );

      await approvalDialog.getByRole("button", { name: /^Approve$/i }).click();

      expect(decisionRequests).toEqual([]);
      await expect(approvalDialog).toHaveCount(0);
      await expect(page.getByText(/status=pending/i)).toBeVisible();
    } finally {
      await page.context().setOffline(false);
    }
  });
});
