import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import {
  createCapabilitySearchRequest,
  fetchCapabilitySearch,
  type CapturedCapabilitySearch,
} from "@/api/hooks/useCapabilitySearch";
import {
  mockRuntimeGetFailure,
  mockRuntimeGetSuccess,
} from "@/test/runtimeApi";
import { buildFeatureFlags } from "@/test/featureFlags";
import { RUN_DETAIL_SURFACES } from "@/app/surfaces/surfaceRegistry";

const {
  cycleDensityMock,
  locationPathnameMock,
  navigateMock,
  toggleThemeMock,
  useFeatureFlagsMock,
  useGlobalShortcutMock,
  useAuthzDecisionMock,
  useCapabilitySearchMock,
  useMaybeAuthzMock,
  listComposerDraftsMock,
  buildComposerHrefMock,
} = vi.hoisted(() => ({
  cycleDensityMock: vi.fn(),
  locationPathnameMock: vi.fn(),
  navigateMock: vi.fn(),
  toggleThemeMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
  useGlobalShortcutMock: vi.fn(),
  useAuthzDecisionMock: vi.fn(),
  useCapabilitySearchMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  listComposerDraftsMock: vi.fn(),
  buildComposerHrefMock: vi.fn(),
}));

vi.mock("@/api/hooks/useCapabilitySearch", async () => {
  const actual = await vi.importActual<
    typeof import("@/api/hooks/useCapabilitySearch")
  >("@/api/hooks/useCapabilitySearch");
  return {
    ...actual,
    useCapabilitySearch: (...args: unknown[]) =>
      useCapabilitySearchMock(...args),
  };
});

vi.mock("react-router-dom", async () => {
  const actual =
    await vi.importActual<typeof import("react-router-dom")>(
      "react-router-dom",
    );
  return {
    ...actual,
    useLocation: () => ({
      hash: "",
      key: "test",
      pathname: locationPathnameMock(),
      search: "",
      state: null,
    }),
    useNavigate: () => navigateMock,
  };
});

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => useAuthzDecisionMock(),
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));

vi.mock("@/features/composer", () => ({
  composerRouteHandle: {
    buildHref: (...args: unknown[]) => buildComposerHrefMock(...args),
  },
  listComposerDrafts: (...args: unknown[]) => listComposerDraftsMock(...args),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => useFeatureFlagsMock(),
}));

vi.mock("@polisyos/atlas-ui", async (importOriginal) => {
  const atlas = await importOriginal<typeof import("@polisyos/atlas-ui")>();
  return {
    ...atlas,
    CommandDialog: ({ children }: { children: React.ReactNode }) => (
      <atlas.Command>{children}</atlas.Command>
    ),
  };
});

vi.mock("@/app/providers/ThemeProvider", () => ({
  useTheme: () => ({
    resolvedTheme: "dark",
    toggleTheme: toggleThemeMock,
  }),
}));

vi.mock("@/app/providers/DensityProvider", () => ({
  useDensity: () => ({
    cycleDensity: cycleDensityMock,
    density: "comfortable",
  }),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const { default: en } = await import("@/shared/i18n/locales/en.json");
  return {
    useI18n: () => ({
      // The candidate label is now translated in production. Preserve the
      // existing assertion on its authored text while other fixture keys stay visible.
      t: (key: string) =>
        key === "capabilityDiscovery.candidateLabel"
          ? en.capabilityDiscovery.candidateLabel
          : key,
    }),
  };
});

vi.mock("@/shared/lib/hooks", () => ({
  useGlobalShortcut: (...args: unknown[]) => useGlobalShortcutMock(...args),
}));

import { CommandPalette } from "./CommandPalette";

const ownerCapabilityManifest = {
  meta: {
    generated_at: "2026-08-09T00:00:00Z",
    request_id: "command-palette-owner-manifest",
    source_kinds: ["core_run"],
  },
  runtime_api_version: "2.0.0",
  shell_flavor: "atlas",
  default_execution_profile: "dev",
  default_locale: "en",
  supported_execution_profiles: ["dev"],
  supported_locales: ["en"],
  state_store_backend: "sqlite",
  worker_backend: "embedded",
  workspaces: [],
  features: [
    {
      key: "evaluator_reports",
      label: "Evaluator reports",
      description: "Owner-issued enabled capability.",
      category: "governance",
      enabled: true,
      stage: "active",
    },
    {
      key: "promotion_lane",
      label: "Promotion lane",
      description: "Owner-issued disabled capability.",
      category: "evidence",
      enabled: false,
      stage: "deferred",
    },
    {
      key: "source_profiles",
      label: "Source profiles",
      description: "Owner-issued enabled capability.",
      category: "evidence",
      enabled: true,
      stage: "active",
    },
  ],
  constraints: {},
};

const observedAt = {
  response: "2026-08-26T15:00:00Z",
  item: "2026-08-26T01:00:00Z",
  discovery: "2026-08-24T04:00:00Z",
  execution: "2026-08-26T07:00:00Z",
  authority: "2026-08-26T10:00:00Z",
};

type CapabilityFixture = Pick<
  CapturedCapabilitySearch["response"]["results"][number],
  "capability_ref" | "description" | "label" | "resource_kind"
>;
const generatedCandidate: CapabilityFixture = {
  capability_ref: "capability:generated:owner-row",
  description: "Generated owner-index candidate",
  label: "Generated owner row",
  resource_kind: "legal_norm",
};
// The stock HTTP case index matches "subsidy" by instrument_families. Its
// returned display fields do not contain the matched search term.
const caseCandidate: CapabilityFixture = {
  capability_ref: `case-binding:sha256:${"b".repeat(64)}`,
  description: "Persisted S2 candidate for run R_case_index_producer",
  label: "case:missing-producers",
  resource_kind: "case",
};

async function captureCapabilityResponse(
  query: string,
  candidate: CapabilityFixture | null,
  requestId = "command-palette-capability-discovery",
) {
  const request = createCapabilitySearchRequest(query, requestId);
  const { authority_purpose, request_id, rule_version } = request.search;
  const digest = "sha256:" + "a".repeat(64);
  const isCase = candidate?.resource_kind === "case";
  function observation(
    observed_at: string,
    freshness: CapturedCapabilitySearch["response"]["time"]["freshness"] = "current",
  ): CapturedCapabilitySearch["response"]["time"] {
    return {
      freshness,
      observed_at,
      valid_from: observed_at,
      valid_until: null,
    };
  }
  const response = {
    audience: request.audience,
    authority_purpose,
    frontier: {
      candidates: candidate
        ? [
            {
              candidate_ref: candidate.capability_ref,
              evidence_refs: [],
              limitation_refs: [],
              match_mode: "lexical",
              may_not_use_for: ["authority"],
              score: 1,
              source_layer: isCase ? "GlobalCaseIndex" : "capability_discovery",
            },
          ]
        : [],
      completeness_status: isCase
        ? "recall_unmeasured"
        : candidate
          ? "complete"
          : "complete_no_match",
      corpus_kind: "fixture",
      corpus_path: "fixture://capabilities",
      corpus_ref: "fixture-capabilities",
      corpus_snapshot_hash: digest,
      evaluated_count: 1,
      incompleteness_reasons: [],
      index_version_refs: [],
      indexes_used: ["owner-index"],
      no_hit_frontier: candidate ? [] : [query],
      query_expansion_traces: [],
      rejected_candidates: [],
      replay_command: "replay command palette test",
      replay_expected_output_hash: digest,
      replay_key: "command-palette-replay",
      request_ref: request_id,
      requested_count: 1,
      returned_count: candidate ? 1 : 0,
      schema_version: "policyos.core.contracts.search.v1",
    },
    meta: {
      generated_at: "2026-08-26T18:00:00Z",
      request_id,
      source_kinds: ["core_run"],
    },
    provenance_refs: ["owner-index"],
    request,
    request_digest: digest,
    results: candidate
      ? [
          {
            ...candidate,
            authoritative_for: [],
            authority_purpose,
            authority_result: {
              authority_purpose,
              producer_ref: "authority-owner",
              provenance_refs: ["authority-receipt"],
              reason_codes: ["not_established"],
              state: "bridge_missing",
              time: observation(
                isCase ? observedAt.response : observedAt.authority,
                "unknown",
              ),
            },
            content_digest: digest,
            discovery_result: {
              producer_ref: "index-owner",
              provenance_refs: ["index-receipt"],
              reason_codes: [],
              state: isCase ? "recall_unmeasured" : "discoverable",
              time: observation(
                isCase ? observedAt.item : observedAt.discovery,
              ),
            },
            execution_result: {
              producer_ref: "execution-owner",
              provenance_refs: ["execution-receipt"],
              reason_codes: ["not_established"],
              state: isCase ? "operation_missing" : "not_established",
              time: observation(
                isCase ? observedAt.response : observedAt.execution,
              ),
            },
            may_not_use_for: ["authority"],
            provenance_refs: ["index-receipt", "execution-receipt"],
            rule_version,
            schema_version: "policyos.capability_discovery.v1",
            time: observation(observedAt.item),
          },
        ]
      : [],
    rule_version,
    schema_version: "policyos.capability_discovery.v1",
    time: observation(observedAt.response),
  } satisfies CapturedCapabilitySearch["response"];
  return fetchCapabilitySearch(
    request,
    async () =>
      new Response(JSON.stringify(response), {
        headers: { "Content-Type": "application/json" },
      }),
    "http://runtime.test",
  );
}

function renderCommandPalette() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<CommandPalette />, {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
}

function openCommandPalette() {
  act(() => {
    const open = useGlobalShortcutMock.mock.calls[0]?.[3] as
      | (() => void)
      | undefined;
    open?.();
  });
}

describe("CommandPalette", () => {
  beforeEach(() => {
    cycleDensityMock.mockReset();
    locationPathnameMock.mockReset();
    navigateMock.mockReset();
    toggleThemeMock.mockReset();
    useFeatureFlagsMock.mockReset();
    useGlobalShortcutMock.mockReset();
    useAuthzDecisionMock.mockReset();
    useCapabilitySearchMock.mockReset();
    useMaybeAuthzMock.mockReset();
    listComposerDraftsMock.mockReset();
    buildComposerHrefMock.mockReset();
    locationPathnameMock.mockReturnValue("/runs/run-1/overview");
    mockRuntimeGetSuccess(ownerCapabilityManifest);
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags(),
    });
    useMaybeAuthzMock.mockReturnValue({
      can: () => true,
      isWorkspaceAllowed: () => true,
    });
    useAuthzDecisionMock.mockReturnValue({
      can: () => true,
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });
    useCapabilitySearchMock.mockReturnValue({ data: undefined });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("routes theme toggles through the theme provider", async () => {
    const user = userEvent.setup();
    renderCommandPalette();

    await user.click(
      screen.getByRole("option", { name: /commandPalette\.toggleTheme/i }),
    );

    expect(toggleThemeMock).toHaveBeenCalledTimes(1);
  });

  it("routes density cycling through the density provider", async () => {
    const user = userEvent.setup();
    renderCommandPalette();

    await user.click(
      screen.getByRole("option", { name: /commandPalette\.cycleDensity/i }),
    );

    expect(cycleDensityMock).toHaveBeenCalledTimes(1);
  });

  it("opens contextual run surfaces from the surface registry", async () => {
    const user = userEvent.setup();
    renderCommandPalette();

    await user.click(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    );

    expect(navigateMock).toHaveBeenCalledWith("/runs/run-1/causal");
  });

  it("does not treat the global Cycle Board route as a run context", () => {
    locationPathnameMock.mockReturnValue("/runs/cycle-board");

    renderCommandPalette();

    for (const surface of RUN_DETAIL_SURFACES) {
      expect(
        screen.queryByRole("option", { name: surface.labelKey }),
      ).not.toBeInTheDocument();
    }
    expect(
      screen.getByRole("option", {
        name: /surfaceRegistry\.run\.cycleBoard\.label/i,
      }),
    ).toBeInTheDocument();
  });

  it("keeps the Cycle Board out of navigation while authorization is unsettled", () => {
    locationPathnameMock.mockReturnValue("/runs/cycle-board");
    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });

    renderCommandPalette();

    expect(
      screen.queryByRole("option", {
        name: /surfaceRegistry\.run\.cycleBoard\.label/i,
      }),
    ).not.toBeInTheDocument();
  });

  it("does not mount or register the palette when its rollout flag is false", () => {
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({ enableCommandPalette: false }),
    });

    renderCommandPalette();

    expect(useGlobalShortcutMock).toHaveBeenCalledWith(
      "command-palette",
      { key: "k", meta: true },
      "Open command palette",
      expect.any(Function),
      { enabled: false, group: "Global" },
    );
    expect(
      screen.queryByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).not.toBeInTheDocument();
  });

  it("does not let permission grants override a false causal rollout flag", () => {
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({ enableCausalGraph: false }),
    });
    useMaybeAuthzMock.mockReturnValue({
      can: () => true,
      isWorkspaceAllowed: () => true,
    });

    renderCommandPalette();

    expect(
      screen.queryByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", {
        name: /surfaceRegistry\.panels\.causalAtlas\.label/i,
      }),
    ).not.toBeInTheDocument();
  });

  it("does not let rollout flags satisfy a denied server permission", () => {
    useFeatureFlagsMock.mockReturnValue({ flags: buildFeatureFlags() });
    useMaybeAuthzMock.mockReturnValue({
      can: () => false,
      isWorkspaceAllowed: () => true,
    });
    useAuthzDecisionMock.mockReturnValue({
      can: () => false,
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });

    renderCommandPalette();

    expect(
      screen.queryByRole("option", { name: /pages\.runs\.tabs\.governance/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).toBeInTheDocument();
  });

  it("opens nested workspace surfaces from the surface registry", async () => {
    const user = userEvent.setup();
    renderCommandPalette();

    await user.click(
      await screen.findByRole("option", {
        name: /surfaceRegistry\.panels\.freshnessBraid\.label/i,
      }),
    );

    expect(navigateMock).toHaveBeenCalledWith(
      "/evidence?runId=run-1&surface=freshness-braid",
    );
  });

  it("makes registered aliases searchable in command values", async () => {
    renderCommandPalette();

    expect(
      await screen.findByRole("option", {
        name: /surfaceRegistry\.panels\.freshnessBraid\.label/i,
      }),
    ).toHaveAttribute("data-value", expect.stringContaining("source lag"));
  });

  it("selects the coverage alias at its registered run destination", async () => {
    const user = userEvent.setup();
    renderCommandPalette();
    openCommandPalette();
    await user.type(screen.getByRole("combobox"), "geography evidence");

    const coverageMap = await screen.findByRole("option", {
      name: /surfaceRegistry\.panels\.coverageMap\.label/i,
    });
    expect(coverageMap).toHaveAttribute(
      "data-value",
      expect.stringContaining("geography evidence"),
    );

    await user.click(coverageMap);

    expect(navigateMock).toHaveBeenCalledExactlyOnceWith(
      "/runs/run-1/overview?surface=coverage-map",
    );
  });

  it("withdraws a run-panel alias when its ancestor permission is revoked while open", () => {
    const view = renderCommandPalette();
    openCommandPalette();
    expect(
      screen.getByRole("option", {
        name: /surfaceRegistry\.panels\.coverageMap\.label/i,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", {
        name: /pages\.runs\.tabs\.overview/i,
      }),
    ).toBeInTheDocument();

    useAuthzDecisionMock.mockReturnValue({
      can: (permission: string) => permission !== "evidence.review",
      isWorkspaceAllowed: () => true,
      kind: "verified",
    });
    view.rerender(<CommandPalette />);

    expect(
      screen.queryByRole("option", {
        name: /surfaceRegistry\.panels\.coverageMap\.label/i,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("option", {
        name: /pages\.runs\.tabs\.overview/i,
      }),
    ).toBeInTheDocument();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("hides contextual run surfaces outside a run route", () => {
    locationPathnameMock.mockReturnValue("/runs");

    renderCommandPalette();

    expect(
      screen.queryByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).not.toBeInTheDocument();
  });

  it("keeps fixed surfaces visible while capability discovery is unavailable", () => {
    mockRuntimeGetFailure(500, {
      code: "capabilities_unavailable",
      detail: "Capability manifest is unavailable",
      status: 500,
    });

    renderCommandPalette();

    expect(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.governance/i }),
    ).toBeInTheDocument();
  });

  it("keeps fixed entries independent of owner discovery", async () => {
    renderCommandPalette();

    expect(
      await screen.findByRole("option", {
        name: /pages\.runs\.tabs\.governance/i,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.evidence/i }),
    ).toBeInTheDocument();
  });

  it("discovers the verified user's saved drafts and opens their exact composer context", async () => {
    const user = userEvent.setup();
    const draft = {
      fromRunId: "run-7",
      key: "workflow:run-7",
      mode: "workflow",
      updatedAt: 1_710_000_000_000,
      values: { executionIntent: "Assess regional energy affordability" },
    };
    useMaybeAuthzMock.mockReturnValue({
      decision: {
        kind: "verified",
        isWorkspaceAllowed: () => true,
      },
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });
    listComposerDraftsMock.mockResolvedValue({
      status: "available",
      drafts: [draft],
    });
    buildComposerHrefMock.mockReturnValue(
      "/compose?mode=workflow&fromRun=run-7",
    );
    renderCommandPalette();
    openCommandPalette();

    const savedDraft = await screen.findByRole("option", {
      name: /pages\.composer\.workflow · Assess regional energy affordability · run-7/i,
    });
    expect(listComposerDraftsMock).toHaveBeenCalledExactlyOnceWith({
      tenantId: "tenant-a",
      userId: "analyst-a",
    });
    await user.click(savedDraft);

    expect(buildComposerHrefMock).toHaveBeenCalledExactlyOnceWith({
      mode: "workflow",
      fromRun: "run-7",
    });
    expect(navigateMock).toHaveBeenCalledExactlyOnceWith(
      "/compose?mode=workflow&fromRun=run-7",
    );
  });

  it("does not present an unavailable local read as an empty draft list", async () => {
    useMaybeAuthzMock.mockReturnValue({
      decision: {
        kind: "verified",
        isWorkspaceAllowed: () => true,
      },
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });
    listComposerDraftsMock.mockResolvedValue({ status: "unavailable" });
    renderCommandPalette();
    openCommandPalette();

    expect(
      await screen.findByText("commandPalette.draftsUnavailable"),
    ).toBeVisible();
    expect(
      screen.queryByText("commandPalette.noSavedDrafts"),
    ).not.toBeInTheDocument();
  });

  it("does not list drafts for a denied workspace or a changed unverified session", async () => {
    const pending: { resolve?: (value: unknown) => void } = {};
    listComposerDraftsMock.mockReturnValue(
      new Promise((resolve) => {
        pending.resolve = resolve;
      }),
    );
    useMaybeAuthzMock.mockReturnValue({
      decision: {
        kind: "verified",
        isWorkspaceAllowed: () => false,
      },
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "viewer-a",
      },
    });
    const view = renderCommandPalette();
    openCommandPalette();
    expect(listComposerDraftsMock).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("heading", { name: "commandPalette.savedDrafts" }),
    ).not.toBeInTheDocument();

    useMaybeAuthzMock.mockReturnValue({
      decision: {
        kind: "verified",
        isWorkspaceAllowed: () => true,
      },
      sessionGeneration: 18,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });
    view.rerender(<CommandPalette />);
    await vi.waitFor(() =>
      expect(listComposerDraftsMock).toHaveBeenCalledExactlyOnceWith({
        tenantId: "tenant-a",
        userId: "analyst-a",
      }),
    );

    useMaybeAuthzMock.mockReturnValue({
      decision: { kind: "unknown" },
      sessionGeneration: null,
      status: "unverified",
      user: undefined,
    });
    view.rerender(<CommandPalette />);
    await act(async () => {
      pending.resolve?.({
        status: "available",
        drafts: [
          {
            fromRunId: null,
            key: "nl:new",
            mode: "nl",
            updatedAt: 1,
            values: { nlRequest: "Do not disclose to the next session" },
          },
        ],
      });
    });
    expect(
      screen.queryByText("Do not disclose to the next session"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "commandPalette.savedDrafts" }),
    ).not.toBeInTheDocument();
  });

  it("renders open capability candidates only from the generic search hook", async () => {
    const user = userEvent.setup();
    useCapabilitySearchMock.mockReturnValue({
      data: await captureCapabilityResponse("generated", generatedCandidate),
    });
    renderCommandPalette();

    openCommandPalette();
    await user.type(screen.getByRole("combobox"), "generated");

    expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        resource_kinds: [
          "method",
          "dataset",
          "source",
          "legal_norm",
          "case",
          "agent",
        ],
        search: expect.objectContaining({
          construct_refs: ["generated"],
          query_text: "generated",
        }),
      }),
      undefined,
      true,
    );
    const candidate = screen.getByRole("option", {
      name: /Generated owner row · Candidate · legal_norm/i,
    });
    const result = within(candidate);
    expect(
      result.getByText(`epochChrome.observedAt: ${observedAt.item}`),
    ).toBeVisible();
    for (const [name, state] of [
      ["discovery", "discoverable"],
      ["execution", "not_established"],
      ["authority", "bridge_missing"],
    ] as const) {
      expect(
        result.getByText(
          `${name} · ${state} · epochChrome.observedAt: ${observedAt[name]}`,
        ),
      ).toBeVisible();
    }
    expect(result.getByText("epochChrome.notEstablished")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    await user.click(candidate);
    expect(navigateMock).toHaveBeenCalledWith(
      "/evidence?capability=capability%3Agenerated%3Aowner-row",
    );
  });

  it("withholds a foreign or failed capture and distinguishes pending from an observed empty frontier", async () => {
    const user = userEvent.setup();
    const captured = await captureCapabilityResponse(
      "generated",
      generatedCandidate,
    );
    const otherRequest = await captureCapabilityResponse(
      "generated",
      generatedCandidate,
      "header-capability-discovery",
    );
    const confirmedEmpty = await captureCapabilityResponse("different", null);
    useCapabilitySearchMock.mockReturnValue({ data: captured });
    const { rerender } = renderCommandPalette();
    openCommandPalette();
    const input = screen.getByRole("combobox");
    await user.type(input, "generated");
    expect(screen.getByText(/Generated owner row · Candidate/)).toBeVisible();

    useCapabilitySearchMock.mockReturnValue({ data: otherRequest });
    rerender(<CommandPalette />);
    expect(
      screen.queryByRole("option", { name: /Generated owner row/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("common.unknown")).toBeVisible();

    useCapabilitySearchMock.mockReturnValue({ data: captured, isError: true });
    rerender(<CommandPalette />);
    expect(
      screen.queryByText(/Generated owner row · Candidate/),
    ).not.toBeInTheDocument();
    expect(screen.getByText("capabilityDiscovery.unavailable")).toBeVisible();
    expect(
      screen.queryByText("commandPalette.noResults"),
    ).not.toBeInTheDocument();

    useCapabilitySearchMock.mockReturnValue({ data: captured });
    await user.clear(input);
    await user.type(input, "different");
    expect(
      screen.queryByText(/Generated owner row · Candidate/),
    ).not.toBeInTheDocument();
    expect(screen.getByText("common.unknown")).toBeVisible();

    useCapabilitySearchMock.mockReturnValue({ isLoading: true });
    rerender(<CommandPalette />);
    expect(screen.getByText("common.loading")).toBeVisible();
    expect(
      screen.queryByText(/commandPalette.candidateFrontier/),
    ).not.toBeInTheDocument();

    useCapabilitySearchMock.mockReturnValue({ data: confirmedEmpty });
    rerender(<CommandPalette />);
    const frontier = screen.getByRole("option", {
      name: /commandPalette.candidateFrontier · complete_no_match/,
    });
    expect(frontier).toHaveAttribute("aria-disabled", "true");
    expect(frontier).toHaveTextContent(
      `epochChrome.observedAt: ${observedAt.response}`,
    );
  });

  it("keeps an owner vocabulary hit selectable with the real command keyboard", async () => {
    const user = userEvent.setup();
    const captured = await captureCapabilityResponse("subsidy", caseCandidate);
    useCapabilitySearchMock.mockReturnValue({ data: captured });
    renderCommandPalette();
    openCommandPalette();
    expect(
      screen.getByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).toBeVisible();

    await user.type(screen.getByRole("combobox"), "subsidy");
    const candidate = screen.getByRole("option", {
      name: /case:missing-producers · Candidate · case/,
    });
    expect(candidate).toHaveAttribute(
      "data-value",
      `${caseCandidate.label} ${caseCandidate.description} ${caseCandidate.capability_ref} case`,
    );
    expect(candidate).toHaveTextContent(
      `discovery · recall_unmeasured · epochChrome.observedAt: ${observedAt.item}`,
    );
    expect(
      screen.queryByRole("option", { name: /pages\.runs\.tabs\.causal/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("commandPalette.noResults"),
    ).not.toBeInTheDocument();

    const precedingOptions = screen.getAllByRole("option").indexOf(candidate);
    expect(precedingOptions).toBeGreaterThan(0);
    await user.keyboard("{Home}" + "{ArrowDown}".repeat(precedingOptions));
    expect(candidate).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(navigateMock).toHaveBeenCalledExactlyOnceWith(
      `/evidence?capability=${encodeURIComponent(caseCandidate.capability_ref)}`,
    );
  });
});
