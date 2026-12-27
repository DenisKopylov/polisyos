import { QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";

import { runtimeApiClient } from "@/api/client";
import type { ControlPreAdmissionRecoveryData } from "@/api/hooks/useControlPreAdmissionRecovery";
import { queryKeys } from "@/api/queryKeys";
import type { ProgramChoice } from "@/features/runs/api/programPlanning";
import { failedCandidateSimulationFixture } from "@/test/fixtures/failedCandidateSimulation";
import { createTestQueryClient } from "@/test/queryClient";
import {
  mockRuntimeGetFailure,
  mockRuntimeGetSuccess,
  mockRuntimePostFailure,
  mockRuntimePostSuccess,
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
  useI18n: () => ({
    t: (key: string) => key,
    label: (_map: string, value: string) => value,
  }),
}));
vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetry: () => ({ track: vi.fn() }),
}));
vi.mock("@/app/providers/ToastProvider", () => ({
  useToast: () => ({ pushToast: vi.fn() }),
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
    effective_execution_profile: "dev",
    owner_binding: {
      tenant_id: "tenant-a",
      cell_id: "cell-a",
      run_id: "run-A",
    },
    producer_event_ids: [],
  },
} as unknown as ControlPreAdmissionRecoveryData;
const storedRecord = {
  ...recovered.record,
  attemptId: "stored-attempt",
  runId: "stored-run",
  jobId: "stored-job",
  status: "settled",
  producerEventIds: ["stored-event"],
} as const;
const recoveredForTenantB = {
  ...recovered,
  record: {
    ...recovered.record,
    runId: "run-B",
  },
  attempt: {
    ...recovered.attempt!,
    attempt_id: "b".repeat(32),
    job_id: "job-B",
    run_id: "run-B",
    owner_binding: {
      tenant_id: "tenant-b",
      cell_id: "cell-b",
      run_id: "run-B",
    },
  },
} as unknown as ControlPreAdmissionRecoveryData;

const verifiedStatusScope = {
  tenantId: "tenant-a",
  cellId: "cell-a",
  userId: "user-a",
  sessionGeneration: 1,
} as const;

const runDetails = {
  meta: {
    generated_at: "2026-11-29T10:00:00Z",
    request_id: "request-run-A",
    source_kinds: ["core_run"],
  },
  run: {
    run_id: "core-A",
    source_kind: "core_run",
    status: "ok",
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
  effective_execution_profile: "dev",
  progress: { core_run_id: "core-A" },
};

const programReviewRef = {
  artifact_id: `sha256:${"e".repeat(64)}`,
  kind: "runtime.quality.program_composition_review",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"f".repeat(64)}`,
};
const programSelectionRef = {
  artifact_id: `sha256:${"1".repeat(64)}`,
  kind: "runtime.quality.program_composition_selection",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"2".repeat(64)}`,
};
const programChoices = [
  ["home_repair", "cash_support"],
  ["cash_support", "relocation"],
] as const;
const reviewedJob = {
  ...completedJob,
  progress: {
    ...completedJob.progress,
    run_id: completedJob.run_id,
    state: "completed",
    stage: "program_composition_review",
    execution_intent_band: "candidate_only",
    core_run_attempt: 1,
    program_review_ref: programReviewRef,
    program_review_status: "candidate_relation",
    program_review_relation: "one_of_bundles",
    program_review_option_count: programChoices.length,
    program_review_group_member_ids: [
      "home_repair",
      "cash_support",
      "relocation",
    ],
    program_review_unresolved_member_ids: [],
    program_review_options: programChoices,
    program_review_authority_purpose: "candidate_review_only",
    producer_cost_projection_status: "reconciled",
    cost_events: [],
    n4_status: "not_run",
    n5_status: "not_run",
    n8_status: "not_run",
    n9_status: "not_run",
    s8_status: "not_run",
    simulation_status: "not_run",
    publication_status: "not_run",
  },
};
const selectedProgramJob = {
  ...completedJob,
  progress: {
    ...completedJob.progress,
    run_id: completedJob.run_id,
    state: "completed",
    stage: "program_composition_selection",
    execution_intent_band: "candidate_only",
    core_run_attempt: 1,
    program_selection_status: "selected_for_planning",
    program_selection_authority_purpose: "candidate_planning_only",
    program_selection_ref: programSelectionRef,
    program_selection_choice: {
      parent_job_id: "job-parent",
      review_ref: programReviewRef,
      member_ids: [...programChoices[1]],
    },
    program_selection_relation: "one_of_bundles",
    program_selection_levers: programChoices[1].map((lever_id) => ({
      lever_id,
    })),
    producer_cost_projection_status: "reconciled",
    cost_events: [],
    n4_status: "not_run",
    n5_status: "not_run",
    n8_status: "not_run",
    n9_status: "not_run",
    s8_status: "not_run",
    simulation_status: "not_run",
    publication_status: "not_run",
  },
};

const partialCoreRunId = `control-${"a".repeat(64)}`;
const selectedPartial = failedCandidateSimulationFixture(partialCoreRunId);
const failedJob = {
  ...completedJob,
  state: "failed",
  progress: {
    run_id: "run-A",
    job_id: "job-A",
    attempt: 1,
    core_run_attempt: 1,
    core_run_id: partialCoreRunId,
    core_terminal_status: "error",
    partial_candidate_simulation: {
      artifact_status: "resolved",
      authority_purpose: "candidate_scenario_n5_only",
      cycle_completed: false,
      publication_authority: false,
      failed_stage: selectedPartial.failed_stage,
      execution_ref: selectedPartial.source_ref,
      simulation_result_ref:
        selectedPartial.n5_observations[0]!.simulation_result_ref,
    },
  },
};
const failedRunDetails = {
  ...runDetails,
  run: {
    ...runDetails.run,
    run_id: partialCoreRunId,
    status: "error",
    candidate_simulation: selectedPartial,
  },
};
const checkpointRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "runtime.control.nl_candidate_n5_checkpoint",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};
const simulationResultRef = {
  artifact_id: `sha256:${"c".repeat(64)}`,
  kind: "polisyos.runtime.joint_simulation_result",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
};
const pauseAvailableJob = {
  ...completedJob,
  state: "running",
  candidate_continuation: {
    status: "pause_available",
    originating_attempt: 1,
  },
};
const pauseAvailableJobForTenantB = {
  ...pauseAvailableJob,
  job_id: "job-B",
  run_id: "run-B",
};
const pauseRequestedJob = {
  ...pauseAvailableJob,
  candidate_continuation: {
    status: "pause_requested",
    originating_attempt: 1,
  },
};
const pausedJob = {
  ...completedJob,
  state: "paused",
  candidate_continuation: {
    status: "paused",
    originating_attempt: 1,
    checkpoint_ref: checkpointRef,
    simulation_result_ref: simulationResultRef,
    authority_purpose: "candidate_scenario_n5_only",
  },
};

function readFreshJob(data: object) {
  useControlJobStatusMock.mockReturnValue({
    data,
    isFetchedAfterMount: true,
    isFetching: false,
    isSuccess: true,
  });
}

function OpenedRun() {
  const { runId } = useParams();
  return <p data-testid="opened-run">opened {runId}</p>;
}

function renderNotice(
  data: ControlPreAdmissionRecoveryData | null = recovered,
  error: unknown = null,
  onChooseProgram?: (choice: ProgramChoice) => void,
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
                onChooseProgram={onChooseProgram}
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
    queryClient,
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
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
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

  function grantProgramPlanning() {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
  }

  it("shows complete reviewed programs only after the fresh run matches and asks for one choice", async () => {
    grantProgramPlanning();
    readFreshJob(reviewedJob);
    const get = mockRuntimeGetSuccess(runDetails);
    const post = vi.spyOn(runtimeApiClient, "POST");
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(recovered, null, onChooseProgram);

    expect(
      await screen.findByText("common.admissionRecovery.program.review"),
    ).toBeVisible();
    expect(
      screen.getByText("common.admissionRecovery.program.one_of_bundles"),
    ).toBeVisible();
    expect(screen.getByText("home_repair + cash_support")).toBeVisible();
    expect(screen.getByText("cash_support + relocation")).toBeVisible();
    expect(onChooseProgram).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("button", {
        name: "common.admissionRecovery.program.choose · cash_support + relocation",
      }),
    );
    expect(onChooseProgram).toHaveBeenCalledTimes(1);
    expect(onChooseProgram).toHaveBeenCalledWith({
      parent_job_id: "job-A",
      review_ref: programReviewRef,
      member_ids: [...programChoices[1]],
    });
    expect(post).not.toHaveBeenCalled();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("shows the exact selected planning receipt after a fresh same-job Core read without another choice button", async () => {
    grantProgramPlanning();
    readFreshJob(selectedProgramJob);
    const get = mockRuntimeGetSuccess(runDetails);
    const post = vi.spyOn(runtimeApiClient, "POST");
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(recovered, null, onChooseProgram);

    expect(
      await screen.findByText("common.admissionRecovery.program.selected"),
    ).toBeVisible();
    expect(screen.getByText("job-parent")).toBeVisible();
    expect(screen.getByText(programSelectionRef.artifact_id)).toBeVisible();
    expect(screen.getByText("cash_support + relocation")).toBeVisible();
    expect(
      screen.queryByRole("button", {
        name: /common\.admissionRecovery\.program\.choose/,
      }),
    ).not.toBeInTheDocument();
    expect(onChooseProgram).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["with no fresh job", false, false, undefined],
    ["while the job is fetching", true, true, undefined],
    ["after a different Core run resolves", true, false, "core-old-attempt"],
  ] as const)(
    "withholds program choice %s",
    async (_label, isFetchedAfterMount, isFetching, coreRunId) => {
      grantProgramPlanning();
      useControlJobStatusMock.mockReturnValue({
        data: reviewedJob,
        isFetchedAfterMount,
        isFetching,
        isSuccess: true,
      });
      const get = mockRuntimeGetSuccess({
        ...runDetails,
        run: { ...runDetails.run, run_id: coreRunId ?? runDetails.run.run_id },
      });
      const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
      renderNotice(recovered, null, onChooseProgram);

      const expectedReads = isFetchedAfterMount && !isFetching ? 1 : 0;
      await waitFor(() => expect(get).toHaveBeenCalledTimes(expectedReads));

      expect(
        screen.queryByText("common.admissionRecovery.program.review"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: /common\.admissionRecovery\.program\.choose/,
        }),
      ).not.toBeInTheDocument();
      expect(onChooseProgram).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["unknown authority", { program_review_authority_purpose: "publication" }],
    ["missing review receipt", { program_review_ref: undefined }],
    ["non-candidate status", { program_review_status: "not_established" }],
    ["unsettled costs", { producer_cost_projection_status: "not_established" }],
  ])("withholds the reviewed options for %s", async (_label, changed) => {
    grantProgramPlanning();
    readFreshJob({
      ...reviewedJob,
      progress: { ...reviewedJob.progress, ...changed },
    });
    mockRuntimeGetSuccess(runDetails);
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(recovered, null, onChooseProgram);

    await waitFor(() => expect(runtimeApiClient.GET).toHaveBeenCalled());
    expect(
      screen.queryByText("common.admissionRecovery.program.review"),
    ).not.toBeInTheDocument();
    expect(onChooseProgram).not.toHaveBeenCalled();
  });

  it("withholds reviewed programs when the fresh Core read is denied", async () => {
    grantProgramPlanning();
    readFreshJob(reviewedJob);
    const get = mockRuntimeGetFailure(403, { code: "forbidden" });
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(recovered, null, onChooseProgram);

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(
      screen.queryByText("common.admissionRecovery.program.review"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: /common\.admissionRecovery\.program\.choose/,
      }),
    ).not.toBeInTheDocument();
    expect(onChooseProgram).not.toHaveBeenCalled();
  });

  it("keeps review visible without the verified planning permission and sends no choice", async () => {
    readFreshJob(reviewedJob);
    mockRuntimeGetSuccess(runDetails);
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(recovered, null, onChooseProgram);

    expect(
      await screen.findByText("common.admissionRecovery.program.review"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", {
        name: /common\.admissionRecovery\.program\.choose/,
      }),
    ).not.toBeInTheDocument();
    expect(onChooseProgram).not.toHaveBeenCalled();
  });

  it("keeps review visible without the admitted dev profile and sends no choice", async () => {
    grantProgramPlanning();
    readFreshJob(reviewedJob);
    mockRuntimeGetSuccess(runDetails);
    const restrictedProfileRecovery = {
      ...recovered,
      attempt: {
        ...recovered.attempt!,
        effective_execution_profile: "research",
      },
    } as unknown as ControlPreAdmissionRecoveryData;
    const onChooseProgram = vi.fn<(choice: ProgramChoice) => void>();
    renderNotice(restrictedProfileRecovery, null, onChooseProgram);

    expect(
      await screen.findByText("common.admissionRecovery.program.review"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", {
        name: /common\.admissionRecovery\.program\.choose/,
      }),
    ).not.toBeInTheDocument();
    expect(onChooseProgram).not.toHaveBeenCalled();
  });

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
    expect(useControlJobStatusMock).toHaveBeenCalledWith(
      "job-A",
      verifiedStatusScope,
    );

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

  it("isolates status reads when the verified owner session changes", async () => {
    const get = mockRuntimeGetSuccess(runDetails);
    const sessionB = {
      tenantId: "tenant-b",
      cellId: "cell-b",
      userId: "user-b",
      sessionGeneration: 2,
    } as const;
    const view = renderNotice();
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const initialRunReadCount = get.mock.calls.length;

    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: sessionB.sessionGeneration,
      can: (permission: string) => permission === "runs.view",
      user: {
        tenant_id: sessionB.tenantId,
        cell_id: sessionB.cellId,
        user_id: sessionB.userId,
      },
    });
    view.rerenderNotice();

    expect(useControlJobStatusMock).toHaveBeenLastCalledWith(null, sessionB);
    expect(
      queryKeys.controlJobStatus("job-A", verifiedStatusScope),
    ).not.toEqual(queryKeys.controlJobStatus("job-A", sessionB));
    expect(queryKeys.controlJobStatus("job-A")).toEqual([
      "control",
      "jobs",
      "job-A",
      "status",
    ]);
    expect(
      screen.queryByTestId("recovery-job-execution"),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(initialRunReadCount);
  });

  it("requests pause for the selected N5 attempt without promoting the POST reply", async () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob(pauseAvailableJob);
    const postReply = {
      ...pauseRequestedJob,
      state: "running",
    };
    const post = mockRuntimePostSuccess(postReply);
    const view = renderNotice();

    fireEvent.click(
      await screen.findByRole("button", {
        name: "common.admissionRecovery.continuation.requestPause",
      }),
    );

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledWith(
      "/api/v1/control/jobs/{job_id}/pause",
      expect.objectContaining({
        params: { path: { job_id: "job-A" } },
        body: {
          expected_attempt: 1,
          operation_id: "runtime-dashboard:pause:job-A:1",
        },
      }),
    );
    expect(
      screen.queryByTestId("candidate-pause-requested"),
    ).not.toBeInTheDocument();

    readFreshJob(pauseRequestedJob);
    view.rerenderNotice();
    expect(screen.getByTestId("candidate-pause-requested")).toHaveTextContent(
      "common.admissionRecovery.continuation.pauseRequested",
    );
    expect(
      screen.queryByTestId("candidate-pause-action"),
    ).not.toBeInTheDocument();
  });

  it("does not suggest pause when the fresh job lacks an eligible candidate projection", () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob({ ...pauseAvailableJob, candidate_continuation: null });

    renderNotice();

    expect(
      screen.queryByTestId("candidate-pause-action"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("candidate-pause-requested"),
    ).not.toBeInTheDocument();
  });

  it("resumes only from the exact typed checkpoint returned for the paused job", async () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob(pausedJob);
    const post = mockRuntimePostSuccess(pausedJob);
    renderNotice();

    expect(screen.getByTestId("candidate-paused-after-n5")).toHaveTextContent(
      "common.admissionRecovery.continuation.pausedAfterN5",
    );
    expect(
      screen.getByTestId("candidate-selected-checkpoint"),
    ).toHaveTextContent(checkpointRef.artifact_id);
    fireEvent.click(
      screen.getByRole("button", {
        name: "common.admissionRecovery.continuation.resumeSameRun",
      }),
    );

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledWith(
      "/api/v1/control/jobs/{job_id}/resume",
      expect.objectContaining({
        params: { path: { job_id: "job-A" } },
        body: {
          expected_attempt: 1,
          operation_id: "runtime-dashboard:resume:job-A:1",
          checkpoint_ref: checkpointRef,
        },
      }),
    );
    expect(screen.getByTestId("candidate-paused-after-n5")).toBeInTheDocument();
  });

  it.each([
    ["missing checkpoint selector", null],
    [
      "wrong checkpoint kind",
      {
        ...pausedJob.candidate_continuation,
        checkpoint_ref: { ...checkpointRef, kind: "foundry.simulation_result" },
      },
    ],
    [
      "wrong result kind",
      {
        ...pausedJob.candidate_continuation,
        simulation_result_ref: { ...simulationResultRef, kind: "other" },
      },
    ],
    [
      "wrong authority purpose",
      {
        ...pausedJob.candidate_continuation,
        authority_purpose: "publication",
      },
    ],
  ])("withholds resume for %s", (_description, candidateContinuation) => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob({
      ...pausedJob,
      candidate_continuation: candidateContinuation,
    });

    renderNotice();

    expect(
      screen.getByTestId("candidate-checkpoint-unavailable"),
    ).toHaveTextContent(
      "common.admissionRecovery.continuation.checkpointUnavailable",
    );
    expect(
      screen.queryByTestId("candidate-resume-action"),
    ).not.toBeInTheDocument();
  });

  it("does not offer pause without the verified launch permission", () => {
    readFreshJob(pauseAvailableJob);

    renderNotice();

    expect(
      screen.queryByTestId("candidate-pause-action"),
    ).not.toBeInTheDocument();
  });

  it("does not carry mutation pending or error state into another verified owner scope", async () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob(pauseAvailableJob);
    let settlePost: ((result: unknown) => void) | undefined;
    const post = vi.spyOn(runtimeApiClient, "POST").mockReturnValue(
      new Promise((resolve) => {
        settlePost = resolve;
      }) as never,
    );
    const view = renderNotice();

    fireEvent.click(
      await screen.findByRole("button", {
        name: "common.admissionRecovery.continuation.requestPause",
      }),
    );
    await waitFor(() => {
      expect(screen.getByTestId("candidate-pause-action")).toBeDisabled();
    });

    const tenantBScope = {
      tenantId: "tenant-b",
      cellId: "cell-b",
      userId: "user-b",
      sessionGeneration: 2,
    } as const;
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: tenantBScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: tenantBScope.tenantId,
        cell_id: tenantBScope.cellId,
        user_id: tenantBScope.userId,
      },
    });
    readFreshJob(pauseAvailableJobForTenantB);
    view.rerenderNotice(recoveredForTenantB);
    expect(screen.getByTestId("candidate-pause-action")).toBeEnabled();

    await act(async () => {
      settlePost?.({
        data: undefined,
        error: { code: "temporary_unavailable" },
        response: new Response(null, { status: 503 }),
      });
      await Promise.resolve();
    });

    expect(post).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("candidate-pause-action")).toBeEnabled();
    expect(
      screen.queryByTestId("candidate-continuation-action-error"),
    ).not.toBeInTheDocument();
  });

  it("shows a request failure without asserting a pause state", async () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob(pauseAvailableJob);
    const post = mockRuntimePostFailure(503, {
      code: "temporarily_unavailable",
    });
    renderNotice();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "common.admissionRecovery.continuation.requestPause",
      }),
    );

    await waitFor(() => {
      expect(post).toHaveBeenCalledTimes(1);
      expect(
        screen.getByTestId("candidate-continuation-action-error"),
      ).toHaveTextContent("common.requestFailed");
    });
    expect(
      screen.queryByTestId("candidate-pause-requested"),
    ).not.toBeInTheDocument();
  });

  it("trusts a fresh pause-requested read after the pause reply is lost", async () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
      can: (permission: string) =>
        permission === "runs.view" || permission === "runs.launch",
      user: {
        tenant_id: verifiedStatusScope.tenantId,
        cell_id: verifiedStatusScope.cellId,
        user_id: verifiedStatusScope.userId,
      },
    });
    readFreshJob(pauseAvailableJob);
    mockRuntimePostFailure(503, { code: "reply_lost" });
    const view = renderNotice();

    fireEvent.click(
      await screen.findByRole("button", {
        name: "common.admissionRecovery.continuation.requestPause",
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByTestId("candidate-continuation-action-error"),
      ).toBeVisible(),
    );

    readFreshJob(pauseRequestedJob);
    view.rerenderNotice();

    expect(screen.getByTestId("candidate-pause-requested")).toBeVisible();
    expect(
      screen.queryByTestId("candidate-continuation-action-error"),
    ).not.toBeInTheDocument();
  });

  it("withholds a different Core attempt for the same completed job", async () => {
    const differentRun = {
      ...runDetails,
      run: { ...runDetails.run, run_id: "core-previous-attempt" },
    };
    mockRuntimeGetSuccess(differentRun);
    const { queryClient } = renderNotice();

    await waitFor(() => {
      const [read] = queryClient.getQueriesData({ type: "active" });
      expect(read?.[1]).toMatchObject({ run: differentRun.run });
    });
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("opens the exact preserved partial run with a failed status and no new launch", async () => {
    const get = mockRuntimeGetSuccess(failedRunDetails);
    const post = vi.spyOn(runtimeApiClient, "POST");
    readFreshJob(failedJob);
    renderNotice();

    const link = await screen.findByRole("link", {
      name: "common.admissionRecovery.openRun",
    });
    expect(get).toHaveBeenCalledWith("/api/v1/runs/{run_id}", {
      cache: "no-store",
      params: { path: { run_id: partialCoreRunId }, query: {} },
    });
    expect(screen.getByTestId("recovery-job-execution")).toHaveTextContent(
      "failed",
    );
    expect(
      screen.getByText("pages.runs.candidateSimulation.retainedAfterFailure"),
    ).toBeVisible();
    expect(
      screen.getByText("pages.runs.candidateSimulation.cycleIncomplete"),
    ).toBeVisible();
    expect(screen.queryByTestId("opened-run")).not.toBeInTheDocument();
    fireEvent.click(link);
    expect(screen.getByTestId("opened-run")).toHaveTextContent(
      partialCoreRunId,
    );
    expect(screen.getByTestId("working-draft")).toHaveTextContent("draft-B");
    expect(post).not.toHaveBeenCalled();
  });

  it("withholds the partial action when the same result ID carries a different profile", async () => {
    const get = mockRuntimeGetSuccess(failedRunDetails);
    const partial = failedJob.progress.partial_candidate_simulation;
    readFreshJob({
      ...failedJob,
      progress: {
        ...failedJob.progress,
        partial_candidate_simulation: {
          ...partial,
          simulation_result_ref: {
            ...partial.simulation_result_ref,
            manifest_profile_sha256: `sha256:${"f".repeat(64)}`,
          },
        },
      },
    });
    renderNotice();

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(
      screen.queryByText("pages.runs.candidateSimulation.retainedAfterFailure"),
    ).not.toBeInTheDocument();
  });

  it("withholds a preserved partial action when the fresh Core read is denied", async () => {
    const get = mockRuntimeGetFailure(403, { code: "forbidden" });
    readFreshJob(failedJob);
    renderNotice();

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it.each([
    { ...failedJob, state: "cancelled" },
    {
      ...failedJob,
      progress: { ...failedJob.progress, core_run_attempt: 2 },
    },
  ])(
    "never follows an inactive or different attempt's retained partial",
    (job) => {
      const get = vi.spyOn(runtimeApiClient, "GET");
      const post = vi.spyOn(runtimeApiClient, "POST");
      readFreshJob(job);
      renderNotice();

      expect(screen.getByTestId("recovery-job-execution")).toHaveTextContent(
        job.state,
      );
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
      expect(get).not.toHaveBeenCalled();
      expect(post).not.toHaveBeenCalled();
    },
  );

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

  it("keeps stored identifiers hidden when the current lookup finds no attempt", () => {
    const get = vi.spyOn(runtimeApiClient, "GET");
    renderNotice({ record: storedRecord, attempt: null });

    expect(
      screen.getByText("common.admissionRecovery.pending"),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(/^stored-/)).toHaveLength(0);
    expect(
      screen.getByTestId("pre-admission-recovery-status"),
    ).toHaveTextContent("unknown");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it("does not expose a run without the current workspace read permission", () => {
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      decision: { kind: "verified" },
      sessionGeneration: verifiedStatusScope.sessionGeneration,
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

  it("hides a previously verified receipt when a current read is denied", () => {
    readFreshJob({ ...completedJob, state: "running" });
    const data = {
      record: storedRecord,
      attempt: { ...recovered.attempt!, producer_event_ids: ["server-event"] },
    };
    const view = renderNotice(data);
    expect(screen.getByText("server-event")).toBeInTheDocument();
    expect(screen.queryAllByText(/^stored-/)).toHaveLength(0);

    view.rerenderNotice(data, { status: 403, code: "forbidden" });

    expect(
      screen.getByText("common.admissionRecovery.unverified"),
    ).toBeInTheDocument();
    expect(screen.queryByText(data.attempt.attempt_id)).not.toBeInTheDocument();
    expect(screen.queryByText(data.attempt.run_id)).not.toBeInTheDocument();
    expect(screen.queryByText("job-A")).not.toBeInTheDocument();
    expect(screen.queryByText("server-event")).not.toBeInTheDocument();
    expect(screen.queryAllByText(/^stored-/)).toHaveLength(0);
    expect(
      screen.getByTestId("pre-admission-recovery-status"),
    ).toHaveTextContent("unknown");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});
