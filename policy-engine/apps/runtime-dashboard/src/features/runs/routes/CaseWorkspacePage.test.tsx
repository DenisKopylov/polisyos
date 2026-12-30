import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";

import {
  availableRunPaperCaseFixture,
  authorityAbstainingRunPaperPacketFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";
import { parseHumanDecisionPositionSetReadback } from "@/api/hooks/useHumanDecisionPositions";
import { queryKeys } from "@/api/queryKeys";
import type { HumanDecisionMutationRequest } from "@/features/runs/api/useHumanDecisions";
import type {
  AcquisitionRouteListItem,
  MeasurementAcquisitionRouteV13,
} from "@/features/runs/api/acquisitionRouteValidators";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { server } from "@/test/msw/server";
import {
  epochProjection,
  epochStalenessAbsenceFixture,
  withServerSemanticHash,
} from "@/test/fixtures/epochStaleness";
import {
  availableHumanDecisionGate,
  humanDecisionReviewEffectivenessFixture,
  humanDecisionPositionsFixture,
  humanDecisionSourceRef,
  producerMissingHumanDecisionGate,
} from "@/test/fixtures/humanDecision";

const {
  downloadRunPaperPacketMock,
  useAuthzDecisionMock,
  useMaybeAuthzMock,
  useAcquisitionRoutesMock,
  useCaseInspectionMock,
} = vi.hoisted(() => ({
  downloadRunPaperPacketMock: vi.fn(),
  useAuthzDecisionMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useAcquisitionRoutesMock: vi.fn(),
  useCaseInspectionMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/app/authz/AuthzProvider")>()),
  useAuthzDecision: () => useAuthzDecisionMock(),
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));

vi.mock("@/features/runs/api/useCaseInspection", () => ({
  useCaseInspection: (...args: unknown[]) => useCaseInspectionMock(...args),
}));

vi.mock("@/features/runs/api/useAcquisitionRoutes", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/features/runs/api/useAcquisitionRoutes")
  >()),
  useAcquisitionRoutes: (...args: unknown[]) =>
    useAcquisitionRoutesMock(...args),
}));

vi.mock("@/features/runs/components/runPaperExport", () => ({
  downloadRunPaperPacket: (...args: unknown[]) =>
    downloadRunPaperPacketMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/i18n/LocaleProvider")>()),
  useI18n: () => ({ t: (key: string) => key }),
}));

import CaseWorkspacePage from "./CaseWorkspacePage";

function RunSwitcher({
  destination = "/runs/run-2/case",
  label = "Open run two",
}: {
  destination?: string;
  label?: string;
}) {
  const navigate = useNavigate();
  return (
    <button onClick={() => navigate(destination)} type="button">
      {label}
    </button>
  );
}

function testAuthzContext(userId = "reviewer-1") {
  return {
    permissions: new Set([
      "runs.review",
      "runs.human_decisions.create",
      "runs.view",
    ]),
    sessionGeneration: 1,
    status: "ready",
    user: {
      auth_session_revision: `sha256:${"a".repeat(64)}`,
      cell_id: "cell-a",
      principal_type: "user",
      tenant_id: "tenant-fixture",
      user_id: userId,
    },
  };
}

const routeSelectorLabel = "pages.cycleBoard.acquisition.route.chooseRoute";
const requestReviewLabel = "pages.cycleBoard.acquisition.action.requestReview";

function digest(character: string) {
  return `sha256:${character.repeat(64)}`;
}

function acquisitionOffer(character: string): MeasurementAcquisitionRouteV13 {
  const routeId = digest(character);
  const costBasisHash = digest("c");
  return {
    admitted_observation_delta: null,
    authority_badge: "behavioral_fixture_not_production",
    authority_capability: "ready",
    cell_id: "cell-a",
    cost_basis: {
      record_content_hash: costBasisHash,
      schema_version: "AcquisitionCostBasisRecord@1.0",
      total_amount: 1250,
    },
    execution_capability: "ready",
    external_nonclosures: [],
    measurement_action_readiness: "not_applicable",
    measurement_request_reason: "no_measurement_handoff",
    measurement_request_status: "not_applicable",
    planner_record_id: "acquisition-plan-1",
    planner_report_hash: digest("e"),
    qualification_predicate: "not_established",
    qualification_reason: "policy_admission_missing",
    qualification_status: "pending_epoch_activation",
    recommended_strategy: "targeted_primary_data_collection",
    replay_pins: {
      compiled_content_hash: digest("a"),
      compiled_ref: digest("b"),
      cost_basis_hash: costBasisHash,
      design_problem_ref: digest("d"),
      source_job_id: "source-job-1",
      terminal_event_id: "terminal-event-1",
    },
    route_id: routeId,
    route_projection_hash: routeId,
    route_status: "costed_actionable",
    run_id: "run-1",
    schema_version: "AcquisitionRouteProjection@1.3",
    tenant_id: "tenant-fixture",
    world_growth: "not_established",
  };
}

function servedAcquisitionRoutes(
  routes: AcquisitionRouteListItem[],
  runId = "run-1",
) {
  return {
    data: { packet: { routes, run_id: runId } },
    isFetchedAfterMount: true,
  };
}

function mockAcquisitionCase() {
  const packet = runPaperPacketFixture();
  useCaseInspectionMock.mockReturnValue({
    data: { packet, rawPacketBytes: new TextEncoder().encode("{}") },
    isError: false,
    isLoading: false,
  });
  useAuthzDecisionMock.mockReturnValue({
    kind: "verified",
    can: (permission: string) =>
      ["runs.review", "runs.human_decisions.create"].includes(permission),
  });
  server.use(
    http.get("*/api/v1/exports/governed-projections/acquisition-growth", () =>
      HttpResponse.json({}, { status: 404 }),
    ),
  );
}

function renderCase(
  entry = "/runs/run-1/case?paper_projection_hash=pin",
  switchRuns = false,
  switchDestination?: string,
  switchLabel?: string,
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const caseTree = () => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route
            element={
              <>
                {switchRuns ? (
                  <RunSwitcher
                    destination={switchDestination}
                    label={switchLabel}
                  />
                ) : null}
                <CaseWorkspacePage />
              </>
            }
            path="/runs/:runId/case"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const rendered = render(caseTree());
  return {
    ...rendered,
    queryClient,
    rerenderCase: () => rendered.rerender(caseTree()),
  };
}

describe("CaseWorkspacePage", () => {
  beforeEach(() => {
    useAuthzDecisionMock.mockReset();
    useMaybeAuthzMock.mockReset();
    useMaybeAuthzMock.mockReturnValue(testAuthzContext());
    useAcquisitionRoutesMock.mockReset();
    useCaseInspectionMock.mockReset();
    downloadRunPaperPacketMock.mockReset();
    useAuthzDecisionMock.mockReturnValue({
      can: (permission: string) => permission === "runs.review",
      kind: "verified",
    });
    useAcquisitionRoutesMock.mockReturnValue(servedAcquisitionRoutes([]));
    server.use(
      http.get(
        "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
        () => HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
      ),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("reads the exact human-decision position scope without exposing participant text", async () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });
    const selector = {
      case_id: "case.fixture",
      framing_revision_id: `sha256:${"8".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"7".repeat(64)}`,
      framing_frame_id: "frame-private-fixture",
      framing_scope_ref: `sha256:${"6".repeat(64)}`,
    };
    expect(() =>
      parseHumanDecisionPositionSetReadback(
        humanDecisionPositionsFixture(),
        "run-1",
        "tenant-fixture",
        selector,
      ),
    ).not.toThrow();
    let requestedSelector: Record<string, string> | null = null;
    let positionReads = 0;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.get(
        "*/api/v1/runs/:runId/human-decision-positions",
        ({ request }) => {
          positionReads += 1;
          const url = new URL(request.url);
          requestedSelector = Object.fromEntries(url.searchParams.entries());
          return HttpResponse.json(humanDecisionPositionsFixture());
        },
      ),
    );

    renderCase(
      `/runs/run-1/case?${new URLSearchParams({
        source_kind: "agent_action_authority",
        source_ref: humanDecisionSourceRef,
      }).toString()}`,
    );

    const panel = await screen.findByTestId("human-decision-positions");
    await waitFor(() => expect(positionReads).toBe(1));
    expect(requestedSelector).toEqual(selector);
    await within(panel).findByText(
      "pages.runs.report.humanDecision.positions.noAuthority",
    );
    const timeSemantics = within(panel).getByTestId("time-semantics");
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(
      within(timeSemantics).getByTestId("time-semantics-as-of"),
    ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
    expect(within(panel).getAllByRole("definition").at(1)).toHaveTextContent(
      "1",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.report.humanDecision.positions.currentObjections",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.report.humanDecision.positions.expiredObjections",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.report.humanDecision.positions.noSupport",
    );
    expect(panel).not.toHaveTextContent("actor-private-fixture");
    expect(panel).not.toHaveTextContent("record-private-fixture");
    expect(panel).not.toHaveTextContent("unknown-private-fixture");
  });

  it("rejects a readback that includes participant statement text", async () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });
    const selected = humanDecisionPositionsFixture();
    const responseWithText = {
      ...selected,
      positions: selected.positions.map((position) => ({
        ...position,
        statement: "participant-private-statement",
      })),
    };
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.get("*/api/v1/runs/:runId/human-decision-positions", () =>
        HttpResponse.json(responseWithText),
      ),
    );

    renderCase(
      `/runs/run-1/case?${new URLSearchParams({
        source_kind: "agent_action_authority",
        source_ref: humanDecisionSourceRef,
      }).toString()}`,
    );

    const panel = await screen.findByTestId("human-decision-positions");
    await within(panel).findByText(
      "pages.runs.report.humanDecision.positions.unavailable",
    );
    expect(panel).not.toHaveTextContent("participant-private-statement");
  });

  it("rejects aggregate readbacks that include a raw participant identity", async () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });
    const identity = "participant@example.test";
    const selected = humanDecisionPositionsFixture();
    const responseWithIdentity = {
      ...selected,
      positions: selected.positions.map((position) => ({
        ...position,
        actor_ref: identity,
      })),
    };
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.get("*/api/v1/runs/:runId/human-decision-positions", () =>
        HttpResponse.json(responseWithIdentity),
      ),
    );

    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}`,
    );

    const panel = await screen.findByTestId("human-decision-positions");
    await within(panel).findByText(
      "pages.runs.report.humanDecision.positions.unavailable",
    );
    expect(panel).not.toHaveTextContent(identity);
  });

  it("uses only a complete framing selector for the current verified case", async () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });
    let positionReads = 0;
    const incompleteGate = availableHumanDecisionGate();
    incompleteGate.decision_request!.framing_frame_id = null;
    incompleteGate.decision_request!.framing_revision_ref = null;
    incompleteGate.decision_request!.framing_scope_ref = null;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(incompleteGate),
      ),
      http.get("*/api/v1/runs/:runId/human-decision-positions", () => {
        positionReads += 1;
        return HttpResponse.json(humanDecisionPositionsFixture());
      }),
    );

    const incomplete = renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}`,
    );

    const panel = await screen.findByTestId("human-decision-positions");
    expect(
      await within(panel).findByText(
        "pages.runs.report.humanDecision.positions.scopeMissing",
      ),
    ).toBeVisible();
    expect(positionReads).toBe(0);

    incomplete.unmount();
    const wrongCaseGate = availableHumanDecisionGate();
    wrongCaseGate.contestability!.case_id = "case.previous";
    wrongCaseGate.decision_request!.case_id = "case.previous";
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(wrongCaseGate),
      ),
    );
    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}`,
    );
    const reusedPanel = await screen.findByTestId("human-decision-positions");
    expect(
      await within(reusedPanel).findByText(
        "pages.runs.report.humanDecision.positions.scopeMissing",
      ),
    ).toBeVisible();
    expect(positionReads).toBe(0);
  });

  it("shows the same candidate comparison in the authorized case view", async () => {
    const packet = candidateCapacityPacketFixture();
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderCase();

    const candidate = await screen.findByTestId("candidate-capacity");
    expect(candidate).toHaveTextContent(
      "pages.runs.report.paper.capacity.candidateOnly",
    );
    expect(candidate).toHaveTextContent("linden-quay-week");
    expect(within(candidate).getAllByText("36")).toHaveLength(2);
    expect(within(candidate).getByText("34")).toBeVisible();
    expect(candidate).toHaveTextContent(
      "pages.runs.report.paper.capacity.limitCodes.no_completion_forecast",
    );
    expect(candidate).toHaveTextContent(
      "pages.runs.report.paper.capacity.limitCodes.no_causal_effect",
    );
  });

  it("reads the selected historical run with its own replay pins", async () => {
    const current = candidateCapacityPacketFixture();
    const historical = candidateCapacityPacketFixture();
    if (historical.case_record.availability !== "candidate_capacity") {
      throw new Error("Fixture must carry the candidate capacity case arm");
    }
    historical.run.run_id = "run-2";
    historical.stable_address = "/api/v1/runs/run-2/paper";
    historical.case_record.framing_revision_ref.artifact_id = `sha256:${"b".repeat(64)}`;
    historical.case_record.frame_scope_ref = `sha256:${"c".repeat(64)}`;
    historical.case_record.search_ref.artifact_id = `sha256:${"d".repeat(64)}`;
    historical.case_record.selected_program_id = `sha256:${"e".repeat(64)}`;
    historical.case_record.comparison.selected.candidate_id = `sha256:${"e".repeat(64)}`;
    historical.case_record.comparison.selected.do.staffed_hours = 49;
    historical.case_record.comparison.selected.values[1] = [66, 32];
    const historicalSearch =
      "?manifest_artifact_id=old&manifest_schema_version=1&paper_projection_rule_version=old&paper_projection_hash=old";
    useCaseInspectionMock.mockImplementation((runId: string) => {
      const packet = runId === "run-2" ? historical : current;
      return {
        data: {
          packet,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
        },
        isError: false,
        isLoading: false,
      };
    });

    renderCase(
      "/runs/run-1/case?paper_projection_hash=current",
      true,
      `/runs/run-2/case${historicalSearch}`,
    );
    expect(
      within(screen.getByTestId("candidate-capacity")).getByText("51"),
    ).toBeVisible();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Open run two" }));

    const previous = await screen.findByTestId("candidate-capacity");
    expect(within(previous).getByText("49")).toBeVisible();
    expect(within(previous).getByText("32")).toBeVisible();
    expect(within(previous).queryByText("51")).not.toBeInTheDocument();
    expect(previous).toHaveTextContent(
      historical.case_record.framing_revision_ref.artifact_id,
    );
    expect(useCaseInspectionMock).toHaveBeenLastCalledWith(
      "run-2",
      historicalSearch,
    );
  });

  it("withholds a cached candidate when its selected paper cannot be read", () => {
    const packet = candidateCapacityPacketFixture();
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: true,
      isLoading: false,
    });

    renderCase();

    expect(screen.queryByTestId("candidate-capacity")).not.toBeInTheDocument();
    expect(screen.getByText("pages.runs.report.unavailableBody")).toBeVisible();
  });

  it.each([
    { admission: "selected packet", expose: true },
    { admission: "different manifest profile", expose: false },
    { admission: "fixture authority", expose: false },
    { admission: "unsolicited valid coordinate", expose: false },
    { admission: "different run", expose: false },
  ])(
    "binds the Epoch nonreceipt to the $admission",
    async ({ admission, expose }) => {
      const packet = runPaperPacketFixture();
      const output = packet.artifact_links[0];
      const ref = {
        ...output.artifact_ref,
        manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
      };
      output.artifact_ref = ref;
      useCaseInspectionMock.mockReturnValue({
        data: {
          packet,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
        },
        isError: false,
        isLoading: false,
      });
      const absence = epochStalenessAbsenceFixture();
      Object.assign(epochProjection(absence), {
        decision_packet_ref:
          admission === "different manifest profile"
            ? { ...ref, manifest_profile_sha256: `sha256:${"e".repeat(64)}` }
            : ref,
        fixture_only: admission === "fixture authority",
        run_id: admission === "different run" ? "run-2" : "run-1",
        temporal_scope: {
          branch: null,
          scenario_id: null,
          snapshot_id: null,
          tx_at: null,
          valid_at:
            admission === "unsolicited valid coordinate"
              ? "2026-08-29T10:00:00Z"
              : null,
        },
      });
      const requests: string[] = [];
      server.use(
        http.get(
          "*/api/v1/temporal/runs/:runId/epoch-staleness",
          ({ request }) => {
            const url = new URL(request.url);
            requests.push(url.pathname + url.search);
            return HttpResponse.json(withServerSemanticHash(absence));
          },
        ),
      );

      const { queryClient } = renderCase();
      await waitFor(() => {
        const state = queryClient.getQueryCache().find({
          exact: false,
          queryKey: ["runtime", "run", "run-1", "epoch-staleness"],
        })?.state;
        expect(state?.status).toBe(
          admission === "different run" ? "error" : "success",
        );
      });
      expect(requests).toEqual(["/api/v1/temporal/runs/run-1/epoch-staleness"]);
      const boundary = within(
        screen.getByTestId("case-workspace-boundary-time-semantics"),
      );
      await waitFor(() =>
        expect(Boolean(boundary.queryByTestId("epoch-staleness-view"))).toBe(
          expose,
        ),
      );
      const typedReasons =
        boundary.queryByTestId("epoch-staleness-view")?.textContent ?? "";
      expect(typedReasons.includes("policy_admission_missing")).toBe(expose);
      expect(
        typedReasons.includes("epoch_transition_signer_not_established"),
      ).toBe(expose);
      expect(
        boundary.getByTestId("time-semantics-revalidation"),
      ).toHaveTextContent(/Revalidation:\s*not established/u);
      const humanDecision = within(
        screen.getByTestId("case-workspace-time-semantics"),
      );
      expect(
        humanDecision.getByTestId("time-semantics-as-of"),
      ).toHaveTextContent(
        expose ? "Time not established by the owner" : "Time not established",
      );
      expect(humanDecision.getByTestId("time-semantics-as-of")).toHaveAttribute(
        "data-raw-value",
        expose
          ? "owner_time_not_established"
          : "epoch_projection_not_established",
      );
      expect(boundary.getByTestId("time-semantics-valid-at")).toHaveTextContent(
        /Valid at:\s*unknown/iu,
      );
      expect(boundary.getByTestId("time-semantics-tx-at")).toHaveTextContent(
        /Knowledge tx at:\s*unknown/iu,
      );
    },
  );

  it("authorizes before human-decision query and mutation", async () => {
    const sourceRef = humanDecisionSourceRef;
    let reads = 0;
    let writes = 0;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () => {
        reads += 1;
        return HttpResponse.json(producerMissingHumanDecisionGate());
      }),
      http.get(
        "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
        () => HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
      ),
      http.post("*/api/v1/runs/:runId/human-decisions", () => {
        writes += 1;
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    const entry =
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=` +
      `${encodeURIComponent(sourceRef)}&action_kind=data_request`;

    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });
    const unsettled = renderCase(entry);
    expect(
      screen.getByTestId("case-inspection-access-unsettled"),
    ).toBeInTheDocument();
    await Promise.resolve();
    expect({ reads, writes }).toEqual({ reads: 0, writes: 0 });
    unsettled.unmount();

    useAuthzDecisionMock.mockReturnValue({
      kind: "verified",
      can: () => false,
    });
    const denied = renderCase(entry);
    expect(
      screen.getByTestId("case-inspection-access-denied"),
    ).toBeInTheDocument();
    await Promise.resolve();
    expect({ reads, writes }).toEqual({ reads: 0, writes: 0 });
    denied.unmount();

    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });
    useAuthzDecisionMock.mockReturnValue({
      kind: "verified",
      can: (permission: string) => permission === "runs.review",
    });
    renderCase(entry);
    await waitFor(() => expect(reads).toBe(1));
    expect(writes).toBe(0);
  });

  it("clears a selected gate on route denial and rereads it after regrant", async () => {
    const sourceRef = humanDecisionSourceRef;
    const entry = `/runs/run-1/case?${new URLSearchParams({
      source_kind: "agent_action_authority",
      source_ref: sourceRef,
      action_kind: "data_request",
    }).toString()}`;
    const gate = availableHumanDecisionGate();
    const regrantedGate = availableHumanDecisionGate({
      decision_request: {
        ...gate.decision_request!,
        decision_due_at: "2026-08-24T12:21:00Z",
      },
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const route = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route element={<CaseWorkspacePage />} path="/runs/:runId/case" />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture({
          case_record: availableRunPaperCaseFixture(),
        }),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });
    const sameAccountPermissions = new Set([
      "runs.view",
      "runs.review",
      "runs.human_decisions.create",
    ]);
    const sameAccountDecision = {
      can: (permission: string) => sameAccountPermissions.has(permission),
      kind: "verified",
    };
    useAuthzDecisionMock.mockReturnValue(sameAccountDecision);

    let gateReads = 0;
    let positionReads = 0;
    const gateUrls: URL[] = [];
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", ({ request }) => {
        gateReads += 1;
        gateUrls.push(new URL(request.url));
        return HttpResponse.json(gateReads === 1 ? gate : regrantedGate);
      }),
      http.get("*/api/v1/runs/:runId/human-decision-positions", () => {
        positionReads += 1;
        return HttpResponse.json(humanDecisionPositionsFixture());
      }),
    );

    const rendered = render(route());
    const gateQueryKey = ["runtime", "run", "run-1", "human-decision-gate"];
    await screen.findByTestId("human-decision-gate");
    const initialGate = screen.getByTestId("human-decision-gate");
    expect(initialGate).toBeVisible();
    const initialPositions = await screen.findByTestId(
      "human-decision-positions",
    );
    await within(initialPositions).findByText(
      "pages.runs.report.humanDecision.positions.noAuthority",
    );
    await waitFor(() => expect(positionReads).toBe(1));
    const expectDisplayedDecisionDue = (
      gateElement: HTMLElement,
      dueAt: string,
    ) => {
      const ttl = within(gateElement).getByRole("region", {
        name: "pages.runs.report.humanDecision.gate.ttlAria",
      });
      expect(within(ttl).getByText(dueAt, { selector: "dd" })).toBeVisible();
    };
    expectDisplayedDecisionDue(initialGate, "2026-08-24T12:20:00Z");
    expect(gateReads).toBe(1);
    expect(
      queryClient.getQueryCache().findAll({ queryKey: gateQueryKey }),
    ).toHaveLength(1);
    expect(gateUrls[0]?.pathname).toBe(
      "/api/v1/runs/run-1/human-decision-gate",
    );
    expect(gateUrls[0]?.searchParams.get("source_kind")).toBe(
      "agent_action_authority",
    );
    expect(gateUrls[0]?.searchParams.get("source_ref")).toBe(sourceRef);
    expect(gateUrls[0]?.searchParams.get("action_kind")).toBe("data_request");

    sameAccountPermissions.delete("runs.review");
    sameAccountPermissions.delete("runs.human_decisions.create");
    rendered.rerender(route());
    await screen.findByTestId("case-inspection-access-denied");
    expect(screen.queryByTestId("human-decision-gate")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("human-decision-positions"),
    ).not.toBeInTheDocument();
    expect(screen.queryAllByText("pdc://s7/contract")).toHaveLength(0);
    await waitFor(() =>
      expect(
        queryClient.getQueryCache().findAll({ queryKey: gateQueryKey }),
      ).toHaveLength(0),
    );
    await waitFor(() =>
      expect(
        queryClient.getQueryCache().findAll({
          queryKey: ["runtime", "run", "run-1", "human-decision-positions"],
        }),
      ).toHaveLength(0),
    );
    expect(gateReads).toBe(1);
    expect(positionReads).toBe(1);

    sameAccountPermissions.add("runs.review");
    sameAccountPermissions.add("runs.human_decisions.create");
    rendered.rerender(route());
    await waitFor(() => expect(gateReads).toBe(2));
    await screen.findByTestId("human-decision-gate");
    const reloadedPositions = await screen.findByTestId(
      "human-decision-positions",
    );
    await within(reloadedPositions).findByText(
      "pages.runs.report.humanDecision.positions.noAuthority",
    );
    await waitFor(() => expect(positionReads).toBe(2));
    const reloadedGate = screen.getByTestId("human-decision-gate");
    expect(reloadedGate).toBeVisible();
    expectDisplayedDecisionDue(reloadedGate, "2026-08-24T12:21:00Z");
    expect(gateUrls[1]?.pathname).toBe(
      "/api/v1/runs/run-1/human-decision-gate",
    );
    expect(gateUrls[1]?.searchParams.get("source_kind")).toBe(
      "agent_action_authority",
    );
    expect(gateUrls[1]?.searchParams.get("source_ref")).toBe(sourceRef);
    expect(gateUrls[1]?.searchParams.get("action_kind")).toBe("data_request");
    expect(
      queryClient.getQueryCache().findAll({ queryKey: gateQueryKey }),
    ).toHaveLength(1);
    expect(
      queryClient.getQueryCache().findAll({ queryKey: gateQueryKey })[0]?.state
        .data,
    ).toMatchObject({ packet: regrantedGate });
  });

  it("keeps a nonreceipt in recovery-only mode and surfaces pending custody", async () => {
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });
    useAuthzDecisionMock.mockReturnValue({
      kind: "verified",
      can: (permission: string) =>
        ["runs.review", "runs.human_decisions.create"].includes(permission),
    });
    const submissionBodies: unknown[] = [];
    const recoveryBodies: unknown[] = [];
    const exposureHeaders: string[] = [];
    let createCalls = 0;
    let recoveryCalls = 0;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.get(
        "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
        () => HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
      ),
      http.post("*/api/v1/runs/:runId/human-decisions", async ({ request }) => {
        createCalls += 1;
        submissionBodies.push(await request.json());
        exposureHeaders.push(
          request.headers.get("X-PolicyOS-Human-Decision-Exposure") ?? "",
        );
        return new HttpResponse(
          JSON.stringify({
            code: "human_decision_custody_nonreceipt",
            detail: "The durable record receipt was not returned.",
            status: 503,
            title: "Human-decision custody receipt unavailable",
          }),
          {
            headers: { "Content-Type": "application/problem+json" },
            status: 503,
          },
        );
      }),
      http.post(
        "*/api/v1/runs/:runId/human-decisions/recovery",
        async ({ request }) => {
          recoveryCalls += 1;
          recoveryBodies.push(await request.json());
          exposureHeaders.push(
            request.headers.get("X-PolicyOS-Human-Decision-Exposure") ?? "",
          );
          return HttpResponse.json({
            authority_purpose: "historical_human_decision_custody_only",
            binding_rule:
              "policyos.runtime.human_decision_submission_binding.v2",
            binding_sha256: `sha256:${"2".repeat(64)}`,
            cell_id: null,
            operational_authority: false,
            reservation_id: "reservation-pending",
            reservation_version: 1,
            run_id: "run-1",
            schema_version: "policyos.runtime.human_decision_recovery.v1",
            status: "pending",
            tenant_id: "tenant-fixture",
          });
        },
      ),
    );

    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}&action_kind=data_request`,
      true,
    );
    const user = userEvent.setup();
    await user.type(
      await screen.findByLabelText(
        "pages.runs.report.humanDecision.gate.accountability",
      ),
      "I accept accountability.",
    );
    await user.type(
      screen.getByLabelText("pages.runs.report.humanDecision.gate.dissent"),
      "I considered dissenting evidence.",
    );
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    );

    expect(
      await screen.findByTestId("human-decision-submission-status"),
    ).toHaveTextContent(
      "pages.runs.report.humanDecision.submission.recoveryPending",
    );
    expect(
      screen.getByTestId("human-decision-submission-status"),
    ).toHaveTextContent("reservation-pending");
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.report.humanDecision.submission.checkStatus",
      }),
    );

    await waitFor(() => expect(recoveryCalls).toBe(2));
    expect(createCalls).toBe(1);
    expect(recoveryBodies).toHaveLength(2);
    expect(recoveryBodies[0]).toEqual(submissionBodies[0]);
    expect(recoveryBodies[1]).toEqual(submissionBodies[0]);
    expect(exposureHeaders[1]).toBe(exposureHeaders[0]);
    expect(exposureHeaders[2]).toBe(exposureHeaders[0]);

    await user.click(screen.getByRole("button", { name: "Open run two" }));
    await waitFor(() =>
      expect(
        screen.queryByTestId("human-decision-submission-status"),
      ).not.toBeInTheDocument(),
    );
    expect(createCalls).toBe(1);
    expect(recoveryCalls).toBe(2);
  });

  it("drops a late create receipt after the selected run changes", async () => {
    const entry =
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=` +
      `${encodeURIComponent(humanDecisionSourceRef)}&action_kind=data_request`;
    let completeSubmission: ((response: Response) => void) | undefined;
    let createCalls = 0;
    useCaseInspectionMock.mockImplementation((runId: string) => {
      const packet = runPaperPacketFixture();
      packet.run.run_id = runId;
      return {
        data: {
          packet,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
        },
        isError: false,
        isLoading: false,
      };
    });
    useAcquisitionRoutesMock.mockImplementation((runId: string) => ({
      data: { packet: { routes: [], run_id: runId } },
      isLoading: false,
    }));
    useAuthzDecisionMock.mockReturnValue({
      kind: "verified",
      can: (permission: string) =>
        ["runs.review", "runs.human_decisions.create"].includes(permission),
    });
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.post("*/api/v1/runs/:runId/human-decisions", async () => {
        createCalls += 1;
        return await new Promise<Response>((resolve) => {
          completeSubmission = resolve;
        });
      }),
    );

    const rendered = renderCase(entry, true);
    const user = userEvent.setup();
    await user.type(
      await screen.findByLabelText(
        "pages.runs.report.humanDecision.gate.accountability",
      ),
      "I accept accountability.",
    );
    await user.type(
      screen.getByLabelText("pages.runs.report.humanDecision.gate.dissent"),
      "I considered dissenting evidence.",
    );
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    );
    await waitFor(() => expect(createCalls).toBe(1));

    await user.click(screen.getByRole("button", { name: "Open run two" }));
    await screen.findByTestId("case-workspace-document");
    expect(useCaseInspectionMock).toHaveBeenLastCalledWith("run-2", "");

    const finish = completeSubmission;
    if (!finish) {
      throw new Error("The create receipt must still be pending");
    }
    await act(async () => {
      finish(
        HttpResponse.json(
          {
            durable_event_id: "event-late-run-1",
            record: {},
            record_digest: `sha256:${"b".repeat(64)}`,
            record_ref: `sha256:${"b".repeat(64)}`,
            reservation_id: "reservation-late",
            reservation_version: 1,
            run_id: "run-1",
          },
          { status: 201 },
        ),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(screen.queryByTestId("human-decision-submission-status")).toBeNull();
    expect(
      screen.queryByText("pages.runs.report.humanDecision.submission.created"),
    ).toBeNull();
    expect(createCalls).toBe(1);
    rendered.unmount();
  });

  it("keeps an unresolved submission unavailable to a different identity", async () => {
    const entry =
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=` +
      `${encodeURIComponent(humanDecisionSourceRef)}&action_kind=data_request`;
    let completeSubmission: ((response: Response) => void) | undefined;
    let createCalls = 0;
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });
    useAuthzDecisionMock.mockReturnValue({
      kind: "verified",
      can: (permission: string) =>
        ["runs.review", "runs.human_decisions.create"].includes(permission),
    });
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
      http.post("*/api/v1/runs/:runId/human-decisions", async () => {
        createCalls += 1;
        return await new Promise<Response>((resolve) => {
          completeSubmission = resolve;
        });
      }),
    );

    const rendered = renderCase(entry);
    const user = userEvent.setup();
    await user.type(
      await screen.findByLabelText(
        "pages.runs.report.humanDecision.gate.accountability",
      ),
      "I accept accountability.",
    );
    await user.type(
      screen.getByLabelText("pages.runs.report.humanDecision.gate.dissent"),
      "I considered dissenting evidence.",
    );
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    );
    await waitFor(() => expect(createCalls).toBe(1));

    useMaybeAuthzMock.mockReturnValue(testAuthzContext("reviewer-2"));
    rendered.rerender(
      <QueryClientProvider client={rendered.queryClient}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route path="/runs/:runId/case" element={<CaseWorkspacePage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const finish = completeSubmission;
    if (!finish) {
      throw new Error("The create receipt must still be pending");
    }
    await act(async () => {
      finish(
        HttpResponse.json(
          {
            durable_event_id: "event-late-reviewer-1",
            record: {},
            record_digest: `sha256:${"c".repeat(64)}`,
            record_ref: `sha256:${"c".repeat(64)}`,
            reservation_id: "reservation-owner",
            reservation_version: 1,
            run_id: "run-1",
          },
          { status: 201 },
        ),
      );
    });

    expect(
      await screen.findByTestId("human-decision-submission-status"),
    ).toHaveTextContent("recoveryUnavailable");
    expect(
      screen.queryByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: "pages.runs.report.humanDecision.submission.checkStatus",
      }),
    ).toBeNull();
    expect(createCalls).toBe(1);
    rendered.unmount();
  });

  it("keeps one run-bound acquisition route in the same case workspace", async () => {
    mockAcquisitionCase();
    const route = acquisitionOffer("a");
    useAcquisitionRoutesMock.mockReturnValue(servedAcquisitionRoutes([route]));
    server.use(
      http.get("*/api/v1/runs/run-1/acquisition-routes/:routeId", () =>
        HttpResponse.json(route),
      ),
    );

    renderCase();

    expect(screen.getByTestId("case-workspace-document")).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: routeSelectorLabel }),
    ).toHaveValue(route.route_id);
    expect(
      await screen.findByTestId("acquisition-approval-flow"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("human-decision-workspace"),
    ).not.toBeInTheDocument();
  });

  it("keeps authorization stable when the same-run decision selector changes", async () => {
    const sourceRef = humanDecisionSourceRef;
    const selectorSearch =
      "?paper_projection_hash=pin&source_kind=agent_action_authority&source_ref=" +
      encodeURIComponent(sourceRef);
    const entry = "/runs/run-1/case?paper_projection_hash=pin";
    mockAcquisitionCase();
    const route = acquisitionOffer("a");
    useAcquisitionRoutesMock.mockReturnValue(servedAcquisitionRoutes([route]));
    server.use(
      http.get("*/api/v1/runs/run-1/acquisition-routes/:routeId", () =>
        HttpResponse.json(route),
      ),
      http.get("*/api/v1/runs/run-1/human-decision-gate", () =>
        HttpResponse.json(availableHumanDecisionGate()),
      ),
    );

    renderCase(
      entry,
      true,
      "/runs/run-1/case" + selectorSearch,
      "Change decision selector",
    );

    const initialFlow = await screen.findByTestId("acquisition-approval-flow");
    const scopeKey = useAcquisitionRoutesMock.mock.lastCall?.[2];
    expect(scopeKey).toEqual(expect.any(String));
    expect(
      within(initialFlow).getByRole("button", { name: requestReviewLabel }),
    ).toBeEnabled();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Change decision selector" }));

    await waitFor(() =>
      expect(useCaseInspectionMock).toHaveBeenLastCalledWith(
        "run-1",
        selectorSearch,
      ),
    );
    const selectedFlow = screen.getByTestId("acquisition-approval-flow");
    expect(selectedFlow).toBe(initialFlow);
    expect(
      await within(selectedFlow).findByTestId("human-decision-gate"),
    ).toBeVisible();
    expect(useAcquisitionRoutesMock).toHaveBeenLastCalledWith(
      "run-1",
      undefined,
      scopeKey,
    );
  });

  it("requests and executes only the exact second offer after the list is reordered", async () => {
    mockAcquisitionCase();
    const first = acquisitionOffer("a");
    const second = acquisitionOffer("b");
    const decisions = vi.fn();
    const executions = vi.fn();
    let inFlight = false;
    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([first, second]),
    );
    server.use(
      http.get(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId",
        ({ params }) => {
          if (inFlight && params.routeId === second.route_id) {
            return HttpResponse.json(
              { detail: "acquisition_action_outcome_not_terminal" },
              { status: 409 },
            );
          }
          return HttpResponse.json(
            params.routeId === second.route_id ? second : first,
          );
        },
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/decision-request",
        async ({ params, request }) => {
          decisions(params.routeId, await request.json());
          return HttpResponse.json({
            authority_decision_ref: humanDecisionSourceRef,
            human_decision_request: null,
            outcome: "decision_available",
            route_id: params.routeId,
            run_id: "run-1",
            world_growth: "not_established",
          });
        },
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/execute",
        async ({ params, request }) => {
          executions(params.routeId, await request.json());
          inFlight = true;
          return HttpResponse.json(
            {
              authority_decision_ref: digest("9"),
              job_id:
                "acquisition-938faf3708ab03ada45cc1ce44676ff8e9453fe1d77588ffa99d82d20763d9b0",
              receipt_phase: "requested",
              route_id: params.routeId,
              run_id: "run-1",
              status: "accepted",
              world_growth: "not_established",
            },
            { status: 202 },
          );
        },
      ),
      http.get(
        "*/api/v1/control/jobs/acquisition-938faf3708ab03ada45cc1ce44676ff8e9453fe1d77588ffa99d82d20763d9b0",
        () => HttpResponse.json({}, { status: 404 }),
      ),
    );
    const { queryClient, rerenderCase } = renderCase();
    const user = userEvent.setup();
    const selector = screen.getByRole("combobox", { name: routeSelectorLabel });
    expect(selector).toHaveValue("");
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();
    await user.selectOptions(selector, second.route_id);
    const requestReview = await screen.findByRole("button", {
      name: requestReviewLabel,
    });

    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([second, first]),
    );
    rerenderCase();
    expect(selector).toHaveValue(second.route_id);
    expect(selector).toHaveFocus();
    expect(screen.getByRole("button", { name: requestReviewLabel })).toBe(
      requestReview,
    );
    expect(decisions).not.toHaveBeenCalled();
    expect(executions).not.toHaveBeenCalled();

    await user.click(requestReview);
    await waitFor(() => expect(executions).toHaveBeenCalledTimes(1));
    const exactRequest = expect.objectContaining({
      idempotency_key: second.route_projection_hash,
      planner_report_hash: second.planner_report_hash,
      replay_pins: second.replay_pins,
      route_projection_hash: second.route_projection_hash,
    });
    expect(decisions).toHaveBeenCalledExactlyOnceWith(
      second.route_id,
      exactRequest,
    );
    expect(executions).toHaveBeenCalledExactlyOnceWith(
      second.route_id,
      exactRequest,
    );
    await waitFor(() =>
      expect(
        screen.getByTestId("acquisition-execution-timeline"),
      ).toHaveTextContent(
        "acquisition-938faf3708ab03ada45cc1ce44676ff8e9453fe1d77588ffa99d82d20763d9b0",
      ),
    );

    await act(() =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.runAcquisitionRoute("run-1", second.route_id),
      }),
    );
    expect(
      await screen.findByTestId("acquisition-accepted-receipt"),
    ).toHaveTextContent(
      "acquisition-938faf3708ab03ada45cc1ce44676ff8e9453fe1d77588ffa99d82d20763d9b0",
    );
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();

    useAcquisitionRoutesMock.mockReturnValue({
      ...servedAcquisitionRoutes([second, first]),
      isError: true,
    });
    rerenderCase();
    expect(
      screen.getByTestId("acquisition-accepted-receipt"),
    ).toHaveTextContent(
      "acquisition-938faf3708ab03ada45cc1ce44676ff8e9453fe1d77588ffa99d82d20763d9b0",
    );
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();
    expect(executions).toHaveBeenCalledTimes(1);
  });

  it("keeps the first route selected until its pending execution receipt arrives", async () => {
    mockAcquisitionCase();
    const first = acquisitionOffer("a");
    const second = acquisitionOffer("b");
    const decisions = vi.fn();
    const executions = vi.fn();
    let respondToExecution: ((response: Response) => void) | undefined;
    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([first, second]),
    );
    server.use(
      http.get(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId",
        ({ params }) =>
          HttpResponse.json(params.routeId === first.route_id ? first : second),
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/decision-request",
        ({ params }) => {
          decisions(params.routeId);
          return HttpResponse.json({
            authority_decision_ref: humanDecisionSourceRef,
            human_decision_request: null,
            outcome: "decision_available",
            route_id: params.routeId,
            run_id: "run-1",
            world_growth: "not_established",
          });
        },
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/execute",
        async ({ params, request }) => {
          executions(params.routeId, await request.json());
          return await new Promise<Response>((resolve) => {
            respondToExecution = resolve;
          });
        },
      ),
      http.get(
        "*/api/v1/control/jobs/acquisition-9e6650b4a6642c6d632121e7fbd5703b97c5724266eef50f0eb6ce5f982a3164",
        () => HttpResponse.json({}, { status: 404 }),
      ),
    );
    renderCase();
    const user = userEvent.setup();
    const selector = screen.getByRole("combobox", { name: routeSelectorLabel });
    const selectorTime = screen.getByTestId(
      "case-acquisition-selector-time-semantics",
    );
    expect(within(selectorTime).getByTestId("time-semantics")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );

    await user.selectOptions(selector, first.route_id);
    await user.click(
      await screen.findByRole("button", { name: requestReviewLabel }),
    );
    await waitFor(() => expect(executions).toHaveBeenCalledTimes(1));
    expect(selector).toBeDisabled();

    fireEvent.change(selector, { target: { value: second.route_id } });
    expect(selector).toHaveValue(first.route_id);

    const settleExecution = respondToExecution;
    if (!settleExecution) throw new Error("Expected an in-flight execution");
    settleExecution(
      HttpResponse.json(
        {
          authority_decision_ref: humanDecisionSourceRef,
          job_id:
            "acquisition-9e6650b4a6642c6d632121e7fbd5703b97c5724266eef50f0eb6ce5f982a3164",
          receipt_phase: "requested",
          route_id: first.route_id,
          run_id: "run-1",
          status: "accepted",
          world_growth: "not_established",
        },
        { status: 202 },
      ),
    );

    await waitFor(() =>
      expect(
        screen.getByTestId("acquisition-execution-timeline"),
      ).toHaveTextContent(
        "acquisition-9e6650b4a6642c6d632121e7fbd5703b97c5724266eef50f0eb6ce5f982a3164",
      ),
    );
    expect(selector).toHaveValue(first.route_id);
    expect(selector).toBeEnabled();
    await user.selectOptions(selector, second.route_id);
    expect(selector).toHaveValue(second.route_id);
    expect(decisions).toHaveBeenCalledExactlyOnceWith(first.route_id);
    expect(executions).toHaveBeenCalledExactlyOnceWith(
      first.route_id,
      expect.objectContaining({
        route_projection_hash: first.route_projection_hash,
      }),
    );
  });

  it("shows both Native limitations read-only beside an ordinary refusal", async () => {
    mockAcquisitionCase();
    const ordinary = {
      ...acquisitionOffer("a"),
      authority_capability: "producer_missing",
    } as const;
    const ref = <Kind extends string>(kind: Kind) => ({
      artifact_id: digest("f"),
      kind,
      manifest_profile_sha256: digest("e"),
      media_type: "application/json" as const,
    });
    const common = {
      cell_id: ordinary.cell_id,
      planner_record_id: ordinary.planner_record_id,
      requirement_gap_id: "missing-input",
      run_id: ordinary.run_id,
      tenant_id: ordinary.tenant_id,
    };
    const leaf = {
      ...common,
      derivation_bundle_ref: ref("runtime.quality.n7_derivation_bundle"),
      reason_codes: ["native_leaf_supplier_not_established"],
      route_id: digest("b"),
      route_status: "inputs_pending",
      schema_version: "NativeDerivationLeafRouteProjection@1.0",
      source_node_id: "leaf-1",
    } satisfies AcquisitionRouteListItem;
    const target = {
      ...common,
      action_authority: "not_established",
      configured_port_source_ref: ref(
        "runtime.quality.n7_configured_candidate_port_source",
      ),
      model_goal_status: "inputs_pending",
      model_input_obligation_ref: ref("runtime.quality.model_input_obligation"),
      obligation_set_ref: ref("runtime.quality.model_input_obligation_set"),
      planner_report_ref: ref("runtime.acquisition_planner_report"),
      publication_authority: false,
      reason_codes: ["native_derivation_plan_not_selected"],
      route_id: digest("c"),
      schema_version: "NativeModelInputTargetProjection@1.0",
      source_currentness: "not_established",
    } satisfies AcquisitionRouteListItem;
    const readDetail = vi.fn();
    const acquire = vi.fn();
    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([leaf, ordinary, target]),
    );
    server.use(
      http.get(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId",
        ({ params }) => {
          readDetail(params.routeId);
          return HttpResponse.json(ordinary);
        },
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/:action",
        () => {
          acquire();
          return HttpResponse.json({}, { status: 400 });
        },
      ),
    );
    renderCase();
    const user = userEvent.setup();
    const selector = screen.getByRole("combobox", { name: routeSelectorLabel });
    for (const [item, reason] of [
      [leaf, "native_leaf_supplier_not_established"],
      [target, "native_derivation_plan_not_selected"],
    ] as const) {
      await user.selectOptions(selector, item.route_id);
      expect(screen.getByText(reason)).toBeVisible();
      expect(
        screen.queryByRole("button", { name: requestReviewLabel }),
      ).not.toBeInTheDocument();
    }
    expect(readDetail).not.toHaveBeenCalled();

    await user.selectOptions(selector, ordinary.route_id);
    const detail = await screen.findByTestId("acquisition-route-detail");
    expect(detail).toHaveAttribute("data-action-eligible", "false");
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();
    expect(readDetail).toHaveBeenCalledExactlyOnceWith(ordinary.route_id);
    expect(acquire).not.toHaveBeenCalled();
  });

  it.each(["removed", "replaced", "unavailable"])(
    "discards a draft when the selected route is %s",
    async (change) => {
      mockAcquisitionCase();
      const first = acquisitionOffer("a");
      const second = acquisitionOffer("b");
      const decisions = vi.fn();
      const mutations = vi.fn();
      let secondDetail = second;
      useAcquisitionRoutesMock.mockReturnValue(
        servedAcquisitionRoutes([first, second]),
      );
      server.use(
        http.get(
          "*/api/v1/runs/run-1/acquisition-routes/:routeId",
          ({ params }) =>
            HttpResponse.json(
              params.routeId === second.route_id ? secondDetail : first,
            ),
        ),
        http.post(
          "*/api/v1/runs/run-1/acquisition-routes/:routeId/decision-request",
          ({ params }) => {
            decisions(params.routeId);
            return HttpResponse.json({
              authority_decision_ref: humanDecisionSourceRef,
              human_decision_request: { required_role: "data_steward" },
              outcome: "decision_required",
              route_id: params.routeId,
              run_id: "run-1",
              world_growth: "not_established",
            });
          },
        ),
        http.get("*/api/v1/runs/run-1/human-decision-gate", () =>
          HttpResponse.json(availableHumanDecisionGate()),
        ),
        http.post("*/api/v1/runs/run-1/human-decisions", () => {
          mutations("decision");
          return HttpResponse.json({}, { status: 400 });
        }),
        http.post(
          "*/api/v1/runs/run-1/acquisition-routes/:routeId/execute",
          () => {
            mutations("execute");
            return HttpResponse.json({}, { status: 400 });
          },
        ),
      );
      const { rerenderCase } = renderCase();
      const user = userEvent.setup();
      const selector = screen.getByRole("combobox", {
        name: routeSelectorLabel,
      });
      await user.selectOptions(selector, second.route_id);
      await user.click(
        await screen.findByRole("button", { name: requestReviewLabel }),
      );
      await user.type(
        await screen.findByLabelText(
          "pages.runs.report.humanDecision.gate.accountability",
        ),
        "I reviewed the second offer.",
      );

      const listUnavailable = change === "unavailable";
      const unchangedList = servedAcquisitionRoutes([first, second]);
      secondDetail =
        change === "replaced"
          ? { ...second, route_projection_hash: digest("d") }
          : second;
      useAcquisitionRoutesMock.mockReturnValue(
        listUnavailable
          ? { ...unchangedList, isError: true }
          : servedAcquisitionRoutes(
              change === "removed" ? [first] : [first, secondDetail],
            ),
      );
      rerenderCase();
      const statusKey = listUnavailable
        ? "routeListUnavailable"
        : "selectionChanged";
      expect(
        screen.getByText(`pages.cycleBoard.acquisition.route.${statusKey}`),
      ).toBeVisible();
      expect(
        screen.queryByTestId("human-decision-gate"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: requestReviewLabel }),
      ).not.toBeInTheDocument();

      if (listUnavailable) {
        useAcquisitionRoutesMock.mockReturnValue(unchangedList);
        rerenderCase();
      }
      expect(
        screen.getByRole("combobox", { name: routeSelectorLabel }),
      ).toHaveValue(listUnavailable ? second.route_id : "");
      await waitFor(() => {
        const review = screen.queryByRole("button", {
          name: requestReviewLabel,
        });
        expect(review instanceof HTMLButtonElement && !review.disabled).toBe(
          listUnavailable,
        );
      });
      expect(
        screen.queryByTestId("human-decision-gate"),
      ).not.toBeInTheDocument();

      await user.selectOptions(
        screen.getByRole("combobox", { name: routeSelectorLabel }),
        first.route_id,
      );
      expect(
        await screen.findByRole("button", { name: requestReviewLabel }),
      ).toBeEnabled();
      expect(
        screen.queryByTestId("human-decision-gate"),
      ).not.toBeInTheDocument();
      expect(decisions).toHaveBeenCalledExactlyOnceWith(second.route_id);
      expect(mutations).not.toHaveBeenCalled();
    },
  );

  it("checks the original receipt after its offer is removed and another is selected", async () => {
    mockAcquisitionCase();
    const original = acquisitionOffer("a");
    const other = acquisitionOffer("b");
    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([original]),
    );

    const gate = availableHumanDecisionGate();
    if (
      gate.continuation?.source_kind !== "agent_action_authority" ||
      !gate.submission ||
      !gate.mandate
    ) {
      throw new Error("Expected an accountable review fixture");
    }
    const actionKind = "runtime.evidence.acquisition.execute";
    const selector = { ...gate.continuation, action_kind: actionKind };
    const submissionRequests: { body: string; exposure: string | null }[] = [];
    const recoveryRequests: typeof submissionRequests = [];
    const decisions = vi.fn();
    const executions = vi.fn();
    const selectedRecords = vi.fn();
    const recoveryBinding = {
      authority_purpose: "historical_human_decision_custody_only",
      binding_rule: "policyos.runtime.human_decision_submission_binding.v2",
      binding_sha256: digest("2"),
      cell_id: "cell-a",
      operational_authority: false,
      reservation_id: "reservation-original",
      reservation_version: 1,
      run_id: "run-1",
      schema_version: "policyos.runtime.human_decision_recovery.v1",
      tenant_id: "tenant-fixture",
    };
    const recordRef = {
      artifact_id: digest("9"),
      kind: "runtime_quality.agent_action_human_decision",
      manifest_profile_sha256: digest("7"),
      media_type: "application/json",
    };

    server.use(
      http.get(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId",
        ({ params }) =>
          HttpResponse.json(
            params.routeId === original.route_id ? original : other,
          ),
      ),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/decision-request",
        ({ params }) => {
          decisions(params.routeId);
          return HttpResponse.json({
            authority_decision_ref: humanDecisionSourceRef,
            human_decision_request: { required_role: "data_steward" },
            outcome: "decision_required",
            route_id: params.routeId,
            run_id: "run-1",
            world_growth: "not_established",
          });
        },
      ),
      http.get("*/api/v1/runs/run-1/human-decision-gate", () =>
        HttpResponse.json({
          ...gate,
          continuation: selector,
          mandate: { ...gate.mandate, action_kind: actionKind },
          submission: { ...gate.submission, selector },
        }),
      ),
      http.post("*/api/v1/runs/run-1/human-decisions", async ({ request }) => {
        submissionRequests.push({
          body: await request.text(),
          exposure: request.headers.get("X-PolicyOS-Human-Decision-Exposure"),
        });
        return HttpResponse.error();
      }),
      http.post(
        "*/api/v1/runs/run-1/human-decisions/recovery",
        async ({ request }) => {
          recoveryRequests.push({
            body: await request.text(),
            exposure: request.headers.get("X-PolicyOS-Human-Decision-Exposure"),
          });
          return recoveryRequests.length === 1
            ? HttpResponse.json({ ...recoveryBinding, status: "pending" })
            : HttpResponse.json({
                ...recoveryBinding,
                durable_event_id: "event-original",
                record_digest: recordRef.artifact_id,
                record_ref: recordRef,
                record_valid_until: "2030-01-01T00:00:00Z",
                reservation_state: "committed",
                status: "committed",
              });
        },
      ),
      http.get("*/api/v1/runs/run-1/human-decisions", ({ request }) => {
        const query = new URL(request.url).searchParams;
        selectedRecords(
          query.get("record_ref"),
          query.get("manifest_profile_sha256"),
        );
        const submission = submissionRequests[0];
        if (!submission) throw new Error("Expected the original submission");
        const body = JSON.parse(
          submission.body,
        ) as HumanDecisionMutationRequest;
        return HttpResponse.json({
          ...body,
          actor_ref: "actor-fixture",
          binding_sha256: recoveryBinding.binding_sha256,
          decision_action_exercised: body.action,
          exposure_session_digest: submission.exposure,
          exposure_session_ref: submission.exposure,
          human_decision_request_ref: body.decision_request_ref,
          presentation_contract_digest: body.presentation_contract_ref,
          principal_binding_digest: body.principal_binding_ref,
          reservation_id: recoveryBinding.reservation_id,
          reservation_version: recoveryBinding.reservation_version,
          reviewer_separation_digest: body.reviewer_separation_ref,
          run_id: "run-1",
          source_digest: body.source_ref,
          tenant_id: recoveryBinding.tenant_id,
        });
      }),
      http.post(
        "*/api/v1/runs/run-1/acquisition-routes/:routeId/execute",
        () => {
          executions();
          return HttpResponse.json({}, { status: 400 });
        },
      ),
    );

    const { rerenderCase } = renderCase();
    const user = userEvent.setup();
    const checkLabel = "pages.runs.report.humanDecision.submission.checkStatus";
    await user.click(
      await screen.findByRole("button", { name: requestReviewLabel }),
    );
    await user.type(
      await screen.findByLabelText(
        "pages.runs.report.humanDecision.gate.accountability",
      ),
      "I accept accountability.",
    );
    await user.type(
      screen.getByLabelText("pages.runs.report.humanDecision.gate.dissent"),
      "I considered dissenting evidence.",
    );
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: checkLabel })).toBeEnabled(),
    );
    expect(recoveryRequests).toEqual(submissionRequests);

    useAcquisitionRoutesMock.mockReturnValue(servedAcquisitionRoutes([other]));
    rerenderCase();
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: checkLabel })).toBeEnabled();

    await user.selectOptions(
      screen.getByRole("combobox", { name: routeSelectorLabel }),
      other.route_id,
    );
    const otherReview = await screen.findByRole("button", {
      name: requestReviewLabel,
    });
    expect(otherReview).toBeDisabled();
    expect(recoveryRequests).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: checkLabel }));

    await waitFor(() =>
      expect(
        screen.getByTestId("human-decision-submission-status"),
      ).toHaveTextContent(
        "pages.runs.report.humanDecision.submission.recoveredCommitted",
      ),
    );
    expect(otherReview).toBeEnabled();
    expect(submissionRequests).toHaveLength(1);
    expect(recoveryRequests).toEqual([
      submissionRequests[0],
      submissionRequests[0],
    ]);
    expect(selectedRecords).toHaveBeenCalledExactlyOnceWith(
      recordRef.artifact_id,
      recordRef.manifest_profile_sha256,
    );
    expect(decisions).toHaveBeenCalledExactlyOnceWith(original.route_id);
    expect(executions).not.toHaveBeenCalled();
  });

  it("withholds old and foreign offers when the reviewer changes", async () => {
    mockAcquisitionCase();
    const route = acquisitionOffer("a");
    const capture = servedAcquisitionRoutes([route]);
    const readDetail = vi.fn();
    useAcquisitionRoutesMock.mockReturnValue(capture);
    server.use(
      http.get("*/api/v1/runs/run-1/acquisition-routes/:routeId", () => {
        readDetail();
        return HttpResponse.json(route);
      }),
    );
    const { rerenderCase } = renderCase();
    expect(
      await screen.findByRole("button", { name: requestReviewLabel }),
    ).toBeEnabled();
    const originalScope = useAcquisitionRoutesMock.mock.lastCall?.[2];

    useMaybeAuthzMock.mockReturnValue(testAuthzContext("reviewer-2"));
    useAcquisitionRoutesMock.mockReturnValue({
      ...capture,
      isFetchedAfterMount: false,
      isFetching: true,
    });
    rerenderCase();
    expect(useAcquisitionRoutesMock).toHaveBeenLastCalledWith(
      "run-1",
      undefined,
      expect.any(String),
    );
    expect(useAcquisitionRoutesMock.mock.lastCall?.[2]).not.toBe(originalScope);
    expect(
      screen.getByText("pages.cycleBoard.acquisition.route.routeListChecking"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();

    useAcquisitionRoutesMock.mockReturnValue(
      servedAcquisitionRoutes([route], "run-2"),
    );
    rerenderCase();
    expect(
      screen.getByText(
        "pages.cycleBoard.acquisition.route.routeListUnavailable",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: requestReviewLabel }),
    ).not.toBeInTheDocument();
    expect(readDetail).toHaveBeenCalledTimes(1);
  });

  it("opens an orphaned acquisition review link without offering a decision", async () => {
    mockAcquisitionCase();
    const gate = availableHumanDecisionGate();
    if (
      gate.continuation?.source_kind !== "agent_action_authority" ||
      !gate.submission ||
      !gate.mandate
    ) {
      throw new Error("Expected an accountable review fixture");
    }
    const actionKind = "runtime.evidence.acquisition.execute";
    const selector = { ...gate.continuation, action_kind: actionKind };
    server.use(
      http.get("*/api/v1/runs/run-1/human-decision-gate", () =>
        HttpResponse.json({
          ...gate,
          continuation: selector,
          mandate: { ...gate.mandate, action_kind: actionKind },
          submission: { ...gate.submission, selector },
        }),
      ),
    );

    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}`,
    );
    const review = await screen.findByTestId("human-decision-gate");
    expect(review).toHaveTextContent(actionKind);
    expect(
      within(review).queryByRole("button", {
        name: "pages.runs.report.humanDecision.gate.action.approve",
      }),
    ).not.toBeInTheDocument();
  });

  it("keeps same-blob run-paper profiles separately identifiable in the case surface", () => {
    const packet = runPaperPacketFixture();
    const original = packet.artifact_links[0];
    if (!original) {
      throw new Error("Fixture must carry a run-paper artifact link");
    }
    const firstProfile = `sha256:${"a".repeat(64)}`;
    const secondProfile = `sha256:${"b".repeat(64)}`;
    packet.artifact_links = [firstProfile, secondProfile].map((profile) => ({
      artifact_ref: {
        ...original.artifact_ref,
        manifest_profile_sha256: profile,
      },
      href: `/api/v1/artifacts/${original.artifact_ref.artifact_id}?${new URLSearchParams(
        { manifest_profile_sha256: profile },
      ).toString()}`,
      relation: "run_output" as const,
    }));
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderCase();

    const firstLink = packet.artifact_links[0];
    const secondLink = packet.artifact_links[1];
    if (!firstLink || !secondLink) {
      throw new Error("Fixture must carry both selected profile links");
    }
    const firstKey = evidenceArtifactRefKey(firstLink.artifact_ref);
    const secondKey = evidenceArtifactRefKey(secondLink.artifact_ref);
    const expectedProfileByRefKey = new Map([
      [firstKey, firstProfile],
      [secondKey, secondProfile],
    ]);
    const expectedLinkByRefKey = new Map([
      [firstKey, firstLink],
      [secondKey, secondLink],
    ]);
    const artifactRows = within(
      screen.getByTestId("case-workspace-document"),
    ).getAllByRole("listitem");
    const renderedProfileRefKeys = artifactRows.flatMap((row) =>
      within(row)
        .queryAllByRole("link")
        .map((link) => link.getAttribute("data-run-paper-artifact-ref-key"))
        .filter((refKey): refKey is string => refKey !== null),
    );
    expect([...renderedProfileRefKeys].sort()).toEqual(
      [firstKey, secondKey].sort(),
    );

    for (const [refKey, expectedProfile] of expectedProfileByRefKey) {
      const expectedLink = expectedLinkByRefKey.get(refKey);
      if (!expectedLink) {
        throw new Error(
          "Fixture must bind each profile key to its source link",
        );
      }
      const matchingRows = artifactRows.flatMap((row) =>
        within(row)
          .queryAllByRole("link")
          .filter(
            (link) =>
              link.getAttribute("data-run-paper-artifact-ref-key") === refKey,
          )
          .map((link) => ({ link, row })),
      );
      expect(matchingRows).toHaveLength(1);
      const selectedRow = matchingRows[0];
      if (!selectedRow) {
        throw new Error("Each selected profile key must resolve to one row");
      }
      const rowProfileLinks = within(selectedRow.row)
        .queryAllByRole("link")
        .filter((link) => link.hasAttribute("data-run-paper-artifact-ref-key"));
      expect(rowProfileLinks).toHaveLength(1);
      expect(rowProfileLinks[0]).toBe(selectedRow.link);
      expect(selectedRow.link).toHaveAttribute("href", expectedLink.href);
      expect(
        within(selectedRow.row).getAllByText(new RegExp(expectedProfile, "u")),
      ).toHaveLength(1);
    }
  });

  it("MACHINE export bytes equal the one human-decision response bytes", async () => {
    const sourceRef = humanDecisionSourceRef;
    const packet = producerMissingHumanDecisionGate();
    const wire = ` ${JSON.stringify(packet)}\n`;
    let reads = 0;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () => {
        reads += 1;
        return new HttpResponse(wire, {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
      http.get(
        "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
        () => HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
      ),
    );
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode('{"paper":"different"}'),
      },
      isError: false,
      isLoading: false,
    });
    let blob: Blob | null = null;
    vi.spyOn(URL, "createObjectURL").mockImplementation((value) => {
      blob = value as Blob;
      return "blob:human-decision";
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );

    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(sourceRef)}&action_kind=data_request`,
    );
    const user = userEvent.setup();
    await user.click(
      await screen.findByTestId("human-decision-machine-export"),
    );

    expect(reads).toBe(1);
    expect(downloadRunPaperPacketMock).not.toHaveBeenCalled();
    expect(blob).not.toBeNull();
    const bytes = await new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(reader.error ?? new Error("Failed to read decision Blob"));
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.readAsArrayBuffer(blob!);
    });
    expect(Array.from(new Uint8Array(bytes))).toEqual(
      Array.from(new TextEncoder().encode(wire)),
    );
  });

  it("downloads verified evidence bytes before revalidating the action gate", async () => {
    const digest =
      "sha256:2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824";
    const opened = availableHumanDecisionGate();
    opened.decision_request!.five_rights_binding.required_information_refs = [
      digest,
    ];
    opened.exposure.required_artifact_digests = [
      opened.continuation!.basis_digest,
      digest,
    ];
    opened.exposure.completed_artifact_digests = [
      opened.continuation!.basis_digest,
      digest,
    ];
    const blocked = structuredClone(opened);
    blocked.exposure.completed_artifact_digests = [
      blocked.continuation!.basis_digest,
    ];
    blocked.status = "blocked";
    blocked.reasons = [
      {
        code: "DS9-EVIDENCE-EXPOSURE-INCOMPLETE",
        message: "Evidence must be opened.",
        status: "blocked",
      },
    ];
    blocked.reason_codes = ["DS9-EVIDENCE-EXPOSURE-INCOMPLETE"];
    blocked.submission = null;
    const events: string[] = [];
    let gateReads = 0;
    server.use(
      http.get("*/api/v1/runs/:runId/human-decision-gate", () => {
        gateReads += 1;
        if (gateReads > 1) events.push("revalidate");
        return HttpResponse.json(gateReads === 1 ? blocked : opened);
      }),
      http.get(
        "*/api/v1/runs/:runId/human-decision-evidence/:digest/content",
        () => {
          events.push("evidence");
          return new HttpResponse("hello", {
            headers: {
              "Cache-Control": "no-store",
              "Content-Encoding": "identity",
              "Content-Type": "text/plain",
              ETag: `"${digest}"`,
              "X-Content-Type-Options": "nosniff",
              "X-PolicyOS-Exposure-Session":
                opened.exposure.exposure_session_ref!,
            },
          });
        },
      ),
      http.get(
        "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
        () => HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
      ),
    );
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });
    let evidenceBlob: Blob | null = null;
    vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      evidenceBlob = blob as Blob;
      events.push("download");
      return "blob:evidence";
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );

    renderCase(
      `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(humanDecisionSourceRef)}&action_kind=data_request`,
    );
    await userEvent
      .setup()
      .click(await screen.findByRole("button", { name: /openEvidence/i }));

    await waitFor(() => expect(gateReads).toBe(2));
    expect(events).toEqual(["evidence", "download", "revalidate"]);
    expect(evidenceBlob).not.toBeNull();
    const bytes = await new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(reader.error ?? new Error("evidence blob read failed"));
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.readAsArrayBuffer(evidenceBlob!);
    });
    expect(new TextDecoder().decode(bytes)).toBe("hello");
  });

  it("authorizes before query", () => {
    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });
    const { rerender, queryClient } = renderCase();
    expect(
      screen.getByTestId("case-inspection-access-unsettled"),
    ).toBeInTheDocument();
    expect(useCaseInspectionMock).not.toHaveBeenCalled();

    useAuthzDecisionMock.mockReturnValue({
      can: () => false,
      kind: "verified",
    });
    rerender(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/runs/run-1/case"]}>
          <Routes>
            <Route path="/runs/:runId/case" element={<CaseWorkspacePage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(
      screen.getByTestId("case-inspection-access-denied"),
    ).toBeInTheDocument();
    expect(useCaseInspectionMock).not.toHaveBeenCalled();
  });

  it("renders the typed unavailable refusal and exports the captured bytes", async () => {
    const user = userEvent.setup();
    const packet = runPaperPacketFixture();
    const rawPacketBytes = new TextEncoder().encode(
      ` ${JSON.stringify(packet)}\n`,
    );
    useCaseInspectionMock.mockReturnValue({
      data: { packet, rawPacketBytes },
      isError: false,
      isLoading: false,
    });

    renderCase();

    const refusal = screen.getByTestId("case-inspection-unavailable");
    expect(refusal).toHaveTextContent("artifact_missing");
    expect(refusal).toHaveTextContent("producer_missing");
    expect(refusal).toHaveTextContent("case-record-not-run-bound");
    expect(refusal).toHaveTextContent("team-runtime");
    if (packet.case_record.availability !== "artifact_missing") {
      throw new Error("Fixture must carry the typed-unavailable case arm");
    }
    for (const deniedUse of packet.case_record.may_not_use_for) {
      expect(refusal).toHaveTextContent(deniedUse);
    }
    expect(refusal).not.toHaveTextContent(/loading|ready|false/iu);
    expect(screen.getByTestId("case-stage-trace")).toHaveAttribute(
      "id",
      "stage-trace",
    );
    const documentRoot = screen.getByTestId("case-workspace-document");
    expect(documentRoot).not.toHaveAttribute("data-paper-payload");
    expect(documentRoot).not.toHaveAttribute("data-print-document");
    expect(within(documentRoot).getAllByRole("link")).toHaveLength(
      packet.artifact_links.length,
    );

    await user.click(
      screen.getByRole("button", { name: "pages.runs.report.exportMachine" }),
    );
    expect(downloadRunPaperPacketMock).toHaveBeenCalledTimes(1);
    expect(downloadRunPaperPacketMock).toHaveBeenCalledWith(
      packet.run.run_id,
      rawPacketBytes,
    );
    expect(useCaseInspectionMock).toHaveBeenCalledWith(
      "run-1",
      "?paper_projection_hash=pin",
    );
    expect(useCaseInspectionMock).toHaveBeenCalled();
    expect(
      useCaseInspectionMock.mock.calls.every(
        ([runId, search]) =>
          runId === "run-1" && search === "?paper_projection_hash=pin",
      ),
    ).toBe(true);
  });

  it("keeps available authority states and negative object kinds distinct", () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderCase();

    const available = screen.getByTestId("case-inspection-available");
    expect(available).toHaveTextContent("current_valid");
    expect(available).toHaveTextContent("admitted_to_claim");
    expect(available).toHaveTextContent("governed_promoted");
    for (const kind of ["blocker", "limitation", "objection", "abstention"]) {
      expect(available).toHaveTextContent(`${kind} fixture statement`);
    }
  });

  it("renders the bound record and each authority-abstaining nonreceipt", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    useCaseInspectionMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderCase();

    const abstaining = screen.getByTestId(
      "case-inspection-authority-abstaining",
    );
    for (const value of [
      "case.fixture",
      "binding.fixture",
      "case.design.fixture",
      "run-1",
      "tenant-a",
      "cell-a",
      "abstained",
      `sha256:${"c".repeat(64)}`,
      `sha256:${"9".repeat(64)}`,
      "generation_cycle_grounding_authority",
      "hypothesis_ledger_admission_authority",
      "layer3_g4_promotion_authority",
      "polisyos.runtime.quality.generation_cycle.GroundingStatus",
      "polisyos.runtime.quality.hypothesis_ledger.HypothesisAdmissionState",
      "polisyos.runtime.quality.proving_ground.governed_promotion_gate.Layer3G4PromotionRecord.promotion_state",
      "grounding_state",
      "grounded_case_projection",
      "admission_state",
      "admitted_case_projection",
      "promotion_state",
      "governed_case_projection",
      "available_run_paper_case",
      "not_established",
      "absent/unallocated",
    ]) {
      expect(abstaining).toHaveTextContent(value);
    }
  });
});
