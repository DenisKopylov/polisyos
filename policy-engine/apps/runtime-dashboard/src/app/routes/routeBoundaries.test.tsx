import { lazy, type ReactNode } from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import en from "@/shared/i18n/locales/en.json";
import type { FeatureFlagKey } from "@/shared/lib/featureFlags";

const workspaceAccessMessages: Record<string, string> = {
  "shell.header.workspaceAccessChecking":
    en.shell.header.workspaceAccessChecking,
  "shell.header.workspaceAccessUnverified":
    en.shell.header.workspaceAccessUnverified,
  "shell.header.workspaceSessionRequired":
    en.shell.header.workspaceSessionRequired,
  "shell.header.workspaceAccessCheckRejected":
    en.shell.header.workspaceAccessCheckRejected,
  "shell.header.workspaceAccessDenied": en.shell.header.workspaceAccessDenied,
};

const {
  isCapabilityEnabledMock,
  isRouteErrorResponseMock,
  useCapabilitiesMock,
  useFeatureFlagsMock,
  useMaybeAuthzMock,
  useRouteErrorMock,
} = vi.hoisted(() => ({
  isCapabilityEnabledMock: vi.fn(),
  isRouteErrorResponseMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useRouteErrorMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => useMaybeAuthzMock()?.decision ?? { kind: "unknown" },
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");

  return {
    ...actual,
    isRouteErrorResponse: (error: unknown) => isRouteErrorResponseMock(error),
    useRouteError: () => useRouteErrorMock(),
  };
});

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: () => useCapabilitiesMock(),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlag: (key: FeatureFlagKey) => useFeatureFlagsMock().flags[key],
  useFeatureFlags: () => useFeatureFlagsMock(),
}));

vi.mock("@/features/clerk/routes.public", () => ({
  ClerkChatPage: () => <div>Clerk home fixture</div>,
}));

vi.mock("@/features/dashboard/routes.public", () => ({
  DashboardPage: () => <div>Analyst home fixture</div>,
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (path: string) => workspaceAccessMessages[path] ?? path,
  }),
}));

vi.mock("@/shared/lib/capabilities", () => ({
  isCapabilityEnabled: (...args: unknown[]) => isCapabilityEnabledMock(...args),
}));

vi.mock("@/shared/components/ErrorBoundary", () => ({
  PageErrorBoundary: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@polisyos/atlas-ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@polisyos/atlas-ui")>();
  return {
    ...actual,
    Card: ({ children }: { children: ReactNode }) => (
      <div data-testid="card">{children}</div>
    ),
    EmptyState: ({ body, title }: { body: string; title: string }) => (
      <div data-testid="empty-state">
        <span>{title}</span>
        <span>{body}</span>
      </div>
    ),
    PageSkeleton: () => <div data-testid="page-skeleton" />,
    PanelSkeleton: () => <div data-testid="panel-skeleton" />,
  };
});

import {
  InterfaceModeProvider,
  useInterfaceMode,
} from "@/app/providers/InterfaceModeProvider";
import { ModeAwareHome } from "@/app/routes/ModeAwareHome";
import { RouteErrorElement } from "@/app/routes/RouteErrorElement";
import { TabBoundary } from "@/app/routes/TabBoundary";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { HeroSection } from "@/features/landing/components/HeroSection";
import { buildFeatureFlags } from "@/test/featureFlags";

const interfaceModeStorageKey = "polisyos.runtime.interface-mode";

function HomeModeProbe() {
  const { pathname, search, hash } = useLocation();
  const { setMode } = useInterfaceMode();

  return (
    <>
      <output data-testid="home-entry-url">
        {pathname}
        {search}
        {hash}
      </output>
      <button type="button" onClick={() => setMode("analyst")}>
        Choose Analyst
      </button>
    </>
  );
}

function HomeEntryRoutes({ entry }: { entry: string }) {
  return (
    <InterfaceModeProvider>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/welcome" element={<HeroSection />} />
          <Route
            path="/"
            element={
              <>
                <HomeModeProbe />
                <WorkspaceBoundary workspaceKey="commandCenter">
                  <ModeAwareHome />
                </WorkspaceBoundary>
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </InterfaceModeProvider>
  );
}

describe("route boundaries", () => {
  beforeEach(() => {
    useMaybeAuthzMock.mockReset();
    useMaybeAuthzMock.mockReturnValue({
      decision: {
        can: () => true,
        isWorkspaceAllowed: () => true,
        kind: "verified",
      },
      errorKind: null,
      status: "ready",
    });
    isCapabilityEnabledMock.mockReset();
    isCapabilityEnabledMock.mockReturnValue(true);
    isRouteErrorResponseMock.mockReset();
    isRouteErrorResponseMock.mockReturnValue(false);
    useCapabilitiesMock.mockReset();
    useCapabilitiesMock.mockReturnValue({
      data: {},
      isLoading: false,
    });
    useFeatureFlagsMock.mockReset();
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags(),
      status: { label: "ready" },
    });
    useRouteErrorMock.mockReset();
    useRouteErrorMock.mockReturnValue(new Error("boom"));
  });

  it("renders route response and error messages through RouteErrorElement", () => {
    isRouteErrorResponseMock.mockReturnValueOnce(true);
    useRouteErrorMock.mockReturnValueOnce({
      status: 404,
      statusText: "Not Found",
    });

    const view = render(<RouteErrorElement />);
    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      "common.pageErrorTitle",
    );
    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      "404 Not Found",
    );

    view.unmount();

    render(<RouteErrorElement />);
    expect(screen.getByTestId("empty-state")).toHaveTextContent("boom");
  });

  it("falls back when route response status text is empty or the error is unknown", () => {
    isRouteErrorResponseMock.mockReturnValueOnce(true);
    useRouteErrorMock.mockReturnValueOnce({
      status: 418,
      statusText: "",
    });

    const view = render(<RouteErrorElement />);
    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      "418 Route error",
    );

    view.unmount();

    isRouteErrorResponseMock.mockReturnValueOnce(false);
    useRouteErrorMock.mockReturnValueOnce({ reason: "opaque" });
    render(<RouteErrorElement />);
    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      "Unknown route error",
    );
  });

  it("blocks workspaces disabled by feature flags", () => {
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({
        enableScenarioComposer: false,
      }),
    });

    render(
      <MemoryRouter initialEntries={["/compose"]}>
        <WorkspaceBoundary workspaceKey="scenarioComposer">
          <div>content</div>
        </WorkspaceBoundary>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      "shell.header.workspaceDisabled",
    );
  });

  it("keeps protected children closed and explains each auth verification state", () => {
    const states = [
      {
        context: { status: "loading", errorKind: null },
        message: en.shell.header.workspaceAccessChecking,
      },
      {
        context: { status: "error", errorKind: "network" },
        message: en.shell.header.workspaceAccessUnverified,
      },
      {
        context: { status: "error", errorKind: "transient" },
        message: en.shell.header.workspaceAccessUnverified,
      },
      {
        context: { status: "error", errorKind: "unknown" },
        message: en.shell.header.workspaceAccessUnverified,
      },
      {
        context: { status: "error", errorKind: "auth" },
        message: en.shell.header.workspaceSessionRequired,
      },
      {
        context: { status: "error", errorKind: "forbidden" },
        message: en.shell.header.workspaceAccessCheckRejected,
      },
    ];

    for (const { context, message } of states) {
      useMaybeAuthzMock.mockReturnValue({
        ...context,
        decision: { kind: "unknown" },
      });
      const view = render(
        <MemoryRouter initialEntries={["/compose"]}>
          <WorkspaceBoundary workspaceKey="scenarioComposer">
            <div data-testid="protected-workspace-content">
              sensitive content
            </div>
          </WorkspaceBoundary>
        </MemoryRouter>,
      );

      expect(screen.getByTestId("empty-state")).toHaveTextContent(message);
      expect(
        screen.queryByTestId("protected-workspace-content"),
      ).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it("uses role denial only for a verified identity without workspace permission", () => {
    useMaybeAuthzMock.mockReturnValue({
      decision: {
        can: () => false,
        isWorkspaceAllowed: () => false,
        kind: "verified",
      },
      errorKind: null,
      status: "ready",
    });

    render(
      <MemoryRouter initialEntries={["/compose"]}>
        <WorkspaceBoundary workspaceKey="scenarioComposer">
          <div data-testid="protected-workspace-content">sensitive content</div>
        </WorkspaceBoundary>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("empty-state")).toHaveTextContent(
      en.shell.header.workspaceAccessDenied,
    );
    expect(en.shell.header.workspaceAccessDenied).not.toBe(
      en.shell.header.workspaceAccessCheckRejected,
    );
    expect(en.shell.header.workspaceAccessCheckRejected).toBe(
      "The server refused to confirm access. This workspace stays locked.",
    );
    expect(
      screen.queryByTestId("protected-workspace-content"),
    ).not.toBeInTheDocument();
  });

  it("keeps fixed workspaces available when the capability manifest is unavailable", () => {
    isCapabilityEnabledMock.mockReturnValue(false);

    render(
      <MemoryRouter initialEntries={["/runs"]}>
        <WorkspaceBoundary workspaceKey="runsDecisions">
          <div data-testid="fixed-workspace-content">content</div>
        </WorkspaceBoundary>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("fixed-workspace-content")).toBeInTheDocument();
  });

  it("renders workspace content in the configured layout and shows suspense fallbacks", () => {
    const PendingWorkspaceChild = lazy(
      () =>
        new Promise<{ default: () => ReactNode }>(() => {
          // Keep the promise pending to assert the suspense fallback.
        }),
    );

    const view = render(
      <MemoryRouter initialEntries={["/runs"]}>
        <WorkspaceBoundary workspaceKey="runsDecisions">
          <div data-testid="workspace-child">loaded</div>
        </WorkspaceBoundary>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("workspace-child")).toBeInTheDocument();

    view.unmount();

    render(
      <MemoryRouter initialEntries={["/runs"]}>
        <WorkspaceBoundary workspaceKey="runsDecisions">
          <PendingWorkspaceChild />
        </WorkspaceBoundary>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("page-skeleton")).toBeInTheDocument();
  });

  it("shows the tab suspense fallback while lazy tab content is pending", () => {
    const PendingTab = lazy(
      () =>
        new Promise<{ default: () => ReactNode }>(() => {
          // Keep the promise pending to assert the suspense fallback.
        }),
    );

    render(
      <TabBoundary>
        <PendingTab />
      </TabBoundary>,
    );

    expect(screen.getByTestId("panel-skeleton")).toBeInTheDocument();
  });

  describe("Clerk quick entry", () => {
    let previousMode: string | null;

    beforeEach(() => {
      previousMode = window.localStorage.getItem(interfaceModeStorageKey);
      window.localStorage.setItem(interfaceModeStorageKey, "analyst");
      useMaybeAuthzMock.mockReturnValue({
        decision: {
          can: (permission: string) => permission === "mode.analyst",
          isWorkspaceAllowed: (workspace: string) =>
            workspace === "commandCenter",
          kind: "verified",
        },
        errorKind: null,
        status: "ready",
      });
    });

    afterEach(() => {
      if (previousMode === null) {
        window.localStorage.removeItem(interfaceModeStorageKey);
      } else {
        window.localStorage.setItem(interfaceModeStorageKey, previousMode);
      }
    });

    it("opens Clerk from the landing link when activated by keyboard", async () => {
      const user = userEvent.setup();
      render(<HomeEntryRoutes entry="/welcome" />);

      const quickEntry = screen.getByRole("link", {
        name: "landing.heroExploreCta",
      });
      expect(quickEntry).toHaveAttribute("href", "/?mode=clerk");
      await user.tab();
      await user.tab();
      expect(quickEntry).toHaveFocus();
      await user.keyboard("{Enter}");

      expect(await screen.findByText("Clerk home fixture")).toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(/^\/$/);
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "clerk",
      );
    });

    it("waits for the Clerk flag, preserves other URL parts, and consumes the requested mode once", async () => {
      const user = userEvent.setup();
      const entry = "/?mode=clerk&view=brief#packet";
      useFeatureFlagsMock.mockReturnValue({
        flags: buildFeatureFlags(),
        status: { label: "loading" },
      });
      const view = render(<HomeEntryRoutes entry={entry} />);

      expect(screen.getByTestId("page-skeleton")).toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(entry);
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "analyst",
      );

      useFeatureFlagsMock.mockReturnValue({
        flags: buildFeatureFlags(),
        status: { label: "ready" },
      });
      view.rerender(<HomeEntryRoutes entry={entry} />);

      expect(await screen.findByText("Clerk home fixture")).toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(
        "/?view=brief#packet",
      );
      await user.click(screen.getByRole("button", { name: "Choose Analyst" }));
      expect(
        await screen.findByText("Analyst home fixture"),
      ).toBeInTheDocument();
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "analyst",
      );
    });

    it("explains when Clerk is disabled and leaves the current mode intact", async () => {
      useFeatureFlagsMock.mockReturnValue({
        flags: buildFeatureFlags({ enableClerkMode: false }),
        status: { label: "ready" },
      });
      render(<HomeEntryRoutes entry="/?mode=clerk" />);

      expect(
        await screen.findByText("Analyst home fixture"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("mode.clerk · common.unavailable"),
      ).toHaveAttribute("role", "status");
      expect(screen.queryByText("Clerk home fixture")).not.toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(
        "/?mode=clerk",
      );
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "analyst",
      );
    });

    it.each([
      {
        mode: "analyst",
        visibleHome: "Analyst home fixture",
        unavailableMessages: 1,
      },
      {
        mode: "clerk",
        visibleHome: "Clerk home fixture",
        unavailableMessages: 0,
      },
    ])(
      "keeps the existing $mode mode and link on a failed flag read with an enabled fallback",
      async ({ mode, visibleHome, unavailableMessages }) => {
        const entry = "/?mode=clerk";
        window.localStorage.setItem(interfaceModeStorageKey, mode);
        useFeatureFlagsMock.mockReturnValue({
          flags: buildFeatureFlags({ enableClerkMode: true }),
          status: { label: "error" },
        });
        render(<HomeEntryRoutes entry={entry} />);

        expect(await screen.findByText(visibleHome)).toBeInTheDocument();
        expect(screen.getByTestId("home-entry-url")).toHaveTextContent(entry);
        expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(mode);
        expect(
          screen.queryAllByText("mode.clerk · common.unavailable"),
        ).toHaveLength(unavailableMessages);
      },
    );

    it("ignores an ambiguous mode request", async () => {
      const entry = "/?mode=clerk&mode=analyst";
      render(<HomeEntryRoutes entry={entry} />);

      expect(
        await screen.findByText("Analyst home fixture"),
      ).toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(entry);
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "analyst",
      );
    });

    it("keeps unverified users at the workspace boundary", () => {
      useMaybeAuthzMock.mockReturnValue({
        decision: { kind: "unknown" },
        errorKind: "auth",
        status: "error",
      });
      render(<HomeEntryRoutes entry="/?mode=clerk" />);

      expect(screen.getByTestId("empty-state")).toHaveTextContent(
        en.shell.header.workspaceSessionRequired,
      );
      expect(screen.queryByText("Clerk home fixture")).not.toBeInTheDocument();
      expect(screen.getByTestId("home-entry-url")).toHaveTextContent(
        "/?mode=clerk",
      );
      expect(window.localStorage.getItem(interfaceModeStorageKey)).toBe(
        "analyst",
      );
    });
  });
});
