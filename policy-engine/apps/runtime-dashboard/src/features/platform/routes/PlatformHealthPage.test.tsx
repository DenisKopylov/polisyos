import type { PropsWithChildren } from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { CapturedCapabilitySearch } from "@/api/hooks/useCapabilitySearch";

const observationTimes = {
  response: {
    freshness: "current",
    observed_at: "2026-08-26T15:00:00Z",
    valid_from: "2026-08-26T14:00:00Z",
    valid_until: "2026-08-27T14:00:00Z",
  },
  item: {
    freshness: "current",
    observed_at: "2026-08-26T01:00:00Z",
    valid_from: "2026-08-26T00:00:00Z",
    valid_until: "2026-08-27T00:00:00Z",
  },
  discovery: {
    freshness: "stale",
    observed_at: "2026-08-24T04:00:00Z",
    valid_from: "2026-08-24T03:00:00Z",
    valid_until: "2026-08-25T03:00:00Z",
  },
  execution: {
    freshness: "current",
    observed_at: "2026-08-26T07:00:00Z",
    valid_from: "2026-08-26T06:00:00Z",
    valid_until: "2026-08-27T06:00:00Z",
  },
  authority: {
    freshness: "unknown",
    observed_at: "2026-08-26T10:00:00Z",
    valid_from: "2026-08-26T09:00:00Z",
    valid_until: null,
  },
} satisfies Record<string, CapturedCapabilitySearch["response"]["time"]>;

const capabilityResponse = {
  frontier: {
    completeness_status: "complete",
    incompleteness_reasons: [],
  },
  results: [
    {
      authority_result: {
        state: "bridge_missing",
        time: observationTimes.authority,
      },
      capability_ref: "capability:legal_norm:generated",
      description: "Owner-projected legal norm.",
      discovery_result: {
        state: "discoverable",
        time: observationTimes.discovery,
      },
      execution_result: {
        state: "not_established",
        time: observationTimes.execution,
      },
      label: "Generated owner row",
      resource_kind: "legal_norm",
      time: observationTimes.item,
    },
  ],
  time: observationTimes.response,
};

const {
  cycleDensityMock,
  useCapabilitiesMock,
  useCapabilitySearchMock,
  useConnectorsMock,
  useHealthMock,
  usePermissionMock,
  useRunsMock,
  useThemeSetThemeMock,
  useTelemetryReadyMarkMock,
} = vi.hoisted(() => ({
  cycleDensityMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useCapabilitySearchMock: vi.fn(),
  useConnectorsMock: vi.fn(),
  useHealthMock: vi.fn(),
  usePermissionMock: vi.fn(),
  useRunsMock: vi.fn(),
  useThemeSetThemeMock: vi.fn(),
  useTelemetryReadyMarkMock: vi.fn(),
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: (...args: unknown[]) => useCapabilitiesMock(...args),
}));
vi.mock("@/api/hooks/useCapabilitySearch", () => ({
  createCapabilitySearchRequest: () => ({}),
  useCapabilitySearch: (...args: unknown[]) => useCapabilitySearchMock(...args),
}));

vi.mock("@/api/hooks/useConnectors", () => ({
  useConnectors: (...args: unknown[]) => useConnectorsMock(...args),
}));

vi.mock("@/api/hooks/useHealth", () => ({
  useHealth: (...args: unknown[]) => useHealthMock(...args),
}));

vi.mock("@/api/hooks/useRuns", () => ({
  useRuns: (...args: unknown[]) => useRunsMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/app/authz/AuthzProvider")
  >("@/app/authz/AuthzProvider");
  return {
    ...actual,
    usePermission: (...args: unknown[]) => usePermissionMock(...args),
  };
});

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetryReadyMark: (...args: unknown[]) =>
    useTelemetryReadyMarkMock(...args),
}));

vi.mock("@/app/providers/DensityProvider", () => ({
  DensityProvider: ({ children }: PropsWithChildren) => children,
  useDensity: () => ({
    cycleDensity: cycleDensityMock,
    density: "comfortable",
    setDensity: vi.fn(),
  }),
}));

vi.mock("@/app/providers/ThemeProvider", () => ({
  ThemeProvider: ({ children }: PropsWithChildren) => children,
  readStoredThemePreference: () => "light",
  useTheme: () => ({
    isSystemTheme: false,
    resolvedTheme: "light",
    setTheme: useThemeSetThemeMock,
    theme: "light",
    toggleTheme: vi.fn(),
  }),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  const { default: en } = await import("@/shared/i18n/locales/en.json");
  return {
    ...actual,
    useI18n: () => ({
      label: (
        _namespace: string,
        value: string | null | undefined,
        fallback: string,
      ) => fallback ?? value ?? "",
      t: (key: string, payload?: Record<string, unknown>) => {
        // This label is now translated in production; keep the existing DOM
        // assertion on the authored output rather than exposing a mock key.
        if (key === "capabilityDiscovery.candidateLabel") {
          return en.capabilityDiscovery.candidateLabel;
        }
        return payload ? `${key}:${JSON.stringify(payload)}` : key;
      },
    }),
  };
});

import PlatformHealthPage from "@/features/platform/routes/PlatformHealthPage";

function renderPlatformHealthPage() {
  return render(<PlatformHealthPage />, { wrapper: MemoryRouter });
}

describe("PlatformHealthPage", () => {
  beforeEach(() => {
    cycleDensityMock.mockReset();
    useCapabilitiesMock.mockReset();
    usePermissionMock.mockReset();
    useThemeSetThemeMock.mockReset();
    usePermissionMock.mockReturnValue(true);
    useCapabilitiesMock.mockReturnValue({
      data: {
        constraints: {
          max_parallel_models: 4,
        },
        features: [
          {
            category: "control",
            description: "Workflow runs",
            enabled: true,
            key: "workflow_runs",
            label: "Workflow runs",
            stage: "active",
          },
          {
            category: "evidence",
            description: "Promotion lane",
            enabled: false,
            key: "promotion_lane",
            label: "Promotion lane",
            stage: "planned",
          },
        ],
        runtime_api_version: "2026.03",
        default_execution_profile: "governed",
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useCapabilitySearchMock.mockReset();
    useCapabilitySearchMock.mockReturnValue({
      data: { response: capabilityResponse },
      error: null,
      isError: false,
      isLoading: false,
    });
    useConnectorsMock.mockReset();
    useConnectorsMock.mockReturnValue({
      data: {
        connectors: [
          {
            connector_id: "world-bank",
            last_health_check: "2026-03-09T10:00:00Z",
            loaded: true,
          },
          {
            connector_id: "imf",
            last_health_check: null,
            loaded: false,
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useHealthMock.mockReset();
    useHealthMock.mockReturnValue({
      data: {
        service: "runtime-api",
        status: "ok",
        ts: "2026-03-10T08:00:00Z",
      },
      error: null,
      isError: false,
    });
    useRunsMock.mockReset();
    useRunsMock.mockReturnValue({
      data: {
        runs: [{ run_id: "run-1" }, { run_id: "run-2" }],
      },
    });
    useTelemetryReadyMarkMock.mockReset();
  });

  it("renders runtime, capability, connector, and run status cards", () => {
    renderPlatformHealthPage();

    expect(screen.getByTestId("platform-page")).toBeInTheDocument();
    expect(screen.getByText("pages.platform.heroTitle")).toBeInTheDocument();
    expect(screen.getAllByText("runtime-api")).not.toHaveLength(0);
    expect(screen.getByText("Generated owner row")).toBeInTheDocument();
    expect(screen.queryByText("Workflow runs")).not.toBeInTheDocument();
    expect(screen.queryByText("Promotion lane")).not.toBeInTheDocument();
    expect(screen.getByText("Candidate")).toBeInTheDocument();
    expect(screen.getByText("world-bank")).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.connectorUnavailable"),
    ).toBeInTheDocument();
    expect(useTelemetryReadyMarkMock).toHaveBeenCalledWith(
      "platform.health.page",
      { routeId: "platform.health" },
    );
  });

  it("binds the frontier, selected candidate and each posture to its own time", () => {
    renderPlatformHealthPage();

    const scopes = [
      ["capabilityDiscovery.frontier", observationTimes.response, "complete"],
      ["Generated owner row", observationTimes.item, "Candidate"],
      ["discovery", observationTimes.discovery, "discoverable"],
      ["execution", observationTimes.execution, "not_established"],
      ["authority", observationTimes.authority, "bridge_missing"],
    ] as const;
    for (const [name, time, status] of scopes) {
      const scope = screen.getByRole("group", { name });
      expect(scope).toHaveTextContent(status);
      expect(scope).toHaveTextContent(
        `epochChrome.observedAt: ${time.observed_at}`,
      );
      expect(scope).toHaveTextContent(
        `pages.runs.report.humanDecision.gate.validFrom: ${time.valid_from}`,
      );
      expect(scope).toHaveTextContent(
        `pages.runs.report.humanDecision.gate.validUntil: ${time.valid_until ?? "common.unavailable"}`,
      );
      expect(scope).toHaveTextContent(
        `capabilityDiscovery.freshnessLabel ${time.freshness}`,
      );
    }
    expect(screen.getByText("epochChrome.notEstablished")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
  });

  it("reports zero only after a current empty response and withholds a retained failed read", () => {
    useCapabilitySearchMock.mockReturnValue({
      isError: false,
      isLoading: true,
    });
    const { rerender } = renderPlatformHealthPage();

    expect(
      screen.getByText("pages.platform.loadingCandidateRows"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.candidateRowsLabel common.unknown"),
    ).toBeInTheDocument();

    useCapabilitySearchMock.mockReturnValue({
      data: { response: capabilityResponse },
      isError: false,
      isLoading: false,
    });
    rerender(<PlatformHealthPage />);
    expect(
      screen.getByText("pages.platform.candidateRowsLabel 1"),
    ).toBeInTheDocument();

    useCapabilitySearchMock.mockReturnValue({
      data: { response: capabilityResponse },
      error: new Error("candidate search failed"),
      isError: true,
      isLoading: false,
    });
    rerender(<PlatformHealthPage />);
    expect(
      screen.getByText("pages.platform.searchCapabilityRegistryError"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.candidateRowsLabel common.unknown"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.frontierLabel common.unknown"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Generated owner row")).not.toBeInTheDocument();
    expect(
      screen.queryByText(observationTimes.response.observed_at, {
        exact: false,
      }),
    ).not.toBeInTheDocument();

    useCapabilitySearchMock.mockReturnValue({
      data: {
        response: {
          ...capabilityResponse,
          frontier: {
            ...capabilityResponse.frontier,
            completeness_status: "complete_no_match",
          },
          results: [],
        },
      },
      isError: false,
      isLoading: false,
    });
    rerender(<PlatformHealthPage />);
    expect(
      screen.getByText("pages.platform.candidateRowsLabel 0"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.noCandidateRows · complete_no_match"),
    ).toBeInTheDocument();
  });

  it("renders capability and runtime errors while leaving the rest of the page intact", () => {
    useCapabilitiesMock.mockReturnValueOnce({
      data: undefined,
      error: new Error("capability failed"),
      isError: true,
      isLoading: false,
    });
    useHealthMock.mockReturnValueOnce({
      data: undefined,
      error: new Error("health failed"),
      isError: true,
    });

    renderPlatformHealthPage();

    expect(
      screen.getByText("pages.platform.loadCapabilityManifestError"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.loadRuntimeHealthError"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.platform.connectorReadiness"),
    ).toBeInTheDocument();
  });
});
