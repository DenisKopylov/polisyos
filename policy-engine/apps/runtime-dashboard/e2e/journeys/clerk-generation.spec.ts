import { expect, test } from "@playwright/test";

import { ClerkSseFixture } from "../helpers/clerk-sse-fixture";
import { installDashboardTestState } from "../helpers/runtime-dashboard";

type LaunchResponse = {
  message: string;
  meta: {
    generated_at: string;
    request_id: string;
    source_kinds: string[];
  };
  run_id: string;
  status: "accepted";
};

function accepted(runId: string): LaunchResponse {
  return {
    message: "Fixture launch accepted",
    meta: {
      generated_at: new Date().toISOString(),
      request_id: `ui01-${runId}`,
      source_kinds: ["core_run"],
    },
    run_id: runId,
    status: "accepted",
  };
}

function deferred<Value>() {
  let resolve!: (_value: Value) => void;
  const promise = new Promise<Value>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

test("@smoke native Clerk stream follows the selected conversation through reload", async ({
  page,
}, testInfo) => {
  test.skip(
    testInfo.project.name !== "chromium",
    "Native EventSource journey is scoped to desktop Chromium.",
  );
  test.setTimeout(45_000);
  const oldPrompt = "UI01 old stream question alpha";
  const currentPrompt = "UI01 selected conversation question beta";
  const oldRunId = "ui01-run-a";
  const currentRunId = "ui01-run-b";
  const stream = new ClerkSseFixture();
  const secondLaunchReceived = deferred<void>();
  const releaseSecondLaunch = deferred<LaunchResponse>();
  let launchCount = 0;
  let secondLaunchBody: unknown;

  await installDashboardTestState(page, { interfaceMode: "clerk" });
  await stream.start();
  await stream.routeEventSources(page);
  await page.route("**/api/v1/control/runs/nl", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    launchCount += 1;
    if (launchCount === 1) {
      await route.fulfill({ status: 200, json: accepted(oldRunId) });
      return;
    }
    if (launchCount === 2) {
      secondLaunchBody = route.request().postDataJSON();
      secondLaunchReceived.resolve();
      const response = await releaseSecondLaunch.promise;
      await route.fulfill({ status: 200, json: response });
      return;
    }
    await route.fulfill({ status: 500, json: { detail: "Unexpected launch" } });
  });

  try {
    const firstAuthResponse = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return (
        url.pathname === "/api/v1/auth/me" &&
        response.request().method() === "GET"
      );
    });
    await page.goto("/");
    const authResponse = await firstAuthResponse;
    expect(authResponse.ok()).toBe(true);
    expect((await authResponse.json()).user_id).toBe("fixture-analyst");

    const input = page.getByPlaceholder("Ask a policy question...");
    await expect(input).toBeVisible();
    await input.fill(oldPrompt);
    await page.getByRole("button", { name: "Analyze" }).click();
    await stream.waitForConnection(oldRunId);
    await expect(page.getByLabel("Processing")).toBeVisible();

    await page.getByRole("button", { name: "History" }).click();
    await page.getByRole("button", { name: "New Conversation" }).click();
    await stream.waitForDisconnect(oldRunId);
    await expect(input).toBeEnabled();
    const historyHeader = page
      .getByTestId("app-shell")
      .getByRole("heading", { name: "Conversation History", exact: true })
      .locator("xpath=../..");
    await historyHeader
      .getByRole("button", { name: "Close", exact: true })
      .click();

    await input.fill(currentPrompt);
    await page.getByRole("button", { name: "Analyze" }).click();
    await secondLaunchReceived.promise;
    expect(JSON.stringify(secondLaunchBody)).toContain(currentPrompt);
    await expect(input).toBeDisabled();
    await expect(page.getByText(currentPrompt, { exact: true })).toBeVisible();
    expect(stream.activeConnections(currentRunId)).toBe(0);

    // Native EventSource has closed. The hook-level test separately delivers a
    // late callback after close; this browser check proves the transport edge.
    expect(stream.activeConnections(oldRunId)).toBe(0);
    expect(
      stream.sendSnapshot(oldRunId, {
        finished_at: new Date().toISOString(),
        status: "completed",
      }),
    ).toBe(0);
    await expect(page.getByText(currentPrompt, { exact: true })).toBeVisible();

    releaseSecondLaunch.resolve(accepted(currentRunId));
    await stream.waitForConnection(currentRunId);
    await expect(page.getByLabel("Processing")).toBeVisible();
    const finishedAt = new Date().toISOString();
    expect(
      stream.sendSnapshot(currentRunId, {
        finished_at: finishedAt,
        status: "completed",
      }),
    ).toBe(1);
    const completedLink = page.getByRole("link", {
      name: "View Full Analysis",
    });
    await expect(completedLink).toHaveAttribute(
      "href",
      `/runs/${currentRunId}`,
    );
    await expect(page.getByLabel("Processing")).toHaveCount(0);
    await stream.waitForDisconnect(currentRunId);

    await page.getByRole("button", { name: "History" }).click();
    await page.getByRole("button", { name: "New Conversation" }).click();
    await expect(
      page.getByText("What policy would you like to analyze?"),
    ).toBeVisible();

    const reloadAuthResponse = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return (
        url.pathname === "/api/v1/auth/me" &&
        response.request().method() === "GET"
      );
    });
    await page.reload();
    const reloadedAuth = await reloadAuthResponse;
    expect(reloadedAuth.ok()).toBe(true);
    expect((await reloadedAuth.json()).user_id).toBe("fixture-analyst");
    await expect(
      page.getByPlaceholder("Ask a policy question..."),
    ).toBeVisible();
    await expect(page.getByLabel("Processing")).toHaveCount(0);

    await page.getByRole("button", { name: "History" }).click();
    const loadButtons = page.getByRole("button", { name: "Load" });
    await expect(loadButtons).toHaveCount(2);
    await loadButtons.nth(1).click();
    await expect(page.getByText(oldPrompt, { exact: true })).toBeVisible();
    await expect(
      page.getByRole("link", { name: "View Full Analysis" }),
    ).toHaveCount(0);

    await page.getByRole("button", { name: "History" }).click();
    await page.getByRole("button", { name: "Load" }).first().click();
    await expect(page.getByText(currentPrompt, { exact: true })).toBeVisible();
    await expect(
      page.getByRole("link", { name: "View Full Analysis" }),
    ).toHaveAttribute("href", `/runs/${currentRunId}`);
    await expect(
      page.getByPlaceholder("Ask a policy question..."),
    ).toBeEnabled();
    await expect(page.getByLabel("Processing")).toHaveCount(0);
  } finally {
    releaseSecondLaunch.resolve(accepted(currentRunId));
    await stream.close();
  }
});
