import { onlineManager } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import type { ControlJobResponse } from "@/api/hooks/useControlJobStatus";
import type {
  AcquisitionDecisionRequestResponseCurrent,
  AcquisitionExecutionResponseCurrent,
  AcquisitionRouteProjection,
  PaidInputAdmissionAcquisitionRouteV12,
  PendingAcquisitionRouteV11,
} from "@/features/runs/api/acquisitionRouteValidators";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import {
  EpochSemanticsProvider,
  type EpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

const mocks = vi.hoisted(() => ({
  clearGate: vi.fn(),
  createDecision: vi.fn(),
  download: vi.fn(),
  execute: vi.fn(),
  fetchEvidence: vi.fn(),
  recoverPending: vi.fn(),
  recoveryPosture: vi.fn(),
  resolvePending: vi.fn(),
  pendingContext: vi.fn(),
  refetchGrowth: vi.fn(),
  refetchRoute: vi.fn(),
  requestDecision: vi.fn(),
  revalidateGate: vi.fn(),
  useControlJobStatus: vi.fn(),
  useAcquisitionRoute: vi.fn(),
  useHumanDecisionGate: vi.fn(),
}));

vi.mock("@/api/hooks/useControlJobStatus", () => ({
  useControlJobStatus: (...args: unknown[]) =>
    mocks.useControlJobStatus(...args),
}));

vi.mock("@/features/runs/api/useAcquisitionRoutes", () => ({
  executeAcquisitionRoute: (...args: unknown[]) => mocks.execute(...args),
  requestAcquisitionDecision: (...args: unknown[]) =>
    mocks.requestDecision(...args),
  useAcquisitionGrowth: () => ({
    data: undefined,
    refetch: mocks.refetchGrowth,
  }),
  useAcquisitionRoute: (...args: unknown[]) =>
    mocks.useAcquisitionRoute(...args),
}));

vi.mock("@/features/runs/api/useHumanDecisions", () => ({
  HumanDecisionRecoveryAttemptError: class HumanDecisionRecoveryAttemptError extends Error {
    readonly code: string;
    readonly status: number;

    constructor(code: string, status: number, message = code) {
      super(message);
      this.name = "HumanDecisionRecoveryAttemptError";
      this.code = code;
      this.status = status;
    }
  },
  fetchHumanDecisionEvidence: (...args: unknown[]) =>
    mocks.fetchEvidence(...args),
  freezeHumanDecisionSubmissionContext: (context: unknown) => context,
  humanDecisionSubmissionScopeKey: (scope: {
    actorKey: string;
    authorizationGeneration: number;
    authorized: boolean;
  }) =>
    JSON.stringify([
      scope.actorKey,
      scope.authorizationGeneration,
      scope.authorized,
    ]),
  useCreateHumanDecision: (
    _runId: string,
    scope: {
      actorKey: string;
      authorizationGeneration: number;
      authorized: boolean;
    },
  ) => ({
    get canRecoverPending() {
      return (
        Boolean(mocks.pendingContext()) || Boolean(mocks.recoveryPosture())
      );
    },
    get hasUnresolvedSubmission() {
      return (
        Boolean(mocks.pendingContext()) || Boolean(mocks.recoveryPosture())
      );
    },
    isPending: false,
    mutateAsync: mocks.createDecision,
    pendingContext: mocks.pendingContext(),
    recoverPending: mocks.recoverPending,
    get recoveryPosture() {
      return mocks.recoveryPosture();
    },
    resolvePending: mocks.resolvePending,
    scope,
  }),
  useHumanDecisionGate: (...args: unknown[]) =>
    mocks.useHumanDecisionGate(...args),
  withoutHumanDecisionOwnedQuery: () => "",
}));

vi.mock("@/features/runs/domain/humanDecisionPresentation", () => ({
  buildHumanDecisionMutation: () => ({
    action: "approve",
    action_kind: "data_request",
    decision_mode: "ordinary",
    source_kind: "agent_action_authority",
    source_ref: requestedDecision().authority_decision_ref,
  }),
}));

vi.mock("@/features/runs/components/HumanDecisionGate", () => ({
  HumanDecisionGate: ({
    onSubmit,
  }: {
    onSubmit: (input: object) => Promise<void>;
  }) => (
    <button
      type="button"
      onClick={() =>
        void onSubmit({
          accountabilityStatement: "I accept accountability",
          action: "approve",
          blockingReason: "",
          decisionMode: "ordinary",
          dissentStatement: "",
          overrideReason: "",
        }).catch(() => undefined)
      }
    >
      Approve through DS9
    </button>
  ),
}));

vi.mock("./acquisitionRouteExport", () => ({
  downloadAcquisitionRoutePacket: (...args: unknown[]) =>
    mocks.download(...args),
}));

import { AcquisitionApprovalFlow } from "./AcquisitionApprovalFlow";

const digest = (suffix: string) => `sha256:${suffix.repeat(64).slice(0, 64)}`;

function epoch(status: "current" | "revalidation_required"): EpochSemantics {
  const requiresRevalidation = status === "revalidation_required";
  return {
    asOf: requiresRevalidation
      ? "2026-08-29T13:00:00Z"
      : "2026-08-29T12:00:00Z",
    asOfReason: null,
    currentEpochRef: digest(requiresRevalidation ? "b" : "a"),
    epochRefs: [digest("a"), ...(requiresRevalidation ? [digest("b")] : [])],
    kind: "admitted",
    projectionSemanticHash: digest(requiresRevalidation ? "d" : "c"),
    revalidationRequired: requiresRevalidation,
    status,
    validityStatus: requiresRevalidation ? "review_required" : "active",
  };
}

function runRoute(
  overrides: Partial<PendingAcquisitionRouteV11> = {},
): PendingAcquisitionRouteV11 {
  return {
    authority_badge: "behavioral_fixture_not_production",
    authority_capability: "ready",
    cell_id: "cell-1",
    cost_basis: {
      record_content_hash: digest("c"),
      schema_version: "AcquisitionCostBasisRecord@1.0",
      total_amount: 1250,
    },
    execution_capability: "ready",
    external_nonclosures: [],
    planner_record_id: "plan-1",
    planner_report_hash: digest("p"),
    qualification_predicate: "not_established",
    qualification_reason: "policy_admission_missing",
    qualification_status: "pending_epoch_activation",
    recommended_strategy: "survey",
    replay_pins: {
      compiled_content_hash: digest("a"),
      compiled_ref: digest("b"),
      cost_basis_hash: digest("c"),
      design_problem_ref: digest("d"),
      source_job_id: "source-job-1",
      terminal_event_id: "terminal-event-1",
    },
    route_id: digest("r"),
    route_projection_hash: digest("r"),
    route_status: "costed_actionable",
    run_id: "run-1",
    schema_version: "AcquisitionRouteProjection@1.1",
    tenant_id: "tenant-1",
    world_growth: "not_established",
    admitted_observation_delta: null,
    ...overrides,
  };
}

function paidInputAdmissionRoute(): PaidInputAdmissionAcquisitionRouteV12 {
  const ref = (
    suffix: string,
    kind: string,
    mediaType = "application/json",
  ) => ({
    artifact_id: `sha256:${suffix.repeat(64).slice(0, 64)}`,
    kind,
    media_type: mediaType,
    manifest_profile_sha256: `sha256:${suffix.repeat(64).slice(0, 64)}`,
  });
  const selection = {
    schema_version: "NativePaidInputAdmissionSelection@1.0" as const,
    original_action_job_id: "prior-paid-action-1",
    attempt_ref: ref("a", "runtime_quality.acquisition_world_growth_attempt"),
    executing_phase_ref: ref(
      "b",
      "runtime_quality.acquisition_route_phase_receipt",
    ),
    terminal_ref: ref("c", "runtime_quality.acquisition_route_loop_receipt"),
    deferral_ref: ref("d", "runtime_quality.acquisition_world_growth_deferral"),
    negative_receipt_ref: ref(
      "e",
      "epoch.production_receipt",
      "application/vnd.polisyos.epoch-production-receipt+json",
    ),
    prepared_epoch_ref: ref(
      "f",
      "epoch.prepared",
      "application/vnd.polisyos.epoch+json",
    ),
    owner_declared_profile_ref: ref(
      "6",
      "runtime.quality.native_derivation_leaf_cost_profile",
    ),
  };
  const costBasisHash = digest("c");
  const standard = runRoute();
  return {
    ...standard,
    cost_basis: {
      currency: "USD",
      owner_declared_profile_ref: selection.owner_declared_profile_ref,
      record_content_hash: costBasisHash,
      record_ref: "sha256:historical-cost-basis",
      schema_version: "AcquisitionCostBasisRecord@1.1",
      total_amount: 1250,
    },
    prior_paid_input_admission: selection,
    replay_pins: { ...standard.replay_pins, cost_basis_hash: costBasisHash },
    route_projection_hash: digest("q"),
    route_status: "paid_input_admission_only",
    schema_version: "AcquisitionRouteProjection@1.2",
  };
}

function requestedDecision(): AcquisitionDecisionRequestResponseCurrent {
  return {
    authority_decision_ref: digest("e"),
    human_decision_request: { required_role: "budget_owner" },
    outcome: "decision_required",
    route_id: runRoute().route_id,
    run_id: "run-1",
    world_growth: "not_established",
  };
}

function ownerDecision(): AcquisitionDecisionRequestResponseCurrent {
  return {
    ...requestedDecision(),
    authority_decision_ref: digest("a"),
    human_decision_request: null,
    outcome: "decision_available",
  };
}

function acceptedExecution(): AcquisitionExecutionResponseCurrent {
  return {
    authority_decision_ref: digest("b"),
    job_id:
      "acquisition-9a0cc271d515559721e9afe7b1591ea1198d8681bc34a0e6aa58ebb0744a081e",
    receipt_phase: "requested",
    route_id: runRoute().route_id,
    run_id: "run-1",
    status: "accepted",
    world_growth: "not_established",
  };
}

function recoveredHumanDecisionResult(
  kind: "recovered_committed" | "recovered_expired" = "recovered_committed",
) {
  const receipt = {
    durable_event_id: "human-event-1",
    record: { action: "approve" },
    record_digest: digest("h"),
    record_ref: digest("h"),
    reservation_id: "reservation-1",
    reservation_version: 1,
    run_id: "run-1",
  };
  return {
    kind,
    receipt,
    recovery: {
      authority_purpose: "historical_human_decision_custody_only",
      binding_rule: "policyos.runtime.human_decision_submission_binding.v2",
      binding_sha256: digest("b"),
      cell_id: null,
      durable_event_id: "human-event-1",
      operational_authority: false,
      record_digest: digest("h"),
      record_ref: {
        artifact_id: digest("h"),
        kind: "runtime_quality.agent_action_human_decision",
        manifest_profile_sha256: digest("p"),
        media_type: "application/json",
      },
      record_valid_until: "2030-01-01T00:00:00Z",
      reservation_id: "reservation-1",
      reservation_state: kind === "recovered_expired" ? "expired" : "committed",
      reservation_version: 1,
      run_id: "run-1",
      schema_version: "policyos.runtime.human_decision_recovery.v1",
      status: "committed",
      tenant_id: "tenant-1",
    },
  };
}

function routeCapture(route: AcquisitionRouteProjection = runRoute()) {
  return { packet: route, rawPacketBytes: new TextEncoder().encode("{}") };
}

function flowTree(
  route: AcquisitionRouteProjection,
  epochSemantics?: EpochSemantics,
  canMutate = true,
  routeCurrent = true,
) {
  const content = (
    <MemoryRouter initialEntries={["/runs/run-1/case?paper=kept"]}>
      <AcquisitionApprovalFlow
        canMutate={canMutate}
        route={route}
        routeCurrent={routeCurrent}
      />
    </MemoryRouter>
  );
  return (
    <LocaleProvider>
      {epochSemantics ? (
        <EpochSemanticsProvider value={epochSemantics}>
          {content}
        </EpochSemanticsProvider>
      ) : (
        content
      )}
    </LocaleProvider>
  );
}

function renderFlow(
  route: AcquisitionRouteProjection = runRoute(),
  epochSemantics?: EpochSemantics,
  canMutate = true,
  routeCurrent = true,
) {
  mocks.useAcquisitionRoute.mockReturnValue({
    data: routeCapture(route),
    refetch: mocks.refetchRoute,
  });
  return render(flowTree(route, epochSemantics, canMutate, routeCurrent));
}

describe("AcquisitionApprovalFlow", () => {
  beforeEach(() => {
    onlineManager.setOnline(true);
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.refetchRoute.mockResolvedValue({ data: routeCapture() });
    mocks.refetchGrowth.mockResolvedValue({ data: undefined });
    mocks.requestDecision.mockImplementation(() =>
      Promise.resolve(
        mocks.createDecision.mock.calls.length ||
          mocks.recoverPending.mock.calls.length
          ? ownerDecision()
          : requestedDecision(),
      ),
    );
    mocks.createDecision.mockResolvedValue({
      kind: "created",
      receipt: {
        durable_event_id: "human-event-1",
        record: { action: "approve" },
        record_digest: digest("h"),
        record_ref: digest("h"),
        reservation_id: "reservation-1",
        reservation_version: 1,
        run_id: "run-1",
      },
    });
    mocks.recoveryPosture.mockReturnValue(null);
    mocks.resolvePending.mockReset();
    mocks.pendingContext.mockReturnValue(null);
    mocks.execute.mockResolvedValue(acceptedExecution());
    mocks.useControlJobStatus.mockReturnValue({ data: undefined });
    mocks.useHumanDecisionGate.mockReturnValue({
      clear: mocks.clearGate,
      data: {
        packet: {
          continuation: { source_kind: "agent_action_authority" },
          source_kind: "agent_action_authority",
          source_ref: requestedDecision().authority_decision_ref,
        },
      },
      hasSelector: true,
      isError: false,
      isLoading: false,
      revalidate: mocks.revalidateGate,
    });
    mocks.revalidateGate.mockResolvedValue({
      packet: {
        continuation: { source_kind: "agent_action_authority" },
        exposure: { exposure_session_ref: digest("x") },
        run_id: "run-1",
        source_kind: "agent_action_authority",
        source_ref: requestedDecision().authority_decision_ref,
      },
    });
  });

  afterEach(() => {
    onlineManager.setOnline(true);
  });

  it("renders its own epoch disclosure and reacts to revalidation", () => {
    const route = runRoute();
    const { rerender } = renderFlow(route, epoch("current"));
    const flow = screen.getByTestId("acquisition-approval-flow");
    const semantics = within(flow).getByTestId(
      "acquisition-approval-time-semantics",
    );
    expect(
      within(semantics).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("2026-08-29T12:00:00Z");
    expect(
      within(semantics).getByTestId("time-semantics-epoch"),
    ).toHaveTextContent(digest("a"));
    expect(
      within(semantics).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("current");
    expect(
      within(semantics).getByTestId("time-semantics-validity"),
    ).toHaveTextContent("Active");

    rerender(flowTree(route, epoch("revalidation_required")));
    const moved = within(
      screen.getByTestId("acquisition-approval-time-semantics"),
    );
    expect(moved.getByTestId("time-semantics-as-of")).toHaveTextContent(
      "2026-08-29T13:00:00Z",
    );
    expect(moved.getByTestId("time-semantics-epoch")).toHaveTextContent(
      digest("b"),
    );
    expect(moved.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      "revalidation required",
    );
    expect(moved.getByTestId("time-semantics-validity")).toHaveTextContent(
      "Review required",
    );
    expect(moved.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      "required",
    );

    rerender(flowTree(route));
    const unknown = within(
      screen.getByTestId("acquisition-approval-time-semantics"),
    );
    expect(
      unknown.getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("not established");
    expect(unknown.getByTestId("time-semantics-epoch")).toHaveTextContent(
      "Epoch not established",
    );
    expect(unknown.getByTestId("time-semantics-validity")).toHaveTextContent(
      "not established",
    );
  });

  it("shows epoch nonreceipt beside an accepted receipt after its route disappears", async () => {
    const route = runRoute();
    const execution = acceptedExecution();
    mocks.execute.mockResolvedValue(execution);
    const currentEpoch = epoch("current");
    const { rerender } = renderFlow(route, currentEpoch);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    await screen.findByTestId("acquisition-execution-timeline");

    rerender(flowTree(route, currentEpoch, true, false));

    expect(
      screen.getByTestId("acquisition-accepted-receipt"),
    ).toHaveTextContent("accepted · requested");
    const semantics = within(
      screen.getByTestId("acquisition-approval-time-semantics"),
    );
    expect(
      semantics.getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("not established");
    expect(semantics.getByTestId("time-semantics-epoch")).toHaveTextContent(
      "Epoch not established",
    );
    expect(semantics.getByTestId("time-semantics-as-of")).toHaveTextContent(
      "Time not established",
    );
  });

  it("executes one approved request and settles its confirmed acquisition once", async () => {
    const route = runRoute();
    const execution = acceptedExecution();
    let selectedJob: ControlJobResponse = {
      effective_execution_profile: "production",
      job_id: execution.job_id,
      kind: "acquisition",
      meta: { request_id: "request-1" },
      progress: { receipt_phase: "requested" },
      run_id: route.run_id,
      state: "pending",
    };
    mocks.useControlJobStatus.mockImplementation((jobId?: string) => ({
      data: jobId === execution.job_id ? selectedJob : undefined,
    }));
    const { rerender } = renderFlow(route);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    expect(mocks.requestDecision).toHaveBeenCalledTimes(2);
    expect(mocks.requestDecision.mock.calls[1]).toEqual(
      mocks.requestDecision.mock.calls[0],
    );
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.createDecision.mock.calls[0]?.[0]).toMatchObject({
      body: {
        action: "approve",
        source_ref: requestedDecision().authority_decision_ref,
      },
      context: {
        body: {
          action: "approve",
          source_ref: requestedDecision().authority_decision_ref,
        },
        continuation: { source_kind: "agent_action_authority" },
        exposureSessionRef: digest("x"),
        input: { action: "approve" },
        runId: "run-1",
      },
      exposureSessionRef: digest("x"),
      runId: "run-1",
    });
    expect(mocks.refetchRoute).toHaveBeenCalledTimes(4);
    const executeBody = mocks.execute.mock.calls[0]?.[2];
    expect(executeBody).toEqual(mocks.requestDecision.mock.calls[0]?.[2]);
    expect(executeBody).not.toHaveProperty("human_decision_record_ref");
    expect(executeBody).toMatchObject({
      planner_report_hash: digest("p"),
      route_projection_hash: digest("r"),
    });
    const timeline = within(
      screen.getByTestId("acquisition-execution-timeline"),
    );
    expect(timeline.getByTestId("acquisition-job-phase")).toHaveTextContent(
      "pending:requested",
    );
    expect(mocks.refetchGrowth).not.toHaveBeenCalled();

    const terminalReceipt = digest("t");
    expect(timeline.queryByRole("link", { name: terminalReceipt })).toBeNull();
    selectedJob = {
      ...selectedJob,
      progress: {
        receipt_phase: "terminal",
        terminal_receipt_ref: terminalReceipt,
      },
      state: "completed",
    };
    rerender(flowTree(route));

    expect(timeline.getByTestId("acquisition-job-phase")).toHaveTextContent(
      "completed:terminal",
    );
    expect(timeline.getByRole("link", { name: terminalReceipt })).toBeVisible();
    expect(mocks.refetchRoute).toHaveBeenCalledTimes(5);
    expect(mocks.refetchGrowth).toHaveBeenCalledTimes(1);

    selectedJob = { ...selectedJob, meta: { request_id: "request-2" } };
    rerender(flowTree(route));
    expect(timeline.getByTestId("acquisition-job-phase")).toHaveTextContent(
      "completed:terminal",
    );
    expect(timeline.getByRole("link", { name: terminalReceipt })).toBeVisible();
    expect(mocks.refetchRoute).toHaveBeenCalledTimes(5);
    expect(mocks.refetchGrowth).toHaveBeenCalledTimes(1);
    expect(mocks.execute).toHaveBeenCalledTimes(1);
    expect(mocks.resolvePending).toHaveBeenCalledTimes(1);
  });

  it("waits for owner appointment without creating a second human record", async () => {
    mocks.requestDecision.mockResolvedValue(requestedDecision());
    renderFlow();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    const check = await screen.findByRole("button", {
      name: "Check authorization and submit if authorized",
    });
    await waitFor(() => expect(check).toBeEnabled());
    expect(screen.getByText(/The mandate owner must confirm/)).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Approve through DS9" }),
    ).toBeNull();
    expect(mocks.execute).not.toHaveBeenCalled();
    mocks.requestDecision.mockResolvedValue(ownerDecision());
    await user.click(check);
    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    expect(mocks.requestDecision).toHaveBeenCalledTimes(3);
    expect(mocks.execute.mock.calls[0]).toEqual(
      mocks.requestDecision.mock.calls[0],
    );
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/The mandate owner must confirm/)).toBeNull();
  });

  it("withholds a requested receipt for a different job on the same route", async () => {
    mocks.requestDecision.mockResolvedValue(ownerDecision());
    mocks.execute.mockResolvedValue({
      ...acceptedExecution(),
      job_id: "foreign-job",
      authority_decision_ref: ownerDecision().authority_decision_ref,
    });
    renderFlow();
    await userEvent
      .setup()
      .click(
        screen.getByRole("button", { name: "Request accountable review" }),
      );
    expect(
      await screen.findByText("DS15-SAME-CASE-MISMATCH"),
    ).toBeInTheDocument();
    expect(mocks.useControlJobStatus).not.toHaveBeenCalledWith("foreign-job");
    expect(screen.queryByTestId("acquisition-job-phase")).toBeNull();
  });

  it("does not continue after the current exposure changes", async () => {
    const gateForExposure = (exposureSessionRef: string) => ({
      packet: {
        continuation: { source_kind: "agent_action_authority" },
        exposure: { exposure_session_ref: exposureSessionRef },
        run_id: "run-1",
        source_kind: "agent_action_authority",
        source_ref: requestedDecision().authority_decision_ref,
      },
    });
    mocks.revalidateGate
      .mockResolvedValueOnce(gateForExposure(digest("x")))
      .mockResolvedValueOnce(gateForExposure(digest("y")));
    renderFlow();
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    await screen.findByTestId("human-decision-submission-status");
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(2);
    expect(mocks.execute).not.toHaveBeenCalled();
    expect(mocks.resolvePending).not.toHaveBeenCalled();
  });

  it("does not continue after the current continuation changes", async () => {
    const gateForContinuation = (continuation: object) => ({
      packet: {
        continuation,
        exposure: { exposure_session_ref: digest("x") },
        run_id: "run-1",
        source_kind: "agent_action_authority",
        source_ref: requestedDecision().authority_decision_ref,
      },
    });
    mocks.revalidateGate
      .mockResolvedValueOnce(
        gateForContinuation({ source_kind: "agent_action_authority" }),
      )
      .mockResolvedValueOnce(
        gateForContinuation({
          source_kind: "agent_action_authority",
          source_ref: digest("z"),
        }),
      );
    renderFlow();
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    await screen.findByTestId("human-decision-submission-status");
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(2);
    expect(mocks.execute).not.toHaveBeenCalled();
    expect(mocks.resolvePending).not.toHaveBeenCalled();
  });

  it("does not continue a protected effect after the permission scope changes", async () => {
    let resolveSubmission:
      | ((result: ReturnType<typeof recoveredHumanDecisionResult>) => void)
      | undefined;
    mocks.createDecision.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSubmission = resolve;
        }),
    );
    const route = runRoute();
    const { rerender } = renderFlow(route);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    await waitFor(() => expect(mocks.createDecision).toHaveBeenCalledTimes(1));
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(1);

    rerender(flowTree(route, undefined, false));
    const completeSubmission = resolveSubmission;
    if (!completeSubmission) {
      throw new Error("The create request must be awaiting its receipt");
    }
    await act(async () => {
      completeSubmission(recoveredHumanDecisionResult());
    });

    expect(mocks.execute).not.toHaveBeenCalled();
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByTestId("human-decision-submission-status"),
    ).not.toBeInTheDocument();
  });

  it("recovers a pending decision without resubmitting before current gate checks", async () => {
    const pending = {
      binding_rule: "policyos.runtime.human_decision_submission_binding.v2",
      binding_sha256: digest("b"),
      reservation_id: "reservation-1",
      reservation_version: 1,
      status: "pending",
    };
    mocks.createDecision.mockImplementationOnce(async () => {
      const result = { kind: "recovery_pending" as const, recovery: pending };
      mocks.recoveryPosture.mockReturnValue(result);
      return result;
    });
    mocks.recoverPending.mockImplementation(async () => {
      mocks.recoveryPosture.mockReturnValue(null);
      return recoveredHumanDecisionResult();
    });
    renderFlow();
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.execute).not.toHaveBeenCalled();
    expect(
      screen.getByTestId("human-decision-submission-status"),
    ).toHaveTextContent("The original submission remains pending.");
    await user.click(
      screen.getByRole("button", { name: "Check this submission" }),
    );

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.recoverPending).toHaveBeenCalledTimes(1);
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(2);
    expect(mocks.requestDecision).toHaveBeenCalledTimes(2);
    expect(mocks.execute.mock.calls[0]).toEqual(
      mocks.requestDecision.mock.calls[0],
    );
  });

  it("refuses the old review when its route changes before submission", async () => {
    const { rerender } = renderFlow();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await screen.findByRole("button", { name: "Approve through DS9" });
    const updated = runRoute({ route_projection_hash: digest("v") });
    mocks.useAcquisitionRoute.mockReturnValue({
      data: routeCapture(updated),
      refetch: mocks.refetchRoute,
    });
    mocks.refetchRoute.mockResolvedValue({ data: routeCapture(updated) });
    rerender(flowTree(updated));
    await user.click(
      screen.getByRole("button", { name: "Approve through DS9" }),
    );
    expect(mocks.requestDecision).toHaveBeenCalledTimes(1);
    expect(mocks.createDecision).not.toHaveBeenCalled();
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("does not recover a saved approval from a changed route in the same run", async () => {
    const pending = {
      binding_rule: "policyos.runtime.human_decision_submission_binding.v2",
      binding_sha256: digest("b"),
      reservation_id: "reservation-1",
      reservation_version: 1,
      status: "pending",
    };
    mocks.createDecision.mockImplementationOnce(async () => {
      const result = { kind: "recovery_pending" as const, recovery: pending };
      mocks.recoveryPosture.mockReturnValue(result);
      return result;
    });
    const { rerender } = renderFlow();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    await screen.findByText(/original submission remains pending/i);
    const replacement = runRoute({ route_projection_hash: digest("v") });
    mocks.refetchRoute.mockResolvedValue({ data: routeCapture(replacement) });
    rerender(flowTree(replacement));
    expect(
      screen.queryByRole("button", { name: "Check this submission" }),
    ).not.toBeInTheDocument();
    expect(mocks.recoverPending).not.toHaveBeenCalled();
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(1);
    expect(mocks.resolvePending).not.toHaveBeenCalled();
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("never executes an expired recovered record", async () => {
    mocks.createDecision.mockResolvedValueOnce(
      recoveredHumanDecisionResult("recovered_expired"),
    );
    renderFlow();
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    expect(mocks.execute).not.toHaveBeenCalled();
    expect(
      screen.getByTestId("human-decision-submission-status"),
    ).toHaveTextContent(
      "The committed record was recovered, but its validity has expired.",
    );
    const timeline = within(
      screen.getByTestId("acquisition-execution-timeline"),
    );
    expect(timeline.getByText("custody_expired")).toBeInTheDocument();
    expect(
      timeline.getAllByText(
        "Expired historical custody only; no current approval.",
      ).length,
    ).toBeGreaterThan(0);
    expect(mocks.clearGate).toHaveBeenCalled();
  });

  it("does not carry a pending approval recovery into another run", async () => {
    const pending = {
      binding_rule: "policyos.runtime.human_decision_submission_binding.v2",
      binding_sha256: digest("b"),
      reservation_id: "reservation-1",
      reservation_version: 1,
      status: "pending",
    };
    let resolveRecovery:
      | ((result: ReturnType<typeof recoveredHumanDecisionResult>) => void)
      | undefined;
    mocks.createDecision.mockImplementationOnce(async () => {
      const result = { kind: "recovery_pending" as const, recovery: pending };
      mocks.recoveryPosture.mockReturnValue(result);
      return result;
    });
    mocks.recoverPending.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRecovery = resolve;
        }),
    );
    const firstRun = runRoute();
    const { rerender } = renderFlow(firstRun);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Check this submission" }),
    );
    await waitFor(() => expect(mocks.recoverPending).toHaveBeenCalledTimes(1));

    mocks.recoveryPosture.mockReturnValue(null);
    const secondRun = runRoute({ run_id: "run-2" });
    rerender(flowTree(secondRun));
    expect(screen.getByRole("status")).toHaveTextContent(
      "The current acquisition route could not be verified.",
    );
    expect(
      screen.queryByRole("button", { name: "Request accountable review" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("human-decision-submission-status"),
    ).not.toBeInTheDocument();

    const secondCapture = routeCapture(secondRun);
    mocks.useAcquisitionRoute.mockReturnValue({
      data: secondCapture,
      refetch: mocks.refetchRoute,
    });
    mocks.refetchRoute.mockResolvedValue({ data: secondCapture });
    rerender(flowTree(secondRun));
    const secondReview = screen.getByRole("button", {
      name: "Request accountable review",
    });
    expect(secondReview).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Check this submission" }),
    ).not.toBeInTheDocument();

    const finishRecovery = resolveRecovery;
    if (!finishRecovery) throw new Error("Expected an in-flight recovery");
    await act(async () => {
      finishRecovery(recoveredHumanDecisionResult());
    });

    expect(secondReview).toBeEnabled();
    expect(mocks.execute).not.toHaveBeenCalled();
    expect(mocks.resolvePending).not.toHaveBeenCalled();
    expect(mocks.revalidateGate).toHaveBeenCalledTimes(1);
    expect(mocks.createDecision).toHaveBeenCalledTimes(1);
    expect(mocks.createDecision.mock.calls[0]?.[0].runId).toBe("run-1");
    expect(
      screen.queryByTestId("human-decision-submission-status"),
    ).not.toBeInTheDocument();
  });

  it.each(["omitted", "null"] as const)(
    "does not offer review when the legacy route status is %s",
    (status) => {
      const route = { ...runRoute() } as unknown as Record<string, unknown>;
      if (status === "omitted") {
        delete route.route_status;
      } else {
        route.route_status = null;
      }

      renderFlow(route as unknown as AcquisitionRouteProjection);

      expect(
        screen.queryByRole("button", { name: "Request accountable review" }),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("acquisition-route-detail")).toHaveTextContent(
        "not established",
      );
      expect(screen.getByTestId("acquisition-route-detail")).toHaveTextContent(
        "1250",
      );
      expect(mocks.requestDecision).not.toHaveBeenCalled();
      expect(mocks.execute).not.toHaveBeenCalled();
    },
  );

  it("re-admits a prior paid input through current review and the hash-bound DS9 action", async () => {
    const route = paidInputAdmissionRoute();
    mocks.execute.mockResolvedValue({
      ...acceptedExecution(),
      job_id:
        "acquisition-71d2d37eb8f2e60941dd6e3e1cf008c4027312075c4c9baa7dde9e58a7bbb228",
    });
    mocks.refetchRoute.mockResolvedValue({ data: routeCapture(route) });
    renderFlow(route);
    const user = userEvent.setup();

    const review = screen.getByRole("button", {
      name: "Request current admission review",
    });
    expect(review).toBeEnabled();
    expect(screen.getByTestId("prior-paid-input-admission")).toHaveTextContent(
      "prior-paid-action-1",
    );
    expect(screen.getByTestId("prior-paid-input-admission")).toHaveTextContent(
      "does not grant authority to act or publish",
    );
    await user.click(review);

    await waitFor(() => expect(mocks.requestDecision).toHaveBeenCalledTimes(1));
    const decisionBody = mocks.requestDecision.mock.calls[0]?.[2];
    expect(decisionBody).toMatchObject({
      idempotency_key: route.route_projection_hash,
      route_projection_hash: route.route_projection_hash,
    });
    expect(decisionBody).not.toHaveProperty("prior_paid_input_admission");
    expect(decisionBody).not.toHaveProperty("action_mode");
    expect(mocks.execute).not.toHaveBeenCalled();
    expect(mocks.useHumanDecisionGate).toHaveBeenLastCalledWith(
      route.run_id,
      expect.stringContaining("source_kind=agent_action_authority"),
      true,
      expect.any(String),
    );

    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );
    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    const executionBody = mocks.execute.mock.calls[0]?.[2];
    expect(executionBody).toEqual(decisionBody);
    expect(executionBody).not.toHaveProperty("human_decision_record_ref");
    expect(executionBody).toMatchObject({
      idempotency_key: route.route_projection_hash,
      route_projection_hash: route.route_projection_hash,
    });
    expect(executionBody).not.toHaveProperty("prior_paid_input_admission");
  });

  it.each([
    [{ code: "review_scope_conflict" }, "review_scope_conflict"],
    [{ code: " " }, "DS15-ACCOUNTABLE-REVIEW-UNAVAILABLE"],
    [new Error("private context"), "DS15-ACCOUNTABLE-REVIEW-UNAVAILABLE"],
  ] as const)(
    "localizes unavailable accountable review and keeps its code in technical details (%#)",
    async (error, diagnostic) => {
      mocks.useHumanDecisionGate.mockReturnValue({
        error,
        clear: mocks.clearGate,
        data: undefined,
        hasSelector: true,
        isError: true,
        isLoading: false,
        revalidate: mocks.revalidateGate,
      });
      renderFlow();
      const user = userEvent.setup();

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "The required check for submitting a decision could not be completed. You cannot submit a decision here.",
      );
      expect(alert).not.toHaveTextContent(diagnostic);
      expect(screen.queryByText("private context")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Approve through DS9" }),
      ).not.toBeInTheDocument();
      const code = screen.getByText(diagnostic);
      expect(code).not.toBeVisible();
      await user.click(
        screen.getByText("Technical details", { selector: "summary" }),
      );
      expect(code).toBeVisible();
    },
  );

  it("fails DS15-OFFLINE-AUTHORITY before any decision or execution fetch", async () => {
    onlineManager.setOnline(false);
    renderFlow();
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "This review action could not be completed. Check the run status before trying again.",
    );
    expect(alert).not.toHaveTextContent("DS15-OFFLINE-AUTHORITY");
    const code = screen.getByText("DS15-OFFLINE-AUTHORITY");
    expect(code).not.toBeVisible();
    await user.click(
      screen.getByText("Technical details", { selector: "summary" }),
    );
    expect(code).toBeVisible();
    expect(mocks.requestDecision).not.toHaveBeenCalled();
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("rejects stale decision replay before recording a human decision", async () => {
    mocks.refetchRoute
      .mockResolvedValueOnce({ data: routeCapture() })
      .mockResolvedValueOnce({
        data: routeCapture(
          runRoute({
            cost_basis: {
              ...runRoute().cost_basis,
              total_amount: 1251,
            },
          }),
        ),
      });
    mocks.clearGate.mockImplementation(() => {
      mocks.useHumanDecisionGate.mockReturnValue({
        clear: mocks.clearGate,
        data: undefined,
        hasSelector: false,
        isError: false,
        isLoading: false,
        revalidate: mocks.revalidateGate,
      });
    });
    renderFlow();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "This review action could not be completed. Check the run status before trying again.",
    );
    expect(alert).not.toHaveTextContent("DS15-STALE-DECISION-REPLAY");
    const code = screen.getByText("DS15-STALE-DECISION-REPLAY");
    expect(code).not.toBeVisible();
    await user.click(
      screen.getByText("Technical details", { selector: "summary" }),
    );
    expect(code).toBeVisible();
    expect(mocks.createDecision).not.toHaveBeenCalled();
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("withholds review when a rejected refetch still carries the old owner route", async () => {
    const route = runRoute();
    const retained = routeCapture(route);
    mocks.refetchRoute.mockResolvedValue({ data: retained, isError: true });
    const { rerender } = renderFlow(route);

    await userEvent
      .setup()
      .click(
        screen.getByRole("button", { name: "Request accountable review" }),
      );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "This review action could not be completed. Check the run status before trying again.",
    );
    expect(alert).not.toHaveTextContent("DS15-STALE-DECISION-REPLAY");
    const detailsCode = screen.getByText("DS15-STALE-DECISION-REPLAY");
    expect(detailsCode).not.toBeVisible();
    await userEvent
      .setup()
      .click(screen.getByText("Technical details", { selector: "summary" }));
    expect(detailsCode).toBeVisible();
    expect(mocks.requestDecision).not.toHaveBeenCalled();
    expect(mocks.execute).not.toHaveBeenCalled();

    mocks.useAcquisitionRoute.mockReturnValue({
      data: retained,
      isError: true,
      refetch: mocks.refetchRoute,
    });
    rerender(flowTree(route));

    expect(screen.getByRole("status")).toHaveTextContent(
      "The current acquisition route could not be verified.",
    );
    expect(screen.queryByTestId("acquisition-route-detail")).toBeNull();

    mocks.useAcquisitionRoute.mockReturnValue({
      data: undefined,
      isPending: true,
      refetch: mocks.refetchRoute,
    });
    rerender(flowTree(route));

    expect(screen.getByRole("status")).toHaveTextContent(
      "Checking the current acquisition route.",
    );
    expect(screen.queryByTestId("acquisition-route-detail")).toBeNull();
  });

  it("drops a late decision even when its exact route returns after a failed read", async () => {
    let completeDecision:
      | ((value: AcquisitionDecisionRequestResponseCurrent) => void)
      | undefined;
    mocks.requestDecision.mockImplementation(
      () =>
        new Promise<AcquisitionDecisionRequestResponseCurrent>((resolve) => {
          completeDecision = resolve;
        }),
    );
    const route = runRoute();
    const captured = routeCapture(route);
    const { rerender } = renderFlow(route);
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await waitFor(() => expect(mocks.requestDecision).toHaveBeenCalledTimes(1));

    mocks.useAcquisitionRoute.mockReturnValue({
      data: captured,
      isError: true,
      refetch: mocks.refetchRoute,
    });
    rerender(flowTree(route));
    expect(
      screen.queryByRole("button", { name: "Request accountable review" }),
    ).not.toBeInTheDocument();
    mocks.useAcquisitionRoute.mockReturnValue({
      data: captured,
      refetch: mocks.refetchRoute,
    });
    rerender(flowTree(route));

    const finishDecision = completeDecision;
    if (!finishDecision)
      throw new Error("Expected an in-flight decision request");
    await act(async () => {
      finishDecision({
        ...requestedDecision(),
        outcome: "decision_available",
        human_decision_request: null,
      });
    });
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("does not misclassify reordered JSON object keys as a stale route", async () => {
    const original = runRoute();
    const reordered: PendingAcquisitionRouteV11 = {
      admitted_observation_delta: original.admitted_observation_delta,
      world_growth: original.world_growth,
      tenant_id: original.tenant_id,
      schema_version: original.schema_version,
      run_id: original.run_id,
      route_status: original.route_status,
      route_projection_hash: original.route_projection_hash,
      route_id: original.route_id,
      replay_pins: {
        terminal_event_id: original.replay_pins.terminal_event_id,
        source_job_id: original.replay_pins.source_job_id,
        design_problem_ref: original.replay_pins.design_problem_ref,
        cost_basis_hash: original.replay_pins.cost_basis_hash,
        compiled_ref: original.replay_pins.compiled_ref,
        compiled_content_hash: original.replay_pins.compiled_content_hash,
      },
      recommended_strategy: original.recommended_strategy,
      qualification_status: original.qualification_status,
      qualification_reason: original.qualification_reason,
      qualification_predicate: original.qualification_predicate,
      planner_report_hash: original.planner_report_hash,
      planner_record_id: original.planner_record_id,
      external_nonclosures: original.external_nonclosures,
      execution_capability: original.execution_capability,
      cost_basis: original.cost_basis,
      cell_id: original.cell_id,
      authority_capability: original.authority_capability,
      authority_badge: original.authority_badge,
    };
    mocks.refetchRoute.mockResolvedValue({ data: routeCapture(reordered) });
    renderFlow(original);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    await user.click(
      await screen.findByRole("button", { name: "Approve through DS9" }),
    );

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
  });

  it("prevents double execution while one approval is in flight", async () => {
    let release:
      | ((value: AcquisitionExecutionResponseCurrent) => void)
      | undefined;
    mocks.execute.mockImplementation(
      () =>
        new Promise<AcquisitionExecutionResponseCurrent>((resolve) => {
          release = resolve;
        }),
    );
    renderFlow();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Request accountable review" }),
    );
    const approve = await screen.findByRole("button", {
      name: "Approve through DS9",
    });
    await Promise.all([user.click(approve), user.click(approve)]);
    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    release?.(acceptedExecution());
  });

  it.each([
    ["missing", {}],
    [
      "default-zero",
      {
        record_content_hash: digest("c"),
        schema_version: "AcquisitionCostBasisRecord@1.0",
        total_amount: 0,
      },
    ],
    [
      "unverified",
      {
        record_content_hash: digest("u"),
        schema_version: "AcquisitionCostBasisRecord@1.0",
        total_amount: 1250,
      },
    ],
  ])("stops a %s cost before review", (_name, costBasis) => {
    renderFlow(runRoute({ cost_basis: costBasis }));

    expect(
      screen.getByRole("button", { name: "Request accountable review" }),
    ).toBeDisabled();
    expect(screen.getByTestId("acquisition-cost-refusal")).toHaveTextContent(
      "not_established",
    );
  });
});
