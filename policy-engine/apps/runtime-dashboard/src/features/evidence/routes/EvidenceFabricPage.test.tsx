import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useLocation } from "react-router-dom";

import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { evidenceArtifactRefKey } from "@/features/evidence/domain/context";
import { LOCALE_STORAGE_KEY, type ProductLocale } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { renderRouteWithProviders } from "@/test/routes";
import { server } from "@/test/msw/server";

const {
  markUiMilestoneMock,
  measureUiLatencyMock,
  localeMode,
  useConnectorsMock,
  useDataIndexStatsMock,
  useDataPromotionCandidatesMock,
  useRunDetailsMock,
  useRunEvidenceContextMock,
  useSourceProfilesMock,
  runDetailsById,
} = vi.hoisted(() => ({
  markUiMilestoneMock: vi.fn(),
  measureUiLatencyMock: vi.fn(),
  localeMode: { actual: false },
  useConnectorsMock: vi.fn(),
  useDataIndexStatsMock: vi.fn(),
  useDataPromotionCandidatesMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
  useRunEvidenceContextMock: vi.fn(),
  useSourceProfilesMock: vi.fn(),
  runDetailsById: new Map<string, unknown>(),
}));

vi.mock("@/features/evidence/components/CapabilityDiscoveryPanel", () => ({
  CapabilityDiscoveryPanel: ({
    request,
  }: {
    request: { search: { query_text: string } };
  }) => (
    <div data-testid="capability-discovery-request">
      {request.search.query_text}
    </div>
  ),
}));

vi.mock("@/api/hooks/useConnectors", () => ({
  useConnectors: (...args: unknown[]) => useConnectorsMock(...args),
}));

vi.mock("@/api/hooks/useDataIndexStats", () => ({
  useDataIndexStats: (...args: unknown[]) => useDataIndexStatsMock(...args),
}));

vi.mock("@/api/hooks/useDataPromotionCandidates", () => ({
  useDataPromotionCandidates: (...args: unknown[]) =>
    useDataPromotionCandidatesMock(...args),
}));

vi.mock("@/api/hooks/useRunEvidenceContext", () => ({
  useRunEvidenceContext: (...args: unknown[]) =>
    useRunEvidenceContextMock(...args),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/api/hooks/useSourceProfiles", () => ({
  useSourceProfiles: (...args: unknown[]) => useSourceProfilesMock(...args),
}));

vi.mock("@/features/evidence/components/DataIntelligencePanel", () => ({
  __esModule: true,
  default: ({
    degradedMessages,
    focus,
    mode,
    selectedArtifact,
  }: {
    degradedMessages: string[];
    focus: string;
    mode: string;
    selectedArtifact?: {
      artifact_id: string;
      kind?: string | null;
      media_type?: string | null;
      manifest_profile_sha256?: string | null;
    } | null;
  }) => (
    <div data-testid="data-intelligence-panel">
      {mode}:{focus}:{degradedMessages.join("|")}
      <span data-testid="selected-artifact-profile">
        {selectedArtifact?.manifest_profile_sha256 ?? "none"}
      </span>
      <span data-testid="selected-artifact-kind">
        {selectedArtifact?.kind ?? "none"}
      </span>
      <span data-testid="selected-artifact-media-type">
        {selectedArtifact?.media_type ?? "none"}
      </span>
    </div>
  ),
}));

vi.mock("@/shared/lib/domain/evidence", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/lib/domain/evidence")
  >("@/shared/lib/domain/evidence");

  return {
    ...actual,
    findRunEvidenceNeed: (
      context: { dataNeeds?: Array<{ needId: string }> } | null,
      needId: string | null,
    ) => context?.dataNeeds?.find((item) => item.needId === needId) ?? null,
    findRunEvidencePlan: (
      context: { fetchPlans?: Array<{ planId: string }> } | null,
      planId: string | null,
    ) => context?.fetchPlans?.find((item) => item.planId === planId) ?? null,
    findRunEvidencePromotion: (
      context: { promotionCandidates?: Array<{ promotionId: string }> } | null,
      promotionId: string | null,
    ) =>
      context?.promotionCandidates?.find(
        (item) => item.promotionId === promotionId,
      ) ?? null,
    normalizeRunEvidenceContext: (context: unknown) => context,
    resolveDefaultEvidenceFocus: () => "overview",
  };
});

vi.mock("@/shared/telemetry/performance", () => ({
  markUiMilestone: (...args: unknown[]) => markUiMilestoneMock(...args),
  measureUiLatency: (...args: unknown[]) => measureUiLatencyMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => {
      const current = actual.useI18n();
      return localeMode.actual
        ? current
        : {
            ...current,
            label: (
              _namespace: string,
              value: string | null | undefined,
              fallback: string,
            ) => fallback ?? value ?? "",
            t: (key: string, payload?: Record<string, unknown>) =>
              payload ? `${key}:${JSON.stringify(payload)}` : key,
          };
    },
  };
});

import EvidenceFabricPage from "@/features/evidence/routes/EvidenceFabricPage";

const observedIndexUpdate = "2026-03-10T08:00:00Z";

function LocationProbe() {
  const location = useLocation();

  return (
    <div data-testid="location">
      {location.pathname}
      {location.search}
    </div>
  );
}

function renderEvidencePage(
  initialEntry = "/evidence",
  locale?: ProductLocale,
) {
  if (locale) {
    localeMode.actual = true;
    window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  }

  return renderRouteWithProviders({
    element: (
      <>
        <EvidenceFabricPage />
        <LocationProbe />
      </>
    ),
    path: "/evidence",
    initialEntry,
  });
}

function renderEvidencePageThroughWorkspace(initialEntry = "/evidence") {
  return renderRouteWithProviders({
    element: (
      <>
        <WorkspaceBoundary workspaceKey="evidenceFabric">
          <EvidenceFabricPage />
        </WorkspaceBoundary>
        <LocationProbe />
      </>
    ),
    path: "/evidence",
    initialEntry,
  });
}

async function renderAuthorizedEvidencePage(initialEntry = "/evidence") {
  const view = renderEvidencePageThroughWorkspace(initialEntry);
  await screen.findByTestId("evidence-page");
  return view;
}

describe("EvidenceFabricPage", () => {
  beforeEach(() => {
    localeMode.actual = false;
    markUiMilestoneMock.mockReset();
    measureUiLatencyMock.mockReset();
    runDetailsById.clear();
    useRunDetailsMock.mockReset();
    useRunDetailsMock.mockImplementation((runId: unknown) => {
      if (typeof runId !== "string") {
        return {
          data: undefined,
          error: null,
          isError: false,
          isFetching: false,
          isFetchedAfterMount: false,
          isLoading: false,
          isSuccess: false,
        };
      }
      return (
        runDetailsById.get(runId) ?? {
          data: { run: { run_id: runId, source_kind: "core_run" } },
          error: null,
          isError: false,
          isFetching: false,
          isFetchedAfterMount: false,
          isLoading: false,
          isSuccess: true,
        }
      );
    });
    useConnectorsMock.mockReset();
    useConnectorsMock.mockReturnValue({
      data: {
        connectors: [
          {
            connector_id: "world-bank",
            last_health_check: "2026-03-10T08:00:00Z",
            loaded: true,
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useDataIndexStatsMock.mockReset();
    useDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          docs_added_last_run: 8,
          index_docs_total: 42,
          last_updated: observedIndexUpdate,
        },
      },
    });
    useDataPromotionCandidatesMock.mockReset();
    useDataPromotionCandidatesMock.mockReturnValue({
      data: {
        candidates: [
          {
            confidence: 0.82,
            connector_id: "world-bank",
            created_at: null,
            dataset_id: "inflation",
            metadata: {},
            metric_id: "CPI",
            profile_id: "profile-1",
            promotion_id: "promotion-1",
            signals: [],
            source_lane: "fastlane",
            status: "pending",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunEvidenceContextMock.mockReset();
    useRunEvidenceContextMock.mockReturnValue({
      data: undefined,
      error: null,
      isError: false,
      isLoading: false,
    });
    useSourceProfilesMock.mockReset();
    useSourceProfilesMock.mockReturnValue({
      data: {
        profiles: [
          {
            connector_available: true,
            connector_family: "warehouse",
            description: "Inflation feed",
            display_name: "World Bank CPI",
            estimated_datasets: 4,
            profile_id: "profile-1",
            source_organization: "World Bank",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
  });

  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("keeps seven registered connectors, four loaded and separately known and estimated datasets", () => {
    useConnectorsMock.mockReturnValue({
      data: {
        connectors: Array.from({ length: 7 }, (_, index) => ({
          connector_id: `registry-${index}`,
          namespace: `source-${index}`,
          version: "1.0",
          loaded: index < 4,
          known_datasets: [[], undefined, "bogus"][index],
        })),
      },
      isError: false,
      isLoading: false,
    });
    useDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          index_docs_total: 5_000,
          docs_added_last_run: 1_234,
          last_updated: observedIndexUpdate,
        },
      },
    });

    renderEvidencePage("/evidence?surface=connector-cards", "en");

    const metrics = within(screen.getByTestId("evidence-metric-strip"));
    const loaded = within(
      metrics.getByRole("group", { name: "Loaded connectors" }),
    );
    expect(loaded.getByText("4")).toBeInTheDocument();
    expect(screen.getByText("7 registered connectors")).toBeInTheDocument();
    expect(
      screen.queryByText("4 registered connectors"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "registry-0" })).toHaveTextContent(
      "Known datasets: 0",
    );
    expect(screen.getByRole("group", { name: "registry-1" })).toHaveTextContent(
      "Known datasets: Unknown",
    );
    expect(screen.getByRole("group", { name: "registry-2" })).toHaveTextContent(
      "Known datasets: Unknown",
    );
    expect(screen.getAllByText(/Estimated datasets: 4/)).not.toHaveLength(0);
    const connectorCards = within(
      screen.getByTestId("connector-character-cards"),
    );
    expect(connectorCards.getByText("Datasets: 0")).toBeVisible();
    expect(connectorCards.getAllByText("Datasets: Unknown")).not.toHaveLength(
      0,
    );
    expect(
      connectorCards.queryAllByText(
        /\bp(?:50|95)\b|latency|cost|error budget/i,
      ),
    ).toHaveLength(0);
    expect(screen.getAllByText("1,234 docs added last run")).not.toHaveLength(
      0,
    );
  });

  it.each([
    {
      name: "missing response",
      data: undefined,
      isError: false,
      isLoading: false,
    },
    { name: "missing list", data: {}, isError: false, isLoading: false },
    {
      name: "malformed list",
      data: { connectors: "bogus" },
      isError: false,
      isLoading: false,
    },
    {
      name: "malformed registry row",
      data: { connectors: [null] },
      isError: false,
      isLoading: false,
    },
    { name: "loading", data: undefined, isError: false, isLoading: true },
    {
      name: "request error with cached empty inventory",
      data: { connectors: [] },
      error: new Error("registry load fixture failed"),
      isError: true,
      isLoading: false,
    },
  ])("does not report a measured zero for $name", (response) => {
    useConnectorsMock.mockReturnValue(response);
    useDataIndexStatsMock.mockReturnValue({
      data: { stats: {} },
      error: new Error("index load fixture failed"),
      isError: true,
    });

    renderEvidencePage("/evidence", "en");

    const metrics = within(screen.getByTestId("evidence-metric-strip"));
    expect(
      metrics.getByRole("group", { name: "Loaded connectors" }),
    ).toHaveTextContent("Unknown");
    expect(
      screen.queryByText("0 registered connectors"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(
        "No registered connectors were returned by the runtime.",
      ),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("0 docs added last run")).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Index docs" })).toHaveTextContent(
      "Unknown",
    );
    expect(screen.getByText(/index load fixture failed/)).toBeInTheDocument();
    expect(screen.queryByText("Unable to load connectors") !== null).toBe(
      response.isError,
    );
    expect(screen.queryByText("Loading connectors...") !== null).toBe(
      response.isLoading,
    );
  });

  it.each(["freshness-braid", "connector-cards"])(
    "withholds rejected cached connector rows from %s",
    (surface) => {
      useConnectorsMock.mockReturnValue({
        data: {
          connectors: [
            {
              connector_id: "stale-cached-connector",
              namespace: "stale-cached-connector",
              version: "1.0",
              loaded: true,
            },
          ],
        },
        error: new Error("Connector registry unavailable"),
        isError: true,
        isLoading: false,
      });

      renderEvidencePage(`/evidence?surface=${surface}`, "en");

      expect(screen.getByTestId("evidence-page")).toBeVisible();
      expect(screen.getByText("Unable to load connectors")).toBeVisible();
      expect(screen.queryAllByText(/stale-cached-connector/i)).toHaveLength(0);
    },
  );

  it("reports zero from an empty registry or an observed update and uses the selected Ukrainian plural", () => {
    useConnectorsMock.mockReturnValue({
      data: { connectors: [] },
      isError: false,
      isLoading: false,
    });
    useDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          index_docs_total: 0,
          docs_added_last_run: 0,
          last_updated: "2026-03-10T10:00:00.123456+02:00",
        },
      },
    });

    renderEvidencePage("/evidence", "uk");

    const metrics = within(screen.getByTestId("evidence-metric-strip"));
    const loaded = within(
      metrics.getByRole("group", { name: "Завантажені конектори" }),
    );
    expect(loaded.getByText("0")).toBeInTheDocument();
    expect(screen.getByText("0 зареєстрованих конекторів")).toBeInTheDocument();
    expect(
      screen.getAllByText("0 документів додано за останній run"),
    ).not.toHaveLength(0);
  });

  it.each([
    { name: "the cold Runtime default", lastUpdated: null },
    { name: "an omitted update timestamp", lastUpdated: undefined },
    { name: "a date without an observed time", lastUpdated: "2026-03-10" },
    { name: "an invalid calendar date", lastUpdated: "2026-02-31T08:00:00Z" },
    { name: "a malformed update timestamp", lastUpdated: "not-an-instant" },
  ])("keeps the last-run count unknown for $name", ({ lastUpdated }) => {
    useDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          index_docs_total: 42,
          docs_added_last_run: 0,
          last_updated: lastUpdated,
        },
      },
    });

    renderEvidencePage("/evidence", "en");

    const index = within(screen.getByRole("group", { name: "Index docs" }));
    expect(index.getByText("42")).toBeVisible();
    expect(index.getByText("Docs added last run · Unknown")).toBeVisible();
    expect(screen.queryByText("0 docs added last run")).not.toBeInTheDocument();
  });

  it.each([
    { name: "missing index stats", data: undefined, expected: "Unknown" },
    { name: "empty index stats", data: { stats: {} }, expected: "Unknown" },
    {
      name: "malformed index stats",
      data: { stats: { index_docs_total: "0", docs_added_last_run: -1 } },
      expected: "Unknown",
    },
    {
      name: "a valid zero with a malformed recent count",
      data: {
        stats: {
          index_docs_total: 0,
          docs_added_last_run: -1,
          last_updated: observedIndexUpdate,
        },
      },
      expected: "0",
    },
  ])(
    "renders only observed counts for $name and no profile list",
    ({ data, expected }) => {
      useSourceProfilesMock.mockReturnValue({ data: {} });
      useDataIndexStatsMock.mockReturnValue({ data });

      renderEvidencePage("/evidence", "en");

      const metrics = within(screen.getByTestId("evidence-metric-strip"));
      expect(
        metrics.getByRole("group", { name: "Source profiles" }),
      ).toHaveTextContent("Unknown");
      expect(metrics.getByRole("group", { name: "Gaps" })).toHaveTextContent(
        "Unknown",
      );
      const index = within(screen.getByRole("group", { name: "Index docs" }));
      expect(index.getByText(expected)).toBeInTheDocument();
      expect(screen.queryByText(/docs added last run/)).not.toBeInTheDocument();
    },
  );

  it("preserves registered and loaded counts in the mobile overview", () => {
    const previousWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { value: 375 });
    useConnectorsMock.mockReturnValue({
      data: {
        connectors: [
          { connector_id: "mobile-loaded", loaded: true },
          { connector_id: "mobile-unloaded", loaded: false },
        ],
      },
      isError: false,
      isLoading: false,
    });

    try {
      renderEvidencePage("/evidence", "en");

      const overview = within(screen.getByTestId("evidence-mobile-overview"));
      const loaded = within(
        overview.getByRole("group", { name: "Loaded connectors" }),
      );
      expect(loaded.getByText("1")).toBeInTheDocument();
      expect(loaded.getByText("2 registered connectors")).toBeInTheDocument();
    } finally {
      Object.defineProperty(window, "innerWidth", { value: previousWidth });
    }
  });

  it("renders the server-derived data-view profile-selection status", () => {
    useRunEvidenceContextMock.mockReturnValueOnce({
      data: {
        context: {
          dataNeeds: [],
          dataViewRequestProfileStatus: "caller_selected_profile",
          dataViewRequestRef: {
            artifact_id: "sha256:request-profile",
            kind: "ir.data_view_request",
            media_type: "application/json",
            manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
          },
          executionPlanRef: null,
          evidenceBundleRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId: "run-profile-origin",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderEvidencePage("/evidence?runId=run-profile-origin");

    expect(useRunDetailsMock).toHaveBeenCalledWith("run-profile-origin", {
      resolveCurrentAlias: true,
    });
    expect(useRunEvidenceContextMock).toHaveBeenCalledWith(
      "run-profile-origin",
      true,
    );

    const profileStatus = screen.getByTestId(
      "evidence-data-view-request-profile-status",
    );
    expect(profileStatus).toHaveAttribute(
      "data-profile-status",
      "caller_selected_profile",
    );
    expect(profileStatus).toHaveTextContent(
      "pages.evidence.profileSelection.status.callerSelected",
    );
    expect(profileStatus).toHaveTextContent(
      "pages.evidence.profileSelection.provenanceOnly",
    );
  });

  it("resolves a stable alias to Core context while keeping evidence links on the alias", () => {
    const artifactRef = {
      artifact_id: "alias-artifact",
      kind: "fabric.data_snapshot",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
    };
    runDetailsById.set("R_control-alias", {
      data: {
        run: { run_id: "core-attempt-1", source_kind: "core_run" },
      },
      error: null,
      isError: false,
      isFetching: false,
      isFetchedAfterMount: true,
      isLoading: false,
      isSuccess: true,
    });
    useRunEvidenceContextMock.mockReturnValueOnce({
      data: {
        context: {
          dataNeeds: [],
          dataSnapshotRef: artifactRef,
          dataViewRequestRef: null,
          evidenceBundleRef: null,
          executionPlanRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId: "core-attempt-1",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderEvidencePage(
      "/evidence?runId=R_control-alias&artifactId=alias-artifact",
    );

    expect(useRunEvidenceContextMock).toHaveBeenCalledWith(
      "core-attempt-1",
      true,
    );
    expect(screen.getByTestId("location")).toHaveTextContent(
      "runId=R_control-alias",
    );
    const evidenceLink = screen.getByRole("link", {
      name: /Open evidence alias-artifact/,
    });
    expect(
      new URL(
        evidenceLink.getAttribute("href") ?? "",
        window.location.origin,
      ).searchParams.get("runId"),
    ).toBe("R_control-alias");
  });

  it.each([
    {
      name: "non-Core route observation",
      details: {
        data: {
          run: { run_id: "R_control-alias", source_kind: "control_run" },
        },
        error: null,
        isError: false,
        isFetching: false,
        isFetchedAfterMount: true,
        isLoading: false,
        isSuccess: true,
      },
    },
    {
      name: "old Core observation during alias refresh",
      details: {
        data: {
          run: { run_id: "core-attempt-old", source_kind: "core_run" },
        },
        error: null,
        isError: false,
        isFetching: true,
        isFetchedAfterMount: true,
        isLoading: false,
        isSuccess: true,
      },
    },
    {
      name: "Core observation after a failed alias refresh",
      details: {
        data: {
          run: { run_id: "core-attempt-old", source_kind: "core_run" },
        },
        error: new Error("alias refresh failed"),
        isError: true,
        isFetching: false,
        isFetchedAfterMount: true,
        isLoading: false,
        isSuccess: false,
      },
    },
  ])("does not expose cached context for $name", ({ details }) => {
    runDetailsById.set("R_control-alias", details);
    useRunEvidenceContextMock.mockReturnValue({
      data: {
        context: {
          dataNeeds: [{ needId: "previous-attempt-need" }],
          executionPlanRef: null,
          evidenceBundleRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId: "core-attempt-old",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderEvidencePage(
      "/evidence?runId=R_control-alias&focus=need&needId=previous-attempt-need",
    );

    expect(useRunEvidenceContextMock).toHaveBeenCalledWith(undefined, false);
    expect(
      screen.queryByTestId("evidence-need-previous-attempt-need"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("data-intelligence-panel")).toHaveTextContent(
      "pages.evidence.degraded.needMissing",
    );
    expect(Boolean(screen.queryByText("pages.evidence.contextLoadError"))).toBe(
      details.isError,
    );
    expect(Boolean(screen.queryByText("pages.evidence.contextLoading"))).toBe(
      details.isFetching,
    );
  });

  it("switches evidence context after the same alias resolves to a new Core run", async () => {
    const user = userEvent.setup();
    const alias = "control-run-alias";
    const runA = "core-attempt-1";
    const runB = "core-attempt-2";
    const details = (coreRunId: string, isFetching = false) => ({
      data: { run: { run_id: coreRunId, source_kind: "core_run" } },
      error: null,
      isError: false,
      isFetching,
      isFetchedAfterMount: true,
      isLoading: false,
      isSuccess: true,
    });
    const context = (runId: string, needId: string) => ({
      data: {
        context: {
          dataNeeds: [{ needId }],
          dataViewRequestRef: null,
          executionPlanRef: null,
          evidenceBundleRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId,
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    let runBContextAvailable = false;
    runDetailsById.set(alias, details(runA));
    useRunEvidenceContextMock.mockImplementation((requestedRunId: unknown) => {
      if (requestedRunId === runA) return context(runA, "need-from-run-a");
      if (requestedRunId === runB && runBContextAvailable) {
        return context(runB, "need-from-run-b");
      }
      return context(runA, "need-from-run-a");
    });

    renderEvidencePage(
      `/evidence?runId=${alias}&focus=need&needId=need-from-run-a`,
    );
    expect(
      await screen.findByTestId("evidence-need-need-from-run-a"),
    ).toBeInTheDocument();

    runDetailsById.set(alias, details(runB, true));
    await user.click(screen.getByTestId("evidence-focus-plan"));
    expect(useRunEvidenceContextMock).toHaveBeenLastCalledWith(
      undefined,
      false,
    );
    expect(
      screen.queryByTestId("evidence-need-need-from-run-a"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("evidence-need-need-from-run-b"),
    ).not.toBeInTheDocument();

    runDetailsById.set(alias, details(runB));
    await user.click(screen.getByTestId("evidence-focus-promotion"));
    expect(useRunEvidenceContextMock).toHaveBeenLastCalledWith(runB, true);
    expect(
      screen.queryByTestId("evidence-need-need-from-run-a"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("evidence-need-need-from-run-b"),
    ).not.toBeInTheDocument();

    runBContextAvailable = true;
    await user.click(screen.getByTestId("evidence-focus-overview"));
    expect(
      screen.getByTestId("evidence-need-need-from-run-b"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "runId=control-run-alias",
    );
  });

  it("binds a palette-selected capability ref into the real discovery request", () => {
    renderEvidencePage(
      "/evidence?capability=capability%3Agenerated%3Aowner-row",
    );

    expect(
      screen.getByTestId("capability-discovery-request"),
    ).toHaveTextContent("capability:generated:owner-row");
  });

  it("does not render impossible authored manifest feature rows", () => {
    renderEvidencePage();

    expect(screen.queryByText("Profiles")).not.toBeInTheDocument();
  });

  it("renders the workspace evidence overview", () => {
    renderEvidencePage();

    expect(screen.getByTestId("evidence-page")).toBeInTheDocument();
    const metricStrip = screen.getByTestId("evidence-metric-strip");
    expect(metricStrip).toBeInTheDocument();
    expect(screen.getByText("pages.evidence.heroTitle")).toBeInTheDocument();
    expect(
      within(metricStrip).getByText("pages.evidence.loadedConnectors"),
    ).toBeInTheDocument();
    expect(
      within(metricStrip).getByText("common.confidence"),
    ).toBeInTheDocument();
    expect(screen.getByText("workspace:overview:")).toBeInTheDocument();
    expect(screen.getByTestId("freshness-braid-panel")).toHaveTextContent(
      "world-bank",
    );
    expect(screen.getAllByText("World Bank CPI")).not.toHaveLength(0);
    expect(screen.getAllByText("CPI")).not.toHaveLength(0);
    expect(markUiMilestoneMock).toHaveBeenCalledWith(
      "evidence.workspace.insight.ready",
      expect.any(Object),
    );
  });

  it("hard-coded copy cannot mint verified provenance", () => {
    renderEvidencePage();

    const strip = screen.getByTestId("provenance-strip");
    expect(
      within(strip).getByText("Live", { selector: "span" }),
    ).toBeInTheDocument();
    expect(within(strip).queryByLabelText("verified")).not.toBeInTheDocument();
    for (const item of within(strip).getAllByRole("listitem")) {
      expect(item).not.toHaveAttribute("data-intent");
    }
    for (const glyph of within(strip).getAllByRole("img")) {
      expect(glyph).not.toHaveAttribute("data-glyph-intent");
    }
  });

  it("switches the production slice between freshness braid and connector cards", async () => {
    const user = userEvent.setup();

    await renderAuthorizedEvidencePage();

    await user.click(
      screen.getByRole("button", {
        name: "phase32.connectors.title",
      }),
    );

    expect(screen.getByTestId("connector-character-cards")).toHaveTextContent(
      "world-bank",
    );
    expect(screen.getByTestId("location")).toHaveTextContent(
      "surface=connector-cards",
    );
  });

  it("surfaces degraded run-context selectors and clears query params", async () => {
    const user = userEvent.setup();

    useRunEvidenceContextMock.mockReturnValueOnce({
      data: {
        context: {
          dataNeeds: [],
          executionPlanRef: null,
          evidenceBundleRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId: "run-1",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderEvidencePage(
      "/evidence?runId=run-1&focus=need&needId=missing-need&artifactId=missing-artifact",
    );

    expect(
      screen.getByText(
        'context:need:pages.evidence.degraded.needMissing:{"needId":"missing-need"}|pages.evidence.degraded.artifactMissing:{"artifactId":"missing-artifact"}',
      ),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "pages.evidence.clearContext" }),
    );

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/evidence"),
    );
  });

  it("keeps same-blob profile refs separately selectable through the evidence view", async () => {
    const user = userEvent.setup();
    const profileA = `sha256:${"a".repeat(64)}`;
    const profileB = `sha256:${"b".repeat(64)}`;
    const refA = {
      artifact_id: "shared-blob",
      kind: "fabric.data_snapshot",
      media_type: "application/json",
      manifest_profile_sha256: profileA,
    };
    const refB = { ...refA, manifest_profile_sha256: profileB };
    useRunEvidenceContextMock.mockReturnValue({
      data: {
        context: {
          dataNeeds: [],
          dataSnapshotRef: refA,
          dataViewRequestRef: null,
          evidenceBundleRef: null,
          executionPlanRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [refB],
          runId: "run-profiled",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderAuthorizedEvidencePage("/evidence?runId=run-profiled");

    const refKeyA = evidenceArtifactRefKey(refA);
    const refKeyB = evidenceArtifactRefKey(refB);
    const profileAButton = screen.getByTestId(
      `evidence-artifact-${encodeURIComponent(refKeyA)}`,
    );
    const profileBButton = screen.getByTestId(
      `evidence-artifact-${encodeURIComponent(refKeyB)}`,
    );
    expect(profileAButton).not.toBe(profileBButton);
    expect(profileAButton).toHaveTextContent(profileA);
    expect(profileBButton).toHaveTextContent(profileB);

    const expectSelectedProfile = (profile: string, refKey: string) => {
      expect(screen.getByTestId("selected-artifact-profile")).toHaveTextContent(
        profile,
      );
      const selectedRoute = new URL(
        screen.getByTestId("location").textContent ?? "",
        window.location.origin,
      );
      expect(selectedRoute.pathname).toBe("/evidence");
      expect(selectedRoute.searchParams.get("runId")).toBe("run-profiled");
      expect(selectedRoute.searchParams.get("focus")).toBe("artifact");
      expect(selectedRoute.searchParams.get("artifactId")).toBe("shared-blob");
      expect(selectedRoute.searchParams.get("artifactRefKey")).toBe(refKey);
    };

    await user.click(profileAButton);
    expectSelectedProfile(profileA, refKeyA);
    await user.click(profileBButton);
    expectSelectedProfile(profileB, refKeyB);

    const profileNavigation = screen.getByRole("link", {
      name: "Open evidence shared-blob",
    });
    expect(profileNavigation).toHaveAttribute(
      "data-evidence-ref",
      refA.artifact_id,
    );
    const profileNavigationRoute = new URL(
      profileNavigation.getAttribute("href") ?? "",
      window.location.origin,
    );
    expect(profileNavigationRoute.pathname).toBe("/evidence");
    expect(profileNavigationRoute.searchParams.get("runId")).toBe(
      "run-profiled",
    );
    expect(profileNavigationRoute.searchParams.get("focus")).toBe("artifact");
    expect(profileNavigationRoute.searchParams.get("artifactId")).toBe(
      refA.artifact_id,
    );
    expect(profileNavigationRoute.searchParams.get("artifactRefKey")).toBe(
      refKeyA,
    );
  });

  it.each([
    ["en", "Artifact shared-blob has multiple profiles."],
    ["uk", "Артефакт shared-blob має кілька профілів."],
  ] as const)(
    "refuses an ambiguous ID-only selector in %s",
    (locale, message) => {
      const profileA = `sha256:${"a".repeat(64)}`;
      const profileB = `sha256:${"b".repeat(64)}`;
      const refA = {
        artifact_id: "shared-blob",
        kind: "fabric.data_snapshot",
        media_type: "application/json",
        manifest_profile_sha256: profileA,
      };
      useRunEvidenceContextMock.mockReturnValueOnce({
        data: {
          context: {
            dataNeeds: [],
            dataSnapshotRef: refA,
            dataViewRequestRef: null,
            evidenceBundleRef: null,
            executionPlanRef: null,
            fetchPlans: [],
            inputBindingsRef: null,
            promotionCandidates: [],
            relatedArtifacts: [{ ...refA, manifest_profile_sha256: profileB }],
            runId: "run-profiled",
            warnings: [],
          },
        },
        error: null,
        isError: false,
        isLoading: false,
      });

      renderEvidencePage(
        "/evidence?runId=run-profiled&artifactId=shared-blob",
        locale,
      );

      expect(screen.getByTestId("selected-artifact-profile")).toHaveTextContent(
        "none",
      );
      expect(screen.getByTestId("data-intelligence-panel")).toHaveTextContent(
        message,
      );
    },
  );

  it("keeps same-ID same-profile refs with different kind or media selectable", async () => {
    const user = userEvent.setup();
    const profile = `sha256:${"a".repeat(64)}`;
    const jsonRef = {
      artifact_id: "shared-blob",
      kind: "fabric.data_snapshot",
      media_type: "application/json",
      manifest_profile_sha256: profile,
    };
    const textRef = {
      ...jsonRef,
      kind: "fabric.text_snapshot",
      media_type: "text/plain",
    };
    useRunEvidenceContextMock.mockReturnValue({
      data: {
        context: {
          dataNeeds: [],
          dataSnapshotRef: jsonRef,
          dataViewRequestRef: null,
          evidenceBundleRef: null,
          executionPlanRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [textRef],
          runId: "run-profiled",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderAuthorizedEvidencePage("/evidence?runId=run-profiled");

    const jsonKey = evidenceArtifactRefKey(jsonRef);
    const textKey = evidenceArtifactRefKey(textRef);
    expect(
      screen.getByTestId(`evidence-artifact-${encodeURIComponent(jsonKey)}`),
    ).toBeInTheDocument();
    await user.click(
      screen.getByTestId(`evidence-artifact-${encodeURIComponent(textKey)}`),
    );
    expect(screen.getByTestId("selected-artifact-kind")).toHaveTextContent(
      "fabric.text_snapshot",
    );
    expect(
      screen.getByTestId("selected-artifact-media-type"),
    ).toHaveTextContent("text/plain");
  });

  it("holds the mounted page and connector hook until current identity is verified", async () => {
    let releaseAuth!: () => void;
    let markAuthStarted!: () => void;
    const authHeld = new Promise<void>((resolve) => {
      releaseAuth = resolve;
    });
    const authStarted = new Promise<void>((resolve) => {
      markAuthStarted = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        markAuthStarted();
        await authHeld;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    try {
      renderEvidencePageThroughWorkspace();
      await authStarted;

      expect(screen.queryByTestId("evidence-page")).not.toBeInTheDocument();
      expect(useConnectorsMock).not.toHaveBeenCalled();
    } finally {
      releaseAuth();
    }

    expect(await screen.findByTestId("evidence-page")).toBeInTheDocument();
    expect(useConnectorsMock).toHaveBeenCalled();
    expect(useConnectorsMock).toHaveBeenCalledWith();
  });

  it("refuses repeated full-ref selectors instead of selecting the last value", () => {
    const ref = {
      artifact_id: "shared-blob",
      kind: "fabric.data_snapshot",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
    };
    useRunEvidenceContextMock.mockReturnValueOnce({
      data: {
        context: {
          dataNeeds: [],
          dataSnapshotRef: ref,
          dataViewRequestRef: null,
          evidenceBundleRef: null,
          executionPlanRef: null,
          fetchPlans: [],
          inputBindingsRef: null,
          promotionCandidates: [],
          relatedArtifacts: [],
          runId: "run-profiled",
          warnings: [],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    const key = evidenceArtifactRefKey(ref);

    renderEvidencePage(
      `/evidence?runId=run-profiled&artifactId=shared-blob&artifactRefKey=${encodeURIComponent(key)}&artifactRefKey=${encodeURIComponent(key)}`,
    );

    expect(screen.getByTestId("selected-artifact-profile")).toHaveTextContent(
      "none",
    );
    expect(screen.getByTestId("data-intelligence-panel")).toHaveTextContent(
      "artifactReferenceInvalid",
    );
  });
});
