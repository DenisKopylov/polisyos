import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

import {
  expect,
  test,
  type APIResponse,
  type Page,
  type Route,
} from "@playwright/test";

import {
  installDashboardTestState,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

type BrowserLaunchBody = Readonly<{
  context: Readonly<Record<string, unknown>>;
  llm_model: string;
  request: string;
}>;

type ForwardedReply = Readonly<{
  idempotencyKey: string | null;
  requestBody: unknown;
  responseHeaders: Record<string, string>;
  responseBody: unknown;
  status: number;
}>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function record(value: unknown, label: string): Record<string, unknown> {
  if (!isRecord(value)) throw new Error(`${label} is not an object.`);
  return value;
}

function nonemptyString(value: unknown, label: string): string {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new Error(`${label} is not a nonempty string.`);
  }
  return value;
}

function readBrowserLaunchBody(fixturePath: string): BrowserLaunchBody {
  if (
    !path.isAbsolute(fixturePath) ||
    path.basename(fixturePath) !== "browser-launch.json"
  ) {
    throw new Error(
      "UX05 launch path must name an absolute browser-launch.json file.",
    );
  }
  const body = record(
    JSON.parse(readFileSync(fixturePath, "utf8")) as unknown,
    "UX05 launch body",
  );
  expect(Object.keys(body).sort()).toEqual(["context", "llm_model", "request"]);
  const context = record(body.context, "UX05 launch context");
  expect(Object.keys(context)).toEqual(["evaluation_safety_attempt"]);
  const safetyAttempt = record(
    context.evaluation_safety_attempt,
    "UX05 evaluation-safety attempt",
  );
  expect(safetyAttempt.requested_mode_token).toBe("simulate_only");
  expect(
    record(safetyAttempt.mode_resolution, "UX05 mode resolution")
      .canonical_mode,
  ).toBe("simulate_only");
  expect(
    record(safetyAttempt.mode_resolution, "UX05 mode resolution").status,
  ).toBe("accepted");
  return {
    request: nonemptyString(body.request, "UX05 request"),
    llm_model: nonemptyString(body.llm_model, "UX05 model"),
    context,
  };
}

function deferred<Value>() {
  let resolve!: (_value: Value) => void;
  const promise = new Promise<Value>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

async function forwardAndDropReply(route: Route): Promise<ForwardedReply> {
  let response: APIResponse | undefined;
  try {
    response = await route.fetch();
    return {
      idempotencyKey: route.request().headers()["idempotency-key"] ?? null,
      requestBody: route.request().postDataJSON(),
      responseHeaders: await response.headers(),
      responseBody: await response.json(),
      status: response.status(),
    };
  } finally {
    await response?.dispose();
    await route.abort("failed").catch(() => undefined);
  }
}

async function readRuntimeJson(page: Page, pathname: string) {
  return page.evaluate(async (url) => {
    const response = await fetch(url, {
      credentials: "same-origin",
      headers: { accept: "application/json" },
    });
    return {
      body: (await response.json()) as unknown,
      status: response.status,
    };
  }, pathname);
}

test.use({ locale: "en-US" });

test("UX05 recovers a lost launch and pause reply, then resumes the same candidate run", async ({
  page,
}) => {
  const fixturePath = process.env.POLISYOS_UX05_BROWSER_LAUNCH_PATH;
  if (fixturePath === undefined) {
    test.skip(
      true,
      "Set POLISYOS_UX05_BROWSER_LAUNCH_PATH for the joined fixture.",
    );
    return;
  }
  test.setTimeout(180_000);

  const launchBody = readBrowserLaunchBody(fixturePath);
  const idempotencyKey = `ux05-browser-${randomUUID()}`;
  await installDashboardTestState(page, { theme: "light" });
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });
  await page.goto("/compose");
  await waitForDashboardSurface(page, "composer");

  const claimed = await page.evaluate(
    async ({ body, key }) => {
      const authResponse = await fetch("/api/v1/auth/me", {
        credentials: "same-origin",
        headers: { accept: "application/json" },
      });
      if (!authResponse.ok)
        throw new Error("Runtime /auth/me did not succeed.");
      const auth = (await authResponse.json()) as Record<string, unknown>;
      const scope = {
        userId: auth.user_id,
        tenantId: auth.tenant_id,
        cellId: auth.cell_id,
      };
      if (
        Object.values(scope).some(
          (value) => typeof value !== "string" || value.trim().length === 0,
        )
      ) {
        throw new Error(
          "Runtime /auth/me did not provide a complete caller scope.",
        );
      }
      type Scope = { userId: string; tenantId: string; cellId: string };
      type ClaimRecord = {
        attemptId: string | null;
        bodySha256: string;
        idempotencyKey: string | null;
        status: string | null;
      };
      type StoredRecord = {
        attemptId: string | null;
        bodySha256: string;
        idempotencyKey: string | null;
        intentSha256: string | null;
      };
      const sourceModulePath: string =
        "/src/api/controlPreAdmissionRecovery.ts";
      const recoveryModule = (await import(sourceModulePath)) as {
        controlPreAdmissionRecoveryRepository: {
          claim: (
            _caller: Scope,
            _request: unknown,
            _idempotencyKey: string,
          ) => Promise<ClaimRecord>;
          read: (_caller: Scope) => Promise<StoredRecord | null>;
        };
      };
      const repository = recoveryModule.controlPreAdmissionRecoveryRepository;
      const claim = await repository.claim(scope as Scope, body, key);
      const storedClaim = await repository.read(scope as Scope);
      if (
        !storedClaim ||
        storedClaim.bodySha256 !== claim.bodySha256 ||
        storedClaim.idempotencyKey !== key
      ) {
        throw new Error("The durable browser claim differs from its producer.");
      }
      return {
        scope,
        claim: {
          attemptId: claim.attemptId,
          bodySha256: claim.bodySha256,
          idempotencyKey: claim.idempotencyKey,
          status: claim.status,
        },
        storedClaim: {
          attemptId: storedClaim.attemptId,
          bodySha256: storedClaim.bodySha256,
          idempotencyKey: storedClaim.idempotencyKey,
          intentSha256: storedClaim.intentSha256,
        },
      };
    },
    { body: launchBody, key: idempotencyKey },
  );
  expect(claimed.claim).toMatchObject({
    attemptId: null,
    bodySha256: expect.stringMatching(/^[a-f0-9]{64}$/u),
    idempotencyKey,
    status: null,
  });
  expect(claimed.storedClaim).toMatchObject({
    attemptId: null,
    bodySha256: claimed.claim.bodySha256,
    idempotencyKey,
    intentSha256: null,
  });

  const launchForwarded = deferred<ForwardedReply>();
  let launchRequestCount = 0;
  await page.route("**/api/v1/control/runs/nl", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    launchRequestCount += 1;
    launchForwarded.resolve(await forwardAndDropReply(route));
  });
  const transport = await page.evaluate(
    async ({ body, key }) => {
      try {
        const response = await fetch("/api/v1/control/runs/nl", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "content-type": "application/json",
            "Idempotency-Key": key,
          },
          body: JSON.stringify(body),
        });
        return { kind: "response", status: response.status };
      } catch {
        return { kind: "transport-failed" };
      }
    },
    { body: launchBody, key: idempotencyKey },
  );
  expect(transport.kind).toBe("transport-failed");

  const launchReceipt = await launchForwarded.promise;
  expect(launchRequestCount).toBe(1);
  expect(launchReceipt.requestBody).toEqual(launchBody);
  expect(launchReceipt.idempotencyKey).toBe(idempotencyKey);
  expect(launchReceipt.status).toBe(200);
  const accepted = record(
    launchReceipt.responseBody,
    "accepted launch response",
  );
  expect(accepted.status).toBe("accepted");
  const jobId = nonemptyString(accepted.job_id, "accepted job id");
  const runId = nonemptyString(accepted.run_id, "accepted run id");
  const controlAttemptId =
    launchReceipt.responseHeaders["x-control-admission-attempt-id"] ?? null;
  expect(controlAttemptId).toMatch(/^[a-f0-9]{32}$/u);

  const recoveryLookup = page.waitForResponse((response) => {
    const request = response.request();
    return (
      request.method() === "GET" &&
      new URL(response.url()).pathname ===
        "/api/v1/control/admission-attempts/by-idempotency-key" &&
      request.headers()["idempotency-key"] === idempotencyKey
    );
  });
  await page.reload();
  await waitForDashboardSurface(page, "composer");
  const recoveredResponse = await recoveryLookup;
  expect(recoveredResponse.status()).toBe(200);
  const recoveredAttempt = record(
    await recoveredResponse.json(),
    "attempt recovered by idempotency key",
  );
  const recoveredAttemptId = nonemptyString(
    recoveredAttempt.attempt_id,
    "recovered attempt id",
  );
  expect(recoveredAttempt).toMatchObject({
    job_id: jobId,
    run_id: runId,
    status: "admitted",
  });
  if (controlAttemptId !== null)
    expect(recoveredAttemptId).toBe(controlAttemptId);
  const ownerBinding = record(
    recoveredAttempt.owner_binding,
    "attempt owner binding",
  );
  const serverIntentSha256 = nonemptyString(
    recoveredAttempt.intent_sha256,
    "recovered server intent digest",
  );
  expect(serverIntentSha256).toMatch(/^[a-f0-9]{64}$/u);
  // The local digest binds the submitted body; the server digest binds its full intent.
  expect(ownerBinding).toMatchObject({
    body_sha256: serverIntentSha256,
    cell_id: claimed.scope.cellId,
    run_id: runId,
    tenant_id: claimed.scope.tenantId,
  });
  expect(serverIntentSha256).not.toBe(claimed.claim.bodySha256);
  await expect(page.getByTestId("pre-admission-recovery-status")).toHaveText(
    "admitted",
  );
  await expect(
    page.getByTestId("control-pre-admission-recovery"),
  ).toContainText(jobId);
  const persistedRecovery = await page.evaluate(async (caller) => {
    const recoveryModule =
      (await import("/src/api/controlPreAdmissionRecovery.ts")) as {
        controlPreAdmissionRecoveryRepository: {
          read: (_scope: typeof caller) => Promise<{
            attemptId: string | null;
            bodySha256: string;
            intentSha256: string | null;
          } | null>;
        };
      };
    return recoveryModule.controlPreAdmissionRecoveryRepository.read(caller);
  }, claimed.scope);
  expect(persistedRecovery).toMatchObject({
    attemptId: recoveredAttemptId,
    bodySha256: claimed.claim.bodySha256,
    intentSha256: serverIntentSha256,
  });
  const serverAttemptReread = await readRuntimeJson(
    page,
    `/api/v1/control/admission-attempts/${encodeURIComponent(recoveredAttemptId)}`,
  );
  expect(serverAttemptReread.status).toBe(200);
  const rereadAttempt = record(
    serverAttemptReread.body,
    "attempt recovered by its server attempt id",
  );
  expect(rereadAttempt.attempt_id).toBe(recoveredAttemptId);
  expect(rereadAttempt.intent_sha256).toBe(serverIntentSha256);
  expect(rereadAttempt.owner_binding).toEqual(ownerBinding);

  const jobPath = `/api/v1/control/jobs/${encodeURIComponent(jobId)}`;
  const pauseButton = page.getByRole("button", {
    name: "Pause after the current candidate calculation",
  });
  await expect(pauseButton).toBeVisible({
    timeout: 45_000,
  });
  const pauseForwarded = deferred<ForwardedReply>();
  await page.route(`**${jobPath}/pause`, async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    pauseForwarded.resolve(await forwardAndDropReply(route));
  });
  const pendingPauseRead = page.waitForResponse(async (response) => {
    if (
      response.request().method() !== "GET" ||
      new URL(response.url()).pathname !== jobPath ||
      response.status() !== 200
    ) {
      return false;
    }
    const job = await response.json();
    const continuation = isRecord(job) ? job.candidate_continuation : null;
    return isRecord(continuation) && continuation.status === "pause_requested";
  });
  await pauseButton.click();
  const pauseReceipt = await pauseForwarded.promise;
  expect(pauseReceipt.status).toBe(202);
  expect(pauseReceipt.requestBody).toEqual({
    expected_attempt: 1,
    operation_id: `runtime-dashboard:pause:${jobId}:1`,
  });
  const pauseResponse = record(pauseReceipt.responseBody, "pause response");
  expect(pauseResponse).toMatchObject({
    job_id: jobId,
    run_id: runId,
    state: "running",
  });
  expect(pauseResponse).not.toHaveProperty("candidate_continuation");
  const pauseReadResponse = await pendingPauseRead;
  expect(
    record(await pauseReadResponse.json(), "pause-requested GET"),
  ).toMatchObject({
    job_id: jobId,
    run_id: runId,
    state: "running",
    candidate_continuation: {
      status: "pause_requested",
      originating_attempt: 1,
    },
  });
  await expect(page.getByTestId("candidate-pause-requested")).toBeVisible();
  await expect(page.getByTestId("candidate-paused-after-n5")).toBeVisible({
    timeout: 90_000,
  });
  const resumeButton = page.getByRole("button", {
    name: "Resume this run from the selected checkpoint",
  });
  await expect(resumeButton).toBeVisible();

  const pausedRead = await readRuntimeJson(page, jobPath);
  expect(pausedRead.status).toBe(200);
  const pausedJob = record(pausedRead.body, "paused job response");
  expect(pausedJob).toMatchObject({
    job_id: jobId,
    run_id: runId,
    state: "paused",
  });
  const pausedContinuation = record(
    pausedJob.candidate_continuation,
    "paused candidate continuation",
  );
  expect(pausedContinuation).toMatchObject({
    authority_purpose: "candidate_scenario_n5_only",
    originating_attempt: 1,
    status: "paused",
  });
  const checkpointRef = record(
    pausedContinuation.checkpoint_ref,
    "selected N5 checkpoint",
  );
  const simulationResultRef = record(
    pausedContinuation.simulation_result_ref,
    "selected N5 result",
  );
  expect(checkpointRef).toMatchObject({
    kind: "runtime.control.nl_candidate_n5_checkpoint",
    media_type: "application/json",
  });
  await expect(page.getByTestId("candidate-selected-checkpoint")).toHaveText(
    nonemptyString(checkpointRef.artifact_id, "checkpoint artifact id"),
  );

  const resumeRequest = page.waitForRequest(
    (request) =>
      request.method() === "POST" &&
      new URL(request.url()).pathname === `${jobPath}/resume`,
  );
  const resumeResponse = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `${jobPath}/resume`,
  );
  await resumeButton.click();
  const resumePost = await resumeRequest;
  expect(resumePost.postDataJSON()).toEqual({
    expected_attempt: 1,
    operation_id: `runtime-dashboard:resume:${jobId}:1`,
    checkpoint_ref: checkpointRef,
  });
  const resumeReply = await resumeResponse;
  expect(resumeReply.status()).toBe(202);
  expect(record(await resumeReply.json(), "resume response")).toMatchObject({
    job_id: jobId,
    run_id: runId,
    state: "pending",
  });

  await expect
    .poll(
      async () => {
        const read = await readRuntimeJson(page, jobPath);
        if (read.status !== 200 || !isRecord(read.body)) return null;
        const progress = isRecord(read.body.progress) ? read.body.progress : {};
        return {
          attempt: progress.core_run_attempt,
          job_id: read.body.job_id,
          run_id: read.body.run_id,
          state: read.body.state,
        };
      },
      { timeout: 90_000, intervals: [500, 1_000, 2_000] },
    )
    .toEqual({ attempt: 2, job_id: jobId, run_id: runId, state: "completed" });
  await expect(page.getByTestId("recovery-job-execution")).toHaveText(
    "Completed",
  );

  const completedRead = await readRuntimeJson(page, jobPath);
  expect(completedRead.status).toBe(200);
  const completedJob = record(completedRead.body, "completed job response");
  expect(completedJob).toMatchObject({
    job_id: jobId,
    run_id: runId,
    state: "completed",
  });
  const completedProgress = record(completedJob.progress, "completed progress");
  expect(completedProgress.core_run_attempt).toBe(2);
  const selectedCoreRunId = nonemptyString(
    completedProgress.core_run_id,
    "selected Core run",
  );

  const runRead = await readRuntimeJson(
    page,
    `/api/v1/runs/${encodeURIComponent(runId)}`,
  );
  expect(runRead.status).toBe(200);
  const runEnvelope = record(runRead.body, "fresh run response");
  const run = record(runEnvelope.run, "fresh run projection");
  expect(run).toMatchObject({
    run_id: selectedCoreRunId,
    control_job_id: jobId,
  });
  const candidateSimulation = record(
    run.candidate_simulation,
    "current candidate simulation projection",
  );
  expect(candidateSimulation.artifact_status).toBe("resolved");
  expect(candidateSimulation.n5_observations).toHaveLength(1);
  const [observationValue] = candidateSimulation.n5_observations as unknown[];
  const observation = record(observationValue, "selected N5 observation");
  expect(observation).toMatchObject({
    result_body_status: "resolved",
    simulation_result_ref: simulationResultRef,
    status: "joint_simulated",
    selected_outcomes: ["employment_retention"],
    replication_seeds: [11, 12],
  });
  const resultBody = record(observation.result_body, "selected N5 result body");
  const trajectories = resultBody.trajectories;
  expect(Array.isArray(trajectories)).toBe(true);
  const effects = (trajectories as unknown[]).flatMap((trajectoryValue) => {
    const trajectory = record(trajectoryValue, "N5 trajectory");
    if (!Array.isArray(trajectory.points))
      throw new Error("N5 trajectory has no points.");
    return trajectory.points.map((pointValue) => {
      const point = record(pointValue, "N5 trajectory point");
      return record(point.effects, "N5 point effects").employment_retention;
    });
  });
  expect(effects.length).toBeGreaterThan(0);
  expect(effects.every((effect) => effect === 0.5)).toBe(true);
  expect(launchRequestCount).toBe(1);
});
