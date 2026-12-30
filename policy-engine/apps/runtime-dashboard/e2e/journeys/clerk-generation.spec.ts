import { expect, test, type Route } from "@playwright/test";

import { ClerkSseFixture } from "../helpers/clerk-sse-fixture";
import {
  installDashboardTestState,
  selectExactModelRecipient,
} from "../helpers/runtime-dashboard";

type LaunchResponse = {
  effective_execution_profile: "dev" | "research" | "governed" | "production";
  job_id: string;
  message: string;
  meta: {
    generated_at: string;
    request_id: string;
    source_kinds: string[];
  };
  run_id: string;
  status: "accepted" | "rejected";
};

type LaunchReceipt = {
  attemptId: string | null;
  httpStatus: number;
  requestBody: unknown;
  response: LaunchResponse;
};

function requireReceipt(
  receipt: LaunchReceipt | null,
  launch: string,
): LaunchReceipt {
  if (receipt === null) {
    throw new Error(`Fixture Runtime did not return launch ${launch}.`);
  }
  return receipt;
}

function expectAcceptedReceipt(receipt: LaunchReceipt, question: string) {
  expect(receipt.httpStatus).toBe(200);
  expect(receipt.response).toMatchObject({
    effective_execution_profile: "dev",
    job_id: expect.any(String),
    meta: {
      generated_at: expect.any(String),
      request_id: expect.any(String),
      source_kinds: expect.any(Array),
    },
    run_id: expect.any(String),
    status: "accepted",
  });
  expect(receipt.attemptId).toMatch(/^[a-f0-9]{32}$/u);
  expect(receipt.requestBody).toMatchObject({
    execution_plan: {
      auto_materialization: true,
      require_preflight: true,
    },
    llm_model: expect.any(String),
    llm_models: [expect.any(String)],
    max_parallel_models: 1,
    request: question,
  });
  const requestBody = receipt.requestBody as {
    execution_profile?: unknown;
    llm_model?: unknown;
    llm_models?: unknown;
  };
  expect(requestBody.llm_models).toEqual([requestBody.llm_model]);
  expect(requestBody).not.toHaveProperty("execution_profile");
}

function deferred<Value>() {
  let resolve!: (_value: Value) => void;
  const promise = new Promise<Value>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

function fetchWithVerifiedFixtureSession(route: Route) {
  const url = new URL(route.request().url());
  url.pathname = url.pathname.replace(
    /^\/api\/v1\//u,
    "/api/v1/_dashboard_fixture_clerk/",
  );
  return route.fetch({ url: url.href, maxRedirects: 0 });
}

test("@smoke native Clerk stream follows the selected conversation through reload", async ({
  baseURL,
  page,
}) => {
  test.setTimeout(45_000);
  const oldPrompt = "UI01 old stream question alpha";
  const currentPrompt = "UI01 selected conversation question beta";
  const stream = new ClerkSseFixture();
  const releaseSecondLaunch = deferred<void>();
  let launchCount = 0;
  let firstLaunch: LaunchReceipt | null = null;
  let secondLaunch: LaunchReceipt | null = null;

  await installDashboardTestState(page, { interfaceMode: "clerk" });
  const origin = new URL(baseURL ?? "");
  expect(origin.hostname).toBe("127.0.0.1");
  await page.route(
    (url) =>
      url.origin === origin.origin && url.pathname.startsWith("/api/v1/"),
    async (route) => {
      await route.fulfill({
        response: await fetchWithVerifiedFixtureSession(route),
      });
    },
  );
  await stream.start();
  await stream.routeEventSources(page);
  await page.route(
    (url) =>
      url.origin === origin.origin &&
      url.pathname === "/api/v1/control/runs/nl",
    async (route) => {
      if (route.request().method() !== "POST") {
        await route.fallback();
        return;
      }
      launchCount += 1;
      const requestBody = route.request().postDataJSON();
      const response = await fetchWithVerifiedFixtureSession(route);
      const launchResponse = (await response.json()) as LaunchResponse;
      const receipt: LaunchReceipt = {
        attemptId: response.headers()["x-control-admission-attempt-id"] ?? null,
        httpStatus: response.status(),
        requestBody,
        response: launchResponse,
      };
      if (launchCount === 1) {
        firstLaunch = receipt;
        await route.fulfill({ response });
        return;
      }
      if (launchCount === 2) {
        secondLaunch = receipt;
        await releaseSecondLaunch.promise;
        await route.fulfill({ response });
        return;
      }
      await route.fulfill({
        status: 500,
        json: { detail: "Unexpected launch" },
      });
    },
  );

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
    const session = await authResponse.json();
    expect(session).toMatchObject({
      user_id: "fixture-clerk-analyst",
      auth_session_revision: expect.stringMatching(/^sha256:[a-f0-9]{64}$/u),
    });

    const input = page.getByPlaceholder("Ask a policy question...");
    await expect(input).toBeVisible();
    await selectExactModelRecipient(page, "gpt5_mini_gateway");
    await input.fill(oldPrompt);
    await page.getByRole("button", { name: "Analyze" }).click();
    await expect
      .poll(() => firstLaunch !== null, { timeout: 15_000 })
      .toBe(true);
    const first = requireReceipt(firstLaunch, "A");
    expectAcceptedReceipt(first, oldPrompt);
    const oldRunId = first.response.run_id;
    await stream.waitForConnection(oldRunId);
    await expect(page.getByLabel("Processing")).toBeVisible();
    // A's real durable Runtime attempt must be read back before B may use a
    // different request key. This also prevents the fixture from hiding an
    // unresolved admission behind a synthetic accepted response.
    await expect(page.getByTestId("pre-admission-recovery-status")).toHaveText(
      "admitted",
      { timeout: 10_000 },
    );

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

    // Creating a conversation clears its recipient selection; bind the exact
    // profile again before sending the new prompt.
    await selectExactModelRecipient(page, "gpt5_mini_gateway");
    await input.fill(currentPrompt);
    const secondLaunchRequest = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname === "/api/v1/control/runs/nl",
      { timeout: 15_000 },
    );
    await page.getByRole("button", { name: "Analyze" }).click();
    const request = await secondLaunchRequest;
    expect(request.postDataJSON()).toMatchObject({ request: currentPrompt });
    await expect
      .poll(() => secondLaunch !== null, { timeout: 15_000 })
      .toBe(true);
    const second = requireReceipt(secondLaunch, "B");
    expectAcceptedReceipt(second, currentPrompt);
    const currentRunId = second.response.run_id;
    expect(currentRunId).not.toBe(oldRunId);
    expect(launchCount).toBe(2);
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

    releaseSecondLaunch.resolve();
    await stream.waitForConnection(currentRunId);
    await expect(page.getByLabel("Processing")).toBeVisible();
    const finishedAt = new Date().toISOString();
    expect(
      stream.sendSnapshot(currentRunId, {
        cursor: finishedAt,
        finished_at: finishedAt,
        run_id: currentRunId,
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
    expect(await reloadedAuth.json()).toMatchObject({
      user_id: session.user_id,
      auth_session_revision: session.auth_session_revision,
    });
    await expect(
      page.getByPlaceholder("Ask a policy question..."),
    ).toBeVisible();
    await expect(page.getByLabel("Processing")).toHaveCount(0);
    const currentAttemptId = second.attemptId;
    if (!currentAttemptId) {
      throw new Error("Fixture Runtime did not return B's durable attempt ID.");
    }
    await expect(page.getByTestId("pre-admission-recovery-status")).toHaveText(
      "admitted",
      { timeout: 10_000 },
    );
    await expect(
      page.getByTestId("control-pre-admission-recovery"),
    ).toContainText(currentAttemptId);

    await page.getByRole("button", { name: "History" }).click();
    await expect(page.getByRole("button", { name: "Load" })).toHaveCount(2);
    const transcript = page.getByRole("log");
    await page.getByRole("button", { name: oldPrompt, exact: true }).click();
    await expect(
      transcript.getByText(oldPrompt, { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "View Full Analysis" }),
    ).toHaveCount(0);

    await page.getByRole("button", { name: "History" }).click();
    await page
      .getByRole("button", { name: currentPrompt, exact: true })
      .click();
    await expect(
      transcript.getByText(currentPrompt, { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "View Full Analysis" }),
    ).toHaveAttribute("href", `/runs/${currentRunId}`);
    await expect(
      page.getByPlaceholder("Ask a policy question..."),
    ).toBeEnabled();
    await expect(page.getByLabel("Processing")).toHaveCount(0);
  } finally {
    releaseSecondLaunch.resolve();
    await stream.close();
  }
});
