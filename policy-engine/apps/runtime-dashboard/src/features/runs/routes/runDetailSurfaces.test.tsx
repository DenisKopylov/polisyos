import { Suspense, type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { RuntimeApiRequestError } from "@/api/http";
import {
  readReadingOnboardingState,
  readReviewerThresholdProfile,
} from "@/features/runs/domain/operatorCraft";
import { policyDiffFixture } from "@/features/runs/compare/fixtures";
import { parseDecisionCardPayload } from "@/shared/lib/domain/decision";
import { resolveGovernanceBlockerProjection } from "@/shared/lib/domain/governance";
import {
  evidenceArtifactRefKey,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";
import { buildFeatureFlags } from "@/test/featureFlags";
import {
  epochProjection,
  epochStalenessPositiveFixture,
} from "@/test/fixtures/epochStaleness";
import { ToastProvider } from "@/app/providers/ToastProvider";
import {
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";
import { LiveAnnouncerProvider } from "@/shared/a11y";

const ownerCapabilityManifest = {
  features: [
    { key: "evaluator_reports", enabled: true },
    { key: "promotion_lane", enabled: true },
    { key: "unified_dag", enabled: true },
    { key: "natural_language_runs", enabled: true },
    { key: "source_profiles", enabled: true },
  ],
};

const {
  renderArtifactViewerMock,
  useArtifactContentMock,
  useAuthzDecisionMock,
  useAuthzMock,
  useCapabilitiesMock,
  useCompareCandidatesMock,
  useCompareRunsMock,
  useCounterfactualMetricsMock,
  useDepthNCycleBoardProjectionMock,
  useEpochStalenessMock,
  useGovernanceDebugMock,
  useNodeDebugMock,
  usePermissionMock,
  useReviewCollaborationEnabledMock,
  useFeatureFlagsMock,
  useRunAgentsMock,
  useRunDetailSummaryMock,
  useRunDetailsMock,
  useRunEvidenceContextMock,
  useRunErrorsMock,
  useRunInspectorMock,
  useRunLineageMock,
  useRunPaperMock,
  useRunNodesMock,
  useRunScenariosMock,
  useRunTimelineMock,
  useRunAuthorityValuesMock,
  useRunWorkflowMock,
  useTelemetryReadyMarkMock,
  useTelemetryTrackMock,
} = vi.hoisted(() => ({
  renderArtifactViewerMock: vi.fn(),
  useArtifactContentMock: vi.fn(),
  useAuthzDecisionMock: vi.fn(),
  useAuthzMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useCompareCandidatesMock: vi.fn(),
  useCompareRunsMock: vi.fn(),
  useCounterfactualMetricsMock: vi.fn(),
  useDepthNCycleBoardProjectionMock: vi.fn(),
  useEpochStalenessMock: vi.fn(),
  useGovernanceDebugMock: vi.fn(),
  useNodeDebugMock: vi.fn(),
  usePermissionMock: vi.fn(),
  useReviewCollaborationEnabledMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
  useRunAgentsMock: vi.fn(),
  useRunDetailSummaryMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
  useRunEvidenceContextMock: vi.fn(),
  useRunErrorsMock: vi.fn(),
  useRunInspectorMock: vi.fn(),
  useRunLineageMock: vi.fn(),
  useRunPaperMock: vi.fn(),
  useRunNodesMock: vi.fn(),
  useRunScenariosMock: vi.fn(),
  useRunTimelineMock: vi.fn(),
  useRunAuthorityValuesMock: vi.fn(),
  useRunWorkflowMock: vi.fn(),
  useTelemetryReadyMarkMock: vi.fn(),
  useTelemetryTrackMock: vi.fn(),
}));

vi.mock("@/shared/i18n/LocaleProvider", async (importOriginal) => {
  const { useOptionalI18n } =
    await importOriginal<typeof import("@/shared/i18n/LocaleProvider")>();
  const label = (
    _namespace: string,
    value: string | null | undefined,
    fallback: string,
  ) => fallback ?? value ?? "";

  return {
    useOptionalI18n: () => ({ label, t: (key: string) => key }),
    useI18n: () => {
      const { t } = useOptionalI18n();
      return {
        label,
        t: (...args: Parameters<typeof t>) => {
          const [key, interpolation] = args;
          if (
            key.startsWith("shared.charts.uncertaintyBand.") ||
            key === "shared.charts.common.confidenceIntervalShort"
          ) {
            return t(...args);
          }
          if (key === "pages.runs.diagnosticsCount") {
            return `${key}:${JSON.stringify(interpolation)}`;
          }
          return key === "pages.cycleBoard.globalCohortLink"
            ? "Open the policy design overview across runs"
            : key;
        },
      };
    },
  };
});

vi.mock("@/features/runs/api/useEpochStaleness", () => ({
  useEpochStaleness: (...args: unknown[]) => useEpochStalenessMock(...args),
}));

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetryReadyMark: (...args: unknown[]) =>
    useTelemetryReadyMarkMock(...args),
  useTelemetry: () => ({ track: useTelemetryTrackMock }),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlag: (key: string) => Boolean(useFeatureFlagsMock().flags[key]),
  useFeatureFlags: (...args: unknown[]) => useFeatureFlagsMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  AuthzProvider: ({ children }: { children: React.ReactNode }) => children,
  useAuthzDecision: () => useAuthzDecisionMock(),
  useAuthz: () => useAuthzMock(),
  useMaybeAuthz: () => useAuthzMock(),
  usePermission: (...args: unknown[]) => usePermissionMock(...args),
  useReviewCollaborationEnabled: () => useReviewCollaborationEnabledMock(),
}));

vi.mock("@/shared/components/ErrorBoundary", () => ({
  FeatureErrorBoundary: ({ children }: { children: ReactNode }) => children,
  PageErrorBoundary: ({ children }: { children: ReactNode }) => children,
  PanelErrorBoundary: ({ children }: { children: ReactNode }) => children,
}));

vi.mock("@/features/runs/context/RunInspectorContext", () => ({
  RunInspectorProvider: ({ children }: { children: React.ReactNode }) =>
    children,
  useRunInspector: () => useRunInspectorMock(),
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: (...args: unknown[]) => useCapabilitiesMock(...args),
}));

vi.mock("@/api/hooks/useCompareRuns", () => ({
  useCompareCandidates: (...args: unknown[]) =>
    useCompareCandidatesMock(...args),
  useCompareRuns: (...args: unknown[]) => useCompareRunsMock(...args),
}));

vi.mock("@/api/hooks/useCounterfactualMetrics", () => ({
  useCounterfactualMetrics: (...args: unknown[]) =>
    useCounterfactualMetricsMock(...args),
}));

vi.mock("@/features/runs/api/useDepthNCycleBoardProjection", () => ({
  useDepthNCycleBoardProjection: (...args: unknown[]) =>
    useDepthNCycleBoardProjectionMock(...args),
}));

vi.mock("@/features/runs/api/useRunPaper", () => ({
  useRunPaper: (...args: unknown[]) => useRunPaperMock(...args),
}));

vi.mock("@/api/hooks/useScenarioCapabilities", () => ({
  useRunScenarios: (...args: unknown[]) => useRunScenariosMock(...args),
  useScenarioCapabilities: vi.fn(),
}));

vi.mock("@/api/hooks/useArtifactContent", () => ({
  useArtifactContent: (...args: unknown[]) => useArtifactContentMock(...args),
  useSuspenseArtifactContent: (...args: unknown[]) =>
    useArtifactContentMock(...args),
}));

vi.mock("@/api/hooks/useRunTimeline", () => ({
  useRunTimeline: (...args: unknown[]) => useRunTimelineMock(...args),
  useSuspenseRunTimeline: (...args: unknown[]) => useRunTimelineMock(...args),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/api/hooks/useRunErrors", () => ({
  useRunErrors: (...args: unknown[]) => useRunErrorsMock(...args),
  useSuspenseRunErrors: (...args: unknown[]) => useRunErrorsMock(...args),
}));

vi.mock("@/api/hooks/useRunNodes", () => ({
  useRunNodes: (...args: unknown[]) => useRunNodesMock(...args),
}));

vi.mock("@/api/hooks/useNodeDebug", () => ({
  useNodeDebug: (...args: unknown[]) => useNodeDebugMock(...args),
}));

vi.mock("@/api/hooks/useRunWorkflow", () => ({
  useRunWorkflow: (...args: unknown[]) => useRunWorkflowMock(...args),
  useSuspenseRunWorkflow: (...args: unknown[]) => useRunWorkflowMock(...args),
}));

vi.mock("@/api/hooks/useRunLineage", () => ({
  useRunLineage: (...args: unknown[]) => useRunLineageMock(...args),
  useSuspenseRunLineage: (...args: unknown[]) => useRunLineageMock(...args),
}));

vi.mock("@/api/hooks/useRunAuthorityValues", () => ({
  useRunAuthorityValues: (...args: unknown[]) =>
    useRunAuthorityValuesMock(...args),
}));

vi.mock("@/api/hooks/useGovernanceDebug", () => ({
  useGovernanceDebug: (...args: unknown[]) => useGovernanceDebugMock(...args),
  useSuspenseGovernanceDebug: (...args: unknown[]) =>
    useGovernanceDebugMock(...args),
}));

vi.mock("@/api/hooks/useRunEvidenceContext", () => ({
  useRunEvidenceContext: (...args: unknown[]) =>
    useRunEvidenceContextMock(...args),
  useSuspenseRunEvidenceContext: (...args: unknown[]) =>
    useRunEvidenceContextMock(...args),
}));

vi.mock("@/api/hooks/useRunAgents", () => ({
  useRunAgents: (...args: unknown[]) => useRunAgentsMock(...args),
  useSuspenseRunAgents: (...args: unknown[]) => useRunAgentsMock(...args),
}));

vi.mock("@/features/artifacts", async () => {
  const actual = await vi.importActual<typeof import("@/features/artifacts")>(
    "@/features/artifacts",
  );

  return {
    ...actual,
    renderArtifactViewer: (...args: unknown[]) =>
      renderArtifactViewerMock(...args),
  };
});

vi.mock("@/features/runs/components/AgentPipelinePanel", () => ({
  default: ({ payload }: { payload: { mode?: string } }) => (
    <div data-testid="agent-pipeline-panel">{payload.mode ?? "pipeline"}</div>
  ),
}));

vi.mock("@/features/runs/components/GovernanceReport", () => ({
  default: ({ data }: { data: { status?: string } }) => (
    <div data-testid="governance-report">{data.status ?? "governance"}</div>
  ),
}));

vi.mock("@/features/runs/components/debug/ErrorsPanel", () => ({
  default: ({ errors }: { errors: Array<{ code: string }> }) => (
    <div data-testid="errors-panel">{errors.length}</div>
  ),
}));

vi.mock("@/features/runs/components/debug/NodeDebugPanel", () => ({
  default: ({
    debugData,
    onSelectAlias,
    selectedAlias,
  }: {
    debugData: { detail?: string } | null;
    onSelectAlias: (alias: string) => void;
    selectedAlias: string | null;
  }) => (
    <button
      data-testid="node-debug-panel"
      type="button"
      onClick={() => onSelectAlias("node-b")}
    >
      {selectedAlias ?? "none"}:{debugData?.detail ?? "no-debug"}
    </button>
  ),
}));

vi.mock("@/features/runs/components/WorkflowDagPanel", () => ({
  default: ({ runId }: { runId: string }) => (
    <div data-testid="workflow-dag-panel">{runId}</div>
  ),
}));

vi.mock("@/features/causal", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/causal")>();

  return {
    ...actual,
    AdjustmentSetHighlight: () => (
      <div data-testid="adjustment-set-highlight" />
    ),
    CausalGraphSvg: ({
      edges,
      highlightedPath,
      nodes,
    }: {
      edges: unknown[];
      highlightedPath?: string[];
      nodes: unknown[];
    }) => (
      <div data-testid="causal-graph-canvas">
        {nodes.length}:{edges.length}:{highlightedPath?.length ?? 0}
      </div>
    ),
    EdgeDetailPanel: () => <div data-testid="edge-detail-panel" />,
    IdentificationOverlay: () => <div data-testid="identification-overlay" />,
    NodeDetailPanel: () => <div data-testid="node-detail-panel" />,
    DirectedPathPreview: ({ paths }: { paths: unknown[] }) => (
      <div data-testid="path-analysis-panel">{paths.length}</div>
    ),
    TransportOverlay: () => <div data-testid="transport-overlay" />,
  };
});

vi.mock("@/shared/ui/LineageGraph", () => ({
  default: ({ nodes }: { nodes: unknown[] }) => (
    <div data-testid="lineage-graph">{nodes.length}</div>
  ),
}));

vi.mock("@/features/runs/routes/useRunDetailSummary", async () => {
  const actual = await vi.importActual(
    "@/features/runs/routes/useRunDetailSummary",
  );
  return {
    ...actual,
    useRunDetailSummary: (...args: unknown[]) =>
      useRunDetailSummaryMock(...args),
  };
});

import RunComparePage from "@/features/runs/routes/RunComparePage";
import { runsRoutes } from "@/features/runs/route";
import RunDeckPage from "@/features/runs/routes/RunDeckPage";
import RunDetailLayout from "@/features/runs/routes/RunDetailLayout";
import RunReportPage from "@/features/runs/routes/RunReportPage";
import AgentsTab from "@/features/runs/routes/tabs/AgentsTab";
import ArtifactsTab from "@/features/runs/routes/tabs/ArtifactsTab";
import CausalTab from "@/features/runs/routes/tabs/CausalTab";
import DebugTab from "@/features/runs/routes/tabs/DebugTab";
import EvidenceTab from "@/features/runs/routes/tabs/EvidenceTab";
import GovernanceTab from "@/features/runs/routes/tabs/GovernanceTab";
import OverviewTab from "@/features/runs/routes/tabs/OverviewTab";
import WorkflowTab from "@/features/runs/routes/tabs/WorkflowTab";

function createSummary(overrides: Record<string, unknown> = {}) {
  const projectedBlockerCount = Object.hasOwn(overrides, "blockerCount")
    ? (overrides.blockerCount as number | null)
    : 2;
  const governanceBlockerProjection = resolveGovernanceBlockerProjection(
    projectedBlockerCount === null
      ? {}
      : {
          issue_summary: { blocker_count: projectedBlockerCount },
          report_ref: {
            artifact_id: "fixture-governance-report",
            kind: "scientist.governance_report",
          },
        },
  );
  const selectedNeed = {
    geography: "CA",
    metric: "Inflation",
    needId: "need-1",
    notes: ["need-note"],
    timeEnd: "2024",
    timeStart: "2020",
    granularity: "annual",
  };
  const selectedPlan = {
    connectorId: "world-bank",
    datasetId: "inflation-dataset",
    matchedNeedIds: ["need-1"],
    metricId: "inflation",
    notes: ["plan-note"],
    planId: "plan-1",
    sourceLane: "fastlane",
  };
  const selectedPromotion = {
    confidence: 0.82,
    connectorId: "world-bank",
    datasetId: "inflation-dataset",
    metricId: "inflation",
    promotionId: "promotion-1",
    sourceLane: "explorelane",
    status: "pending",
  };

  return {
    agentsQuery: { error: null, isError: false, isLoading: false },
    artifactRefs: [
      { artifact_id: "artifact-1", kind: "decision_card" },
      { artifact_id: "artifact-2", kind: "simulation_results" },
    ],
    blockerCount: projectedBlockerCount,
    governanceBlockerProjection,
    decisionArtifact: { kind: "decision_card", mode: "preview" },
    decisionArtifactQuery: { error: null, isError: false, isLoading: false },
    decisionHeadline: "Decision headline",
    decisionScore: untracedDecisionQuantity({
      metricId: "test.decision_score",
      point: 0.82,
    }),
    decisionScoreStyle: { "--score-angle": "278deg" },
    decisionView: {
      confidence: "HIGH",
      distributional: {
        breakdowns: [
          {
            dimensionLabel: "Region",
            rows: [
              {
                cohortLabel: "North",
                direction: "positive",
                isVulnerable: false,
                populationShare: 0.41,
                primaryDelta: 0.2,
              },
              {
                cohortLabel: "South",
                direction: "negative",
                isVulnerable: true,
                populationShare: 0.12,
                primaryDelta: -0.1,
              },
            ],
          },
        ],
      },
      keyMetrics: [
        {
          ciLevel: 0.95,
          ciLower: 0.8,
          ciUpper: 1.6,
          formatted: "+1.2",
          name: "GDP",
          unit: "%",
          value: 1.2,
        },
        {
          assumptionWarnings: ["unmeasured confounder"],
          ciLevel: null,
          ciLower: null,
          ciUpper: null,
          formatted: "+0.4",
          name: "Inflation",
          unit: "%",
          value: 0.4,
        },
      ],
      policySummary: "Policy summary",
      verdict: "APPROVE",
    },
    evidenceContext: {
      dataNeeds: [selectedNeed],
      fetchPlans: [selectedPlan],
      promotionCandidates: [selectedPromotion],
      relatedArtifacts: [{ artifact_id: "artifact-1", kind: "decision_card" }],
      warnings: ["warning-a"],
    },
    evidenceContextQuery: { error: null, isError: false, isLoading: false },
    governance: {
      status: "ready",
      transport_summary: { status: "transportable" },
    },
    governanceIssues: [
      {
        code: "issue-1",
        message: "Issue one",
        passId: "legal-pass",
        severity: "warning",
      },
    ],
    governanceQuery: { error: null, isError: false, isLoading: false },
    pipeline: {
      decision_packet_ref: {
        artifact_id: "artifact-1",
        kind: "scientist.decision_packet",
      },
      evaluator: { scores: { total_score: 0.91 }, verdict: "APPROVE" },
      iteration_lifecycle: { state: "completed" },
      mode: "nl",
      preflight: { diagnostics: [{}], ready_to_run: true },
    },
    primaryDecisionArtifactId: "artifact-1",
    primaryDecisionArtifactRef: null,
    primaryIssue: null,
    run: {
      duration_ms: 1200,
      root_artifacts: [{ artifact_id: "artifact-1", kind: "decision_card" }],
      run_id: "run-1",
      source_kind: "core_run",
      started_at: "2026-03-09T10:00:00Z",
      status: "completed",
    },
    runBootstrapPending: false,
    runDetailsQuery: { error: null, isError: false, isLoading: false },
    runReady: true,
    selectedNeed,
    selectedPlan,
    selectedPromotion,
    transportStatus: "transportable",
    ...overrides,
  };
}

function selectedDecisionSummary(ref: EvidenceArtifactRef) {
  const summary = createSummary();
  return {
    ...summary,
    decisionArtifact: {
      artifact_id: ref.artifact_id,
      kind: ref.kind,
      media_type: ref.media_type,
      manifest_profile_sha256: ref.manifest_profile_sha256 ?? null,
      mode: "preview",
    },
    pipeline: {
      ...summary.pipeline,
      decision_packet_ref: ref,
    },
    primaryDecisionArtifactId: ref.artifact_id,
    primaryDecisionArtifactRef: ref,
  };
}

function selectedArtifactRoute(link: HTMLElement): URL {
  const href = link.getAttribute("href");
  if (href === null) {
    throw new Error("Selected artifact link must have an href");
  }
  return new URL(href, "http://localhost");
}

function toEvidenceContextPayload(
  context: ReturnType<typeof createSummary>["evidenceContext"],
) {
  return {
    run_id: "run-1",
    source_kind: "core_run",
    related_artifacts: context.relatedArtifacts ?? [],
    warnings: context.warnings ?? [],
    data_needs: (context.dataNeeds ?? []).map((need) => ({
      need_id: need.needId,
      metric: need.metric,
      geography: need.geography,
      time_start: need.timeStart,
      time_end: need.timeEnd,
      granularity: need.granularity,
      notes: need.notes,
    })),
    fetch_plans: (context.fetchPlans ?? []).map((plan) => ({
      plan_id: plan.planId,
      metric_id: plan.metricId,
      connector_id: plan.connectorId,
      dataset_id: plan.datasetId,
      source_lane: plan.sourceLane,
      matched_need_ids: plan.matchedNeedIds,
      notes: plan.notes,
    })),
    promotion_candidates: (context.promotionCandidates ?? []).map(
      (promotion) => ({
        promotion_id: promotion.promotionId,
        metric_id: promotion.metricId,
        connector_id: promotion.connectorId,
        dataset_id: promotion.datasetId,
        source_lane: promotion.sourceLane,
        confidence: promotion.confidence,
        status: promotion.status,
      }),
    ),
  };
}

function RouteSurfaceProviders({ children }: { children: ReactNode }) {
  return (
    <LiveAnnouncerProvider>
      <ToastProvider>{children}</ToastProvider>
    </LiveAnnouncerProvider>
  );
}

function renderRoute(
  path: string,
  routePath: string,
  element: React.ReactNode,
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <RouteSurfaceProviders>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path={routePath} element={element} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </RouteSurfaceProviders>,
  );
}

function renderNestedRunDetail(path: string) {
  // The DS16 panels are producer-bound as of C05, so this route now needs a query client
  // like `renderRoute` already had.
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <RouteSurfaceProviders>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/runs/:runId" element={<RunDetailLayout />}>
              <Route
                path="overview"
                element={<div data-testid="outlet-overview" />}
              />
              <Route
                path="governance"
                element={<div data-testid="outlet-governance" />}
              />
            </Route>
            <Route path="/runs" element={<RunDetailLayout />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </RouteSurfaceProviders>,
  );
}

function captureScrollIntoView() {
  const original = Object.getOwnPropertyDescriptor(
    HTMLElement.prototype,
    "scrollIntoView",
  );
  const targets: HTMLElement[] = [];
  const options: Array<ScrollIntoViewOptions | undefined> = [];
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: function (this: HTMLElement, value?: ScrollIntoViewOptions) {
      targets.push(this);
      options.push(value);
    },
  });

  return {
    restore() {
      if (original) {
        Object.defineProperty(
          HTMLElement.prototype,
          "scrollIntoView",
          original,
        );
      } else {
        Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
      }
    },
    targets,
    options,
  };
}

describe("run detail surfaces", () => {
  beforeEach(() => {
    const summary = createSummary();

    window.localStorage.clear();
    useTelemetryReadyMarkMock.mockReset();
    useTelemetryTrackMock.mockReset();
    useFeatureFlagsMock.mockReset();
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags(),
      isEnabled: () => true,
      source: "props",
      status: "ready",
    });
    useAuthzMock.mockReturnValue({
      can: () => true,
      hasRole: () => false,
      isWorkspaceAllowed: () => true,
      permissions: new Set<string>(),
      roles: new Set<string>(),
      status: "ready",
      user: {
        feature_overrides: { enableReviewCollaboration: false },
        tenant_id: "tenant-a",
        user_id: "reviewer-a",
      },
    });
    useAuthzDecisionMock.mockReturnValue({
      can: () => true,
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });
    usePermissionMock.mockReset();
    usePermissionMock.mockReturnValue(true);
    useReviewCollaborationEnabledMock.mockReturnValue(false);
    useCapabilitiesMock.mockReturnValue({
      data: ownerCapabilityManifest,
    });
    useCompareCandidatesMock.mockReturnValue({
      data: { candidates: [] },
      error: null,
      isError: false,
      isLoading: false,
    });
    useCompareRunsMock.mockReturnValue({
      data: policyDiffFixture,
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunScenariosMock.mockReturnValue({
      data: { scenarios: [] },
      error: null,
      isError: false,
      isLoading: false,
    });
    useCounterfactualMetricsMock.mockReturnValue({
      data: { metrics: {} },
      error: null,
      isError: false,
      isLoading: false,
    });
    useDepthNCycleBoardProjectionMock.mockReset();
    useDepthNCycleBoardProjectionMock.mockReturnValue({
      data: undefined,
      error: null,
      isError: false,
      isLoading: false,
    });
    useEpochStalenessMock.mockReset();
    useEpochStalenessMock.mockReturnValue({
      data: undefined,
      error: null,
      isError: false,
      isLoading: true,
    });
    const paperPacket = runPaperPacketFixture();
    useRunPaperMock.mockReset();
    useRunPaperMock.mockReturnValue({
      data: {
        packet: paperPacket,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(paperPacket)),
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunInspectorMock.mockReturnValue(summary);
    useGovernanceDebugMock.mockReturnValue({
      data: {
        debug: {
          ...summary.governance,
          issues: summary.governanceIssues,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunAgentsMock.mockReturnValue({
      data: { pipeline: summary.pipeline },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunEvidenceContextMock.mockReturnValue({
      data: {
        context: toEvidenceContextPayload(summary.evidenceContext),
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunTimelineMock.mockReturnValue({
      data: {
        timeline: {
          events: [
            {
              event: "start",
              index: 1,
              input_artifact_ids: ["artifact-1"],
              output_artifact_ids: ["artifact-2"],
              phase: "bootstrap",
              timestamp: "2026-03-09T10:00:05Z",
            },
          ],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunErrorsMock.mockReturnValue({
      data: {
        errors: [
          {
            code: "runtime_failed",
            message: "Runtime failed",
            source: "executor",
            timestamp: "2026-03-09T10:01:00Z",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunNodesMock.mockReturnValue({
      data: {
        nodes: [{ alias: "node-a" }, { alias: "node-b" }],
        notes: ["workflow_report_missing_or_unavailable"],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useNodeDebugMock.mockReturnValue({
      data: { debug: { detail: "node-debug" } },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunWorkflowMock.mockReturnValue({
      data: { workflow: { summary: { node_count: 2 } } },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          artifacts: [],
          run_id: "run-1",
          source_kind: "core_run",
          status: "completed",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunLineageMock.mockReturnValue({
      data: {
        lineage: {
          edges: [{ from: "artifact-1", to: "artifact-2" }],
          is_complete: true,
          missing_artifact_ids: ["artifact-missing"],
          nodes: [{ id: "artifact-1" }, { id: "artifact-2" }],
          root_artifact_ids: ["artifact-1"],
          total_edges: 1,
          total_nodes: 2,
          total_size_bytes: 2048,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunAuthorityValuesMock.mockReset();
    useRunAuthorityValuesMock.mockReturnValue({
      sensitivityDiagnostics: [],
      stressScenarios: [],
      values: [],
    });
    useArtifactContentMock.mockImplementation(
      (
        artifactRef?:
          | string
          | {
              artifact_id: string;
              kind?: string | null;
              media_type?: string | null;
              manifest_profile_sha256?: string | null;
            },
        options?: { manifestProfileSha256?: string | null },
      ) => {
        const artifactId =
          typeof artifactRef === "string"
            ? artifactRef
            : artifactRef?.artifact_id;
        const expectedRef =
          typeof artifactRef === "string" || artifactRef === undefined
            ? undefined
            : artifactRef;
        return {
          data: artifactId
            ? {
                artifact: {
                  artifact_id: artifactId,
                  manifest_profile_sha256:
                    expectedRef?.manifest_profile_sha256 ??
                    options?.manifestProfileSha256 ??
                    null,
                  kind:
                    expectedRef?.kind ??
                    (artifactId === "artifact-2"
                      ? "simulation_results"
                      : "decision_card"),
                  media_type: expectedRef?.media_type ?? "application/json",
                  mode: "preview",
                  preview: { artifactId },
                  size_bytes: artifactId === "artifact-2" ? 4096 : 1024,
                  truncated: artifactId === "artifact-2",
                },
              }
            : undefined,
          error: null,
          isError: false,
          isLoading: false,
        };
      },
    );
    useRunDetailSummaryMock.mockImplementation((runId: string) =>
      createSummary({
        artifactRefs:
          runId === "run-2"
            ? [{ artifact_id: "artifact-3", kind: "decision_card" }]
            : [{ artifact_id: "artifact-1", kind: "decision_card" }],
        blockerCount: runId === "run-2" ? 1 : 2,
        decisionScore: untracedDecisionQuantity({
          metricId: "test.decision_score",
          point: runId === "run-2" ? 0.63 : 0.82,
        }),
        evidenceContext: {
          dataNeeds: [{ metric: runId === "run-2" ? "GDP" : "Inflation" }],
          fetchPlans: runId === "run-2" ? [] : [{ planId: "plan-1" }],
          promotionCandidates:
            runId === "run-2" ? [] : [{ promotionId: "promotion-1" }],
        },
        run: {
          duration_ms: 1200,
          root_artifacts: [],
          run_id: runId,
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed",
        },
      }),
    );
    renderArtifactViewerMock.mockImplementation(
      ({ kind }: { kind: string }) => (
        <div data-testid="artifact-viewer">{kind}</div>
      ),
    );
    vi.spyOn(window, "print").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders bootstrap state and redirects legacy tab requests in RunDetailLayout", async () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: null,
        runBootstrapPending: true,
      }),
    );

    renderNestedRunDetail("/runs/run-1/governance?tab=decision");

    expect(await screen.findByTestId("run-detail-page")).toHaveAttribute(
      "data-print-hidden",
      "true",
    );
    expect(screen.queryByTestId("run-paper-document")).not.toBeInTheDocument();
    expect(screen.getByTestId("run-tab-nav")).toBeInTheDocument();

    useRunInspectorMock.mockReturnValue(createSummary());
    renderNestedRunDetail("/runs/run-1/governance?tab=decision");

    expect(await screen.findByTestId("outlet-overview")).toBeInTheDocument();
    expect(screen.getByTestId("run-tab-link-overview")).toBeInTheDocument();
  });

  it("keeps packet and run lifecycle timestamps out of quantity valid time", async () => {
    const user = userEvent.setup();
    const summary = createSummary();
    useRunInspectorMock.mockReturnValue(
      createSummary({
        decisionView: {
          ...summary.decisionView,
          generatedAt: "2026-03-09T10:20:00Z",
        },
        run: {
          ...summary.run,
          finished_at: "2026-03-09T10:30:00Z",
          started_at: "2026-03-09T10:00:00Z",
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const evaluatorQuantity = within(
      screen.getByTestId("run-evaluator-score-quantity"),
    ).getByTestId("quantity");
    await user.click(evaluatorQuantity);

    const popover = await screen.findByRole("dialog");
    const temporalLabel = within(popover).getByText(
      "shared.ui.quantity.popover.temporal",
    );
    expect(temporalLabel).toBeInTheDocument();
    expect(within(popover).getByText("common.unknown")).toBeInTheDocument();
  });

  it("renders the run start instant in UTC and withholds missing or unzoned values", () => {
    const startedAt = "2026-03-09T10:00:00-05:00";
    const summary = createSummary();
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: { ...summary.run, started_at: startedAt },
      }),
    );

    let rendered = renderNestedRunDetail("/runs/run-1/overview");

    const displayedInstant = screen.getByTestId("run-started-at");
    expect(displayedInstant).toHaveAttribute("datetime", startedAt);
    expect(displayedInstant).toHaveTextContent(
      new Intl.DateTimeFormat("en-US", {
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        month: "short",
        timeZone: "UTC",
        timeZoneName: "short",
        year: "numeric",
      }).format(new Date(startedAt)),
    );
    expect(displayedInstant).toHaveTextContent("UTC");

    for (const unavailable of [null, "2026-03-09T10:00:00"] as const) {
      rendered.unmount();
      useRunInspectorMock.mockReturnValue(
        createSummary({
          run: { ...summary.run, started_at: unavailable },
        }),
      );
      rendered = renderNestedRunDetail("/runs/run-1/overview");

      expect(screen.queryByTestId("run-started-at")).not.toBeInTheDocument();
      expect(screen.getByTestId("run-started-at-unknown")).toHaveTextContent(
        "common.unknown",
      );
    }
  });

  it("keeps detail and deck surfaces pending during a current-alias retry", () => {
    const summary = createSummary({
      coreRunId: undefined,
      run: null,
      runBootstrapPending: true,
      runDetailsQuery: {
        error: new Error("previous current-alias request failed"),
        isError: true,
        isFetching: true,
        isLoading: false,
      },
      runReady: false,
    });
    useRunInspectorMock.mockReturnValue(summary);

    const detail = renderNestedRunDetail("/runs/control-run-alias/overview");
    expect(screen.getByTestId("run-detail-page")).toBeInTheDocument();
    expect(screen.getByText("common.pending")).toBeInTheDocument();
    expect(useEpochStalenessMock).toHaveBeenLastCalledWith({
      enabled: false,
      runId: "",
      temporalScope: undefined,
    });
    expect(
      screen.queryByText("pages.runs.unavailableRun"),
    ).not.toBeInTheDocument();
    detail.unmount();

    renderRoute(
      "/runs/control-run-alias/deck",
      "/runs/:runId/deck",
      <RunDeckPage />,
    );

    expect(
      screen.getByRole("status", { name: "common.loading" }),
    ).toHaveAttribute("aria-busy", "true");
    expect(
      screen.queryByText("pages.runs.unavailableRun"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("run-deck-root")).not.toBeInTheDocument();
    expect(useEpochStalenessMock).toHaveBeenLastCalledWith({
      enabled: false,
      runId: "",
    });
    expect(useRunTimelineMock).toHaveBeenLastCalledWith(undefined, false);
    expect(useRunErrorsMock).toHaveBeenLastCalledWith(undefined, false);
  });

  it("binds failed epoch admission to the resolved Core run for an alias", () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: "core-attempt-1",
        run: {
          duration_ms: 1200,
          root_artifacts: [],
          run_id: "core-attempt-1",
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed",
        },
      }),
    );
    useEpochStalenessMock.mockReturnValue({
      data: undefined,
      error: new Error("selected Core run epoch scope unavailable"),
      isError: true,
      isLoading: false,
    });

    renderNestedRunDetail("/runs/control-run-alias/overview");

    expect(screen.getByTestId("scientific-depth-panel")).toBeInTheDocument();
    expect(
      screen.getByTestId("public-sector-readiness-panel"),
    ).toBeInTheDocument();
    expect(useRunAuthorityValuesMock).toHaveBeenCalledWith(
      "core-attempt-1",
      "scientific",
    );
    expect(useRunAuthorityValuesMock).toHaveBeenCalledWith(
      "core-attempt-1",
      "readiness",
    );

    expect(useEpochStalenessMock).toHaveBeenLastCalledWith({
      enabled: true,
      runId: "core-attempt-1",
      temporalScope: undefined,
    });
    const nonreceipt = screen.getByTestId("epoch-staleness-nonreceipt");
    expect(
      within(nonreceipt).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("epochChrome.status.not_established");
    expect(
      within(nonreceipt).getByText("epochChrome.admissionUnavailable"),
    ).toBeInTheDocument();
  });

  it("keeps run authority panels unavailable without a resolved Core identity", () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: undefined,
        run: {
          duration_ms: 1200,
          root_artifacts: [],
          run_id: "control-run-alias",
          source_kind: "control_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed",
        },
      }),
    );
    useRunAuthorityValuesMock.mockClear();

    renderNestedRunDetail("/runs/control-run-alias/overview");

    expect(screen.getByTestId("run-detail-page")).toBeInTheDocument();
    expect(
      screen.queryByTestId("scientific-depth-panel"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("public-sector-readiness-panel"),
    ).not.toBeInTheDocument();
    expect(useRunAuthorityValuesMock).not.toHaveBeenCalled();
  });

  it("shows a terminal run-detail error instead of a pending deck", () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: undefined,
        run: null,
        runBootstrapPending: false,
        runDetailsQuery: {
          error: new Error("current alias lookup failed"),
          isError: true,
          isFetching: false,
          isLoading: false,
        },
        runReady: false,
      }),
    );

    renderRoute(
      "/runs/control-run-alias/deck",
      "/runs/:runId/deck",
      <RunDeckPage />,
    );

    expect(
      screen.getByText("pages.runs.loadRunDetailsError"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("status", { name: "common.loading" }),
    ).not.toBeInTheDocument();
  });

  it("removes the causal tab entry when its rollout flag is false", async () => {
    const flags = buildFeatureFlags({ enableCausalGraph: false });
    useFeatureFlagsMock.mockReturnValue({
      diagnostic: null,
      flags,
      isEnabled: (key: keyof typeof flags) => flags[key],
      source: "props",
      status: { label: "ready" },
    });

    renderNestedRunDetail("/runs/run-1/overview");

    expect(await screen.findByTestId("outlet-overview")).toBeInTheDocument();
    expect(screen.queryByTestId("run-tab-link-causal")).not.toBeInTheDocument();
  });

  it("removes the causal tab entry from bootstrap navigation when its flag is false", async () => {
    const flags = buildFeatureFlags({ enableCausalGraph: false });
    useFeatureFlagsMock.mockReturnValue({
      diagnostic: null,
      flags,
      isEnabled: (key: keyof typeof flags) => flags[key],
      source: "props",
      status: { label: "ready" },
    });
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: null,
        runBootstrapPending: true,
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const navigation = await screen.findByTestId("run-tab-nav");
    expect(
      within(navigation).queryByText("pages.runs.tabs.causal"),
    ).not.toBeInTheDocument();
  });

  it("renders required-state and action branches in RunDetailLayout", async () => {
    renderNestedRunDetail("/runs");
    expect(screen.getByText("pages.runs.requiredRunId")).toBeInTheDocument();

    useRunInspectorMock.mockReturnValue(
      createSummary({
        pipeline: {
          evaluator: { scores: { total_score: 0.5 }, verdict: "REPLAN_NEEDED" },
          preflight: { diagnostics: [{}], ready_to_run: false },
        },
      }),
    );
    renderNestedRunDetail("/runs/run-1/overview");

    expect(await screen.findByTestId("run-replan-link")).toBeInTheDocument();
  });

  it.each([
    {
      name: "reported ready with an empty diagnostic list",
      preflight: { diagnostics: [], ready_to_run: true },
      status: "common.ready",
      diagnosticCount: "0",
    },
    {
      name: "reported blocked with an empty diagnostic list",
      preflight: { diagnostics: [], ready_to_run: false },
      status: "common.blocked",
      diagnosticCount: "0",
    },
    {
      name: "missing readiness with a received empty diagnostic list",
      preflight: { diagnostics: [] },
      status: "common.unknown",
      diagnosticCount: "0",
    },
    {
      name: "a missing preflight report",
      preflight: undefined,
      status: "common.unknown",
      diagnosticCount: "unknown",
    },
    {
      name: "missing diagnostics on a reported blocked result",
      preflight: { ready_to_run: false },
      status: "common.blocked",
      diagnosticCount: "unknown",
    },
  ])(
    "renders $name without inferring missing values",
    async ({ preflight, status, diagnosticCount }) => {
      const summary = createSummary();
      useRunInspectorMock.mockReturnValue(
        createSummary({
          pipeline: { ...summary.pipeline, preflight },
        }),
      );

      renderNestedRunDetail("/runs/run-1/overview");

      expect(
        await screen.findByTestId("run-preflight-status"),
      ).toHaveTextContent(status);
      expect(
        screen.getByTestId("run-preflight-diagnostic-count"),
      ).toHaveAttribute("data-count", diagnosticCount);
      expect(
        screen.getByTestId("run-preflight-diagnostic-count"),
      ).toHaveTextContent(
        diagnosticCount === "unknown"
          ? "common.unknown"
          : `pages.runs.diagnosticsCount:{"count":"${diagnosticCount}"}`,
      );
    },
  );

  it("scrolls a permitted registered selection to its mounted owner", async () => {
    const scroll = captureScrollIntoView();
    try {
      useRunInspectorMock.mockReturnValue(createSummary());
      renderNestedRunDetail("/runs/run-1/overview?surface=reading-onboarding");

      const target = await screen.findByTestId("reading-onboarding-panel");
      await waitFor(() => expect(scroll.targets).toEqual([target]));
      window.dispatchEvent(new Event("pageshow"));
      await waitFor(() => expect(scroll.targets).toEqual([target, target]));
      expect(scroll.options[1]).toEqual({
        behavior: "instant",
        block: "start",
      });
    } finally {
      scroll.restore();
    }
  });

  it("does not scroll to a mounted selection denied by an ancestor permission", async () => {
    const scroll = captureScrollIntoView();
    try {
      useRunInspectorMock.mockReturnValue(createSummary());
      useAuthzDecisionMock.mockReturnValue({
        can: (permission: string) => permission !== "evidence.review",
        isWorkspaceAllowed: () => true,
        kind: "verified",
      });
      renderNestedRunDetail("/runs/run-1/overview?surface=coverage-map");

      expect(
        await screen.findByTestId("coverage-caveat-panel"),
      ).toBeInTheDocument();
      expect(scroll.targets).toEqual([]);
    } finally {
      scroll.restore();
    }
  });

  it("denies protected run controls while keeping permission-free run chrome", async () => {
    useAuthzMock.mockReturnValue(null);
    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });
    useRunInspectorMock.mockReturnValue(
      createSummary({
        pipeline: {
          evaluator: { scores: { total_score: 0.5 }, verdict: "REPLAN_NEEDED" },
          preflight: { diagnostics: [{}], ready_to_run: false },
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    expect(
      await screen.findByTestId("run-tab-link-overview"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-tab-link-causal")).toBeInTheDocument();
    expect(screen.getByTestId("run-tab-link-artifacts")).toBeInTheDocument();
    expect(
      screen.queryByTestId("run-tab-link-governance"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("run-tab-link-evidence"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "pages.runs.openEvidence" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "pages.runs.openEvidence" }),
    ).toBeDisabled();
    expect(screen.getByTestId("run-replan-link")).toBeDisabled();
    expect(
      screen.queryByRole("link", { name: "pages.runs.auditReport" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "pages.runs.auditReport" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("link", { name: "pages.runs.openDeck" }),
    ).toBeInTheDocument();
  });

  it("keeps the selected decision manifest profile in its breadcrumb link", async () => {
    const selectedRef: EvidenceArtifactRef = {
      artifact_id: "artifact-shared",
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
    };
    useRunInspectorMock.mockReturnValue(selectedDecisionSummary(selectedRef));

    renderNestedRunDetail("/runs/run-1/overview");

    const link = await screen.findByRole("link", {
      name: "pages.runs.decisionArtifact",
    });
    const selectedRoute = selectedArtifactRoute(link);
    expect({
      pathname: selectedRoute.pathname,
      tab: selectedRoute.searchParams.get("tab"),
      artifactRefKey: selectedRoute.searchParams.get("artifactRefKey"),
      view: selectedRoute.searchParams.get("view"),
    }).toEqual({
      pathname: `/artifacts/${selectedRef.artifact_id}`,
      tab: "content",
      artifactRefKey: evidenceArtifactRefKey(selectedRef),
      view: null,
    });
  });

  it("denies protected bootstrap tabs while keeping fixed bootstrap tabs", async () => {
    useAuthzMock.mockReturnValue(null);
    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: null,
        runBootstrapPending: true,
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const navigation = await screen.findByTestId("run-tab-nav");
    expect(
      within(navigation).getByText("pages.runs.tabs.overview"),
    ).toBeInTheDocument();
    expect(
      within(navigation).getByText("pages.runs.tabs.causal"),
    ).toBeInTheDocument();
    expect(
      within(navigation).getByText("pages.runs.tabs.artifacts"),
    ).toBeInTheDocument();
    expect(
      within(navigation).queryByText("pages.runs.tabs.governance"),
    ).not.toBeInTheDocument();
    expect(
      within(navigation).queryByText("pages.runs.tabs.evidence"),
    ).not.toBeInTheDocument();
  });

  it("keeps novel owner grades neutral and does not infer replanning from their labels", async () => {
    const summary = createSummary();
    useRunInspectorMock.mockReturnValue(
      createSummary({
        decisionView: {
          ...summary.decisionView,
          verdict: "future-packet-grade",
        },
        pipeline: {
          ...summary.pipeline,
          evaluator: {
            ...summary.pipeline.evaluator,
            verdict: "REPLAN_FUTURE_OWNER_GRADE",
          },
          preflight: { diagnostics: [], ready_to_run: true },
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    expect(await screen.findByTestId("run-evaluator-grade")).toHaveTextContent(
      "REPLAN_FUTURE_OWNER_GRADE",
    );
    expect(screen.getByTestId("run-evaluator-grade")).toHaveAttribute(
      "data-owner-verdict-diagnostic",
      "REPLAN_FUTURE_OWNER_GRADE",
    );
    expect(screen.getByTestId("run-packet-grade")).toHaveTextContent(
      "common.unknownDecisionGrade",
    );
    expect(screen.getByTestId("run-packet-grade")).not.toHaveTextContent(
      "future-packet-grade",
    );
    expect(screen.queryByTestId("run-replan-link")).not.toBeInTheDocument();
  });

  it("keeps an absent decision packet unknown when the evaluator approves", async () => {
    const summary = createSummary();
    useRunInspectorMock.mockReturnValue(
      createSummary({
        decisionHeadline: "common.unknown",
        decisionView: null,
        pipeline: {
          ...summary.pipeline,
          evaluator: { ...summary.pipeline.evaluator, verdict: "APPROVE" },
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const evaluatorGrade = await screen.findByTestId("run-evaluator-grade");
    expect(evaluatorGrade).toHaveTextContent("APPROVE");
    expect(evaluatorGrade).toHaveAttribute(
      "data-owner-verdict-diagnostic",
      "APPROVE",
    );
    expect(screen.getByTestId("run-packet-grade")).toHaveTextContent(
      "common.unknownDecisionGrade",
    );
    expect(
      within(screen.getByTestId("run-decision-packet")).getAllByText(
        "common.unknown",
      ).length,
    ).toBeGreaterThan(1);
  });

  it("keeps packet rejection separate from evaluator approval", async () => {
    const summary = createSummary();
    useRunInspectorMock.mockReturnValue(
      createSummary({
        decisionView: { ...summary.decisionView, verdict: "REJECT" },
        pipeline: {
          ...summary.pipeline,
          evaluator: { ...summary.pipeline.evaluator, verdict: "APPROVE" },
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const evaluatorGrade = await screen.findByTestId("run-evaluator-grade");
    const packetGrade = screen.getByTestId("run-packet-grade");
    expect(evaluatorGrade).toHaveAttribute(
      "data-owner-verdict-diagnostic",
      "APPROVE",
    );
    expect(evaluatorGrade).toHaveTextContent("APPROVE");
    expect(packetGrade).toHaveTextContent("common.unknownDecisionGrade");
    expect(packetGrade).not.toHaveTextContent("REJECT");
    expect(
      within(packetGrade).getByRole("group", {
        name: "common.unknownDecisionGrade. common.decisionGradeSource",
      }),
    ).toHaveAttribute("data-owner-decision-grade", "REJECT");
  });

  it("does not label a packet verdict as evaluator output when no evaluator exists", async () => {
    const selectedRef: EvidenceArtifactRef = {
      artifact_id: "artifact-1",
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"e".repeat(64)}`,
    };
    const selectedSummary = selectedDecisionSummary(selectedRef);
    const packetOnlySummary = {
      ...selectedSummary,
      decisionView: { ...selectedSummary.decisionView, verdict: "REJECT" },
      pipeline: { ...selectedSummary.pipeline, evaluator: undefined },
    };
    useRunInspectorMock.mockReturnValue(packetOnlySummary);

    const runDetail = renderNestedRunDetail("/runs/run-1/overview");

    const runEvaluatorGrade = await screen.findByTestId("run-evaluator-grade");
    expect(runEvaluatorGrade).toHaveTextContent("common.unknown");
    expect(runEvaluatorGrade).not.toHaveAttribute(
      "data-owner-verdict-diagnostic",
    );
    expect(screen.getByTestId("run-packet-grade")).toHaveTextContent(
      "common.unknownDecisionGrade",
    );
    expect(screen.getByTestId("run-packet-grade")).not.toHaveTextContent(
      "REJECT",
    );

    runDetail.unmount();
    useRunInspectorMock.mockReturnValue(packetOnlySummary);
    renderRoute("/runs/run-1/overview", "/runs/:runId/:tab", <OverviewTab />);

    const overviewEvaluatorGrade = await screen.findByTestId(
      "overview-evaluator-grade",
    );
    expect(overviewEvaluatorGrade).toHaveTextContent("common.unknown");
    expect(overviewEvaluatorGrade).not.toHaveAttribute(
      "data-owner-verdict-diagnostic",
    );
  });

  it("keeps the open run status label opaque and neutral", async () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: {
          duration_ms: 1_200,
          root_artifacts: [],
          run_id: "run-1",
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed_future",
        },
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    expect(await screen.findByText("completed_future")).toHaveClass(
      "bg-white/65",
      "text-muted",
    );
  });

  it("renders the Atlas decision packet summary in RunDetailLayout", async () => {
    const selectedRef: EvidenceArtifactRef = {
      artifact_id: "artifact-1",
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
    };
    useRunInspectorMock.mockReturnValue({
      ...selectedDecisionSummary(selectedRef),
      coreRunId: "run-1",
    });
    const positive = epochStalenessPositiveFixture();
    useEpochStalenessMock.mockReturnValue({
      data: {
        projection: epochProjection(positive),
        rawBytes: new TextEncoder().encode(JSON.stringify(positive)),
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    renderNestedRunDetail("/runs/run-1/overview");

    expect(useRunPaperMock).not.toHaveBeenCalled();
    expect(screen.queryAllByTestId("run-paper-document")).toHaveLength(0);
    expect(
      await screen.findByTestId("run-decision-packet"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("ambient-telemetry-hud")).toBeInTheDocument();
    expect(screen.getByTestId("ambient-trust-threshold")).toBeInTheDocument();
    expect(
      screen.getByText("pages.runs.decisionPacketHeading"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.runs.impactDeltasTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.runs.strongestEvidenceTitle"),
    ).toBeInTheDocument();
    expect(screen.getByText("pages.runs.uncertaintyTitle")).toBeInTheDocument();
    expect(
      screen.getByTestId("run-detail-uncertainty-visual"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("scientific-depth-panel")).toHaveTextContent(
      "common.unavailable",
    );
    expect(
      screen.getByTestId("public-sector-readiness-panel"),
    ).toHaveTextContent("common.unavailable");
    expect(screen.getByTestId("publication-packet-panel")).toBeInTheDocument();
    expect(screen.getByTestId("signed-epoch-semantics")).toHaveTextContent(
      "current",
    );
    expect(screen.getByTestId("argument-map-panel")).toBeInTheDocument();
    expect(
      screen.getByTestId("deterministic-explanations-panel"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("citation-model-card-panel")).toBeInTheDocument();
    expect(screen.getByTestId("coverage-caveat-panel")).toBeInTheDocument();
    expect(screen.getByTestId("threshold-contract-panel")).toBeInTheDocument();
    expect(screen.getByTestId("glossary-lens-panel")).toBeInTheDocument();
    expect(screen.getByTestId("bureaucratic-forms-panel")).toBeInTheDocument();
    expect(screen.getByTestId("operator-craft-panel")).toBeInTheDocument();
    expect(screen.getByTestId("operator-threshold-dial")).toBeInTheDocument();
    expect(screen.getByTestId("annotation-surface-panel")).toBeInTheDocument();
    expect(screen.getByTestId("evidence-wallet-panel")).toBeInTheDocument();
    expect(screen.getByTestId("reading-onboarding-panel")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("run-detail-uncertainty-visual")).getAllByText(
        "GDP",
      ).length,
    ).toBeGreaterThan(0);
    expect(
      screen.getByText(
        "Inflation Dataset is queued on Explorelane with 82% confidence.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Decision Card")).toBeInTheDocument();
    const selectedRoute = selectedArtifactRoute(
      screen.getByTestId("run-reading-view-link"),
    );
    expect({
      pathname: selectedRoute.pathname,
      tab: selectedRoute.searchParams.get("tab"),
      artifactRefKey: selectedRoute.searchParams.get("artifactRefKey"),
      view: selectedRoute.searchParams.get("view"),
    }).toEqual({
      pathname: `/artifacts/${selectedRef.artifact_id}`,
      tab: "content",
      artifactRefKey: evidenceArtifactRefKey(selectedRef),
      view: "reading",
    });
  });

  it("opens the exact native successor and keeps the historical reading available", async () => {
    const original = {
      artifact_id: `sha256:${"c".repeat(64)}`,
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
    };
    const successor = {
      ...original,
      artifact_id: `sha256:${"e".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"f".repeat(64)}`,
    };
    const summary = selectedDecisionSummary(original);
    useRunInspectorMock.mockReturnValue({
      ...summary,
      run: {
        ...summary.run,
        decision_validity_status: "superseded",
        decision_superseded_by_ref: successor,
      },
    });
    renderNestedRunDetail("/runs/run-1/overview");

    const revisionLink = await screen.findByTestId(
      "run-decision-successor-link",
    );
    const revisionRoute = selectedArtifactRoute(revisionLink);
    const originalRoute = selectedArtifactRoute(
      screen.getByTestId("run-reading-view-link"),
    );
    expect(revisionRoute.pathname).toBe(`/artifacts/${successor.artifact_id}`);
    expect(revisionRoute.searchParams.get("artifactRefKey")).toBe(
      evidenceArtifactRefKey(successor),
    );
    expect(revisionRoute.searchParams.get("view")).toBe("reading");
    expect(originalRoute.searchParams.get("artifactRefKey")).toBe(
      evidenceArtifactRefKey(original),
    );
  });

  it("picks a complete typed 80% interval ahead of unusable 95% bounds", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const decisionView = parseDecisionCardPayload({
      governance: { verdict: "review" },
      simulation_results: { invalid: 0.4, observed: 0.5 },
      uncertainty_bounds: {
        invalid_ci_level: 0.95,
        invalid_lower: 0.8,
        invalid_upper: 0.2,
      },
      uncertainty: {
        intervals_by_metric: {
          observed: {
            lower: 0.2,
            upper: 0.8,
            confidence_level: 0.8,
            interval_semantics: "confidence_interval",
            point: 0.5,
            source: "calibration",
          },
        },
      },
    });
    useRunInspectorMock.mockReturnValue(createSummary({ decisionView }));

    renderNestedRunDetail("/runs/run-1/overview");

    const summary = within(
      await screen.findByTestId("run-detail-uncertainty-visual"),
    );
    const chart = summary.getByRole("img", {
      name: "Observed. Point estimate 0.500. Confidence interval at 80% ranges from 0.20 to 0.80.",
    });
    expect(chart).toBeVisible();
    expect(within(chart).getByText("80% CI")).toBeVisible();
    expect(summary.getAllByRole("img")).toHaveLength(1);
    expect(summary.queryByText(/95%/)).not.toBeInTheDocument();
  });

  it("renders complete untyped bounds with an explicit unknown level and no confidence chart", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const decisionView = parseDecisionCardPayload({
      governance: { verdict: "review" },
      simulation_results: { observed: 0.5 },
      uncertainty_bounds: { observed_lower: 0.2, observed_upper: 0.8 },
    });
    useRunInspectorMock.mockReturnValue(createSummary({ decisionView }));

    renderNestedRunDetail("/runs/run-1/overview");

    const summary = within(
      await screen.findByTestId("run-detail-uncertainty-visual"),
    );
    expect(
      summary.getByText("Reported interval [0.2, 0.8] · Level unknown"),
    ).toBeVisible();
    expect(summary.queryByRole("img")).not.toBeInTheDocument();
  });

  it("label text shape blocker count timestamp and truthiness do not change posture", async () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        blockerCount: 9,
        governancePass: true,
        transportStatus: "verified",
        verifiedAt: "2026-07-31T10:00:00Z",
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const strip = await screen.findByTestId("provenance-strip");
    expect(strip).toHaveTextContent("panels.governance.blockerStatus.blocked");
    expect(
      screen.getByRole("status", {
        name: "panels.governance.blockerStatus.blocked",
      }),
    ).toHaveAttribute("data-governance-blocker-state", "blocked");
    expect(within(strip).queryByLabelText("verified")).not.toBeInTheDocument();
    for (const item of within(strip).getAllByRole("listitem")) {
      expect(item).not.toHaveAttribute("data-intent");
    }
    for (const glyph of within(strip).getAllByRole("img")) {
      expect(glyph).not.toHaveAttribute("data-glyph-intent");
    }
  });

  it.each([
    {
      name: "keeps an unlinked zero unknown",
      payload: { issue_summary: { blocker_count: 0 } },
      state: "unknown",
      source: "unavailable",
      accessibleName: "panels.governance.blockerStatus.reportUnavailable",
    },
    {
      name: "shows an explicit report zero without a pass label",
      payload: {
        issue_summary: { blocker_count: 0, unknown_count: 0 },
        report_ref: {
          artifact_id: "report-zero",
          kind: "scientist.governance_report",
        },
      },
      state: "no_blockers_reported",
      source: "report",
      accessibleName: "panels.governance.blockerStatus.noBlockersReported",
    },
    {
      name: "shows a positive report count as blocked",
      payload: {
        issue_summary: { blocker_count: 2 },
        report_ref: {
          artifact_id: "report-positive",
          kind: "scientist.governance_report",
        },
      },
      state: "blocked",
      source: "report",
      accessibleName: "panels.governance.blockerStatus.blocked",
    },
  ])("Run Detail $name", async ({ payload, state, source, accessibleName }) => {
    const projection = resolveGovernanceBlockerProjection(payload);
    useRunInspectorMock.mockReturnValue(
      createSummary({
        blockerCount: projection.blockerCount,
        governanceBlockerProjection: projection,
      }),
    );

    renderNestedRunDetail("/runs/run-1/overview");

    const status = await screen.findByRole("status", {
      name: accessibleName,
    });
    expect(status).toHaveAttribute("data-governance-blocker-state", state);
    expect(status).toHaveAttribute("data-governance-blocker-source", source);
    expect(screen.queryByText("Governance pass")).not.toBeInTheDocument();
    const strip = within(screen.getByTestId("provenance-strip"));
    for (const label of [accessibleName, "pages.runs.reproducibility"]) {
      expect(strip.getByText(label, { selector: "span" })).toBeVisible();
      expect(strip.getByRole("img", { name: label })).toBeVisible();
    }
    expect(strip.queryAllByText("Replayable")).toHaveLength(0);
  });

  it("blocker counts cannot select provenance clothing", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ blockerCount: 7 }));
    const blockedView = renderNestedRunDetail("/runs/run-1/overview");
    const blockedStrip = await screen.findByTestId("provenance-strip");
    const blockedClothing = within(blockedStrip)
      .getAllByRole("img")
      .map((glyph) => ({
        color: glyph.style.color,
        intent: glyph.getAttribute("data-glyph-intent"),
      }));
    blockedView.unmount();

    useRunInspectorMock.mockReturnValue(createSummary({ blockerCount: 0 }));
    renderNestedRunDetail("/runs/run-1/overview");
    const passingStrip = await screen.findByTestId("provenance-strip");
    const passingClothing = within(passingStrip)
      .getAllByRole("img")
      .map((glyph) => ({
        color: glyph.style.color,
        intent: glyph.getAttribute("data-glyph-intent"),
      }));

    expect(blockedClothing).toEqual(passingClothing);
    expect(
      passingClothing.every(
        ({ color, intent }) => color === "" && intent === null,
      ),
    ).toBe(true);
  });

  it("renders honest-diagnostics operator root cause fields from run projection", async () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        run: {
          duration_ms: 1200,
          operator_diagnostic: {
            authoritative_runtime_state: "failed",
            projection_source: "runtime_run_details",
            owner: "team-policy-semantics",
            phase: "policy_grounding",
            first_blocking_cause: "policy_grounding_matrix_ref_missing",
            upstream_missing_input: "policy_grounding_matrix_ref",
            downstream_impact:
              "Readiness and approval projections remain closed.",
            authority_refs: {
              quality_scorecard: "quality_evidence/quality_scorecard.json",
              runtime_event_log: "sha256:bbbb",
            },
            blocker_overridable: false,
            evidence_refs: ["quality_evidence/policy_grounding_matrix.json"],
            next_diagnostic_command:
              "uv run pytest tests/unit/runtime/quality/test_scorecard.py -q",
          },
          root_artifacts: [
            { artifact_id: "artifact-1", kind: "decision_card" },
          ],
          run_id: "run-1",
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "failed",
        },
      }),
    );
    renderNestedRunDetail("/runs/run-1/overview");

    const diagnosticPanel = await screen.findByTestId(
      "operator-diagnostic-panel",
    );
    expect(
      within(diagnosticPanel).getByText("runtime_run_details"),
    ).toBeInTheDocument();
    expect(within(diagnosticPanel).getByText("failed")).toBeInTheDocument();
    expect(
      within(diagnosticPanel).getByText("team-policy-semantics"),
    ).toBeInTheDocument();
    expect(
      within(diagnosticPanel).getByText("policy_grounding_matrix_ref_missing"),
    ).toBeInTheDocument();
    expect(
      within(diagnosticPanel).getByText("policy_grounding_matrix_ref"),
    ).toBeInTheDocument();
    expect(
      within(diagnosticPanel).getByText(
        "uv run pytest tests/unit/runtime/quality/test_scorecard.py -q",
      ),
    ).toBeInTheDocument();
  });

  it("renders comparison, report, and deck pages", async () => {
    const positive = epochStalenessPositiveFixture();
    useEpochStalenessMock.mockReturnValue({
      data: {
        projection: epochProjection(positive),
        rawBytes: new TextEncoder().encode(JSON.stringify(positive)),
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    renderRoute("/runs/compare", "/runs/compare", <RunComparePage />);
    expect(
      screen.getByText("pages.runs.compare.requiredTitle"),
    ).toBeInTheDocument();

    renderRoute(
      "/runs/compare?base=run-1&target=run-2",
      "/runs/compare",
      <RunComparePage />,
    );
    expect(screen.getByTestId("policy-diff-view")).toBeInTheDocument();
    expect(screen.getAllByText("Employment rate").length).toBeGreaterThan(0);

    renderRoute("/report", "/report", <RunReportPage />);
    expect(
      screen.getByText("pages.runs.report.requiredTitle"),
    ).toBeInTheDocument();

    renderRoute("/runs/run-1/report", "/runs/:runId/report", <RunReportPage />);
    await userEvent.click(
      screen.getByRole("button", { name: "pages.runs.report.printPdf" }),
    );
    expect(window.print).toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "pages.runs.report.exportMachine" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-paper-document")).toHaveTextContent(
      "artifact_missing",
    );
    const runPaperDocument = screen.getByTestId("run-paper-document");
    const statusProjection = within(runPaperDocument).getByTestId(
      "run-paper-status-projection",
    );
    expect(
      within(statusProjection).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("epochChrome.status.not_established");
    const admittedTimeSemantics = within(runPaperDocument).getByTestId(
      "run-paper-time-semantics",
    );
    expect(
      within(admittedTimeSemantics).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("epochChrome.status.current");

    renderRoute("/deck", "/deck", <RunDeckPage />);
    expect(
      screen.getByText("pages.runs.deck.requiredTitle"),
    ).toBeInTheDocument();

    const basisBinding = runPaperBasisBindingFixture();
    const decisionPacketRef = basisBinding.decision_packet_ref;
    if (!decisionPacketRef) {
      throw new Error("The deck fixture must carry its selected packet ref");
    }
    const deckPacket = runPaperPacketFixture({
      basis_binding: {
        ...basisBinding,
        claim_head_content_hash: `sha256:${"f".repeat(64)}`,
      },
    });
    const deckSummary = createSummary();
    useRunInspectorMock.mockReturnValue({
      ...deckSummary,
      artifactRefs: [decisionPacketRef, ...deckSummary.artifactRefs],
      pipeline: {
        ...deckSummary.pipeline,
        decision_packet_ref: decisionPacketRef,
      },
    });
    useRunPaperMock.mockReturnValue({
      data: {
        packet: deckPacket,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(deckPacket)),
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderRoute("/runs/run-1/deck", "/runs/:runId/deck", <RunDeckPage />);
    expect(screen.getByTestId("run-deck-page")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "pages.runs.deck.printPdf" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-deck-slide-evidence")).toBeInTheDocument();
    const runDeckEpochStatuses = within(
      screen.getByTestId("run-deck-root"),
    ).getAllByTestId("time-semantics-epoch-status");
    expect(runDeckEpochStatuses.length).toBeGreaterThan(0);
    for (const epochStatus of runDeckEpochStatuses) {
      expect(epochStatus).toHaveTextContent("epochChrome.status.current");
    }
    expect(
      within(screen.getByTestId("run-deck-page")).queryByText(
        /\b(?:ratify|hold|recommendation)\b/iu,
      ),
    ).not.toBeInTheDocument();
  });

  it("renders reading onboarding as a neutral checklist, never an approval gate", async () => {
    renderNestedRunDetail("/runs/run-1/overview");

    const panel = await screen.findByTestId("reading-onboarding-panel");
    expect(within(panel).queryByText(/approval/iu)).not.toBeInTheDocument();
    expect(
      within(panel).getByTestId("reading-onboarding-progress"),
    ).toHaveAttribute("data-presentation", "interaction-neutral");
    expect(
      within(panel).getByTestId("reading-onboarding-completion-step"),
    ).toHaveAttribute("data-presentation", "interaction-neutral");
  });

  it("keeps one completed reading step partial and local", async () => {
    renderNestedRunDetail("/runs/run-1/overview");
    const panel = await screen.findByTestId("reading-onboarding-panel");
    const completion = within(panel).getByTestId(
      "reading-onboarding-completion-step",
    );
    expect(
      within(completion).getByRole("button", {
        name: "phase36.onboarding.complete",
      }),
    ).toBeDisabled();

    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response(null, { status: 204 }));
    const stepButtons = within(panel).getAllByRole("button", {
      name: "phase36.onboarding.complete",
    });
    expect(stepButtons).toHaveLength(8);
    await userEvent.setup().click(stepButtons[0]!);

    const state = readReadingOnboardingState("run-1", {
      tenantId: "tenant-a",
      userId: "reviewer-a",
    });
    expect(state.completedStepIds).toEqual(["read_decision"]);
    expect(state.completedAt).toBeNull();
    expect(state.auditEvents.map((event) => event.kind)).toEqual([
      "onboarding.step.completed",
    ]);
    expect(
      within(completion).getByRole("button", {
        name: "phase36.onboarding.complete",
      }),
    ).toBeDisabled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rechecks the same reviewer's current permission when reopening a saved checklist", async () => {
    const path = "/runs/run-1/overview?surface=reading-onboarding";
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const reviewerDecision = {
      can: (permission: string) =>
        ["runs.view", "runs.review"].includes(permission),
      isWorkspaceAllowed: () => true,
      kind: "verified",
    };
    useAuthzDecisionMock.mockReturnValue(reviewerDecision);
    const user = userEvent.setup();
    const reviewer = renderNestedRunDetail(path);
    const initialChecklist = await screen.findByTestId(
      "reading-onboarding-panel",
    );
    await user.click(
      within(initialChecklist).getAllByRole("button", {
        name: "phase36.onboarding.complete",
      })[0]!,
    );
    reviewer.unmount();
    const saved = readReadingOnboardingState("run-1", scope);
    expect(saved.completedStepIds).toEqual(["read_decision"]);

    const canViewRun = (permission: string) => permission === "runs.view";
    useAuthzDecisionMock.mockReturnValue({
      can: canViewRun,
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });
    const viewer = renderNestedRunDetail(path);
    const threshold = await screen.findByTestId("operator-threshold-dial");
    expect(screen.getByTestId("run-tab-link-overview")).toBeVisible();
    expect(screen.queryByText("phase36.title")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("reading-onboarding-panel"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("annotation-surface-panel"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("evidence-wallet-panel"),
    ).not.toBeInTheDocument();
    const slider = within(threshold).getByRole("slider");
    const previousThreshold = readReviewerThresholdProfile(scope).threshold;
    slider.focus();
    await user.keyboard("{ArrowRight}");
    expect(readReviewerThresholdProfile(scope).threshold).toBeGreaterThan(
      previousThreshold,
    );
    expect(readReadingOnboardingState("run-1", scope)).toEqual(saved);
    viewer.unmount();

    useAuthzDecisionMock.mockReturnValue(reviewerDecision);
    renderNestedRunDetail(path);
    const checklist = within(
      await screen.findByTestId("reading-onboarding-panel"),
    );
    expect(checklist.getAllByText("phase36.onboarding.done")).toHaveLength(1);
    const completion = within(
      checklist.getByTestId("reading-onboarding-completion-step"),
    ).getByRole("button");
    expect(completion).toBeDisabled();
    expect(readReadingOnboardingState("run-1", scope)).toEqual(saved);

    const fetchSpy = vi.spyOn(globalThis, "fetch");
    try {
      const remainingSteps = checklist
        .getAllByRole("button", { name: "phase36.onboarding.complete" })
        .filter((button) => button !== completion);
      for (const step of remainingSteps) {
        await user.click(step);
      }
      expect(completion).toBeEnabled();
      await user.click(completion);

      const finished = readReadingOnboardingState("run-1", scope);
      expect(finished.completedAt).not.toBeNull();
      expect(finished.completedStepIds).toHaveLength(8);
      expect(finished.completedStepIds).toContain("checklist_complete");
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it("renders OverviewTab with decision, governance, evidence, and timeline sections", () => {
    const selectedRef: EvidenceArtifactRef = {
      artifact_id: "artifact-1",
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"e".repeat(64)}`,
    };
    const summary = selectedDecisionSummary(selectedRef);
    useRunInspectorMock.mockReturnValue({
      ...summary,
      pipeline: {
        ...summary.pipeline,
        evaluator: {
          ...summary.pipeline.evaluator,
          verdict: "future-overview-grade",
        },
      },
    });

    renderRoute("/runs/run-1/overview", "/runs/:runId/:tab", <OverviewTab />);

    expect(screen.getByTestId("run-tab-overview")).toBeInTheDocument();
    expect(screen.getAllByText("Policy summary").length).toBeGreaterThan(0);
    const selectedRoute = selectedArtifactRoute(
      screen.getByTestId("overview-reading-view-link"),
    );
    expect({
      pathname: selectedRoute.pathname,
      tab: selectedRoute.searchParams.get("tab"),
      artifactRefKey: selectedRoute.searchParams.get("artifactRefKey"),
      view: selectedRoute.searchParams.get("view"),
    }).toEqual({
      pathname: `/artifacts/${selectedRef.artifact_id}`,
      tab: "content",
      artifactRefKey: evidenceArtifactRefKey(selectedRef),
      view: "reading",
    });
    expect(screen.getByText("Issue one")).toBeInTheDocument();
    expect(screen.getAllByText("Inflation").length).toBeGreaterThan(0);
    expect(screen.getByText("start")).toBeInTheDocument();
    expect(screen.getByTestId("overview-evaluator-grade")).toHaveTextContent(
      "future-overview-grade",
    );
    expect(screen.getByTestId("overview-evaluator-grade")).toHaveAttribute(
      "data-owner-verdict-diagnostic",
      "future-overview-grade",
    );
    expect(
      screen.getByTestId("overview-scenario-workbench"),
    ).toBeInTheDocument();
    expect(useDepthNCycleBoardProjectionMock).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("governed-depth-projection"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", {
        name: "Open the policy design overview across runs",
      }),
    ).toHaveAttribute("href", "/runs/cycle-board");
  });

  it("hides the global Cycle Board link without runs.review", () => {
    usePermissionMock.mockImplementation(
      (permission: string) => permission !== "runs.review",
    );

    renderRoute("/runs/run-1/overview", "/runs/:runId/:tab", <OverviewTab />);

    expect(useDepthNCycleBoardProjectionMock).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("link", {
        name: "Open the policy design overview across runs",
      }),
    ).not.toBeInTheDocument();
  });

  it("keeps novel and missing governance severity labels opaque and neutral", () => {
    const summary = createSummary();
    useGovernanceDebugMock.mockReturnValue({
      data: {
        debug: {
          ...summary.governance,
          issues: [
            {
              code: "future-severity",
              message: "Future owner label",
              severity: "future_owner_severity",
            },
            {
              code: "missing-severity",
              message: "Missing owner label",
            },
          ],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderRoute("/runs/run-1/overview", "/runs/:runId/:tab", <OverviewTab />);

    expect(
      screen.getByTestId("overview-governance-severity-future-severity"),
    ).toHaveTextContent("future_owner_severity");
    expect(
      screen.getByTestId("overview-governance-severity-future-severity"),
    ).toHaveAttribute("data-presentation", "owner-label-neutral");
    expect(
      screen.getByTestId("overview-governance-severity-missing-severity"),
    ).toHaveTextContent("common.unknown");
    expect(
      screen.getByTestId("overview-governance-severity-missing-severity"),
    ).toHaveAttribute("data-presentation", "owner-label-neutral");
  });

  it("reads evidence by Core ID and preserves alias deep links", () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: "core-attempt-1",
        run: {
          duration_ms: 1200,
          root_artifacts: [],
          run_id: "core-attempt-1",
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed",
        },
      }),
    );
    useRunEvidenceContextMock.mockClear();

    renderRoute(
      "/runs/control-run-alias/evidence",
      "/runs/:runId/:tab",
      <EvidenceTab />,
    );

    expect(screen.getByTestId("run-tab-evidence")).toBeInTheDocument();
    expect(useRunEvidenceContextMock).toHaveBeenCalledWith("core-attempt-1");
    expect(screen.getByTestId("evidence-link-need-need-1")).toHaveAttribute(
      "href",
      expect.stringContaining(
        "/evidence?runId=control-run-alias&focus=need&needId=need-1",
      ),
    );
    expect(
      screen.getByTestId("promotion-action-link-promotion-1"),
    ).toHaveAttribute(
      "href",
      expect.stringContaining(
        "/evidence?runId=control-run-alias&focus=promotion&promotionId=promotion-1",
      ),
    );
    expect(screen.getAllByText("warning-a")).toHaveLength(2);
  });

  it("does not issue evidence or workflow reads while alias identity is unresolved", () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: undefined,
        run: null,
        runBootstrapPending: false,
      }),
    );
    useRunEvidenceContextMock.mockClear();
    useRunWorkflowMock.mockClear();
    useRunTimelineMock.mockClear();
    useRunLineageMock.mockClear();

    const evidence = renderRoute(
      "/runs/control-run-alias/evidence",
      "/runs/:runId/:tab",
      <EvidenceTab />,
    );
    expect(
      screen.getByTestId("run-evidence-core-identity-unavailable"),
    ).toHaveAttribute("role", "status");
    evidence.unmount();

    const workflow = renderRoute(
      "/runs/control-run-alias/workflow",
      "/runs/:runId/:tab",
      <WorkflowTab />,
    );
    expect(screen.getByTestId("run-tab-workflow")).toHaveAttribute(
      "role",
      "status",
    );
    expect(useRunEvidenceContextMock).not.toHaveBeenCalled();
    expect(useRunWorkflowMock).not.toHaveBeenCalled();
    expect(useRunTimelineMock).not.toHaveBeenCalled();
    expect(useRunLineageMock).not.toHaveBeenCalled();
    workflow.unmount();
  });

  it("renders ArtifactsTab and switches the selected artifact", async () => {
    renderRoute("/runs/run-1/artifacts", "/runs/:runId/:tab", <ArtifactsTab />);

    expect(screen.getByTestId("run-tab-artifacts")).toBeInTheDocument();
    expect(screen.getByTestId("artifact-viewer")).toHaveTextContent(
      "decision_card",
    );

    await userEvent.click(
      screen.getByTestId(
        `artifact-card-${encodeURIComponent(evidenceArtifactRefKey({ artifact_id: "artifact-2", kind: "simulation_results" }))}`,
      ),
    );

    await waitFor(() =>
      expect(useArtifactContentMock).toHaveBeenLastCalledWith(
        { artifact_id: "artifact-2", kind: "simulation_results" },
        {
          maxBytes: 262144,
        },
      ),
    );
    expect(
      screen.getByRole("link", { name: "common.openArtifact" }),
    ).toHaveAttribute(
      "href",
      expect.stringContaining(
        "artifactRefKey=%5B%22artifact-2%22%2C%22simulation_results%22",
      ),
    );
  });

  it("keeps same-blob run artifact profiles separately selectable and linked", async () => {
    const firstProfile = `sha256:${"a".repeat(64)}`;
    const secondProfile = `sha256:${"b".repeat(64)}`;
    const refs = [
      {
        artifact_id: "artifact-shared",
        kind: "shared_report",
        media_type: "application/json",
        manifest_profile_sha256: firstProfile,
      },
      {
        artifact_id: "artifact-shared",
        kind: "shared_report",
        media_type: "application/json",
        manifest_profile_sha256: secondProfile,
      },
      {
        artifact_id: "artifact-shared",
        kind: "shared_report_text",
        media_type: "text/plain",
        manifest_profile_sha256: firstProfile,
      },
    ];
    useRunInspectorMock.mockReturnValue(createSummary({ artifactRefs: refs }));

    renderRoute("/runs/run-1/artifacts", "/runs/:runId/:tab", <ArtifactsTab />);

    const firstKey = evidenceArtifactRefKey(refs[0]);
    const secondKey = evidenceArtifactRefKey(refs[1]);
    expect(
      screen.getByTestId(`artifact-card-${encodeURIComponent(firstKey)}`),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId(`artifact-card-${encodeURIComponent(secondKey)}`),
    ).toBeInTheDocument();
    const thirdKey = evidenceArtifactRefKey(refs[2]!);
    expect(
      screen.getByTestId(`artifact-card-${encodeURIComponent(thirdKey)}`),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByTestId(`artifact-card-${encodeURIComponent(secondKey)}`),
    );
    await waitFor(() =>
      expect(useArtifactContentMock).toHaveBeenLastCalledWith(refs[1], {
        maxBytes: 262144,
      }),
    );
    expect(screen.getByTestId("run-artifact-profile")).toHaveTextContent(
      secondProfile,
    );
    const openArtifactHref = screen
      .getByRole("link", { name: "common.openArtifact" })
      .getAttribute("href");
    expect(
      new URL(openArtifactHref ?? "", "http://localhost").searchParams.get(
        "artifactRefKey",
      ),
    ).toBe(evidenceArtifactRefKey(refs[1]!));

    await userEvent.click(
      screen.getByTestId(`artifact-card-${encodeURIComponent(thirdKey)}`),
    );
    await waitFor(() =>
      expect(useArtifactContentMock).toHaveBeenLastCalledWith(refs[2], {
        maxBytes: 262144,
      }),
    );
    expect(screen.getByTestId("artifact-viewer")).toHaveTextContent(
      "shared_report_text",
    );
    expect(screen.getByTestId("run-artifact-profile")).toHaveTextContent(
      firstProfile,
    );
  });

  it("keeps same-ID profile refs distinct in the run evidence link handoff", () => {
    const firstProfile = `sha256:${"a".repeat(64)}`;
    const secondProfile = `sha256:${"b".repeat(64)}`;
    const refs = [
      {
        artifact_id: "artifact-shared",
        kind: "shared_report",
        media_type: "application/json",
        manifest_profile_sha256: firstProfile,
      },
      {
        artifact_id: "artifact-shared",
        kind: "shared_report",
        media_type: "application/json",
        manifest_profile_sha256: secondProfile,
      },
    ];
    useRunInspectorMock.mockReturnValue(
      createSummary({ artifactRefs: refs, coreRunId: "run-1" }),
    );

    renderRoute("/runs/run-1/evidence", "/runs/:runId/:tab", <EvidenceTab />);

    const firstLink = screen.getByTestId(
      `run-evidence-artifact-link-${encodeURIComponent(evidenceArtifactRefKey(refs[0]))}`,
    );
    const secondLink = screen.getByTestId(
      `run-evidence-artifact-link-${encodeURIComponent(evidenceArtifactRefKey(refs[1]))}`,
    );
    expect(
      new URL(
        firstLink.getAttribute("href") ?? "",
        "http://localhost",
      ).searchParams.get("artifactRefKey"),
    ).toBe(evidenceArtifactRefKey(refs[0]));
    expect(
      new URL(
        secondLink.getAttribute("href") ?? "",
        "http://localhost",
      ).searchParams.get("artifactRefKey"),
    ).toBe(evidenceArtifactRefKey(refs[1]));
  });

  it("renders DebugTab with timeline, node debug, and runtime errors", async () => {
    renderRoute("/runs/run-1/debug", "/runs/:runId/:tab", <DebugTab />);

    expect(screen.getByTestId("run-tab-debug")).toBeInTheDocument();
    const timelineTable = screen.getByRole("table");
    expect(
      screen.getByRole("region", { name: "pages.runs.timelineEvents" }),
    ).toHaveAttribute("tabindex", "0");
    expect(
      within(timelineTable).getByText((_content, element) =>
        Boolean(
          element?.tagName === "P" &&
          element.textContent?.includes("pages.runs.timelineIndex"),
        ),
      ),
    ).toBeInTheDocument();
    expect(
      within(timelineTable).queryByText("pages.runs.duration"),
    ).not.toBeInTheDocument();
    expect(
      within(timelineTable).queryByText("pages.runs.started"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("pages.runs.workflowTimelineFallback"),
    ).toHaveAttribute("role", "status");
    expect(screen.getAllByText("start").length).toBeGreaterThan(0);
    expect(await screen.findByTestId("node-debug-panel")).toHaveTextContent(
      "node-a:node-debug",
    );
    expect(await screen.findByTestId("errors-panel")).toHaveTextContent("1");
  });

  it("keeps fallback status unknown when an older server omits notes", async () => {
    useRunNodesMock.mockReturnValue({
      data: { nodes: [{ alias: "node-a" }] },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunErrorsMock.mockReturnValue({
      data: { errors: [] },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderRoute("/runs/run-1/debug", "/runs/:runId/:tab", <DebugTab />);

    expect(
      await screen.findByText("pages.runs.workflowLimitationStatusNotReported"),
    ).toHaveAttribute("role", "status");
  });

  it("renders WorkflowTab with DAG, lineage graph, and missing artifact warning", async () => {
    useRunInspectorMock.mockReturnValue(
      createSummary({
        coreRunId: "core-attempt-1",
        run: {
          duration_ms: 1200,
          root_artifacts: [],
          run_id: "core-attempt-1",
          source_kind: "core_run",
          started_at: "2026-03-09T10:00:00Z",
          status: "completed",
        },
      }),
    );
    useRunWorkflowMock.mockClear();
    useRunTimelineMock.mockClear();
    useRunLineageMock.mockClear();

    renderRoute(
      "/runs/control-run-alias/workflow",
      "/runs/:runId/:tab",
      <WorkflowTab />,
    );

    expect(screen.getByTestId("run-tab-workflow")).toBeInTheDocument();
    expect(useRunWorkflowMock).toHaveBeenCalledWith("core-attempt-1");
    expect(useRunTimelineMock).toHaveBeenCalledWith("core-attempt-1");
    expect(useRunLineageMock).toHaveBeenCalledWith("core-attempt-1");
    expect(
      await screen.findByTestId("run-choreography-panel"),
    ).toHaveTextContent("1");
    expect(await screen.findByTestId("workflow-dag-panel")).toHaveTextContent(
      "control-run-alias",
    );
    expect(await screen.findByTestId("lineage-graph")).toHaveTextContent("2");
    expect(screen.getByText("pages.runs.missingArtifacts")).toBeInTheDocument();
  });

  it("keeps workflow available and exposes a typed lineage authority limitation", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    useRunLineageMock.mockReturnValue({
      data: undefined,
      error: new RuntimeApiRequestError(
        {
          type: "https://polisyos.dev/problems/conflict",
          title: "Authority surface admission blocked",
          status: 409,
          status_code: 409,
          detail:
            "Run lineage blocked or downgraded by composed authority surface admission",
          code: "authority_surface_admission_blocked",
          extensions: {
            authority_surface_decision: {
              surface: "lineage",
              purpose: "runtime_closeout_authority",
              status: "downgraded",
              reason: "authority_purpose_forbidden",
            },
          },
        },
        409,
        "Failed to load lineage for run-1",
      ),
      isError: true,
      isLoading: false,
      isPending: false,
    });

    renderRoute("/runs/run-1/workflow", "/runs/:runId/:tab", <WorkflowTab />);

    expect(await screen.findByTestId("workflow-dag-panel")).toHaveTextContent(
      "run-1",
    );
    const limitation = screen.getByTestId("lineage-admission-limitation");
    expect(limitation).toHaveAttribute("role", "status");
    expect(limitation).toHaveTextContent("authority_surface_admission_blocked");
    expect(limitation).toHaveTextContent("downgraded");
    expect(limitation).toHaveTextContent("authority_purpose_forbidden");
    expect(screen.queryByTestId("lineage-graph")).not.toBeInTheDocument();
  });

  it("keeps unrelated lineage errors visible without hiding the workflow", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    useRunLineageMock.mockReturnValue({
      data: undefined,
      error: new Error("lineage transport failed"),
      isError: true,
      isLoading: false,
      isPending: false,
    });

    renderRoute("/runs/run-1/workflow", "/runs/:runId/:tab", <WorkflowTab />);

    expect(await screen.findByTestId("workflow-dag-panel")).toHaveTextContent(
      "run-1",
    );
    expect(screen.getByTestId("lineage-load-error")).toHaveAttribute(
      "role",
      "alert",
    );
    expect(screen.getByTestId("lineage-load-error")).toHaveTextContent(
      "lineage transport failed",
    );
    expect(screen.queryByTestId("lineage-graph")).not.toBeInTheDocument();
  });

  it("renders CausalTab as an editable draft atlas when no DAG artifact exists", async () => {
    const rendered = renderRoute(
      "/runs/run-1/causal",
      "/runs/:runId/:tab",
      <CausalTab />,
    );

    expect(
      await screen.findByTestId("causal-atlas-editor"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("causal-graph-canvas")).toHaveTextContent(
      "2:1:0",
    );
    expect(screen.getByText("phase32.causal.draft")).toBeInTheDocument();

    await userEvent.type(
      screen.getByLabelText("phase32.causal.nodeLabel"),
      "Mediator",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "phase32.causal.addNode" }),
    );
    expect(screen.getByTestId("causal-graph-canvas")).toHaveTextContent(
      "3:1:0",
    );

    rendered.unmount();
    renderRoute("/runs/run-1/causal", "/runs/:runId/:tab", <CausalTab />);

    expect(await screen.findByTestId("causal-graph-canvas")).toHaveTextContent(
      "3:1:0",
    );
  });

  it("blocks a causal deep link when the rollout flag is false and restores it when true", async () => {
    const runDetailRoute = runsRoutes.find(
      (route) => route.path === "runs/:runId",
    );
    const causalRoute = runDetailRoute?.children?.find(
      (route) => route.path === "causal",
    );
    if (!causalRoute?.element) {
      throw new Error("causal route element missing");
    }

    const renderGate = () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      return render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={["/runs/run-1/causal"]}>
            <Suspense fallback={<div>loading</div>}>
              <Routes>
                <Route
                  path="/runs/:runId/causal"
                  element={causalRoute.element}
                />
                <Route
                  path="/runs/:runId/overview"
                  element={<div data-testid="causal-rollout-unavailable" />}
                />
              </Routes>
            </Suspense>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    };

    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({ enableCausalGraph: false }),
    });
    const blocked = renderGate();
    expect(
      await screen.findByTestId("causal-rollout-unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("causal-atlas-editor")).not.toBeInTheDocument();
    blocked.unmount();

    useFeatureFlagsMock.mockReturnValue({ flags: buildFeatureFlags() });
    renderGate();
    expect(
      await screen.findByTestId("causal-atlas-editor"),
    ).toBeInTheDocument();
  });

  it("removes the overview what-if workbench when its rollout flag is false", () => {
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({ enableWhatIfAnalysis: false }),
    });

    renderRoute("/runs/run-1/overview", "/runs/:runId/:tab", <OverviewTab />);

    expect(
      screen.queryByTestId("overview-scenario-workbench"),
    ).not.toBeInTheDocument();
  });

  it("renders AgentsTab and GovernanceTab through lazy panels", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    renderRoute("/runs/run-1/agents", "/runs/:runId/:tab", <AgentsTab />);
    expect(await screen.findByTestId("agent-pipeline-panel")).toHaveTextContent(
      "nl",
    );

    renderRoute(
      "/runs/run-1/governance",
      "/runs/:runId/:tab",
      <GovernanceTab />,
    );
    expect(await screen.findByTestId("governance-report")).toHaveTextContent(
      "ready",
    );
    expect(screen.getByTestId("dispute-registry-panel")).toHaveTextContent(
      "Issue one",
    );
    expect(
      screen.getByTestId("public-sector-readiness-panel"),
    ).toBeInTheDocument();
  });

  it("renders both producer-bound panels with their sanctioned refusal", () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    useRunAuthorityValuesMock.mockImplementation(
      (_runId: string, surface: string) => ({
        sensitivityDiagnostics: [],
        stressScenarios: [],
        values: [
          {
            detail: `${surface} producer refusal`,
            ownerSurface: null,
            refusalCode: "no_runtime_producer",
            state: "refused",
            valueId: `${surface}.no_runtime_producer`,
          },
        ],
      }),
    );
    renderNestedRunDetail("/runs/run-1/overview");

    expect(
      screen.getByTestId("public-sector-readiness-panel"),
    ).toHaveTextContent("readiness producer refusal");
    expect(screen.getByTestId("scientific-depth-panel")).toHaveTextContent(
      "scientific producer refusal",
    );
    expect(useRunAuthorityValuesMock).toHaveBeenCalledWith(
      "run-1",
      "readiness",
    );
    expect(useRunAuthorityValuesMock).toHaveBeenCalledWith(
      "run-1",
      "scientific",
    );
  });

  it("renders the producer's public-sector refusal in Governance", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    useRunAuthorityValuesMock.mockImplementation(
      (runId: string, surface: string) => ({
        sensitivityDiagnostics: [],
        stressScenarios: [],
        values:
          runId === "run-1" && surface === "readiness"
            ? [
                {
                  detail: "readiness producer refusal",
                  ownerSurface: null,
                  refusalCode: "no_runtime_producer",
                  state: "refused",
                  valueId: "readiness.no_runtime_producer",
                },
              ]
            : [],
      }),
    );
    renderRoute(
      "/runs/run-1/governance",
      "/runs/:runId/:tab",
      <GovernanceTab />,
    );

    expect(
      await screen.findByTestId("public-sector-readiness-panel"),
    ).toHaveTextContent("readiness producer refusal");
  });

  it("persists locally added dispute objections across governance remounts", async () => {
    useRunInspectorMock.mockReturnValue(createSummary({ coreRunId: "run-1" }));
    const rendered = renderRoute(
      "/runs/run-1/governance",
      "/runs/:runId/:tab",
      <GovernanceTab />,
    );

    await userEvent.type(
      await screen.findByLabelText("phase32.disputes.titleLabel"),
      "Reviewer objection",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "phase32.disputes.add" }),
    );

    expect(screen.getByTestId("dispute-registry-panel")).toHaveTextContent(
      "Reviewer objection",
    );

    rendered.unmount();
    renderRoute(
      "/runs/run-1/governance",
      "/runs/:runId/:tab",
      <GovernanceTab />,
    );

    expect(
      await screen.findByTestId("dispute-registry-panel"),
    ).toHaveTextContent("Reviewer objection");
  });
});
