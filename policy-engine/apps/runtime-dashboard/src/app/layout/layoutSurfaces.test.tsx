import type { ReactNode } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

const {
  connectedTemporalScrubberMock,
  dismissIncidentMock,
  cycleDensityMock,
  useDensityMock,
  setInterfaceModeMock,
  setLocaleMock,
  toggleThemeMock,
  useCapabilitiesMock,
  useAuthzDecisionMock,
  useMaybeAuthzMock,
  useFeatureFlagsMock,
  useHealthMock,
  useInterfaceModeMock,
  useMaybeCounterfactualMock,
  useRunDetailsMock,
  useRunsLiveStatusMock,
  useRunsSampleMock,
  useRunScenariosMock,
  useRuntimeApiIncidentMock,
  useThemeMock,
  setCounterfactualModeMock,
  setCounterfactualScenarioIdMock,
} = vi.hoisted(() => ({
  connectedTemporalScrubberMock: vi.fn(),
  dismissIncidentMock: vi.fn(),
  cycleDensityMock: vi.fn(),
  setCounterfactualModeMock: vi.fn(),
  setCounterfactualScenarioIdMock: vi.fn(),
  setInterfaceModeMock: vi.fn(),
  setLocaleMock: vi.fn(),
  toggleThemeMock: vi.fn(),
  useDensityMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useAuthzDecisionMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
  useHealthMock: vi.fn(),
  useInterfaceModeMock: vi.fn(),
  useMaybeCounterfactualMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
  useRunsLiveStatusMock: vi.fn(),
  useRunsSampleMock: vi.fn(),
  useRunScenariosMock: vi.fn(),
  useRuntimeApiIncidentMock: vi.fn(),
  useThemeMock: vi.fn(),
}));

vi.mock("@/app/layout/ConnectedTemporalScrubber", () => ({
  ConnectedTemporalScrubber: (props: {
    className?: string;
    runId: string | null;
  }) => {
    connectedTemporalScrubberMock(props);
    return <div data-testid="connected-temporal-scrubber" />;
  },
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => useAuthzDecisionMock(),
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: (...args: unknown[]) => useCapabilitiesMock(...args),
}));

// The chrome owns authorization/layout; capability transport is an ancillary fixture.
vi.mock("@/api/hooks/useCapabilitySearch", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/hooks/useCapabilitySearch")>()),
  useCapabilitySearch: () => ({ data: undefined }),
}));

vi.mock("@/api/hooks/useHealth", () => ({
  useHealth: (...args: unknown[]) => useHealthMock(...args),
}));

vi.mock("@/api/hooks/useScenarioCapabilities", () => ({
  useRunScenarios: (...args: unknown[]) => useRunScenariosMock(...args),
  useScenarioCapabilities: vi.fn(),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/app/providers/useCounterfactual", () => ({
  useMaybeCounterfactual: (...args: unknown[]) =>
    useMaybeCounterfactualMock(...args),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: (...args: unknown[]) => useFeatureFlagsMock(...args),
}));

vi.mock("@/app/providers/DensityProvider", () => ({
  useDensity: (...args: unknown[]) => useDensityMock(...args),
}));

vi.mock("@/app/providers/InterfaceModeProvider", () => ({
  useInterfaceMode: (...args: unknown[]) => useInterfaceModeMock(...args),
}));

vi.mock("@/app/providers/ThemeProvider", () => ({
  useTheme: (...args: unknown[]) => useThemeMock(...args),
}));

vi.mock("@/app/providers/RunsLiveProvider", () => ({
  useRunsLiveStatus: (...args: unknown[]) => useRunsLiveStatusMock(...args),
}));

vi.mock("@/features/commandPalette", () => ({
  CommandPalette: ({ open }: { open: boolean }) => (
    <div data-testid="command-palette" data-open={open} />
  ),
}));

vi.mock("@/features/runs/api/useRunsSample", () => ({
  useRunsSample: (...args: unknown[]) => useRunsSampleMock(...args),
}));

vi.mock("@/app/providers/RuntimeApiProvider", () => ({
  useRuntimeApiIncident: (...args: unknown[]) =>
    useRuntimeApiIncidentMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  SUPPORTED_LOCALES: ["en", "uk"],
  useI18n: () => ({
    label: (
      _namespace: string,
      value: string | null | undefined,
      fallback: string,
    ) => fallback ?? value ?? "",
    locale: "en",
    setLocale: setLocaleMock,
    t: (key: string, payload?: Record<string, unknown>) =>
      payload ? `${key}:${JSON.stringify(payload)}` : key,
  }),
  useOptionalI18n: () => ({
    label: (
      _namespace: string,
      value: string | null | undefined,
      fallback: string,
    ) => fallback ?? value ?? "",
    locale: "en",
    setLocale: setLocaleMock,
    t: (key: string, payload?: Record<string, unknown>) =>
      payload ? `${key}:${JSON.stringify(payload)}` : key,
  }),
}));

import AppShell from "@/app/layout/AppShell";
import { GlobalRuntimeBanner } from "@/app/layout/GlobalRuntimeBanner";
import Header from "@/app/layout/Header";
import Sidebar from "@/app/layout/Sidebar";
import { buildFeatureFlags } from "@/test/featureFlags";

function renderWithRouter(ui: ReactNode, initialEntry = "/runs") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>{ui}</MemoryRouter>,
  );
}

function authorizeRunViewing(canView = true) {
  useMaybeAuthzMock.mockReturnValue({
    can: (permission: string) => canView && permission === "runs.view",
    decision: { kind: canView ? "verified" : "unknown" },
    errorKind: null,
    hasRole: () => false,
    isWorkspaceAllowed: () => canView,
    permissions: new Set(canView ? ["runs.view"] : []),
    roles: new Set<string>(),
    sessionGeneration: 17,
    status: "ready",
    user: undefined,
  });
}

function mockViewport(width: number) {
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    value: width,
    writable: true,
  });

  window.matchMedia = vi.fn((query: string) => {
    const maxWidthMatch = query.match(/\(max-width:\s*(\d+)px\)/);
    const minWidthMatch = query.match(/\(min-width:\s*(\d+)px\)/);
    const matches =
      (maxWidthMatch ? width <= Number(maxWidthMatch[1]) : true) &&
      (minWidthMatch ? width >= Number(minWidthMatch[1]) : true);

    return {
      addEventListener: () => undefined,
      addListener: () => undefined,
      dispatchEvent: () => false,
      matches,
      media: query,
      onchange: null,
      removeEventListener: () => undefined,
      removeListener: () => undefined,
    };
  });
}

describe("layout surfaces", () => {
  beforeEach(() => {
    mockViewport(1280);
    connectedTemporalScrubberMock.mockReset();
    dismissIncidentMock.mockReset();
    setCounterfactualModeMock.mockReset();
    setCounterfactualScenarioIdMock.mockReset();
    setInterfaceModeMock.mockReset();
    setLocaleMock.mockReset();
    toggleThemeMock.mockReset();
    cycleDensityMock.mockReset();
    useCapabilitiesMock.mockReset();
    useAuthzDecisionMock.mockReset();
    useAuthzDecisionMock.mockReturnValue({
      can: () => true,
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });
    useMaybeAuthzMock.mockReset();
    useMaybeAuthzMock.mockReturnValue({
      decision: { kind: "unknown" },
      roles: new Set<string>(),
      sessionGeneration: null,
      status: "loading",
      user: undefined,
    });
    useCapabilitiesMock.mockReturnValue({
      data: {
        features: [
          { enabled: true, key: "workflow_runs", label: "Workflow runs" },
          { enabled: true, key: "lex_pipeline", label: "Lex pipeline" },
        ],
      },
      isError: false,
      isLoading: false,
    });
    useFeatureFlagsMock.mockReset();
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags(),
    });
    useDensityMock.mockReset();
    useDensityMock.mockReturnValue({
      cycleDensity: cycleDensityMock,
      density: "comfortable",
      setDensity: vi.fn(),
    });
    useHealthMock.mockReset();
    useHealthMock.mockReturnValue({
      data: { status: "ok" },
      isError: false,
      isLoading: false,
    });
    useInterfaceModeMock.mockReset();
    useInterfaceModeMock.mockReturnValue({
      mode: "analyst" as const,
      setMode: setInterfaceModeMock,
      isClerk: false,
      isAnalyst: true,
    });
    useMaybeCounterfactualMock.mockReset();
    useMaybeCounterfactualMock.mockReturnValue({
      mode: "actual",
      scenarioId: null,
      setMode: setCounterfactualModeMock,
      setScenarioId: setCounterfactualScenarioIdMock,
    });
    useRunsLiveStatusMock.mockReset();
    useRunsLiveStatusMock.mockReturnValue({
      lastEventAt: Date.now(),
      status: "live",
    });
    useRunsSampleMock.mockReset();
    useRunsSampleMock.mockReturnValue({
      data: {
        page: {
          count: 2,
          total: 2,
          next_cursor: null,
        },
        runs: [
          {
            decision_review_required: true,
            run_id: "run-1",
            status: "blocked_preflight",
          },
          {
            decision_review_required: false,
            run_id: "run-2",
            status: "completed",
          },
        ],
      },
    });
    useRunScenariosMock.mockReset();
    useRunScenariosMock.mockReturnValue({
      data: { scenarios: [] },
      error: null,
      isError: false,
      isLoading: false,
    });
    useRunDetailsMock.mockReset();
    useRunDetailsMock.mockReturnValue({
      data: { run: { run_id: "run-1", source_kind: "core_run" } },
      error: null,
      isError: false,
      isFetchedAfterMount: true,
      isFetching: false,
      isLoading: false,
      isSuccess: true,
    });
    useRuntimeApiIncidentMock.mockReset();
    useRuntimeApiIncidentMock.mockReturnValue({
      dismissIncident: dismissIncidentMock,
      incident: null,
    });
    useThemeMock.mockReset();
    useThemeMock.mockReturnValue({
      theme: "light",
      toggleTheme: toggleThemeMock,
    });
  });

  it("renders the application shell with sidebar, header, and main content", () => {
    renderWithRouter(
      <AppShell>
        <div>Run workspace</div>
      </AppShell>,
    );

    expect(screen.getByTestId("app-shell")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "common.skipToContent" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("shell-sidebar")).toBeInTheDocument();
    expect(screen.getByTestId("shell-header")).toBeInTheDocument();
    expect(screen.getByText("Run workspace")).toBeInTheDocument();
  });

  it("opens visible search and keyboard help from the production shell", async () => {
    const user = userEvent.setup();
    useMaybeAuthzMock.mockReturnValue({
      can: (permission: string) => permission === "runs.view",
      decision: {
        kind: "verified",
        isWorkspaceAllowed: () => true,
      },
      roles: new Set(["policy_analyst"]),
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });

    renderWithRouter(
      <AppShell>
        <div>Run workspace</div>
      </AppShell>,
    );

    expect(screen.getByTestId("command-palette")).toHaveAttribute(
      "data-open",
      "false",
    );
    await user.click(
      screen.getByRole("button", { name: "shell.header.searchWork" }),
    );
    expect(screen.getByTestId("command-palette")).toHaveAttribute(
      "data-open",
      "true",
    );

    expect(screen.getByTestId("header-verified-roles")).toHaveTextContent(
      "policy_analyst",
    );
    await user.click(screen.getByRole("button", { name: "shell.header.help" }));
    expect(
      screen.getByRole("dialog", { name: "shell.shortcuts.dialogLabel" }),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "common.close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each([
    [{ run_id: "run-1", scenarios: [] }, "noScenarioSupport"],
    [{ run_id: "run-1" }, "scenarioLoadError"],
    [{ run_id: "run-2", scenarios: [] }, "scenarioLoadError"],
    [
      {
        run_id: "run-1",
        scenarios: [{ baseline_run_id: "run-2", id: "foreign" }],
      },
      "scenarioLoadError",
    ],
  ] as const)(
    "keeps an unavailable scenario out of shell controls for %o",
    (data, reason) => {
      authorizeRunViewing();
      useRunScenariosMock.mockReturnValueOnce({
        data,
        isPending: false,
        isError: false,
      });
      renderWithRouter(
        <AppShell>
          <div>Run detail</div>
        </AppShell>,
        "/runs/run-1/overview",
      );
      expect(
        screen.getByRole("option", {
          name: "shared.ui.counterfactual." + reason,
        }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("combobox", {
          name: "shared.ui.counterfactual.scenario",
        }),
      ).toBeDisabled();
      expect(setCounterfactualScenarioIdMock).not.toHaveBeenCalled();
    },
  );

  it("shows counterfactual controls on concrete run routes", async () => {
    const user = userEvent.setup();
    authorizeRunViewing();
    useRunScenariosMock.mockReturnValueOnce({
      data: {
        run_id: "run-1",
        scenarios: [
          {
            baseline_run_id: "run-1",
            id: "scn-1",
            policy_question: "Rate cut",
            status: "computed",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderWithRouter(
      <AppShell>
        <div>Run detail</div>
      </AppShell>,
      "/runs/run-1/overview",
    );

    expect(screen.getByTestId("counterfactual-shell-rail")).toBeInTheDocument();
    await user.click(
      screen.getByRole("radio", {
        name: "shared.ui.counterfactual.mode.actual_vs_scenario",
      }),
    );

    expect(setCounterfactualScenarioIdMock).toHaveBeenCalledWith("scn-1");
    expect(setCounterfactualModeMock).toHaveBeenCalledWith(
      "actual_vs_scenario",
    );
  });

  it("loads shell scenarios from the resolved Core run for a stable alias", () => {
    authorizeRunViewing();
    useRunDetailsMock.mockReturnValueOnce({
      data: { run: { run_id: "core-run-1", source_kind: "core_run" } },
      error: null,
      isError: false,
      isFetchedAfterMount: true,
      isFetching: false,
      isLoading: false,
      isSuccess: true,
    });
    useRunScenariosMock.mockReturnValueOnce({
      data: {
        run_id: "core-run-1",
        scenarios: [
          {
            baseline_run_id: "core-run-1",
            id: "scn-1",
            policy_question: "Rate cut",
            status: "computed",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderWithRouter(
      <AppShell>
        <div>Run detail</div>
      </AppShell>,
      "/runs/R_control-alias/overview",
    );

    expect(useRunDetailsMock).toHaveBeenCalledWith("R_control-alias", {
      resolveCurrentAlias: true,
    });
    expect(useRunScenariosMock).toHaveBeenCalledWith("core-run-1", {
      enabled: true,
    });
    expect(screen.getByTestId("counterfactual-shell-rail")).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", {
        name: "shared.ui.counterfactual.scenario",
      }),
    ).toBeEnabled();
  });

  it("uses a cached direct Core observation without waiting for a new fetch", () => {
    authorizeRunViewing();
    useRunDetailsMock.mockReturnValueOnce({
      data: { run: { run_id: "run-1", source_kind: "core_run" } },
      error: null,
      isError: false,
      isFetchedAfterMount: false,
      isFetching: false,
      isLoading: false,
      isSuccess: true,
    });

    renderWithRouter(
      <AppShell>
        <div>Run detail</div>
      </AppShell>,
      "/runs/run-1/overview",
    );

    expect(useRunScenariosMock).toHaveBeenCalledWith("run-1", {
      enabled: true,
    });
  });

  it("keeps direct non-Core run routes without requesting scenarios", () => {
    authorizeRunViewing();
    useRunDetailsMock.mockReturnValueOnce({
      data: { run: { run_id: "run-1", source_kind: "workflow_run" } },
      error: null,
      isError: false,
      isFetchedAfterMount: true,
      isFetching: false,
      isLoading: false,
      isSuccess: true,
    });

    renderWithRouter(
      <AppShell>
        <div>Workflow run</div>
      </AppShell>,
      "/runs/run-1/overview",
    );

    expect(useRunScenariosMock).toHaveBeenCalledWith(undefined, {
      enabled: false,
    });
    expect(
      screen.getByRole("option", {
        name: "shared.ui.counterfactual.noScenarioSupport",
      }),
    ).toBeInTheDocument();
  });

  it("waits for post-mount refresh of a prefetched alias observation", () => {
    authorizeRunViewing();
    useRunDetailsMock.mockReturnValueOnce({
      data: { run: { run_id: "core-run-1", source_kind: "core_run" } },
      error: null,
      isError: false,
      isFetchedAfterMount: false,
      isFetching: false,
      isLoading: false,
      isSuccess: true,
    });

    renderWithRouter(
      <AppShell>
        <div>Run detail</div>
      </AppShell>,
      "/runs/R_control-alias/overview",
    );

    expect(useRunScenariosMock).toHaveBeenCalledWith(undefined, {
      enabled: false,
    });
    expect(
      screen.getByRole("option", {
        name: "shared.ui.counterfactual.loadingScenarios",
      }),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "resolving",
      { isFetchedAfterMount: false, isFetching: true, isError: false },
    ],
    ["denied", { isFetchedAfterMount: true, isFetching: false, isError: true }],
  ] as const)(
    "does not request scenarios while run identity is %s",
    (_state, queryState) => {
      authorizeRunViewing();
      useRunDetailsMock.mockReturnValueOnce({
        data: undefined,
        error: queryState.isError ? new Error("unavailable") : null,
        ...queryState,
        isLoading: !queryState.isFetchedAfterMount,
        isSuccess: false,
      });

      renderWithRouter(
        <AppShell>
          <div>Run detail</div>
        </AppShell>,
        "/runs/R_control-alias/overview",
      );

      expect(useRunScenariosMock).toHaveBeenCalledWith(undefined, {
        enabled: false,
      });
      expect(
        screen.getByRole("combobox", {
          name: "shared.ui.counterfactual.scenario",
        }),
      ).toBeDisabled();
      expect(
        screen.getByRole("option", {
          name:
            "shared.ui.counterfactual." +
            (queryState.isError ? "scenarioLoadError" : "loadingScenarios"),
        }),
      ).toBeInTheDocument();
    },
  );

  it.each(["loading", "denied"] as const)(
    "does not load protected run details while run viewing is %s",
    (authzState) => {
      useMaybeAuthzMock.mockReturnValue({
        can: () => false,
        decision: { kind: "unknown" },
        errorKind: null,
        hasRole: () => false,
        isWorkspaceAllowed: () => false,
        permissions: new Set<string>(),
        roles: new Set<string>(),
        sessionGeneration: null,
        status: authzState === "loading" ? "loading" : "ready",
        user: undefined,
      });

      renderWithRouter(
        <AppShell>
          <div>Protected run detail</div>
        </AppShell>,
        "/runs/run-1/overview",
      );

      expect(useRunDetailsMock).not.toHaveBeenCalled();
      expect(useRunScenariosMock).not.toHaveBeenCalled();
      expect(
        screen.queryByTestId("counterfactual-shell-rail"),
      ).not.toBeInTheDocument();
    },
  );

  it.each(["report", "case", "deck"])(
    "refuses a pasted cursor before mounting %s and preserves replay pins",
    (route) => {
      authorizeRunViewing();
      const base = "/runs/run-1/" + route;
      const query = "?source_ref=a%2Fb&revision=one&revision=two&unknown=z%20x";
      const mounted = renderWithRouter(
        <AppShell>
          <div>Replay reader</div>
        </AppShell>,
        base +
          query +
          "&valid_at=bad&t=2026-04-12&%74x_at=a&branch=draft&snapshot_id=b&scenario_id=c&cf_mode=scenario#trace",
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "common.replayTimeUnsupported",
      );
      expect(
        screen.getByRole("link", { name: "common.openWithoutTime" }),
      ).toHaveAttribute("href", base + query + "#trace");
      expect(screen.queryByText("Replay reader")).not.toBeInTheDocument();
      expect(connectedTemporalScrubberMock).not.toHaveBeenCalled();
      mounted.unmount();
      renderWithRouter(
        <AppShell>
          <div>Replay reader</div>
        </AppShell>,
        base + query + "#trace",
      );
      expect(screen.getByText("Replay reader")).toBeVisible();
      expect(useRunScenariosMock).not.toHaveBeenCalled();
      expect(
        screen.queryByTestId("counterfactual-shell-rail"),
      ).not.toBeInTheDocument();
      expect(connectedTemporalScrubberMock).not.toHaveBeenCalled();
    },
  );

  it("can clear a mode-only scenario link without changing the report anchor", () => {
    authorizeRunViewing();
    renderWithRouter(
      <AppShell>
        <div>Strict reader</div>
      </AppShell>,
      "/runs/run-1/report?cf_mode=compare#trace",
    );
    expect(screen.queryByText("Strict reader")).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "common.openWithoutTime" }),
    ).toHaveAttribute("href", "/runs/run-1/report#trace");
  });

  it("keeps a temporal run tab mounted with its requested cursor", () => {
    renderWithRouter(
      <AppShell>
        <div>Temporal reader</div>
      </AppShell>,
      "/runs/run-1/timeline?valid_at=2026-04-12",
    );
    expect(screen.getByText("Temporal reader")).toBeVisible();
    expect(screen.getByTestId("connected-temporal-scrubber")).toBeVisible();
  });

  it("does not mount run-scoped controls for the global Cycle Board", () => {
    renderWithRouter(
      <AppShell>
        <div>Cycle Board</div>
      </AppShell>,
      "/runs/cycle-board",
    );

    expect(useRunScenariosMock).not.toHaveBeenCalled();
    expect(connectedTemporalScrubberMock).toHaveBeenCalled();
    expect(
      connectedTemporalScrubberMock.mock.calls.every(
        ([props]) => (props as { runId: string | null }).runId === null,
      ),
    ).toBe(true);
    expect(
      screen.queryByTestId("counterfactual-shell-rail"),
    ).not.toBeInTheDocument();
  });

  it("removes command and what-if entry surfaces when rollout flags are false", () => {
    useFeatureFlagsMock.mockReturnValueOnce({
      flags: buildFeatureFlags({
        enableCommandPalette: false,
        enableWhatIfAnalysis: false,
      }),
    });

    renderWithRouter(
      <AppShell>
        <div>Run detail</div>
      </AppShell>,
      "/runs/run-1/overview",
    );

    expect(screen.queryByTestId("command-palette")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("counterfactual-shell-rail"),
    ).not.toBeInTheDocument();
  });

  it("switches to Atlas brand lockups when Atlas v2 is enabled", () => {
    useFeatureFlagsMock.mockReturnValueOnce({
      flags: buildFeatureFlags({ enableAtlasV2: true }),
    });

    renderWithRouter(<Sidebar />);
    expect(screen.getByTestId("atlas-logo-lockup")).toBeInTheDocument();

    useFeatureFlagsMock.mockReturnValueOnce({
      flags: buildFeatureFlags({ enableAtlasV2: true }),
    });
    renderWithRouter(<Header />);
    expect(screen.getByTestId("atlas-logo-mark-24")).toBeInTheDocument();
  });

  it("renders bottom navigation only on real mobile widths", () => {
    mockViewport(700);
    const tabletView = renderWithRouter(
      <AppShell>
        <div>Tablet workspace</div>
      </AppShell>,
    );

    expect(
      screen.queryByRole("navigation", { name: "mobile.nav.ariaLabel" }),
    ).not.toBeInTheDocument();
    tabletView.unmount();

    mockViewport(375);
    renderWithRouter(
      <AppShell>
        <div>Mobile workspace</div>
      </AppShell>,
      "/runs/compare?base=run-1&target=run-2",
    );

    const mobileNav = within(
      screen.getByRole("navigation", { name: "mobile.nav.ariaLabel" }),
    );
    expect(mobileNav.getAllByRole("link", { current: "page" })).toEqual([
      mobileNav.getByRole("link", { name: "mobile.nav.runs" }),
    ]);
    expect(screen.getByTestId("mobile-nav-brand-point")).toBeInTheDocument();
  });

  it("renders header status badges and responds to theme and locale controls", async () => {
    const user = userEvent.setup();

    renderWithRouter(<Header />);

    expect(screen.getByText("ok")).toHaveClass("bg-white/65", "text-muted");
    expect(screen.getByText("shell.header.live")).toBeInTheDocument();
    expect(
      screen.getByText('shell.header.runsInReview:{"count":1}'),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "shell.header.theme" }),
    );
    await user.click(
      screen.getByRole("button", {
        name: "shell.header.locale common.locale.uk",
      }),
    );

    expect(toggleThemeMock).toHaveBeenCalledTimes(1);
    expect(setLocaleMock).toHaveBeenCalledWith("uk");
  });

  it("renders an open health label verbatim with neutral clothing", () => {
    useHealthMock.mockReturnValueOnce({
      data: { status: "awaiting_external_attestation" },
      isError: false,
      isLoading: false,
    });

    renderWithRouter(<Header />);

    const ownerLabel = screen.getByText("awaiting_external_attestation");
    expect(ownerLabel).toHaveClass("bg-white/65", "text-muted");
    expect(screen.queryByText("shell.header.apiOk")).not.toBeInTheDocument();
  });

  it("uses decision_review_required and never status text for the review count", () => {
    useRunsSampleMock.mockReturnValueOnce({
      data: {
        page: {
          count: 3,
          total: 3,
          next_cursor: null,
        },
        runs: [
          {
            decision_review_required: true,
            run_id: "run-review",
            status: "awaiting_external_attestation",
          },
          {
            decision_review_required: false,
            run_id: "run-blocked-1",
            status: "blocked_by_external_owner",
          },
          {
            decision_review_required: false,
            run_id: "run-blocked-2",
            status: "failed",
          },
        ],
      },
    });

    renderWithRouter(<Header />);

    expect(
      screen.getByText('shell.header.runsInReview:{"count":1}'),
    ).toBeInTheDocument();
  });

  it("renders loading and unavailable header states", () => {
    useHealthMock.mockReturnValueOnce({
      data: undefined,
      isError: false,
      isLoading: true,
    });

    renderWithRouter(<Header />);
    expect(screen.getByText("shell.header.checking")).toBeInTheDocument();

    useHealthMock.mockReturnValueOnce({
      data: undefined,
      isError: true,
      isLoading: false,
    });

    renderWithRouter(<Header />);
    expect(screen.getByText("shell.header.unavailable")).toBeInTheDocument();
  });

  it("renders sidebar workspace navigation and unavailable watch posture", () => {
    renderWithRouter(<Sidebar />, "/");

    expect(screen.getByTestId("shell-nav-commandCenter")).toBeInTheDocument();
    expect(screen.getByText("common.unavailable")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "mode.analyst" })).toBeChecked();
  });

  it("renders unavailable watch posture instead of guessing blocked runs", () => {
    useRunsSampleMock.mockReturnValueOnce({
      data: {
        runs: [{ run_id: "run-opaque", status: "blocked_by_external_owner" }],
      },
    });

    renderWithRouter(<Sidebar />, "/");

    expect(screen.getByText("common.unavailable")).toBeInTheDocument();
    expect(
      screen.queryByText("shell.watchStatusBlocked"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("shell.watchStatusStable"),
    ).not.toBeInTheDocument();
  });

  it("uses native radio inputs for the mode toggle with tab and arrow keyboard support", async () => {
    const user = userEvent.setup();
    renderWithRouter(<Sidebar />, "/");

    const clerkRadio = screen.getByRole("radio", { name: "mode.clerk" });
    const analystRadio = screen.getByRole("radio", { name: "mode.analyst" });

    for (let index = 0; index < 12; index += 1) {
      await user.tab();
      try {
        expect(analystRadio).toHaveFocus();
        break;
      } catch {
        // Keep tabbing until the checked radio receives focus.
      }
    }

    expect(analystRadio).toHaveFocus();

    await user.keyboard("{ArrowLeft}");
    expect(setInterfaceModeMock).toHaveBeenCalledWith("clerk");

    await user.click(screen.getByText("mode.clerk"));
    expect(setInterfaceModeMock).toHaveBeenCalledWith("clerk");
  });

  it("renders runtime incidents for network and access errors and allows dismissal", async () => {
    const user = userEvent.setup();

    useRuntimeApiIncidentMock.mockReturnValueOnce({
      dismissIncident: dismissIncidentMock,
      incident: {
        code: "runtime_api_network_error",
        detail: "Gateway timeout",
        source: "/api/v1/runs",
        status: 0,
      },
    });

    renderWithRouter(<GlobalRuntimeBanner />);
    expect(screen.getByRole("alert")).toBe(
      screen.getByTestId("runtime-banner"),
    );
    expect(
      screen.getByText("shell.runtimeBanner.networkTitle"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "shell.runtimeBanner.dismiss" }),
    );
    expect(dismissIncidentMock).toHaveBeenCalledTimes(1);

    useRuntimeApiIncidentMock.mockReturnValueOnce({
      dismissIncident: dismissIncidentMock,
      incident: {
        code: "forbidden",
        detail: "Access denied",
        source: "/api/v1/control",
        status: 403,
      },
    });

    renderWithRouter(<GlobalRuntimeBanner />);
    expect(
      screen.getByText("shell.runtimeBanner.accessDeniedTitle"),
    ).toBeInTheDocument();
  });
});
