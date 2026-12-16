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
