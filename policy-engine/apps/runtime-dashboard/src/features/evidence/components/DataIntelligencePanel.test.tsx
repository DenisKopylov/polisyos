import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { RuntimeApiRequestError } from "@/api/http";
import type { RunEvidenceContext } from "@/shared/lib/domain/evidence";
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

function readExport(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("Failed to read the download"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

describe("DataIntelligencePanel", () => {
  beforeEach(() => {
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
      mutate: discoverMutateMock,
    });
    usePreviewFetchPlanMock.mockReturnValue({
      data: {
        preview: {
          completeness: 0.91,
          coverage_ok: true,
          row_count: 12,
          status: "ok",
        },
      },
      isPending: false,
      mutate: previewMutateMock,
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
      renderWithProviders(
        <DataIntelligencePanel
          mode={mode}
          runId={runId}
          runContext={useRunContext ? runContext : null}
        />,
        { interactiveProviders: true },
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
    renderWithProviders(<DataIntelligencePanel />, {
      interactiveProviders: true,
    });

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

  it("keeps catalog profile selection explicit and explains unresolved or conflicting intent", async () => {
    const user = userEvent.setup();
    renderWithProviders(<DataIntelligencePanel />, {
      interactiveProviders: true,
    });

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

  it("displays the typed refusal code for a runtime profile conflict", () => {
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

    renderWithProviders(<DataIntelligencePanel />, {
      interactiveProviders: true,
    });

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

    renderWithProviders(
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
      { interactiveProviders: true },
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

  it("disables promotion decisions when another reviewer holds the active lease", () => {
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

    renderWithProviders(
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
      { interactiveProviders: true },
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

  it("renders the selected artifact manifest profile in run context", () => {
    const manifestProfile = `sha256:${"c".repeat(64)}`;
    renderWithProviders(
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
      { interactiveProviders: true },
    );

    expect(
      screen.getByTestId("selected-artifact-manifest-profile"),
    ).toHaveTextContent(manifestProfile);
  });
});
