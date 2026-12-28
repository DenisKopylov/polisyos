import { expect, test, type Route } from "@playwright/test";

import { installDashboardTestState } from "../helpers/runtime-dashboard";

type ArtifactRef = {
  artifact_id: string;
  kind: string;
  manifest_profile_sha256: string;
  media_type: string;
};

type FramingReadback = {
  frame_scope_refs: Record<string, string>;
  revision: {
    original_question: string;
    revision_number: number;
    submission: {
      case_context?: {
        answers: Array<{
          answer: {
            action: string;
            option_id?: string | null;
          };
          actor_subject: string;
        }>;
        billing_status: string;
        case_id: string;
        compiler_model: string;
        producer_kind: string;
        status: string;
        targets: Array<{ target_percent: number | string }>;
      } | null;
      previous_revision_ref?: ArtifactRef | null;
      question: string;
      frames: Array<{
        frame_id: string;
        unknowns: Array<{
          allow_refusal: boolean;
          options: Array<{ label: string; option_id: string }>;
          resolution_kind: string;
          unknown_id: string;
        }>;
      }>;
    };
  };
  revision_ref: ArtifactRef;
};

type FramingApiCall = {
  method: string;
  path: string;
  requestBody?: unknown;
  responseBody?: unknown;
  status: number;
};

type LaunchRequest = {
  context?: {
    policy_problem_framing?: {
      frame_id?: string;
      frame_scope_ref?: string;
      revision_ref?: ArtifactRef;
    };
  };
  llm_model?: string;
  llm_models?: string[];
  llm_profile_ids?: string[];
  request?: string;
};

function readbackFrom(value: unknown): FramingReadback {
  return value as FramingReadback;
}

function fetchWithVerifiedFixtureSession(route: Route) {
  const url = new URL(route.request().url());
  url.pathname = url.pathname.replace(
    /^\/api\/v1\//u,
    "/api/v1/_dashboard_fixture_clerk/",
  );
  return route.fetch({ url: url.href, maxRedirects: 0 });
}

test("@smoke Clerk framing uses the local simulation fixture and binds launch scope", async ({
  baseURL,
  page,
}, testInfo) => {
  test.skip(
    testInfo.project.name !== "chromium",
    "The verified Clerk framing journey is scoped to desktop Chromium.",
  );
  test.skip(
    process.env.POLISYOS_DASHBOARD_SOURCE_BOUND_PROFILE_FIXTURE === "1",
    "That fixture deliberately omits the verified Clerk session.",
  );
  test.setTimeout(45_000);

  const firstQuestion = "From a 40% baseline, increase the outcome by 10%.";
  const revisedQuestion =
    "From a 40% baseline, increase by 10 percentage points.";
  const launchProfileId = "gpt5_mini_gateway";
  const origin = new URL(baseURL ?? "");
  expect(origin.origin).toBe("http://127.0.0.1:5173");

  const apiCalls: FramingApiCall[] = [];
  const offOriginRequests: string[] = [];
  let interceptedLaunch: LaunchRequest | null = null;

  await installDashboardTestState(page, { interfaceMode: "clerk" });
  // Proposal, answer and exact readback cross the fixture Runtime API. Only the
  // eventual launch is intercepted before control admission or job creation.
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin.origin) {
      offOriginRequests.push(url.origin);
      await route.abort("blockedbyclient");
      return;
    }
    if (!url.pathname.startsWith("/api/v1/")) {
      await route.fallback();
      return;
    }

    if (
      url.pathname === "/api/v1/control/runs/nl" &&
      request.method() === "POST"
    ) {
      interceptedLaunch = request.postDataJSON() as LaunchRequest;
      await route.fulfill({
        status: 422,
        contentType: "application/json",
        body: JSON.stringify({
          detail: "E2E stopped the launch before job creation.",
        }),
      });
      return;
    }

    const response = await fetchWithVerifiedFixtureSession(route);
    const call: FramingApiCall = {
      method: request.method(),
      path: url.pathname,
      status: response.status(),
    };
    if (request.method() === "POST") {
      call.requestBody = request.postDataJSON();
    }
    if (
      url.pathname === "/api/v1/control/runs/nl/framing/proposal" ||
      url.pathname === "/api/v1/control/runs/nl/framing/answer" ||
      (request.method() === "GET" &&
        url.pathname.startsWith("/api/v1/control/runs/nl/framing/"))
    ) {
      call.responseBody = await response.json();
    }
    apiCalls.push(call);
    await route.fulfill({ response });
  });

  const sessionResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname === "/api/v1/auth/me";
  });
  await page.goto("/");
  const sessionResponse = await sessionResponsePromise;
  expect(sessionResponse.ok()).toBe(true);
  await expect
    .poll(() =>
      apiCalls.some((call) => call.path === "/api/v1/control/llm/profiles"),
    )
    .toBe(true);
  expect(
    apiCalls.find((call) => call.path === "/api/v1/control/llm/profiles")
      ?.status,
  ).toBe(200);

  const input = page.getByPlaceholder("Ask a policy question...");
  await input.fill(firstQuestion);
  await page
    .getByRole("checkbox", { name: "Review problem framing first" })
    .check();
  await page.getByRole("button", { name: "Review framing" }).click();
  await expect(
    page.getByRole("heading", { name: "Problem framing candidate" }),
  ).toBeVisible();
  const profileSelect = page.getByLabel("Choose one model recipient");
  await expect(profileSelect).toHaveValue("");
  await expect(
    page.getByText(
      "A model profile is only needed if you launch an analysis after reviewing the framing.",
      { exact: true },
    ),
  ).toBeVisible();

  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.path === "/api/v1/control/runs/nl/framing/proposal" &&
            call.method === "POST",
        ).length,
    )
    .toBe(1);
  const firstProposalCall = apiCalls.find(
    (call) =>
      call.path === "/api/v1/control/runs/nl/framing/proposal" &&
      call.method === "POST",
  );
  expect(firstProposalCall?.status).toBe(200);
  expect(firstProposalCall?.requestBody).toMatchObject({
    language: "en",
    question: firstQuestion,
  });
  const first = readbackFrom(firstProposalCall?.responseBody);
  const firstContext = first.revision.submission.case_context;
  expect(firstContext).toMatchObject({
    billing_status: "unrun",
    compiler_model: "policyos-framing-local-v1",
    producer_kind: "local_simulation",
    status: "candidate_unverified",
    targets: expect.any(Array),
  });
  expect(
    firstContext?.targets.map((target) => Number(target.target_percent)),
  ).toEqual([44, 50]);
  expect(first.revision.submission.frames).toHaveLength(2);
  expect(new Set(Object.values(first.frame_scope_refs)).size).toBe(2);
  expect(first.revision.submission.frames[0]?.unknowns).toContainEqual(
    expect.objectContaining({
      allow_refusal: true,
      resolution_kind: "user_choice",
      unknown_id: "percent_interpretation",
    }),
  );

  const firstFrame = first.revision.submission.frames[0];
  if (!firstFrame) throw new Error("Initial candidate frame is missing.");
  const firstFrameScope = first.frame_scope_refs[firstFrame.frame_id];
  if (!firstFrameScope) throw new Error("Initial frame scope is missing.");
  expect(firstFrameScope).toMatch(/^sha256:[a-f0-9]{64}$/u);
  await expect(page.getByText(firstFrameScope, { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Select frame" }).first().click();
  await page.getByRole("button", { name: "I decline to choose" }).click();
  await expect(
    page.getByText(
      "No interpretation was selected. Launch is unavailable until the question is revised.",
      { exact: true },
    ),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Launch with this framing" }),
  ).toHaveCount(0);

  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.path === "/api/v1/control/runs/nl/framing/answer" &&
            call.method === "POST",
        ).length,
    )
    .toBe(1);
  const answerCall = apiCalls.find(
    (call) =>
      call.path === "/api/v1/control/runs/nl/framing/answer" &&
      call.method === "POST",
  );
  expect(answerCall?.status).toBe(200);
  expect(answerCall?.requestBody).toMatchObject({
    action: "decline",
    case_id: firstContext?.case_id,
    frame_id: firstFrame.frame_id,
    frame_scope_ref: firstFrameScope,
    previous_revision_ref: first.revision_ref,
    unknown_id: "percent_interpretation",
  });
  const declined = readbackFrom(answerCall?.responseBody);
  expect(
    declined.revision.submission.case_context?.answers.at(-1)?.answer,
  ).toMatchObject({
    action: "decline",
    unknown_id: "percent_interpretation",
  });
  expect(
    declined.revision.submission.case_context?.answers.at(-1)?.actor_subject,
  ).toBe("fixture-clerk-analyst");

  await page.getByRole("button", { name: "Revise this question" }).click();
  await expect(input).toHaveValue(firstQuestion);
  await input.fill(revisedQuestion);
  await page.getByRole("button", { name: "Review framing" }).click();
  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.path === "/api/v1/control/runs/nl/framing/proposal" &&
            call.method === "POST",
        ).length,
    )
    .toBe(2);

  const proposals = apiCalls.filter(
    (call) =>
      call.path === "/api/v1/control/runs/nl/framing/proposal" &&
      call.method === "POST",
  );
  const revisedProposalCall = proposals[1];
  expect(revisedProposalCall?.status).toBe(200);
  expect(revisedProposalCall?.requestBody).toMatchObject({
    case_id: firstContext?.case_id,
    previous_revision_ref: declined.revision_ref,
    question: revisedQuestion,
  });
  const revised = readbackFrom(revisedProposalCall?.responseBody);
  expect(revised.revision.original_question).toBe(firstQuestion);
  expect(revised.revision.submission.question).toBe(revisedQuestion);
  expect(revised.revision.revision_number).toBe(3);
  const currentQuestionSection = page
    .getByRole("region", { name: "Problem framing candidate" })
    .getByRole("heading", { name: "clerk.framing.question" })
    .locator("..");
  await expect(
    currentQuestionSection.getByText(revisedQuestion, { exact: true }),
  ).toBeVisible();
  expect(revised.revision.submission.frames).toHaveLength(1);
  expect(
    revised.revision.submission.case_context?.targets.map((target) =>
      Number(target.target_percent),
    ),
  ).toEqual([50]);
  const revisedFrame = revised.revision.submission.frames[0];
  if (!revisedFrame) throw new Error("Revised candidate frame is missing.");
  const revisedFrameScope = revised.frame_scope_refs[revisedFrame.frame_id];
  if (!revisedFrameScope) throw new Error("Revised frame scope is missing.");
  expect(revisedFrameScope).toMatch(/^sha256:[a-f0-9]{64}$/u);
  expect(revisedFrameScope).not.toBe(firstFrameScope);
  await expect(
    page.getByText(revisedFrameScope, { exact: true }),
  ).toBeVisible();

  const readPath = `/api/v1/control/runs/nl/framing/${encodeURIComponent(revised.revision_ref.artifact_id)}?manifest_profile_sha256=${encodeURIComponent(revised.revision_ref.manifest_profile_sha256)}`;
  const exactRead = await page.evaluate(async (path) => {
    const response = await fetch(path, { cache: "no-store" });
    return { body: await response.json(), status: response.status };
  }, readPath);
  expect(exactRead.status).toBe(200);
  expect(exactRead.body).toEqual(revised);

  await page.getByRole("button", { name: "Select frame" }).click();
  await page
    .getByRole("button", { name: "Confirm this candidate frame" })
    .click();
  const launchButton = page.getByRole("button", {
    name: "Launch with this framing",
  });
  await expect(launchButton).toBeDisabled();

  await expect(
    profileSelect.locator(`option[value='${launchProfileId}']`),
  ).toHaveCount(1);
  await profileSelect.selectOption(launchProfileId);
  await expect(launchButton).toBeEnabled();
  await launchButton.click();
  await expect.poll(() => interceptedLaunch !== null).toBe(true);

  const launch = interceptedLaunch as LaunchRequest;
  expect(launch).toMatchObject({
    llm_model: expect.any(String),
    llm_models: [launch.llm_model],
    llm_profile_ids: [launchProfileId],
    request: revisedQuestion,
    context: {
      policy_problem_framing: {
        frame_id: revisedFrame.frame_id,
        frame_scope_ref: revisedFrameScope,
        revision_ref: revised.revision_ref,
      },
    },
  });
  expect(offOriginRequests).toEqual([]);
  expect(
    apiCalls.filter((call) => call.path === "/api/v1/control/runs/nl").length,
  ).toBe(0);
  await page.unrouteAll({ behavior: "wait" });
});

test("@smoke Composer restores the saved framing pointer and requires fresh confirmation", async ({
  baseURL,
  page,
}, testInfo) => {
  test.skip(
    testInfo.project.name !== "chromium",
    "The verified Composer framing journey is scoped to desktop Chromium.",
  );
  test.skip(
    process.env.POLISYOS_DASHBOARD_SOURCE_BOUND_PROFILE_FIXTURE === "1",
    "That fixture deliberately omits the verified Clerk session.",
  );
  test.setTimeout(45_000);

  const question = "From a 40% baseline, increase the outcome by 10%.";
  const origin = new URL(baseURL ?? "");
  expect(origin.origin).toBe("http://127.0.0.1:5173");
  const apiCalls: FramingApiCall[] = [];
  const offOriginRequests: string[] = [];
  let interceptedLaunch: LaunchRequest | null = null;

  await installDashboardTestState(page);
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin.origin) {
      offOriginRequests.push(url.origin);
      await route.abort("blockedbyclient");
      return;
    }
    if (!url.pathname.startsWith("/api/v1/")) {
      await route.fallback();
      return;
    }
    if (
      url.pathname === "/api/v1/control/runs/nl" &&
      request.method() === "POST"
    ) {
      interceptedLaunch = request.postDataJSON() as LaunchRequest;
      await route.fulfill({
        status: 422,
        contentType: "application/json",
        body: JSON.stringify({
          detail: "E2E stopped the launch before job creation.",
        }),
      });
      return;
    }

    const response = await fetchWithVerifiedFixtureSession(route);
    const call: FramingApiCall = {
      method: request.method(),
      path: url.pathname,
      status: response.status(),
    };
    if (request.method() === "POST") {
      call.requestBody = request.postDataJSON();
    }
    if (
      url.pathname === "/api/v1/control/runs/nl/framing/proposal" ||
      url.pathname === "/api/v1/control/runs/nl/framing/answer" ||
      (request.method() === "GET" &&
        url.pathname.startsWith("/api/v1/control/runs/nl/framing/"))
    ) {
      call.responseBody = await response.json();
    }
    apiCalls.push(call);
    await route.fulfill({ response });
  });

  const sessionResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname === "/api/v1/auth/me";
  });
  await page.goto("/compose");
  const sessionResponse = await sessionResponsePromise;
  expect(sessionResponse.ok()).toBe(true);
  await page.getByTestId("composer-mode-nl").click();
  await expect(page.getByTestId("composer-nl-form")).toBeVisible();
  const brief = page.getByTestId("composer-nl-brief");
  await brief.fill(question);
  await expect(
    page.getByText("Draft saved on this device", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Review problem framing first" })
    .click();

  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.path === "/api/v1/control/runs/nl/framing/proposal" &&
            call.method === "POST",
        ).length,
    )
    .toBe(1);
  const proposalCall = apiCalls.find(
    (call) =>
      call.path === "/api/v1/control/runs/nl/framing/proposal" &&
      call.method === "POST",
  );
  expect(proposalCall?.status).toBe(200);
  expect(proposalCall?.requestBody).toMatchObject({ question });
  const proposed = readbackFrom(proposalCall?.responseBody);
  const unknown = proposed.revision.submission.frames
    .flatMap((frame) => frame.unknowns)
    .find((candidate) => candidate.resolution_kind === "user_choice");
  const option = unknown?.options[0];
  if (!unknown || !option) {
    throw new Error(
      "Fixture proposal did not expose a selectable framing option.",
    );
  }
  await page.getByRole("button", { name: option.label }).click();

  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.path === "/api/v1/control/runs/nl/framing/answer" &&
            call.method === "POST",
        ).length,
    )
    .toBe(1);
  const answerCall = apiCalls.find(
    (call) =>
      call.path === "/api/v1/control/runs/nl/framing/answer" &&
      call.method === "POST",
  );
  expect(answerCall?.status).toBe(200);
  const selected = readbackFrom(answerCall?.responseBody);
  const answeredFrameId = (
    answerCall?.requestBody as { frame_id?: string } | undefined
  )?.frame_id;
  if (!answeredFrameId)
    throw new Error("Framing answer did not select a frame.");
  const acceptedFrame = selected.revision.submission.frames.find(
    (frame) => frame.frame_id === answeredFrameId,
  );
  if (!acceptedFrame) throw new Error("Selected frame was not persisted.");
  const acceptedFrameScope = selected.frame_scope_refs[acceptedFrame.frame_id];
  if (!acceptedFrameScope) {
    throw new Error("Selected frame scope was not persisted.");
  }
  await expect(
    page.getByText("Draft saved on this device", { exact: true }),
  ).toBeVisible();

  await page.reload();
  await page.getByTestId("composer-mode-nl").click();
  await expect(brief).toHaveValue(question);
  await expect
    .poll(
      () =>
        apiCalls.filter(
          (call) =>
            call.method === "GET" &&
            call.path ===
              `/api/v1/control/runs/nl/framing/${encodeURIComponent(selected.revision_ref.artifact_id)}`,
        ).length,
    )
    .toBe(1);
  const exactRead = apiCalls.find(
    (call) =>
      call.method === "GET" &&
      call.path ===
        `/api/v1/control/runs/nl/framing/${encodeURIComponent(selected.revision_ref.artifact_id)}`,
  );
  expect(exactRead?.status).toBe(200);
  expect(readbackFrom(exactRead?.responseBody)).toEqual(selected);
  const confirmButton = page.getByRole("button", {
    name: "Confirm this candidate frame",
  });
  await expect(confirmButton).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Launch with this framing" }),
  ).toHaveCount(0);

  await confirmButton.focus();
  await page.keyboard.press("Enter");
  const launchButton = page.getByRole("button", {
    name: "Launch with this framing",
  });
  await expect(launchButton).toBeDisabled();
  await page
    .getByTestId(/^llm-profile-/)
    .first()
    .click();
  await expect(launchButton).toBeEnabled();
  await launchButton.click();
  await expect.poll(() => interceptedLaunch !== null).toBe(true);

  const launch = interceptedLaunch as LaunchRequest;
  expect(launch).toMatchObject({
    request: question,
    context: {
      policy_problem_framing: {
        frame_id: acceptedFrame.frame_id,
        frame_scope_ref: acceptedFrameScope,
        revision_ref: selected.revision_ref,
      },
    },
  });
  expect(offOriginRequests).toEqual([]);
  expect(
    apiCalls.filter((call) => call.path === "/api/v1/control/runs/nl").length,
  ).toBe(0);
  await page.unrouteAll({ behavior: "wait" });
});
