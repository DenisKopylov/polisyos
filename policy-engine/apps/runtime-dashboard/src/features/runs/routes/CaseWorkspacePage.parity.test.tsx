/* eslint-disable testing-library/no-container, testing-library/no-node-access */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import type { PendingAcquisitionRouteV11 } from "@/features/runs/api/acquisitionRouteValidators";
import { presentRunPaper } from "@/features/runs/domain/runPaperPresentation";
import { buildRunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
import { decodeRunPaperDom } from "@/test/runPaperDomTwin";
import {
  availableRunPaperCaseFixture,
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";

const {
  useAcquisitionRoutesMock,
  useAuthzDecisionMock,
  useCaseInspectionMock,
} = vi.hoisted(() => ({
  useAcquisitionRoutesMock: vi.fn(),
  useAuthzDecisionMock: vi.fn(),
  useCaseInspectionMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => useAuthzDecisionMock(),
  useMaybeAuthz: () => null,
}));

vi.mock("@/features/runs/api/useCaseInspection", () => ({
  useCaseInspection: (...args: unknown[]) => useCaseInspectionMock(...args),
}));

vi.mock("@/features/runs/api/useAcquisitionRoutes", () => ({
  useAcquisitionRoutes: (...args: unknown[]) =>
    useAcquisitionRoutesMock(...args),
}));

vi.mock(
  "@/features/runs/components/AcquisitionApprovalFlow",
  async (importOriginal) => ({
    ...(await importOriginal<
      typeof import("@/features/runs/components/AcquisitionApprovalFlow")
    >()),
    AcquisitionApprovalFlow: ({ route }: { route: { route_id: string } }) => (
      <div data-testid="acquisition-approval-flow">{route.route_id}</div>
    ),
  }),
);

vi.mock("@/shared/i18n/LocaleProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/i18n/LocaleProvider")>()),
  useI18n: () => ({ t: (key: string) => key }),
}));

import CaseWorkspacePage from "./CaseWorkspacePage";

function renderPacket(
  packet = runPaperPacketFixture(),
  routes: readonly PendingAcquisitionRouteV11[] = [],
  routesFetchedAfterMount = true,
) {
  useAuthzDecisionMock.mockReturnValue({
    can: (permission: string) => permission === "runs.review",
    kind: "verified",
  });
  useCaseInspectionMock.mockReturnValue({
    data: {
      packet,
      rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
    },
    isError: false,
    isLoading: false,
  });
  useAcquisitionRoutesMock.mockReturnValue({
    data: { packet: { routes, run_id: "run-1" } },
    isError: false,
    isFetchedAfterMount: routesFetchedAfterMount,
    isFetching: false,
    isLoading: false,
    isPaused: false,
    refetch: vi.fn(),
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/runs/run-1/case"]}>
        <Routes>
          <Route path="/runs/:runId/case" element={<CaseWorkspacePage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function required(container: HTMLElement, selector: string): HTMLElement {
  const element = container.querySelector(selector);
  if (!(element instanceof HTMLElement)) {
    throw new Error(`Missing case workspace test region: ${selector}`);
  }
  return element;
}

function acquisitionRoute(): PendingAcquisitionRouteV11 {
  return {
    authority_badge: "behavioral_fixture_not_production",
    authority_capability: "producer_missing",
    cell_id: "cell-1",
    cost_basis: { total_amount: 100 },
    execution_capability: "producer_missing",
    external_nonclosures: ["current_mandate_owner:producer_missing"],
    planner_record_id: "planner-1",
    planner_report_hash: `sha256:${"1".repeat(64)}`,
    qualification_predicate: "not_established",
    qualification_reason: "policy_admission_missing",
    qualification_status: "pending_epoch_activation",
    recommended_strategy: "targeted_primary_data_collection",
    replay_pins: {
      compiled_content_hash: `sha256:${"2".repeat(64)}`,
      compiled_ref: `sha256:${"3".repeat(64)}`,
      cost_basis_hash: `sha256:${"4".repeat(64)}`,
      design_problem_ref: `sha256:${"5".repeat(64)}`,
      source_job_id: "job-1",
      terminal_event_id: "event-1",
    },
    route_id: `sha256:${"6".repeat(64)}`,
    route_projection_hash: `sha256:${"7".repeat(64)}`,
    route_status: "costed_actionable",
    run_id: "run-1",
    schema_version: "AcquisitionRouteProjection@1.1",
    tenant_id: "tenant-1",
    world_growth: "not_established",
    admitted_observation_delta: null,
  };
}

describe("CaseWorkspacePage MACHINE/rendered-DOM parity", () => {
  beforeEach(() => {
    useAuthzDecisionMock.mockReset();
    useAcquisitionRoutesMock.mockReset();
    useCaseInspectionMock.mockReset();
  });

  it.each([
    { name: "typed unavailable case", packet: runPaperPacketFixture() },
    {
      name: "candidate capacity case",
      packet: candidateCapacityPacketFixture(),
    },
    {
      name: "available structural witness",
      packet: runPaperPacketFixture({
        case_record: availableRunPaperCaseFixture(),
      }),
    },
  ])("decodes the complete $name DOM from the rendered page", ({ packet }) => {
    const { container } = renderPacket(packet);
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
  });

  it.each(["current", "limited"] as const)(
    "renders the %s basis binding as nonauthorizing linkage",
    (status) => {
      const packet = runPaperPacketFixture({
        basis_binding: runPaperBasisBindingFixture(status),
      });
      const { container } = renderPacket(packet);
      const authorityNode = required(
        container,
        '[data-run-paper-path="/basisBinding/may_authorize"]',
      );

      expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
      expect(
        required(
          container,
          '[data-run-paper-path="/basisBinding/binding_status"]',
        ),
      ).toHaveTextContent(status);
      expect(authorityNode).toHaveTextContent("false");
    },
  );

  it("renders status and reference facts from the same packet projection", () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
      case_record: availableRunPaperCaseFixture(),
    });
    const caseRecord = packet.case_record as ReturnType<
      typeof availableRunPaperCaseFixture
    >;
    caseRecord.blockers[0]!.statement =
      "A +9 point estimate applies to the sampled group.";
    caseRecord.limitations[0]!.statement =
      "The estimate excludes residents under age 21.";
    const projection = buildRunPaperStatusProjection(packet);
    const { container } = renderPacket(packet);
    const region = required(
      container,
      "[data-testid='run-paper-status-projection']",
    );
    const renderedFacts = Array.from(
      region.querySelectorAll("[data-run-paper-status-fact]"),
    ).map((element) =>
      JSON.parse(element.getAttribute("data-run-paper-status-value") ?? "null"),
    );

    expect(region).toHaveAttribute(
      "data-run-paper-projection-hash",
      packet.projection_hash,
    );
    expect(renderedFacts).toEqual(projection.facts);
    expect(renderedFacts).toContainEqual({
      path: "/basis_binding/claim_currentness",
      value: "not_established",
    });
    expect(renderedFacts).toContainEqual({
      path: "/basis_binding/claim_head_ref",
      value: null,
    });
    expect(renderedFacts).toContainEqual({
      path: "/case_record/blockers/0/statement",
      value: caseRecord.blockers[0]!.statement,
    });
    expect(renderedFacts).toContainEqual({
      path: "/case_record/limitations/0/statement",
      value: caseRecord.limitations[0]!.statement,
    });
    expect(
      required(region, '[data-run-paper-status-identity="intended_audiences"]'),
    ).toHaveTextContent("reviewer, expert");
  });

  it("rejects a removed rendered authority fact", () => {
    const packet = runPaperPacketFixture();
    const { container } = renderPacket(packet);
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));

    required(
      container,
      '[data-run-paper-path="/caseRecord/reason_code"]',
    ).remove();

    expect(() => decodeRunPaperDom(container)).toThrow();
  });

  it("rejects a synthetic artifact link", () => {
    const packet = runPaperPacketFixture();
    const { container } = renderPacket(packet);
    const anchor = document.createElement("a");
    anchor.href = "/api/v1/artifacts/synthetic";
    required(container, "[data-run-paper-document]").append(anchor);

    expect(() => decodeRunPaperDom(container)).toThrow(
      /unadmitted or missing link/iu,
    );
  });

  it("preserves the complete run-paper twin beside the acquisition flow", () => {
    const packet = runPaperPacketFixture();
    const route = acquisitionRoute();
    const { container } = renderPacket(packet, [route]);

    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
    expect(
      container.querySelector("[data-testid='acquisition-approval-flow']"),
    ).not.toBeNull();
    expect(useAcquisitionRoutesMock).toHaveBeenCalledWith(
      "run-1",
      undefined,
      expect.any(String),
    );
  });

  it("withholds a cached acquisition route until the scoped read refetches after mount", () => {
    const packet = runPaperPacketFixture();
    const { container } = renderPacket(packet, [acquisitionRoute()], false);

    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
    expect(
      container.querySelector("[data-testid='acquisition-approval-flow']"),
    ).toBeNull();
  });
});
