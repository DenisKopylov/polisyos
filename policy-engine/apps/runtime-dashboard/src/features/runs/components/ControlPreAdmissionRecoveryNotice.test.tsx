import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";

import { runtimeApiClient } from "@/api/client";
import type { ControlPreAdmissionRecoveryData } from "@/api/hooks/useControlPreAdmissionRecovery";
import { createTestQueryClient } from "@/test/queryClient";
import {
  mockRuntimeGetFailure,
  mockRuntimeGetSuccess,
} from "@/test/runtimeApi";

const { useMaybeAuthzMock, useControlJobStatusMock } = vi.hoisted(() => ({
  useMaybeAuthzMock: vi.fn(),
  useControlJobStatusMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: (...args: unknown[]) => useMaybeAuthzMock(...args),
}));
vi.mock("@/api/hooks/useControlJobStatus", () => ({
  useControlJobStatus: (...args: unknown[]) => useControlJobStatusMock(...args),
}));
vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ t: (key: string) => key }),
}));

import { ControlPreAdmissionRecoveryNotice } from "./ControlPreAdmissionRecoveryNotice";

const recovered = {
  record: {
    runId: "run-A",
    status: "admitted",
    producerEventIds: [],
  },
  attempt: {
    attempt_id: "a".repeat(32),
    status: "admitted",
    run_id: "run-A",
    job_id: "job-A",
    producer_event_ids: [],
  },
} as unknown as ControlPreAdmissionRecoveryData;

const runDetails = {
  meta: {
    generated_at: "2026-11-29T10:00:00Z",
    request_id: "request-run-A",
    source_kinds: ["core_run"],
  },
  run: {
    run_id: "core-A",
    source_kind: "core_run",
    status: "running",
    tenant_id: "tenant-a",
    cell_id: "cell-a",
    control_job_id: "job-A",
  },
};

const completedJob = {
  job_id: "job-A",
  run_id: "run-A",
  kind: "natural_language_run",
  state: "completed",
};

function OpenedRun() {
  const { runId } = useParams();
  return <p data-testid="opened-run">opened {runId}</p>;
}

function renderNotice(
  data: ControlPreAdmissionRecoveryData | null = recovered,
  error: unknown = null,
) {
  const queryClient = createTestQueryClient();
  const content = (
    selectedData: ControlPreAdmissionRecoveryData | null,
    selectedError: unknown,
  ) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/compose"]}>
        <p data-testid="working-draft">draft-B</p>
        <Routes>
          <Route
            path="/compose"
            element={
              <ControlPreAdmissionRecoveryNotice
                data={selectedData}
                error={selectedError}
              />
            }
          />
          <Route path="/runs/:runId/overview" element={<OpenedRun />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(content(data, error));
  return {
    ...view,
    rerenderNotice: (
      nextData: ControlPreAdmissionRecoveryData | null = data,
      nextError: unknown = error,
    ) => view.rerender(content(nextData, nextError)),
  };
}

describe("ControlPreAdmissionRecoveryNotice", () => {
  beforeEach(() => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      can: (permission: string) => permission === "runs.view",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "user-a",
      },
    });
    useControlJobStatusMock.mockReturnValue({
      data: completedJob,
      isFetchedAfterMount: true,
      isFetching: false,
      isSuccess: true,
    });
  });

  afterEach(() => vi.restoreAllMocks());

  it("opens the server-confirmed accessible run only after a click while preserving draft B", async () => {
    const get = mockRuntimeGetSuccess(runDetails);
    const post = vi.spyOn(runtimeApiClient, "POST");
    renderNotice();

    expect(screen.getByTestId("working-draft")).toHaveTextContent("draft-B");
    expect(screen.queryByTestId("opened-run")).not.toBeInTheDocument();
    const link = await screen.findByRole("link", {
      name: "common.admissionRecovery.openRun",
    });
    expect(link).toHaveAttribute("href", "/runs/core-A/overview");
    expect(get).toHaveBeenCalledWith("/api/v1/runs/{run_id}", {
      cache: "no-store",
      params: { path: { run_id: "run-A" }, query: {} },
    });
    expect(post).not.toHaveBeenCalled();
    expect(useControlJobStatusMock).toHaveBeenCalledWith("job-A");

    fireEvent.click(link);
    expect(screen.getByTestId("opened-run")).toHaveTextContent("core-A");
    expect(screen.getByTestId("working-draft")).toHaveTextContent("draft-B");
    expect(post).not.toHaveBeenCalled();
  });

  it("waits for the same fresh job to complete before reading the Core run", async () => {
    const get = mockRuntimeGetSuccess(runDetails);
    useControlJobStatusMock.mockReturnValue({
      data: { ...completedJob, state: "running" },
      isFetchedAfterMount: true,
      isFetching: false,
      isSuccess: true,
    });
    const view = renderNotice();

    expect(get).not.toHaveBeenCalled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();

    useControlJobStatusMock.mockReturnValue({
      data: completedJob,
      isFetchedAfterMount: true,
      isFetching: false,
      isSuccess: true,
    });
    view.rerenderNotice();
    expect(
      await screen.findByRole("link", {
        name: "common.admissionRecovery.openRun",
      }),
    ).toHaveAttribute("href", "/runs/core-A/overview");
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("does not use a cached completion until this mount reads the same job", async () => {
    const get = mockRuntimeGetSuccess(runDetails);
    useControlJobStatusMock.mockReturnValue({
      data: completedJob,
      isFetchedAfterMount: false,
      isFetching: false,
      isSuccess: true,
    });
    const view = renderNotice();

    expect(get).not.toHaveBeenCalled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();

    useControlJobStatusMock.mockReturnValue({
      data: completedJob,
      isFetchedAfterMount: true,
      isFetching: false,
      isSuccess: true,
    });
    view.rerenderNotice();
    expect(
      await screen.findByRole("link", {
        name: "common.admissionRecovery.openRun",
      }),
    ).toHaveAttribute("href", "/runs/core-A/overview");
  });

  it.each([
    { job_id: "job-other" },
    { run_id: "run-other" },
    { kind: "workflow_run" },
  ])(
    "does not read Core for a status response with different identity %o",
    (different) => {
      const get = vi.spyOn(runtimeApiClient, "GET");
      useControlJobStatusMock.mockReturnValue({
        data: { ...completedJob, ...different },
        isFetchedAfterMount: true,
        isFetching: false,
        isSuccess: true,
      });
      renderNotice();

      expect(get).not.toHaveBeenCalled();
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    },
  );

  it("withholds Core access when the current job read is denied", () => {
    const get = vi.spyOn(runtimeApiClient, "GET");
    useControlJobStatusMock.mockReturnValue({
      data: undefined,
      error: { status: 403, code: "forbidden" },
      isFetchedAfterMount: true,
      isFetching: false,
      isSuccess: false,
    });
    renderNotice();

    expect(get).not.toHaveBeenCalled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("never treats a locally retained run ID or failed status read as a link", () => {
    const get = vi.spyOn(runtimeApiClient, "GET");
    renderNotice({ ...recovered, attempt: null });

    expect(screen.getByText("run-A")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it("does not expose a run without the current workspace read permission", () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      can: () => false,
      user: { tenant_id: "tenant-a", cell_id: "cell-a", user_id: "user-a" },
    });
    const get = vi.spyOn(runtimeApiClient, "GET");
    renderNotice();

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it("does not expose a run when the current server read is denied", async () => {
    const get = mockRuntimeGetFailure(403, { code: "forbidden" });
    renderNotice();

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it.each(["job-other", null])(
    "does not open a run with an unbound job %s",
    async (controlJobId) => {
      const get = mockRuntimeGetSuccess({
        ...runDetails,
        run: { ...runDetails.run, control_job_id: controlJobId },
      });
      renderNotice();

      await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    },
  );

  it("shows a confirmed refusal as a server status without suggesting a run", () => {
    const get = vi.spyOn(runtimeApiClient, "GET");
    renderNotice({
      ...recovered,
      attempt: { ...recovered.attempt!, status: "refused" },
    });

    expect(
      screen.getByText("common.admissionRecovery.serverObserved"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("pre-admission-recovery-status"),
    ).toHaveTextContent("refused");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it("keeps a confirmed refusal and last known state distinct from read errors", () => {
    const get = vi.spyOn(runtimeApiClient, "GET");
    renderNotice(
      {
        ...recovered,
        record: { ...recovered.record, status: "settled" },
        attempt: null,
      },
      { status: 503, code: "temporary_unavailable" },
    );

    expect(
      screen.getByText("common.admissionRecovery.unverified"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("pre-admission-recovery-status"),
    ).toHaveTextContent("settled");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });
});
