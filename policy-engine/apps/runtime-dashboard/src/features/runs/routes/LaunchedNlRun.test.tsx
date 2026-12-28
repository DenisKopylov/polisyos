import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import {
  MemoryRouter,
  createMemoryRouter,
  RouterProvider,
} from "react-router-dom";
import { RunDetailErrorElement } from "./RunDetailErrorElement";
import { runtimeApiClient } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { LaunchedNlRun, launchedJobId } from "./LaunchedNlRun";

const {
  identity,
  recovery,
  cursor,
  historyRead,
  verifyAdmitted,
  verifiedControlScope,
} = vi.hoisted(() => ({
  identity: vi.fn(),
  recovery: vi.fn(),
  cursor: vi.fn(),
  historyRead: vi.fn(),
  verifyAdmitted: vi.fn(),
  verifiedControlScope: vi.fn(),
}));
vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => ({ flags: { enableRunsWorkspace: true } }),
}));
vi.mock("@/app/auth/authSession", () => ({
  captureAuthSessionGuard: () => vi.fn(),
  readAuthSessionGeneration: () => 8,
}));
vi.mock("@/app/authz/AuthzProvider", () => ({ useMaybeAuthz: identity }));
vi.mock("@/api/controlOperationIdentity", () => ({
  useVerifiedControlScope: verifiedControlScope,
}));
vi.mock("@/shared/ui/temporal/TemporalRuntimeBridge", () => ({
  useMaybeTemporalCursor: cursor,
}));
vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (key: string) => key,
    label: (_key: string, value: string) => value,
  }),
}));
vi.mock("@/api/hooks/useControlPreAdmissionRecovery", () => ({
  useControlPreAdmissionRecovery: recovery,
  verifiedRecoveryScopeForRequest: (
    requested: {
      tenantId: string;
      cellId: string;
      userId: string;
      controlActorRef?: string;
    } | null,
    verified: {
      tenantId: string;
      cellId: string;
      userId: string;
      controlActorRef: string;
    } | null,
  ) =>
    requested &&
    verified &&
    requested.tenantId === verified.tenantId &&
    requested.cellId === verified.cellId &&
    requested.userId === verified.userId &&
    (requested.controlActorRef === undefined ||
      requested.controlActorRef === verified.controlActorRef)
      ? verified
      : null,
}));
vi.mock("@/api/hooks/useControlPreAdmissionAttemptStatus", () => ({
  fetchControlPreAdmissionAttemptStatus: historyRead,
}));
vi.mock("@/api/controlPreAdmissionRecovery", () => ({
  controlPreAdmissionRecoveryRepository: { verifyAdmitted },
}));
vi.mock("@/api/client", () => ({ runtimeApiClient: { GET: vi.fn() } }));

const scope = { tenantId: "t", cellId: "c", userId: "u", sessionGeneration: 8 };
const controlActorRef = "sha256:" + "1".repeat(64);
const owner = { tenantId: "t", cellId: "c", userId: "u", controlActorRef };
const verified = {
  status: "ready",
  decision: { kind: "verified" },
  can: () => true,
  user: {
    tenant_id: "t",
    cell_id: "c",
    user_id: "u",
    auth_session_revision: "session-8",
    control_actor_ref: controlActorRef,
  },
  sessionGeneration: 8,
};
const attempt = {
  attempt_id: "a".repeat(32),
  run_id: "run-a",
  job_id: "job-a",
  status: "admitted",
  owner_binding: { tenant_id: "t", cell_id: "c", run_id: "run-a" },
};
const receipt = {
  isSuccess: true,
  isFetchedAfterMount: true,
  data: { attempt },
};
const job = {
  job_id: "job-a",
  run_id: "run-a",
  kind: "natural_language_run",
  state: "pending",
};
const get = vi.mocked(runtimeApiClient.GET);
const key = queryKeys.controlJobStatus(job.job_id, scope);
function reply(data: object) {
  return { response: new Response(null, { status: 200 }), data } as Awaited<
    ReturnType<typeof runtimeApiClient.GET>
  >;
}
function workspace(client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <LaunchedNlRun
          runId="run-a"
          jobId="job-a"
          waiting={<span>waiting for verified job</span>}
        >
          <span>normal alias reader</span>
        </LaunchedNlRun>
      </MemoryRouter>
    </QueryClientProvider>
  );
}
let client: QueryClient;
beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  cursor.mockReturnValue(null);
  identity.mockReturnValue(verified);
  verifiedControlScope.mockReturnValue(owner);
  recovery.mockReturnValue(receipt);
  get.mockReset();
  historyRead.mockReset().mockResolvedValue(attempt);
  verifyAdmitted.mockReset().mockResolvedValue(undefined);
});
afterEach(() => client.clear());

it("uses navigation only as a pointer to the admitted job", () => {
  const state = { acceptedNlRun: { runId: "run-a", jobId: "job-a" } };
  expect(launchedJobId(state, "run-a")).toBe("job-a");
  expect(launchedJobId(state, "run-b")).toBeNull();
  expect(launchedJobId(null, "run-a")).toBeNull();
  expect(
    launchedJobId({ acceptedNlRun: { runId: "run-a", jobId: " " } }, "run-a"),
  ).toBeNull();
});
it("reads live state before using a cached completion and reopens the normal alias after completion", async () => {
  client.setQueryData(key, { ...job, state: "completed" });
  get
    .mockResolvedValueOnce(reply(job))
    .mockResolvedValueOnce(reply({ ...job, state: "running" }))
    .mockResolvedValueOnce(
      reply({
        ...job,
        state: "completed",
        progress: { core_run_id: "untrusted-hint" },
      }),
    );
  render(workspace(client));
  expect(screen.queryByText("normal alias reader")).not.toBeInTheDocument();
  expect(
    await screen.findByText("waiting for verified job"),
  ).toBeInTheDocument();
  expect(get).toHaveBeenCalledWith("/api/v1/control/jobs/{job_id}", {
    cache: "no-store",
    params: { path: { job_id: "job-a" } },
  });
  await act(async () => {
    await client.invalidateQueries({ queryKey: key, exact: true });
  });
  expect(screen.getByText("waiting for verified job")).toBeInTheDocument();
  await act(async () => {
    await client.invalidateQueries({ queryKey: key, exact: true });
  });
  expect(await screen.findByText("normal alias reader")).toBeInTheDocument();
  expect(get).toHaveBeenCalledTimes(3);
});
it.each(["failed", "paused", "cancelled"])(
  "shows %s without announcing a completed run",
  async (state) => {
    get.mockResolvedValueOnce(reply({ ...job, state }));
    render(workspace(client));
    expect(await screen.findByTestId("nl-launch-stopped")).toHaveTextContent(
      state,
    );
    expect(screen.getByRole("status")).toHaveTextContent(state);
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/compose?mode=nl",
    );
    expect(screen.queryByText("normal alias reader")).not.toBeInTheDocument();
  },
);
it.each([{ job_id: "other" }, { run_id: "other" }, { kind: "other" }])(
  "never masks a denial for an unrelated job %o",
  async (change) => {
    get.mockResolvedValueOnce(reply({ ...job, ...change }));
    render(workspace(client));
    expect(await screen.findByText("normal alias reader")).toBeInTheDocument();
    expect(
      screen.queryByText("waiting for verified job"),
    ).not.toBeInTheDocument();
  },
);
it("drops waiting on a failed refresh, even with cached active status", async () => {
  get
    .mockResolvedValueOnce(reply(job))
    .mockRejectedValueOnce(new Error("forbidden"));
  render(workspace(client));
  expect(
    await screen.findByText("waiting for verified job"),
  ).toBeInTheDocument();
  await act(async () => {
    await client.invalidateQueries({ queryKey: key, exact: true });
  });
  expect(await screen.findByText("normal alias reader")).toBeInTheDocument();
});
it.each([
  "tenant",
  "session",
  "history",
  "receipt",
  "owner",
  "stale",
  "permission",
])("does not request a job for a mismatched %s", async (reason) => {
  if (reason === "tenant")
    identity.mockReturnValue({
      ...verified,
      user: { ...verified.user, tenant_id: "foreign" },
    });
  if (reason === "session")
    identity.mockReturnValue({ ...verified, sessionGeneration: 7 });
  if (reason === "history")
    cursor.mockReturnValue({ committedScope: { validAt: "2025-05-12" } });
  if (reason === "receipt")
    recovery.mockReturnValue({
      ...receipt,
      data: { attempt: { ...attempt, job_id: "other" } },
    });
  if (reason === "owner")
    recovery.mockReturnValue({
      ...receipt,
      data: {
        attempt: {
          ...attempt,
          owner_binding: { ...attempt.owner_binding, run_id: "foreign" },
        },
      },
    });
  if (reason === "stale")
    recovery.mockReturnValue({ ...receipt, isFetchedAfterMount: false });
  if (reason === "permission")
    identity.mockReturnValue({ ...verified, can: () => false });
  client.setQueryData(key, job);
  render(workspace(client));
  expect(await screen.findByText("normal alias reader")).toBeInTheDocument();
  expect(get).not.toHaveBeenCalled();
});

it.each([true, false])(
  "retries a completed alias once after loader denial, available = %s",
  async (available) => {
    const load = vi.fn().mockImplementation(() => {
      if (available && load.mock.calls.length === 2) return null;
      throw Object.assign(new Error("Unresolved run"), {
        status: 403,
        code: "authorization_binding_run_unresolved",
      });
    });
    const router = createMemoryRouter(
      [
        {
          path: "/runs/:runId/overview",
          loader: load,
          element: <span>accepted by normal loader</span>,
          errorElement: <RunDetailErrorElement />,
        },
      ],
      { initialEntries: ["/runs/run-a/overview"] },
    );
    get
      .mockResolvedValueOnce(reply(job))
      .mockResolvedValueOnce(reply({ ...job, state: "completed" }));
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("nl-launch-waiting")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(1);
    await act(async () => {
      await client.invalidateQueries({ queryKey: key, exact: true });
    });
    expect(
      await screen.findByText(
        available ? "accepted by normal loader" : "common.accessDenied",
      ),
    ).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenCalledTimes(2);
    router.dispose();
  },
);

it.each([
  "valid",
  "cleared record",
  "wrong actor",
  "absent",
  "same record",
  "same subject, another issuer",
  "missing pointer",
  "missing issuer proof",
  "new session",
  "malformed",
  "changed route",
  "failed recovery",
])(
  "rechecks the displaced tab without replacing the newer receipt (%s)",
  async (condition) => {
    const record = {
      attemptId:
        condition === "same record" ? attempt.attempt_id : "b".repeat(32),
    };
    const valid = condition === "valid" || condition === "cleared record";
    const data =
      condition === "cleared record" ? null : { record, attempt: null };
    recovery.mockReturnValue({
      ...receipt,
      data,
      isSuccess: condition !== "failed recovery",
    });
    if (condition === "wrong actor")
      verifyAdmitted.mockRejectedValueOnce(new Error("actor mismatch"));
    if (condition === "same subject, another issuer") {
      const otherOwner = {
        ...owner,
        controlActorRef: "sha256:" + "2".repeat(64),
      };
      verifiedControlScope.mockReturnValue(otherOwner);
      recovery.mockReturnValueOnce({ ...receipt, data: null });
      historyRead.mockResolvedValueOnce(null);
    }
    if (condition === "missing issuer proof") {
      verifiedControlScope.mockReturnValueOnce(null);
      recovery.mockReturnValueOnce({ ...receipt, data: null });
    }
    if (condition === "absent") historyRead.mockResolvedValueOnce(null);
    if (condition === "new session")
      identity.mockReturnValue({ ...verified, sessionGeneration: 7 });
    const pointer = {
      runId: condition === "changed route" ? "run-b" : "run-a",
      jobId: job.job_id,
      attemptId: condition === "malformed" ? "invalid" : attempt.attempt_id,
    };
    const router = createMemoryRouter(
      [
        {
          path: "/runs/:runId/overview",
          loader: () => {
            throw Object.assign(new Error("Unresolved run"), {
              status: 403,
              code: "authorization_binding_run_unresolved",
            });
          },
          element: <span>ordinary overview</span>,
          errorElement: <RunDetailErrorElement />,
        },
      ],
      {
        initialEntries: [
          {
            pathname: "/runs/run-a/overview",
            state:
              condition === "missing pointer"
                ? null
                : { acceptedNlRun: pointer },
          },
        ],
      },
    );
    get.mockResolvedValueOnce(reply(job));
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const visible = valid
      ? await screen.findByTestId("nl-launch-waiting")
      : await screen.findByText("common.accessDenied");
    expect(visible).toBeInTheDocument();
    const expectedOwner =
      condition === "same subject, another issuer"
        ? { ...owner, controlActorRef: "sha256:" + "2".repeat(64) }
        : condition === "missing issuer proof"
          ? null
          : owner;
    expect(recovery).toHaveBeenCalledWith(expectedOwner);
    expect(get).toHaveBeenCalledTimes(valid ? 1 : 0);
    expect(verifyAdmitted.mock.calls).toEqual(
      valid || condition === "wrong actor" ? [[owner, attempt, pointer]] : [],
    );
    expect(historyRead.mock.calls).toEqual(
      valid ||
        ["wrong actor", "absent"].includes(condition) ||
        condition === "same subject, another issuer"
        ? [[attempt.attempt_id]]
        : [],
    );
    expect(record.attemptId).toBe(
      condition === "same record" ? attempt.attempt_id : "b".repeat(32),
    );
    router.dispose();
  },
);
