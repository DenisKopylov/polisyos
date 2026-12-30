import { useMutation } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import type { ReactElement } from "react";

import { runtimeApiClient } from "@/api/client";
import { RuntimeApiRequestError } from "@/api/http";
import type {
  DataDiscoverRequest,
  DataDiscoverResponse,
} from "@/api/hooks/useDiscoverDataSources";
import type {
  DataPreviewRequest,
  DataPreviewResponse,
} from "@/api/hooks/usePreviewFetchPlan";
import type {
  DataResolveRequest,
  DataResolveResponse,
} from "@/api/hooks/useResolveDataNeeds";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import type {
  RunEvidenceContext,
  RunEvidencePlan,
} from "@/shared/lib/domain/evidence";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

const {
  approveMock,
  usePermissionMock,
  useReviewCollaborationEnabledMock,
  useReviewCollaborationSurfaceMock,
  discoverMutateMock,
  previewMutateMock,
  rejectMock,
  resolveMutateMock,
  useDataIndexStatsMock,
  useDataPromotionCandidatesMock,
  useDiscoverDataSourcesMock,
  usePreviewFetchPlanMock,
  useLivePromotionDecisionMock,
  useResolveDataNeedsMock,
  localeState,
} = vi.hoisted(() => ({
  approveMock: vi.fn(),
  usePermissionMock: vi.fn(),
  useReviewCollaborationEnabledMock: vi.fn(),
  useReviewCollaborationSurfaceMock: vi.fn(),
  discoverMutateMock: vi.fn(),
  previewMutateMock: vi.fn(),
  rejectMock: vi.fn(),
  resolveMutateMock: vi.fn(),
  useDataIndexStatsMock: vi.fn(),
  useDataPromotionCandidatesMock: vi.fn(),
  useDiscoverDataSourcesMock: vi.fn(),
  usePreviewFetchPlanMock: vi.fn(),
  useLivePromotionDecisionMock: vi.fn(),
  useResolveDataNeedsMock: vi.fn(),
  localeState: { value: "en" as "en" | "uk" },
}));

vi.mock("@/api/hooks/useDataIndexStats", () => ({
  useDataIndexStats: (...args: unknown[]) => useDataIndexStatsMock(...args),
}));

vi.mock("@/api/hooks/useDataPromotionCandidates", () => ({
  useDataPromotionCandidates: (...args: unknown[]) =>
    useDataPromotionCandidatesMock(...args),
}));

vi.mock("@/api/hooks/useDiscoverDataSources", () => ({
  useDiscoverDataSources: (...args: unknown[]) =>
    useDiscoverDataSourcesMock(...args),
}));

vi.mock("@/api/hooks/usePreviewFetchPlan", () => ({
  usePreviewFetchPlan: (...args: unknown[]) => usePreviewFetchPlanMock(...args),
}));

vi.mock("@/api/hooks/useResolveDataNeeds", () => ({
  useResolveDataNeeds: (...args: unknown[]) => useResolveDataNeedsMock(...args),
}));

vi.mock("@/features/evidence/hooks/useLivePromotionDecision", () => ({
  useLivePromotionDecision: (...args: unknown[]) =>
    useLivePromotionDecisionMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/app/authz/AuthzProvider")
  >("@/app/authz/AuthzProvider");
  return {
    ...actual,
    usePermission: (...args: unknown[]) => usePermissionMock(...args),
    useReviewCollaborationEnabled: (...args: unknown[]) =>
      useReviewCollaborationEnabledMock(...args),
  };
});

vi.mock("@/app/realtime/useReviewCollaborationSurface", () => ({
  useReviewCollaborationSurface: (...args: unknown[]) =>
    useReviewCollaborationSurfaceMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => ({
      locale: localeState.value,
      label: (
        _namespace: string,
        value: string | null | undefined,
        fallback: string,
      ) => fallback ?? value ?? "",
      t: (key: string, payload?: Record<string, unknown>) =>
        payload ? `${key}:${JSON.stringify(payload)}` : key,
    }),
  };
});

import DataIntelligencePanel from "@/features/evidence/components/DataIntelligencePanel";

const previewPlan = {
  connector_id: "primary-A",
  dataset_id: "requested-series",
  date_end: "2024",
  fallbacks: [{ connector_id: "fallback-B", dataset_id: "returned-series" }],
  metric_id: "inflation",
  plan_id: "same-plan-id",
  quality_min: 0.8,
  source_lane: "fastlane",
} satisfies DataPreviewRequest["fetch_plan"];

function previewResponse(
  fields: Partial<DataPreviewResponse["preview"]> = {},
): DataPreviewResponse {
  return {
    meta: {
      generated_at: "2026-03-10T08:00:00Z",
      request_id: "req_0123456789abcdef",
      source_kinds: [],
    },
    preview: {
      connector_id: "fallback-B",
      dataset_id: "returned-series",
      completeness: 0.9,
      coverage_ok: true,
      quality_min: 0.8,
      row_count: 12,
      status: "ok",
      ...fields,
    },
  };
}

function setResolvedPreviewPlan(plan: DataPreviewRequest["fetch_plan"]) {
  useResolveDataNeedsMock.mockReturnValue({
    data: { fetch_plans: [plan], candidates: [], warnings: [] },
    error: null,
    isPending: false,
    mutate: resolveMutateMock,
  });
}

function useControlledPreviewMutation(
  mutationFn: (request: DataPreviewRequest) => Promise<DataPreviewResponse>,
) {
  return useMutation({ mutationFn });
}

function readExport(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("Failed to read the download"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

function mountEvidencePanel(panel: ReactElement) {
  const inWorkspace = (content: ReactElement) => (
    <WorkspaceBoundary workspaceKey="evidenceFabric">
      {content}
    </WorkspaceBoundary>
  );
  const view = renderWithProviders(inWorkspace(panel), {
    interactiveProviders: true,
  });
  return {
    ...view,
    rerender: (content: ReactElement) => view.rerender(inWorkspace(content)),
  };
}

async function renderEvidencePanel(panel = <DataIntelligencePanel />) {
  const view = mountEvidencePanel(panel);
  await screen.findByTestId("evidence-discover");
  return view;
}

describe("DataIntelligencePanel", () => {
  beforeEach(() => {
    localeState.value = "en";
    approveMock.mockReset();
    usePermissionMock.mockReset();
    useReviewCollaborationEnabledMock.mockReset();
    useReviewCollaborationSurfaceMock.mockReset();
    discoverMutateMock.mockReset();
    previewMutateMock.mockReset();
    rejectMock.mockReset();
    resolveMutateMock.mockReset();
    useDataIndexStatsMock.mockReset();
    useDataPromotionCandidatesMock.mockReset();
    useDiscoverDataSourcesMock.mockReset();
    usePreviewFetchPlanMock.mockReset();
    useLivePromotionDecisionMock.mockReset();
    useResolveDataNeedsMock.mockReset();
    usePermissionMock.mockReturnValue(true);
    useReviewCollaborationEnabledMock.mockReturnValue(false);
    useReviewCollaborationSurfaceMock.mockReturnValue({
      cursors: [],
      isLockedByAnother: false,
      lock: null,
      participants: [],
      status: "idle",
    });

    useDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          docs_added_last_run: 4,
          index_docs_total: 42,
          index_size_bytes: 2_048,
          indexed_sources: 3,
          last_updated: "2026-03-10T08:00:00Z",
        },
      },
      error: null,
      isLoading: false,
    });
    useDataPromotionCandidatesMock.mockReturnValue({
      data: {
        candidates: [
          {
            confidence: 0.82,
            connector_id: "world-bank",
            created_at: "2026-03-10T10:00:00Z",
            dataset_id: "inflation",
            metric_id: "inflation",
            promotion_id: "promotion-1",
            source_lane: "fastlane",
            status: "pending",
          },
        ],
      },
      error: null,
      isLoading: false,
    });
    useResolveDataNeedsMock.mockReturnValue({
      data: {
        candidates: [],
        fetch_plans: [
          {
            connector_id: "world-bank",
            dataset_id: "inflation",
            fallbacks: [],
            metric_id: "inflation",
            plan_id: "plan-1",
            quality_min: 0.8,
            source_lane: "fastlane",
          },
        ],
        warnings: ["Review source freshness"],
      },
      error: null,
      isPending: false,
      mutate: resolveMutateMock,
    });
    useDiscoverDataSourcesMock.mockReturnValue({
      data: {
        candidates: [
          {
            candidate_id: "discover-1",
            confidence: 0.77,
            connector_id: "world-bank",
            dataset_id: "inflation",
            metric_id: "inflation",
          },
        ],
        docs_fetched_total: 6,
      },
      error: null,
      isPending: false,
      isSuccess: true,
      mutate: discoverMutateMock,
    });
    previewMutateMock.mockResolvedValue(previewResponse());
    usePreviewFetchPlanMock.mockReturnValue({
      mutateAsync: previewMutateMock,
    });
    useLivePromotionDecisionMock.mockReturnValue({
      approve: approveMock,
      approveError: null,
      isDecisionPending: () => false,
      reject: rejectMock,
      rejectError: null,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    { mode: "workspace", queueScope: "workspace", useRunContext: false },
    { mode: "context", queueScope: "run_context", useRunContext: true },
    { mode: "context", queueScope: "workspace", useRunContext: false },
  ] as const)(
    "exports stable candidate IDs, UTC creation times and $queueScope in $mode mode",
    async ({ mode, queueScope, useRunContext }) => {
      const user = userEvent.setup();
      const createObjectURL = vi
        .spyOn(URL, "createObjectURL")
        .mockReturnValue("blob:queue");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
      const downloads: string[] = [];
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
        function (this: HTMLAnchorElement) {
          downloads.push(this.download);
        },
      );

      const baseCandidate = {
        connectorId: "world-bank",
        confidence: 0.82,
        datasetId: "inflation",
        matchedPlanId: null,
        metadata: {},
        metricId: "inflation",
        profileId: null,
        signals: [],
        sourceLane: "fastlane",
        status: "pending",
      };
      const promotionCandidates = [
        {
          ...baseCandidate,
          promotionId: "promotion-1",
          createdAt: "2026-03-10T12:00:00.123456+02:00",
        },
        {
          ...baseCandidate,
          promotionId: "promotion-2",
          createdAt: "2026-03-10T10:30:00Z",
        },
        {
          ...baseCandidate,
          promotionId: "promotion-3",
          createdAt: "2026-03-10T11:00:00",
        },
        {
          ...baseCandidate,
          promotionId: "promotion-4",
          createdAt: "2026-03-10T12:00:00.1234+02:00",
        },
      ];
      const runContext: RunEvidenceContext = {
        runId: "run-queue",
        sourceKind: "runtime.run_evidence_context",
        dataNeeds: [],
        executionPlanRef: null,
        evidenceBundleRef: null,
        fetchPlans: [],
        inputBindingsRef: null,
        promotionCandidates,
        relatedArtifacts: [],
        warnings: [],
        dataSnapshotRef: null,
        dataViewRequestProfileStatus: "not_established",
        dataViewRequestRef: null,
        fabricRetrievalTraceRef: null,
        materializationRefs: {},
        productionDataEvidenceContext: {},
      };
      useDataPromotionCandidatesMock.mockReturnValue({
        data: {
          candidates: (!useRunContext
            ? promotionCandidates
            : [
                {
                  ...baseCandidate,
                  promotionId: "foreign-queue",
                  createdAt: null,
                },
              ]
          ).map((row) => ({
            promotion_id: row.promotionId,
            created_at: row.createdAt,
            connector_id: row.connectorId,
            confidence: row.confidence,
            dataset_id: row.datasetId,
            metric_id: row.metricId,
            source_lane: row.sourceLane,
            status: row.status,
          })),
        },
        error: null,
        isLoading: false,
      });
      const runId = mode === "context" ? runContext.runId : null;
      const queueRunId = useRunContext ? runContext.runId : null;
      await renderEvidencePanel(
        <DataIntelligencePanel
          mode={mode}
          runId={runId}
          runContext={useRunContext ? runContext : null}
        />,
      );

      expect(screen.getByTestId("promotion-row-promotion-1")).toHaveTextContent(
        '"createdAt":"2026-03-10T10:00:00.123456Z"',
      );
      expect(screen.getByTestId("promotion-row-promotion-2")).toHaveTextContent(
        '"createdAt":"2026-03-10T10:30:00.000Z"',
      );
      expect(screen.getByTestId("promotion-row-promotion-3")).toHaveTextContent(
        '"createdAt":"common.unknown"',
      );
      expect(screen.getByTestId("promotion-row-promotion-4")).toHaveTextContent(
        '"createdAt":"2026-03-10T10:00:00.1234Z"',
      );

      await user.click(
        screen.getByRole("button", { name: "common.exportCsv" }),
      );
      await user.click(
        screen.getByRole("button", { name: "common.exportJson" }),
      );

      expect(downloads).toEqual([
        "evidence-promotion-queue.csv",
        "evidence-promotion-queue.json",
      ]);
      const csv = await readExport(createObjectURL.mock.calls[0][0] as Blob);
      expect(csv.split("\n")).toEqual([
        "metric,connector,dataset,status,confidence,promotion_id,created_at_utc,queue_scope,run_id",
        `inflation,world-bank,inflation,pending,0.82,promotion-1,2026-03-10T10:00:00.123456Z,${queueScope},${queueRunId ?? ""}`,
        `inflation,world-bank,inflation,pending,0.82,promotion-2,2026-03-10T10:30:00.000Z,${queueScope},${queueRunId ?? ""}`,
        `inflation,world-bank,inflation,pending,0.82,promotion-3,,${queueScope},${queueRunId ?? ""}`,
        `inflation,world-bank,inflation,pending,0.82,promotion-4,2026-03-10T10:00:00.1234Z,${queueScope},${queueRunId ?? ""}`,
      ]);
      const json = await readExport(createObjectURL.mock.calls[1][0] as Blob);
      expect(JSON.parse(json)).toMatchObject({
        mode,
        promotions: promotionCandidates,
        queue_scope: queueScope,
        queue_run_id: queueRunId,
        runId,
      });
    },
  );

  it("renders workspace intelligence controls and dispatches resolve, discover, preview, and promotion actions", async () => {
    const user = userEvent.setup();
    await renderEvidencePanel();

    expect(
      screen.getByText("pages.evidence.sourceAtlasTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.evidence.knowledgeWeaveTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.evidence.promotionReviewTitle"),
    ).toBeInTheDocument();

    await user.type(
      screen.getByLabelText("panels.dataIntelligence.metric"),
      "inflation",
    );
    await user.type(
      screen.getByLabelText("panels.dataIntelligence.geography"),
      "USA",
    );
    await user.clear(
      screen.getByLabelText("panels.dataIntelligence.timeStart"),
    );
    await user.type(
      screen.getByLabelText("panels.dataIntelligence.timeStart"),
      "2015",
    );
    await user.selectOptions(
      screen.getByLabelText("panels.dataIntelligence.granularity"),
      "monthly",
    );
    await user.selectOptions(
      screen.getByLabelText("panels.dataIntelligence.retrievalMode"),
      "fastlane",
    );
    const exploreFallbackSwitch = screen.getByRole("switch", {
      name: "panels.dataIntelligence.allowExploreFallback",
    });
    expect(exploreFallbackSwitch).toHaveAttribute("aria-checked", "true");
    await user.click(exploreFallbackSwitch);
    expect(exploreFallbackSwitch).toHaveAttribute("aria-checked", "false");

    await user.click(screen.getByTestId("evidence-resolve"));
    await user.click(screen.getByTestId("evidence-discover"));
    const previewButton = screen.getByRole("button", {
      name: "panels.dataIntelligence.preview",
    });
    expect(previewButton).toHaveClass("rounded-[var(--radius-pill)]");
    await user.click(previewButton);

    await user.type(
      screen.getByLabelText("panels.dataIntelligence.decisionReason"),
      "Promote the strongest evidence",
    );
    await user.click(screen.getByTestId("promotion-approve-promotion-1"));
    const approveDialog = screen.getByRole("alertdialog");
    await user.click(
      within(approveDialog).getByRole("button", {
        name: "panels.dataIntelligence.approve",
      }),
    );
    await user.click(screen.getByTestId("promotion-reject-promotion-1"));
    const rejectDialog = screen.getByRole("alertdialog");
    await user.click(
      within(rejectDialog).getByRole("button", {
        name: "panels.dataIntelligence.reject",
      }),
    );

    expect(resolveMutateMock).toHaveBeenCalledWith({
      allow_explore_fallback: false,
      data_needs: [
        expect.objectContaining({
          geography: "USA",
          granularity: "monthly",
          metric: "inflation",
          purpose: "data_intelligence_ui",
          time_start: "2015",
        }),
      ],
      mode: "fastlane",
    });
    expect(discoverMutateMock).toHaveBeenCalledWith({
      cost_budget_usd: 0,
      data_needs: [
        expect.objectContaining({
          metric: "inflation",
        }),
      ],
      max_candidates_total: 50,
      max_discovery_calls_per_source: 25,
      max_sources_per_query: 5,
      time_budget_ms: 5000,
    });
    expect(previewMutateMock).toHaveBeenCalledWith({
      allow_fallback: true,
      fetch_plan: expect.objectContaining({
        connector_id: "world-bank",
        dataset_id: "inflation",
        metric_id: "inflation",
        plan_id: "plan-1",
      }),
    });
    expect(approveMock).toHaveBeenCalledWith({
      promotionId: "promotion-1",
      reason: "Promote the strongest evidence",
    });
    expect(rejectMock).toHaveBeenCalledWith({
      promotionId: "promotion-1",
      reason: "Promote the strongest evidence",
    });
    expect(screen.getByText("Review source freshness")).toBeInTheDocument();
    expect(screen.getAllByText(/world-bank/).length).toBeGreaterThan(0);
  }, 15_000);

  it("keeps canceled promotion reasons with their candidate after queue reorder", async () => {
    const user = userEvent.setup();
    let candidates = [
      {
        confidence: 0.82,
        connector_id: "world-bank",
        created_at: "2026-03-10T10:00:00Z",
        dataset_id: "dataset-a",
        metric_id: "metric-a",
        promotion_id: "promotion-a",
        source_lane: "fastlane",
        status: "pending",
      },
      {
        confidence: 0.82,
        connector_id: "world-bank",
        created_at: "2026-03-10T11:00:00Z",
        dataset_id: "dataset-b",
        metric_id: "metric-b",
        promotion_id: "promotion-b",
        source_lane: "fastlane",
        status: "pending",
      },
    ];
    useDataPromotionCandidatesMock.mockImplementation(() => ({
      data: { candidates },
      error: null,
      isLoading: false,
    }));

    const view = await renderEvidencePanel();
    const rowA = screen.getByTestId("promotion-row-promotion-a");
    await user.type(
      within(rowA).getByLabelText("panels.dataIntelligence.decisionReason"),
      "Reason for A",
    );
    await user.click(screen.getByTestId("promotion-approve-promotion-a"));

    const canceledDialog = screen.getByRole("alertdialog");
    expect(canceledDialog).toHaveTextContent(
      "panels.dataIntelligence.decisionReason: Reason for A",
    );
    await user.click(
      within(canceledDialog).getByRole("button", { name: "common.cancel" }),
    );
    expect(approveMock).not.toHaveBeenCalled();

    candidates = [candidates[1]!, candidates[0]!];
    view.rerender(<DataIntelligencePanel />);

    const reorderedRowA = screen.getByTestId("promotion-row-promotion-a");
    const reorderedRowB = screen.getByTestId("promotion-row-promotion-b");
    const reasonA = within(reorderedRowA).getByLabelText(
      "panels.dataIntelligence.decisionReason",
    );
    const reasonB = within(reorderedRowB).getByLabelText(
      "panels.dataIntelligence.decisionReason",
    );
    expect(reasonA).toHaveValue("Reason for A");
    expect(reasonB).toHaveValue("");
    await user.type(reasonB, "Reason for B");
    await user.click(screen.getByTestId("promotion-approve-promotion-b"));

    const approvedDialog = screen.getByRole("alertdialog");
    expect(approvedDialog).toHaveTextContent(
      "panels.dataIntelligence.decisionReason: Reason for B",
    );
    expect(approvedDialog).not.toHaveTextContent("Reason for A");
    await user.click(
      within(approvedDialog).getByRole("button", {
        name: "panels.dataIntelligence.approve",
      }),
    );
    expect(approveMock).toHaveBeenCalledTimes(1);
    expect(approveMock).toHaveBeenCalledWith({
      promotionId: "promotion-b",
      reason: "Reason for B",
    });

    await user.click(screen.getByTestId("promotion-approve-promotion-a"));
    const reopenedDialog = screen.getByRole("alertdialog");
    expect(reopenedDialog).toHaveTextContent(
      "panels.dataIntelligence.decisionReason: Reason for A",
    );
    expect(reopenedDialog).not.toHaveTextContent("Reason for B");
    await user.click(
      within(reopenedDialog).getByRole("button", { name: "common.cancel" }),
    );
    expect(approveMock).toHaveBeenCalledTimes(1);
  });

  it("keeps an empty quality threshold out of the Runtime request and uses a changed plan value", async () => {
    const { useResolveDataNeeds } = await vi.importActual<
      typeof import("@/api/hooks/useResolveDataNeeds")
    >("@/api/hooks/useResolveDataNeeds");
    useResolveDataNeedsMock.mockImplementation(useResolveDataNeeds);

    const observedRequests: DataResolveRequest[] = [];
    const response: DataResolveResponse = {
      candidates: [],
      fetch_plans: [],
      meta: {
        generated_at: "2026-03-10T08:00:00Z",
        request_id: "req-quality-min",
        source_kinds: [],
      },
      mode: "fastlane",
      warnings: [],
    };
    const resolvePost = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (path, options: unknown) => {
        if (path !== "/api/v1/control/data/resolve") {
          throw new Error(`Unexpected quality request ${path}`);
        }
        if (!options || typeof options !== "object" || !("body" in options)) {
          throw new Error("Missing resolver request body");
        }
        observedRequests.push(options.body as DataResolveRequest);
        return {
          data: response,
          error: undefined,
          response: new Response(null, { status: 200 }),
        } as never;
      });

    const firstPlan: RunEvidencePlan = {
      connectorId: "world-bank",
      datasetId: "inflation",
      dateEnd: null,
      dateStart: null,
      fallbackCount: 0,
      filters: {},
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      notes: [],
      planId: "plan-first",
      profileId: null,
      qualityMin: 0.8,
      sourceLane: "fastlane",
    };
    const view = await renderEvidencePanel(
      <DataIntelligencePanel selectedPlan={firstPlan} />,
    );
    const user = userEvent.setup();
    const qualityMin = screen.getByLabelText(
      "panels.dataIntelligence.qualityMin",
    );
    await waitFor(() => expect(qualityMin).toHaveValue("0.8"));

    await user.clear(qualityMin);
    await user.click(screen.getByTestId("evidence-resolve"));
    expect(resolvePost).not.toHaveBeenCalled();

    await user.type(qualityMin, "1.00000000000000001");
    await user.click(screen.getByTestId("evidence-resolve"));
    expect(resolvePost).not.toHaveBeenCalled();

    const changedPlan: RunEvidencePlan = {
      ...firstPlan,
      planId: "plan-changed",
      qualityMin: 0.4,
    };
    view.rerender(<DataIntelligencePanel selectedPlan={changedPlan} />);
    await waitFor(() => expect(qualityMin).toHaveValue("0.4"));
    await user.click(screen.getByTestId("evidence-resolve"));
    await waitFor(() => expect(resolvePost).toHaveBeenCalledTimes(1));

    expect(observedRequests[0]?.data_needs[0]?.quality_min).toBe(0.4);
  });

  it("preserves edited fields across a locale change and sends the localized quality draft", async () => {
    const { useResolveDataNeeds } = await vi.importActual<
      typeof import("@/api/hooks/useResolveDataNeeds")
    >("@/api/hooks/useResolveDataNeeds");
    useResolveDataNeedsMock.mockImplementation(useResolveDataNeeds);

    const observedRequests: DataResolveRequest[] = [];
    const resolvePost = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (path, options: unknown) => {
        if (path !== "/api/v1/control/data/resolve") {
          throw new Error(`Unexpected quality request ${path}`);
        }
        if (!options || typeof options !== "object" || !("body" in options)) {
          throw new Error("Missing resolver request body");
        }
        observedRequests.push(options.body as DataResolveRequest);
        return {
          data: {
            candidates: [],
            fetch_plans: [],
            meta: {
              generated_at: "2026-03-10T08:00:00Z",
              request_id: "req-quality-locale",
              source_kinds: [],
            },
            mode: "explorelane",
            warnings: [],
          } satisfies DataResolveResponse,
          error: undefined,
          response: new Response(null, { status: 200 }),
        } as never;
      });

    const selectedPlan: RunEvidencePlan = {
      connectorId: "world-bank",
      datasetId: "inflation",
      dateEnd: null,
      dateStart: "2010",
      fallbackCount: 0,
      filters: {},
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      notes: [],
      planId: "plan-locale",
      profileId: null,
      qualityMin: 0.8,
      sourceLane: "fastlane",
    };
    const view = await renderEvidencePanel(
      <DataIntelligencePanel selectedPlan={selectedPlan} />,
    );
    const user = userEvent.setup();
    const metric = screen.getByLabelText("panels.dataIntelligence.metric");
    const timeStart = screen.getByLabelText(
      "panels.dataIntelligence.timeStart",
    );
    const granularity = screen.getByLabelText(
      "panels.dataIntelligence.granularity",
    );
    const mode = screen.getByLabelText("panels.dataIntelligence.retrievalMode");
    const qualityMin = screen.getByLabelText(
      "panels.dataIntelligence.qualityMin",
    );
    await waitFor(() => expect(qualityMin).toHaveValue("0.8"));

    await user.clear(metric);
    await user.type(metric, "edited.metric");
    await user.clear(timeStart);
    await user.type(timeStart, "2015");
    await user.selectOptions(granularity, "monthly");
    await user.clear(qualityMin);
    await user.type(qualityMin, "0.25");
    await user.selectOptions(mode, "explorelane");

    localeState.value = "uk";
    view.rerender(<DataIntelligencePanel selectedPlan={selectedPlan} />);

    await waitFor(() => expect(qualityMin).toHaveValue("0,25"));
    expect(metric).toHaveValue("edited.metric");
    expect(timeStart).toHaveValue("2015");
    expect(granularity).toHaveValue("monthly");
    expect(mode).toHaveValue("explorelane");

    await user.click(screen.getByTestId("evidence-resolve"));
    await waitFor(() => expect(resolvePost).toHaveBeenCalledTimes(1));

    expect(observedRequests[0]).toMatchObject({
      data_needs: [
        expect.objectContaining({
          granularity: "monthly",
          metric: "edited.metric",
          quality_min: 0.25,
          time_start: "2015",
        }),
      ],
      mode: "explorelane",
    });
  });

  it("sends an explicitly entered zero quality threshold", async () => {
    const { useResolveDataNeeds } = await vi.importActual<
      typeof import("@/api/hooks/useResolveDataNeeds")
    >("@/api/hooks/useResolveDataNeeds");
    useResolveDataNeedsMock.mockImplementation(useResolveDataNeeds);

    const observedRequests: DataResolveRequest[] = [];
    const resolvePost = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (path, options: unknown) => {
        if (path !== "/api/v1/control/data/resolve") {
          throw new Error(`Unexpected quality request ${path}`);
        }
        if (!options || typeof options !== "object" || !("body" in options)) {
          throw new Error("Missing resolver request body");
        }
        observedRequests.push(options.body as DataResolveRequest);
        return {
          data: {
            candidates: [],
            fetch_plans: [],
            meta: {
              generated_at: "2026-03-10T08:00:00Z",
              request_id: "req-quality-zero",
              source_kinds: [],
            },
            mode: "hybrid",
            warnings: [],
          } satisfies DataResolveResponse,
          error: undefined,
          response: new Response(null, { status: 200 }),
        } as never;
      });

    const user = userEvent.setup();
    await renderEvidencePanel();
    await user.type(
      screen.getByLabelText("panels.dataIntelligence.metric"),
      "inflation",
    );
    const qualityMin = screen.getByLabelText(
      "panels.dataIntelligence.qualityMin",
    );
    await user.clear(qualityMin);
    await user.type(qualityMin, "0");
    await user.click(screen.getByTestId("evidence-resolve"));
    await waitFor(() => expect(resolvePost).toHaveBeenCalledTimes(1));

    expect(observedRequests[0]?.data_needs[0]?.quality_min).toBe(0);
  });

  it("blocks invalid discovery budgets and sends the valid values to Runtime", async () => {
    const { useDiscoverDataSources } = await vi.importActual<
      typeof import("@/api/hooks/useDiscoverDataSources")
    >("@/api/hooks/useDiscoverDataSources");
    useDiscoverDataSourcesMock.mockImplementation(useDiscoverDataSources);

    const observedRequests: DataDiscoverRequest[] = [];
    const discoverPost = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (path, options: unknown) => {
        if (path !== "/api/v1/control/data/discover") {
          throw new Error(`Unexpected discovery request ${path}`);
        }
        if (!options || typeof options !== "object" || !("body" in options)) {
          throw new Error("Missing discovery request body");
        }
        observedRequests.push(options.body as DataDiscoverRequest);
        return {
          data: {
            candidates: [],
            docs_fetched_total: 0,
            meta: { request_id: "req-discover-budget" },
          } satisfies DataDiscoverResponse,
          error: undefined,
          response: new Response(null, { status: 200 }),
        } as never;
      });

    const user = userEvent.setup();
    await renderEvidencePanel();
    await user.type(
      screen.getByLabelText("panels.dataIntelligence.metric"),
      "inflation",
    );
    const candidateBudget = screen.getByLabelText(
      "panels.dataIntelligence.maxCandidatesTotal",
    );
    await user.clear(candidateBudget);
    await user.type(candidateBudget, "1,2");
    await user.click(screen.getByTestId("evidence-discover"));
    expect(discoverPost).not.toHaveBeenCalled();

    await user.clear(candidateBudget);
    await user.type(candidateBudget, "50");
    const cases = [
      {
        invalid: "51",
        label: "panels.dataIntelligence.maxSourcesPerQuery",
        valid: "8",
      },
      {
        invalid: "501",
        label: "panels.dataIntelligence.maxCallsPerSource",
        valid: "30",
      },
      {
        invalid: "1.5",
        label: "panels.dataIntelligence.maxCandidatesTotal",
        valid: "75",
      },
      {
        invalid: "120001",
        label: "panels.dataIntelligence.timeBudgetMs",
        valid: "12000",
      },
    ] as const;

    for (const { invalid, label, valid } of cases) {
      const input = screen.getByLabelText(label);
      await user.clear(input);
      await user.click(screen.getByTestId("evidence-discover"));
      expect(discoverPost).not.toHaveBeenCalled();

      await user.type(input, invalid);
      await user.click(screen.getByTestId("evidence-discover"));
      expect(discoverPost).not.toHaveBeenCalled();

      await user.clear(input);
      await user.type(input, valid);
    }

    await user.click(screen.getByTestId("evidence-discover"));
    await waitFor(() => expect(discoverPost).toHaveBeenCalledTimes(1));
    expect(observedRequests[0]).toMatchObject({
      max_sources_per_query: 8,
      max_discovery_calls_per_source: 30,
      max_candidates_total: 75,
      time_budget_ms: 12000,
    });
  });

  it("does not preview a selected plan with an out-of-range quality minimum", async () => {
    const invalidPlan: RunEvidencePlan = {
      connectorId: "world-bank",
      datasetId: "inflation",
      dateEnd: null,
      dateStart: null,
      fallbackCount: 0,
      filters: {},
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      notes: [],
      planId: "plan-invalid-quality",
      profileId: null,
      qualityMin: 1.01,
      sourceLane: "fastlane",
    };

    mountEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="run-invalid-quality"
        selectedPlan={invalidPlan}
      />,
    );
    await act(async () => {
      await Promise.resolve();
    });

    expect(previewMutateMock).not.toHaveBeenCalled();
  });

  it("does not preview a resolved plan with an out-of-range quality minimum", async () => {
    setResolvedPreviewPlan({ ...previewPlan, quality_min: 1.01 });
    const user = userEvent.setup();
    await renderEvidencePanel();

    const preview = screen.getByRole("button", {
      name: "panels.dataIntelligence.preview",
    });
    expect(preview).toBeDisabled();
    await user.click(preview);

    expect(previewMutateMock).not.toHaveBeenCalled();
  });

  // This component-only fixture covers the success presentation branch. The
  // evidence-flow Playwright journey exercises the real local Runtime refusal.
  it.each([
    { decision: "approve", status: "approved" },
    { decision: "reject", status: "rejected" },
  ] as const)(
    "renders $status from a successful component decision fixture",
    async ({ decision, status }) => {
      const user = userEvent.setup();
      let candidateStatus: "pending" | "approved" | "rejected" = "pending";
      useDataPromotionCandidatesMock.mockImplementation(() => ({
        data: {
          candidates: [
            {
              confidence: 0.82,
              connector_id: "world-bank",
              created_at: "2026-03-10T10:00:00Z",
              dataset_id: "inflation",
              metric_id: "inflation",
              promotion_id: "promotion-1",
              source_lane: "fastlane",
              status: candidateStatus,
            },
          ],
        },
        error: null,
        isLoading: false,
      }));
      const decisionMutation =
        decision === "approve" ? approveMock : rejectMock;
      decisionMutation.mockImplementation(() => {
        candidateStatus = status;
      });

      const view = await renderEvidencePanel();
      expect(screen.getByText(/"status":"pending"/)).toBeInTheDocument();

      await user.click(screen.getByTestId(`promotion-${decision}-promotion-1`));
      const dialog = screen.getByRole("alertdialog");
      await user.click(
        within(dialog).getByRole("button", {
          name: `panels.dataIntelligence.${decision}`,
        }),
      );

      expect(decisionMutation).toHaveBeenCalledWith({
        promotionId: "promotion-1",
        reason: undefined,
      });
      view.rerender(<DataIntelligencePanel />);
      expect(
        screen.getByText(new RegExp(`"status":"${status}"`)),
      ).toBeInTheDocument();
    },
  );

  it.each([
    {
      name: "a cold index",
      lastUpdated: null,
      isError: false,
      expected: "common.unknown",
    },
    {
      name: "an observed update",
      lastUpdated: "2026-03-10T08:00:00Z",
      isError: false,
      expected: "0",
    },
    {
      name: "a failed read with an earlier update",
      lastUpdated: "2026-03-10T08:00:00Z",
      isError: true,
      expected: "common.unknown",
    },
  ])(
    "shows the last-run count consistently in both panels for $name",
    async ({ lastUpdated, isError, expected }) => {
      useDataIndexStatsMock.mockReturnValue({
        data: {
          stats: {
            docs_added_last_run: 0,
            index_docs_total: 42,
            index_size_bytes: 2_048,
            indexed_sources: 3,
            last_updated: lastUpdated,
          },
        },
        error: isError ? new Error("index stats refresh failed") : null,
        isError,
      });
      await renderEvidencePanel();

      const lastRunGroups = screen.getAllByRole("group", {
        name: "panels.dataIntelligence.docsAddedLastRun",
      });
      expect(lastRunGroups).toHaveLength(2);
      for (const group of lastRunGroups) {
        expect(within(group).getByText(expected)).toBeVisible();
      }
      expect(screen.queryByText("42") !== null).toBe(!isError);
      const sourceAtlas = within(
        screen.getByTestId("evidence-source-atlas-panel"),
      );
      expect(sourceAtlas.queryAllByText("3")).toHaveLength(isError ? 0 : 2);
    },
  );

  it("offers current resolver metric choices without starting a preview or selecting a source", async () => {
    const { useResolveDataNeeds } = await vi.importActual<
      typeof import("@/api/hooks/useResolveDataNeeds")
    >("@/api/hooks/useResolveDataNeeds");
    useResolveDataNeedsMock.mockImplementation(useResolveDataNeeds);

    const adult = "local.labour.adult";
    const youth = "local.labour.youth";
    const ambiguousMetric = "survey employment";
    const ambiguousResults = {
      meta: {
        generated_at: "2026-03-10T08:00:00Z",
        request_id: "req_0123456789abcdef",
        source_kinds: [],
      },
      mode: "fastlane",
      fetch_plans: [],
      warnings: [
        "FastLane metric 'survey employment' needs clarification before execution",
      ],
      candidates: [
        { metric: adult, dataset: "adult-primary", confidence: 0.71 },
        { metric: adult, dataset: "adult-fallback", confidence: 0.63 },
        { metric: youth, dataset: "youth-primary", confidence: 0.24 },
      ].map(({ metric: metricId, dataset, confidence }, index) => ({
        candidate_id: dataset,
        metric_id: metricId,
        dataset_id: dataset,
        connector_id: "survey",
        source_lane: "fastlane" as const,
        confidence,
        freshness_score: 0.5,
        match_reason: "curated alias",
        rank: index + 1,
        trust_score: 0.5,
      })),
    } satisfies DataResolveResponse;
    const observedRequests: DataResolveRequest[] = [];
    const resolvePost = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (path, options: unknown) => {
        if (path !== "/api/v1/control/data/resolve") {
          throw new Error(`Unexpected candidate request ${path}`);
        }
        if (!options || typeof options !== "object" || !("body" in options)) {
          throw new Error("Missing resolver request body");
        }
        const body = options.body as DataResolveRequest;
        if (!body || !Array.isArray(body.data_needs)) {
          throw new Error("Missing resolver data needs");
        }
        observedRequests.push(body);
        const data: DataResolveResponse =
          body.data_needs[0]?.metric === ambiguousMetric
            ? ambiguousResults
            : {
                ...ambiguousResults,
                candidates: [],
                warnings: ["No FastLane candidates for this metric"],
              };
        return {
          data,
          error: undefined,
          response: new Response(null, { status: 200 }),
        } as never;
      });

    const user = userEvent.setup();
    await renderEvidencePanel();
    const metric = screen.getByTestId("evidence-metric-input");
    const geography = screen.getByLabelText(
      "panels.dataIntelligence.geography",
    );
    const start = screen.getByLabelText("panels.dataIntelligence.timeStart");
    const end = screen.getByLabelText("panels.dataIntelligence.timeEnd");
    const resolve = screen.getByTestId("evidence-resolve");
    await user.type(metric, ambiguousMetric);
    await user.type(geography, "UA");
    await user.type(start, "2020");
    await user.type(end, "2023");
    await user.selectOptions(
      screen.getByLabelText("panels.dataIntelligence.retrievalMode"),
      "fastlane",
    );
    await user.click(
      screen.getByRole("switch", {
        name: "panels.dataIntelligence.allowExploreFallback",
      }),
    );
    await user.click(resolve);
    await waitFor(() => expect(observedRequests).toHaveLength(1));
    expect(await screen.findByText(ambiguousResults.warnings[0])).toBeVisible();

    const adultOption = {
      name: `panels.dataIntelligence.useMetricCandidate:{"metric":"${adult}"}`,
    };
    const youthOption = {
      name: `panels.dataIntelligence.useMetricCandidate:{"metric":"${youth}"}`,
    };
    expect(await screen.findByRole("button", adultOption)).toBeVisible();
    expect(screen.getAllByRole("button", adultOption)).toHaveLength(1);
    expect(screen.getByText(/survey \/ adult-primary/)).toBeVisible();
    expect(screen.getByText(/survey \/ adult-fallback/)).toBeVisible();
    expect(screen.getByText(/survey \/ youth-primary.*24%/)).toBeVisible();
    expect(metric).toHaveValue(ambiguousMetric);
    expect(
      screen.queryByRole("button", { name: "panels.dataIntelligence.preview" }),
    ).not.toBeInTheDocument();

    // The same result cannot be applied to a different observation period.
    await user.clear(end);
    await user.type(end, "2024");
    expect(screen.queryByRole("button", youthOption)).not.toBeInTheDocument();
    await user.click(resolve);
    await user.click(await screen.findByRole("button", youthOption));
    expect(metric).toHaveValue(youth);
    expect(metric).toHaveFocus();
    expect(geography).toHaveValue("UA");
    expect(start).toHaveValue("2020");
    expect(end).toHaveValue("2024");
    expect(observedRequests).toHaveLength(2);
    expect(previewMutateMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", adultOption)).not.toBeInTheDocument();

    await user.click(resolve);
    expect(
      await screen.findByText("No FastLane candidates for this metric"),
    ).toBeVisible();
    expect(observedRequests).toHaveLength(3);
    expect(observedRequests[2]).toMatchObject({
      data_needs: [
        {
          metric: youth,
          geography: "UA",
          time_start: "2020",
          time_end: "2024",
          granularity: "annual",
        },
      ],
      mode: "fastlane",
      allow_explore_fallback: false,
    });
    expect(
      screen.queryByText("panels.dataIntelligence.resolvedMetricCandidates"),
    ).not.toBeInTheDocument();
    expect(previewMutateMock).not.toHaveBeenCalled();
    expect(resolvePost).toHaveBeenCalledTimes(3);
  });

  it("keeps the successful discovery summary when the index read fails", async () => {
    const user = userEvent.setup();
    const discover = vi.fn<
      (request: DataDiscoverRequest) => Promise<DataDiscoverResponse>
    >(async () => ({
      meta: { request_id: "req-discover" },
      candidates: [
        {
          candidate_id: "discover-selected",
          confidence: 0.77,
          connector_id: "world-bank",
          dataset_id: "inflation",
          description: "Inflation observations",
          metric_id: "inflation",
          source_lane: "explorelane",
        },
      ],
      docs_fetched_total: 6,
    }));
    useDiscoverDataSourcesMock.mockImplementation(
      function useFixtureDiscoverMutation() {
        return useMutation({ mutationFn: discover });
      },
    );
    const view = await renderEvidencePanel();

    await user.type(
      screen.getByLabelText("panels.dataIntelligence.metric"),
      "inflation",
    );
    await user.click(screen.getByTestId("evidence-discover"));
    expect(discover).toHaveBeenCalledTimes(1);
    const summary =
      'panels.dataIntelligence.lastDiscoverSummary:{"docs":"6","candidates":"1"}';
    expect(await screen.findByText(summary)).toBeVisible();

    useDataIndexStatsMock.mockReturnValue({
      data: { stats: { index_docs_total: 42 } },
      error: new RuntimeApiRequestError(null, 503, "Index stats unavailable"),
      isError: true,
      isLoading: false,
    });
    view.rerender(<DataIntelligencePanel />);

    expect(screen.getByText(/Index stats unavailable/)).toBeInTheDocument();
    expect(screen.queryByText("42")).not.toBeInTheDocument();
    expect(screen.getByText(summary)).toBeVisible();
  });

  it("keeps catalog profile selection explicit and explains unresolved or conflicting intent", async () => {
    const user = userEvent.setup();
    await renderEvidencePanel();

    const profileSelect = screen.getByLabelText(
      "panels.dataIntelligence.catalogRunProfile",
    );
    expect(profileSelect).toHaveValue("");
    expect(
      screen.getByText("panels.dataIntelligence.catalogRunProfileHelp"),
    ).toBeInTheDocument();

    await user.type(
      screen.getByLabelText("panels.dataIntelligence.metric"),
      "inflation",
    );
    await user.selectOptions(profileSelect, "prod_core_blocking");
    await user.click(screen.getByTestId("evidence-resolve"));

    expect(resolveMutateMock).toHaveBeenCalledWith({
      allow_explore_fallback: true,
      catalog_run_profile: "prod_core_blocking",
      data_needs: [
        expect.objectContaining({
          metric: "inflation",
          purpose: "data_intelligence_ui",
        }),
      ],
      mode: "hybrid",
    });
  });

  it("shows the observed fallback and withholds it after the exact selected request changes", async () => {
    const user = userEvent.setup();
    setResolvedPreviewPlan(previewPlan);
    let completePreview: (value: DataPreviewResponse) => void = () => undefined;
    const reply = new Promise<DataPreviewResponse>((resolve) => {
      completePreview = resolve;
    });
    const readPreview = vi.fn<
      (request: DataPreviewRequest) => Promise<DataPreviewResponse>
    >(() => reply);
    usePreviewFetchPlanMock.mockImplementation(
      function useSelectedPreviewFixture() {
        return useControlledPreviewMutation(readPreview);
      },
    );

    const view = await renderEvidencePanel();
    await user.click(
      screen.getByRole("button", { name: "panels.dataIntelligence.preview" }),
    );

    expect(readPreview).toHaveBeenCalledWith(
      {
        allow_fallback: true,
        fetch_plan: previewPlan,
      },
      expect.anything(),
    );
    expect(
      within(screen.getByTestId("fetch-plan-preview")).getByText(
        "common.loading",
      ),
    ).toBeVisible();

    await act(async () => {
      completePreview(previewResponse());
    });

    const selected = await screen.findByText(
      'panels.dataIntelligence.previewActualSource:{"connector":"fallback-B","dataset":"returned-series"}',
    );
    expect(selected).toBeVisible();
    expect(
      screen.getByText("inflation -> primary-A / requested-series"),
    ).toBeVisible();
    expect(
      within(screen.getByTestId("fetch-plan-preview")).getByText(/"rows":"12"/),
    ).toBeVisible();

    setResolvedPreviewPlan({ ...previewPlan, date_end: "2025" });
    view.rerender(<DataIntelligencePanel />);
    expect(screen.queryByTestId("fetch-plan-preview")).not.toBeInTheDocument();
    expect(selected).not.toBeInTheDocument();
    expect(readPreview).toHaveBeenCalledTimes(1);
  });

  it.each([
    {
      name: "connector failure",
      fields: {
        status: "error",
        coverage_ok: false,
        completeness: 0,
        row_count: 0,
      },
      expected: "panels.dataIntelligence.previewReturnedError",
      sourceLabel: "previewAttemptedSource",
      showCounts: false,
    },
    {
      name: "successful empty preview",
      fields: { status: "ok", row_count: 0 },
      expected: "panels.dataIntelligence.previewEmpty",
      sourceLabel: "previewActualSource",
      showCounts: false,
    },
    {
      name: "insufficient coverage",
      fields: {
        status: "insufficient_coverage",
        coverage_ok: false,
        completeness: 0.2,
        row_count: 0,
      },
      expected: "panels.dataIntelligence.previewInsufficientCoverage",
      sourceLabel: "previewActualSource",
      showCounts: true,
    },
  ] as const)(
    "separates $name from unavailable counts",
    async ({ fields, expected, showCounts, sourceLabel }) => {
      const user = userEvent.setup();
      setResolvedPreviewPlan(previewPlan);
      usePreviewFetchPlanMock.mockImplementation(
        function usePreviewOutcomeFixture() {
          return useControlledPreviewMutation(() =>
            Promise.resolve(previewResponse(fields)),
          );
        },
      );
      await renderEvidencePanel();
      await user.click(
        screen.getByRole("button", { name: "panels.dataIntelligence.preview" }),
      );

      expect(await screen.findByText(expected)).toBeVisible();
      const preview = within(screen.getByTestId("fetch-plan-preview"));
      expect(
        preview.getByText(
          `panels.dataIntelligence.${sourceLabel}:{"connector":"fallback-B","dataset":"returned-series"}`,
        ),
      ).toBeVisible();
      expect(
        preview.queryByText(/panels\.dataIntelligence\.previewMeta/) !== null,
      ).toBe(showCounts);
    },
  );

  it("shows transport failure separately from a zero-row connector result", async () => {
    const user = userEvent.setup();
    setResolvedPreviewPlan(previewPlan);
    usePreviewFetchPlanMock.mockImplementation(
      function useTransportFailureFixture() {
        return useControlledPreviewMutation(() =>
          Promise.reject(
            new RuntimeApiRequestError(null, 503, "Transport failure fixture"),
          ),
        );
      },
    );
    await renderEvidencePanel();
    await user.click(
      screen.getByRole("button", { name: "panels.dataIntelligence.preview" }),
    );

    expect(
      await screen.findByText("shared.ui.apiErrorAlert.server.summary"),
    ).toBeVisible();
    const preview = within(screen.getByTestId("fetch-plan-preview"));
    expect(
      preview.queryByText(/panels\.dataIntelligence\.previewMeta/),
    ).not.toBeInTheDocument();
    expect(
      preview.queryByText("panels.dataIntelligence.previewEmpty"),
    ).not.toBeInTheDocument();
  });

  it("auto-previews the exact selected context and preserves its known source lane", async () => {
    const selectedPlan = {
      connectorId: "primary-A",
      datasetId: "requested-series",
      dateEnd: "2024",
      dateStart: "2020",
      fallbackCount: 1,
      filters: { country: ["US"] },
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      notes: [],
      planId: "context-plan",
      profileId: null,
      qualityMin: 0.8,
      sourceLane: "catalog",
    } satisfies RunEvidencePlan;
    let completeFirstPreview!: (response: DataPreviewResponse) => void;
    let completeSecondPreview!: (response: DataPreviewResponse) => void;
    const firstPreview = new Promise<DataPreviewResponse>((resolve) => {
      completeFirstPreview = resolve;
    });
    const secondPreview = new Promise<DataPreviewResponse>((resolve) => {
      completeSecondPreview = resolve;
    });
    const readPreview = vi.fn((request: DataPreviewRequest) =>
      request.fetch_plan.date_end === "2024" ? firstPreview : secondPreview,
    );
    usePreviewFetchPlanMock.mockImplementation(
      function useContextPreviewFixture() {
        return useControlledPreviewMutation(readPreview);
      },
    );

    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    const authRequested = vi.fn();
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );
    const view = mountEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="run-first"
        selectedPlan={selectedPlan}
      />,
    );
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(readPreview).not.toHaveBeenCalled();
      expect(screen.queryByTestId("evidence-discover")).not.toBeInTheDocument();
    } finally {
      finishAuthRead();
    }
    await waitFor(() => expect(readPreview).toHaveBeenCalledTimes(1));
    const preview = screen.getByTestId("fetch-plan-preview");
    expect(within(preview).getByText("common.loading")).toBeVisible();

    const updatedPlan = {
      ...selectedPlan,
      dateEnd: "2025",
      qualityMin: 0.4,
    };
    view.rerender(
      <DataIntelligencePanel
        mode="context"
        runId="run-first"
        selectedPlan={updatedPlan}
      />,
    );
    await waitFor(() => expect(readPreview).toHaveBeenCalledTimes(2));
    expect(readPreview.mock.calls[0]?.[0].fetch_plan.quality_min).toBe(0.8);
    expect(readPreview.mock.calls[1]?.[0].fetch_plan.quality_min).toBe(0.4);
    const updatedPreview = screen.getByTestId("fetch-plan-preview");
    expect(within(updatedPreview).getByText("common.loading")).toBeVisible();

    await act(async () => {
      completeFirstPreview(
        previewResponse({
          connector_id: "primary-A",
          dataset_id: "requested-series",
          row_count: 12,
        }),
      );
    });
    expect(within(updatedPreview).getByText("common.loading")).toBeVisible();
    await act(async () => {
      completeSecondPreview(
        previewResponse({
          connector_id: "primary-A",
          dataset_id: "requested-series",
          row_count: 9,
        }),
      );
    });
    expect(await screen.findByText(/"rows":"9"/)).toBeVisible();
    expect(screen.queryByText(/"rows":"12"/)).not.toBeInTheDocument();
    expect(readPreview).toHaveBeenCalledTimes(2);
    expect(readPreview).toHaveBeenNthCalledWith(
      1,
      {
        allow_fallback: true,
        fetch_plan: expect.objectContaining({
          connector_id: "primary-A",
          dataset_id: "requested-series",
          metric_id: "inflation",
          plan_id: "context-plan",
          source_lane: "catalog",
          date_start: "2020",
          date_end: "2024",
          fallbacks: [],
          filters: { country: ["US"] },
        }),
      },
      expect.anything(),
    );

    view.rerender(
      <DataIntelligencePanel
        mode="context"
        runId="run-first"
        selectedPlan={{ ...updatedPlan }}
      />,
    );
    expect(readPreview).toHaveBeenCalledTimes(2);
    expect(readPreview.mock.calls[1]?.[0].fetch_plan.date_end).toBe("2025");
  });

  it("shows the context preview transport failure after a pending response", async () => {
    const selectedPlan = {
      connectorId: "primary-A",
      datasetId: "requested-series",
      dateEnd: "2024",
      dateStart: "2020",
      filters: { country: ["US"] },
      fallbackCount: 1,
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      planId: "context-plan",
      profileId: null,
      qualityMin: 0.8,
      notes: [],
      sourceLane: "catalog",
    } satisfies RunEvidencePlan;
    let failPreview!: (error: Error) => void;
    const pendingPreview = new Promise<DataPreviewResponse>((_, reject) => {
      failPreview = reject;
    });
    const readPreview = vi.fn(() => pendingPreview);
    usePreviewFetchPlanMock.mockImplementation(
      function useContextPreviewFailureFixture() {
        return useControlledPreviewMutation(readPreview);
      },
    );

    await renderEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="run-first"
        selectedPlan={selectedPlan}
      />,
    );
    await waitFor(() => expect(readPreview).toHaveBeenCalledTimes(1));
    const preview = within(screen.getByTestId("fetch-plan-preview"));
    expect(preview.getByText("common.loading")).toBeVisible();

    await act(async () => {
      failPreview(
        new RuntimeApiRequestError(null, 503, "Context preview failure"),
      );
    });

    expect(
      await preview.findByText("shared.ui.apiErrorAlert.server.summary"),
    ).toBeVisible();
    expect(preview.queryByText(/"rows"/)).not.toBeInTheDocument();
  });

  it("displays the typed refusal code for a runtime profile conflict", async () => {
    useResolveDataNeedsMock.mockReturnValueOnce({
      data: null,
      error: new RuntimeApiRequestError(
        {
          code: "catalog_run_profile_conflict",
          detail:
            "The requested catalog run profile conflicts with the runtime selection.",
          status: 422,
          status_code: 422,
          title: "Unprocessable Entity",
          type: "about:blank",
        } as never,
        422,
        "Resolve failed",
      ),
      isPending: false,
      mutate: resolveMutateMock,
    });

    await renderEvidencePanel();

    expect(
      screen.getByText(/catalog_run_profile_conflict/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("panels.dataIntelligence.catalogRunProfileHelp"),
    ).toBeInTheDocument();
  });

  it("hydrates context mode from selected run surfaces and auto-previews the selected plan", async () => {
    const onResetContext = vi.fn();
    const user = userEvent.setup();
    const selectedPlan = {
      connectorId: "world-bank",
      datasetId: "inflation",
      dateEnd: "2024",
      dateStart: "2010",
      filters: {},
      granularity: "annual",
      matchedPlanId: null,
      metricId: "inflation",
      planId: "plan-ctx",
      profileId: "profile-1",
      qualityMin: 0.75,
      sourceLane: "fastlane",
    };

    await renderEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="run-77"
        focus="plan"
        runContext={
          {
            dataNeeds: [
              {
                geography: "USA",
                granularity: "annual",
                metric: "inflation",
                needId: "need-1",
                notes: [],
                qualityMin: 0.7,
                timeEnd: "2024",
                timeStart: "2010",
              },
            ],
            fetchPlans: [selectedPlan],
            promotionCandidates: [
              {
                confidence: 0.82,
                connectorId: "world-bank",
                createdAt: "2026-03-10T10:00:00Z",
                datasetId: "inflation",
                matchedPlanId: "plan-ctx",
                metadata: {},
                metricId: "inflation",
                profileId: "profile-1",
                promotionId: "promotion-ctx",
                signals: [],
                sourceLane: "fastlane",
                status: "pending",
              },
            ],
          } as never
        }
        selectedNeed={
          {
            geography: "USA",
            granularity: "annual",
            metric: "inflation",
            needId: "need-1",
            notes: [],
            qualityMin: 0.7,
            timeEnd: "2024",
            timeStart: "2010",
          } as never
        }
        selectedPlan={selectedPlan as never}
        selectedPromotion={
          {
            confidence: 0.82,
            connectorId: "world-bank",
            createdAt: "2026-03-10T10:00:00Z",
            datasetId: "inflation",
            matchedPlanId: "plan-ctx",
            metadata: {},
            metricId: "inflation",
            profileId: "profile-1",
            promotionId: "promotion-ctx",
            signals: [],
            sourceLane: "fastlane",
            status: "pending",
          } as never
        }
        selectedArtifact={
          { artifact_id: "artifact-ctx", kind: "report" } as never
        }
        degradedMessages={["Missing artifact lineage"]}
        onResetContext={onResetContext}
      />,
    );

    await waitFor(() => {
      expect(previewMutateMock).toHaveBeenCalledWith({
        allow_fallback: true,
        fetch_plan: expect.objectContaining({
          connector_id: "world-bank",
          dataset_id: "inflation",
          metric_id: "inflation",
          plan_id: "plan-ctx",
        }),
      });
    });

    expect(screen.getByText(/run-77/)).toBeInTheDocument();
    expect(screen.getByText(/Missing artifact lineage/)).toBeInTheDocument();
    expect(screen.getByDisplayValue("inflation")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", {
        name: "panels.dataIntelligence.clearRunContext",
      }),
    );

    expect(onResetContext).toHaveBeenCalled();
  });

  it("disables promotion decisions when another reviewer holds the active lease", async () => {
    useReviewCollaborationEnabledMock.mockReturnValue(true);
    useReviewCollaborationSurfaceMock.mockReturnValue({
      cursors: [],
      isLockedByAnother: true,
      lock: {
        accentColor: "#2557a7",
        acquiredAt: "2026-03-10T10:00:00Z",
        displayName: "Reviewer Bob",
        expiresAt: "2026-03-10T10:05:00Z",
        isSelf: false,
        participantId: "reviewer-bob",
      },
      participants: [
        {
          accentColor: "#2557a7",
          displayName: "Reviewer Bob",
          isSelf: false,
          lastSeenAt: "2026-03-10T10:00:00Z",
          participantId: "reviewer-bob",
          sessionCount: 1,
        },
      ],
      status: "live",
    });

    await renderEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="R_core_api_001"
        runContext={{
          runId: "R_core_api_001",
          sourceKind: "runtime.run_evidence_context",
          dataNeeds: [],
          executionPlanRef: null,
          evidenceBundleRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [
            {
              confidence: 0.82,
              connectorId: "world-bank",
              createdAt: "2026-03-10T10:00:00Z",
              datasetId: "inflation",
              matchedPlanId: null,
              metadata: {},
              metricId: "inflation",
              profileId: null,
              promotionId: "promotion-1",
              signals: [],
              sourceLane: "fastlane",
              status: "pending",
            },
          ],
          relatedArtifacts: [],
          warnings: [],
          dataSnapshotRef: null,
          dataViewRequestProfileStatus: "not_established",
          dataViewRequestRef: null,
          fabricRetrievalTraceRef: null,
          materializationRefs: {},
          productionDataEvidenceContext: {},
        }}
        selectedPromotion={{
          confidence: 0.82,
          connectorId: "world-bank",
          createdAt: "2026-03-10T10:00:00Z",
          datasetId: "inflation",
          matchedPlanId: null,
          metadata: {},
          metricId: "inflation",
          profileId: null,
          promotionId: "promotion-1",
          signals: [],
          sourceLane: "fastlane",
          status: "pending",
        }}
      />,
    );

    expect(
      screen.getByText(
        'panels.reviewCollaboration.activeTarget:{"target":"inflation"}',
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("promotion-approve-promotion-1")).toBeDisabled();
    expect(screen.getByTestId("promotion-reject-promotion-1")).toBeDisabled();
    expect(
      screen.getByText(
        'panels.reviewCollaboration.lockedBy:{"name":"Reviewer Bob"}',
      ),
    ).toBeInTheDocument();
  });

  it("renders the selected artifact manifest profile in run context", async () => {
    const manifestProfile = `sha256:${"c".repeat(64)}`;
    await renderEvidencePanel(
      <DataIntelligencePanel
        mode="context"
        runId="run-profiled"
        selectedArtifact={{
          artifact_id: "shared-blob",
          kind: "fabric.data_snapshot",
          media_type: "application/json",
          manifest_profile_sha256: manifestProfile,
        }}
      />,
    );

    expect(
      screen.getByTestId("selected-artifact-manifest-profile"),
    ).toHaveTextContent(manifestProfile);
  });
});
