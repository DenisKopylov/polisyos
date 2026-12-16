import { readFileSync } from "node:fs";
import { join } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ComponentProps } from "react";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import {
  createMemoryRouter,
  MemoryRouter,
  Route,
  RouterProvider,
  Routes,
} from "react-router-dom";

import type { TemporalScope } from "@/shared/lib/domain/temporal";
import { TemporalRuntimeBridgeProvider } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { EpochSemanticsProvider } from "@/shared/ui/temporal/TimeSemanticsLabel";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const {
  causalCanvasRenderMock,
  useAuthzMock,
  useMaybeAuthzMock,
  useRunDetailsMock,
} = vi.hoisted(() => ({
  causalCanvasRenderMock: vi.fn(),
  useAuthzMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();

  return {
    ...actual,
    useAuthz: () => useAuthzMock(),
    useMaybeAuthz: () => useMaybeAuthzMock(),
  };
});

vi.mock("@/shared/i18n/LocaleProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/i18n/LocaleProvider")>()),
  useI18n: () => ({ t: (key: string) => key }),
}));

vi.mock("@/shared/telemetry/performance", () => ({
  markUiMilestone: vi.fn(),
  measureUiLatency: vi.fn(),
}));

vi.mock("@/shared/components/FeatureAsyncBoundary", () => ({
  FeatureAsyncBoundary: ({ children }: { children: React.ReactNode }) =>
    children,
}));

vi.mock("@/shared/charts", () => ({
  BSTSVisualization: () => null,
  DiDVisualization: () => <output data-testid="method-visualization" />,
  ForestPlot: () => null,
  MetaLearnerViz: () => null,
  RDDVisualization: () => null,
  SyntheticControlViz: () => null,
  UncertaintyBand: ({
    estimate,
    bands,
    label,
    unit = "",
  }: {
    estimate: number;
    bands: Array<{ lower: number; upper: number; level: number }>;
    label: string;
    unit?: string;
  }) => (
    <div
      role="img"
      aria-label={`${label}: ${estimate}${unit ? ` ${unit}` : ""}`}
      data-testid="uncertainty-band-mock"
      data-estimate={estimate}
      data-lower={bands[0]?.lower}
      data-upper={bands[0]?.upper}
      data-level={bands[0]?.level}
    />
  ),
}));

vi.mock("@/features/causal", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/causal")>();
  return {
    ...actual,
    createCausalDraftIdentificationDisplay: (label: string) =>
      Object.freeze({
        label,
        purpose: "interaction_only" as const,
        authorityPurpose: "candidate_display" as const,
      }),
    CausalGraphSvg: ({
      edges,
      interaction,
      layoutAlgorithm = "hierarchical",
      nodes,
      onEdgeSelect,
      onInteractionChange,
      onLayoutChange,
      onNodeSelect,
      onOverlayChange,
      overlay = "none",
    }: ComponentProps<typeof actual.CausalGraphSvg>) => {
      causalCanvasRenderMock(nodes);
      return (
        <>
          <actual.CausalGraphControls
            layout={layoutAlgorithm}
            overlay={overlay}
            onLayoutChange={onLayoutChange ?? vi.fn()}
            onOverlayChange={onOverlayChange ?? vi.fn()}
            onZoomIn={vi.fn()}
            onZoomOut={vi.fn()}
            onFitView={vi.fn()}
          />
          <output data-testid="causal-draft-nodes">
            {JSON.stringify(nodes)}
          </output>
          <output data-testid="causal-draft-edges">
            {JSON.stringify(edges)}
          </output>
          {nodes.map((node) => (
            <button
              key={String(node.id)}
              type="button"
              onClick={() => {
                const next =
                  interaction?.selectedNodeId === String(node.id)
                    ? null
                    : String(node.id);
                onInteractionChange?.((previous) => ({
                  ...previous,
                  selectedNodeId: next,
                  selectedEdgeId: null,
                }));
                onNodeSelect?.(next);
              }}
            >
              select node {String(node.id)}
            </button>
          ))}
          {edges.map((edge) => (
            <button
              key={String(edge.id)}
              type="button"
              aria-pressed={interaction?.selectedEdgeId === String(edge.id)}
              data-causal-edge-control={String(edge.id)}
              onClick={() => {
                const next =
                  interaction?.selectedEdgeId === String(edge.id)
                    ? null
                    : String(edge.id);
                onInteractionChange?.((previous) => ({
                  ...previous,
                  selectedEdgeId: next,
                  selectedNodeId: null,
                }));
                onEdgeSelect?.(next);
              }}
            >
              select edge {String(edge.id)}
            </button>
          ))}
        </>
      );
    },
    EdgeDetailPanel: ({
      edge,
      onClose,
    }: {
      edge: { id: string };
      onClose: () => void;
    }) => (
      <div data-testid="edge-detail-panel">
        {edge.id}
        <button type="button" onClick={onClose}>
          close edge details
        </button>
      </div>
    ),
    IdentificationOverlay: () => null,
    NodeDetailPanel: ({ node }: { node: { id: string } }) => (
      <output data-testid="node-detail-panel">{node.id}</output>
    ),
    DirectedPathPreview: (
      props: ComponentProps<typeof actual.DirectedPathPreview>,
    ) => (
      <>
        <actual.DirectedPathPreview {...props} />
        <output data-testid="causal-draft-paths">
          {JSON.stringify(props.paths)}
        </output>
      </>
    ),
    TransportOverlay: () => null,
  };
});

import {
  AdjustmentSetHighlight,
  createCausalDraftIdentificationDisplay,
} from "@/features/causal";
import {
  coreArtifactRefSchema,
  parseRunConditionalTransportCandidateProjection,
  runDetailsSchema,
  type RunConditionalTransportCandidateProjectionView,
} from "@/api/validators";
import { r5RunHteSelectedProjection } from "@/test/fixtures/runExecutionHte";

import CausalTab, {
  createCausalDraftPersistence,
  type CausalArtifactPayload,
} from "./CausalTab";

const NOW = new Date("2026-08-16T12:00:00.000Z");
const DAY_MS = 24 * 60 * 60 * 1_000;
const SCOPE_A = { tenantId: "tenant-a", userId: "user-a" };
const SCOPE_B = { tenantId: "tenant-b", userId: "user-b" };

const packetHteRef = {
  artifact_id: "sha256:" + "b".repeat(64),
  kind: "scientist.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: "sha256:" + "a".repeat(64),
};

function packetHteFixture() {
  const run = {
    run_id: "packet-hte-run",
    source_kind: "core_run",
    status: "completed",
    tenant_id: "tenant-a",
    cell_id: "cell-a",
    root_artifacts: [packetHteRef],
  };
  const projection = {
    schema_version: "1",
    candidate_only: true,
    packet_run_id: run.run_id,
    decision_packet_ref: packetHteRef,
    candidate_status: "selected",
    source: {
      source_run_id: run.run_id,
      association: {
        run_id: run.run_id,
        tenant_id: run.tenant_id,
        cell_id: run.cell_id,
      },
      summary: r5RunHteSelectedProjection().selection.hte,
    },
    limitations: [],
    live_source_currentness: "not_established",
    publication_authorization: "not_established",
    reader_at: "2026-11-30T17:20:00Z",
  };
  const captureDirectory = process.env.POLISYOS_PACKET_HTE_TEST_CAPTURE;
  if (captureDirectory) {
    const captured = Object.fromEntries(
      ["run", "candidate"].map((name) => [
        name,
        JSON.parse(
          readFileSync(join(captureDirectory, `fresh-${name}.json`), "utf8"),
        ),
      ]),
    ) as { run: { run: typeof run }; candidate: typeof projection };
    runDetailsSchema.parse(captured.run);
    return {
      run: captured.run.run,
      packet: captured.candidate.decision_packet_ref,
      projection: captured.candidate,
      displayPoint: "0.5002",
    };
  }
  return { run, packet: packetHteRef, projection, displayPoint: "0.25" };
}

function packetHteAuth(
  { run }: ReturnType<typeof packetHteFixture>,
  canReview: boolean,
  cellId = run.cell_id,
) {
  return {
    status: "ready",
    sessionGeneration: readAuthSessionGeneration(),
    user: {
      user_id: SCOPE_A.userId,
      tenant_id: run.tenant_id,
      cell_id: cellId,
      principal_type: "user",
      mfa_verified: true,
      roles: ["analyst"],
      permissions: ["runs.review"],
    },
    can: (permission: string) => canReview && permission === "runs.review",
  };
}

function packetHteHttpResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function packetCausalContent(
  fixture: ReturnType<typeof packetHteFixture>,
  causal?: unknown,
) {
  return {
    meta: {
      generated_at: "2026-12-02T10:00:00Z",
      request_id: "req-candidate-causal-report",
      source_kinds: ["core_run"],
    },
    artifact: {
      artifact_id: fixture.packet.artifact_id,
      canon_read_status: "declared_bytes_conformant",
      decision_packet_preview: {
        causal_projection_status: causal ? "reconciled" : "absent",
        hte_projection_status: "absent",
        ...(causal ? { causal } : {}),
      },
      kind: fixture.packet.kind,
      manifest_profile_sha256: fixture.packet.manifest_profile_sha256,
      max_bytes: 256 * 1024,
      media_type: fixture.packet.media_type,
      mode: "json",
      preview: null,
      size_bytes: 1024,
      truncated: false,
    },
  };
}

function selectedCausalReport(overrides: Record<string, unknown> = {}) {
  return {
    confidence_interval: [-1.25, 1.25],
    confidence_level: 0.8,
    diagnostics: [
      {
        details: {
          limitation:
            "Non-rejection cannot establish untreated potential-outcome parallel trends.",
        },
      },
    ],
    inference_method: "clustered_robust",
    method: "difference_in_differences",
    method_result_ref: {
      artifact_id: "sha256:" + "c".repeat(64),
      kind: "scientist.method_result.causal.inference.did",
      media_type: "application/json",
      manifest_profile_sha256: "sha256:" + "d".repeat(64),
    },
    n_control: 4,
    n_treated: 8,
    observational_source_ref: {
      artifact_id: "sha256:" + "e".repeat(64),
      kind: "ir.observation_method_input",
      media_type: "application/json",
      manifest_profile_sha256: "sha256:" + "f".repeat(64),
    },
    point_estimate: 0,
    post_periods: 6,
    pre_periods: 6,
    report_manifest_profile_sha256: "sha256:" + "a".repeat(64),
    report_ref: "sha256:" + "9".repeat(64),
    status: "success",
    status_reason: null,
    ...overrides,
  };
}

function readBlobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("Failed to read blob text"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

const enclosingRunEpoch = {
  asOf: "2026-10-15T13:00:00Z",
  asOfReason: null,
  currentEpochRef: `sha256:${"e".repeat(64)}`,
  epochRefs: [`sha256:${"e".repeat(64)}`],
  kind: "admitted",
  projectionSemanticHash: `sha256:${"d".repeat(64)}`,
  revalidationRequired: false,
  status: "current",
  validityStatus: "active",
} as const;

function mountPacketHte(
  fixture: ReturnType<typeof packetHteFixture>,
  {
    response = fixture.projection,
    canReview = true,
    causal,
  }: { response?: unknown; canReview?: boolean; causal?: unknown } = {},
) {
  const authz = packetHteAuth(fixture, canReview);
  useAuthzMock.mockReturnValue(authz);
  useMaybeAuthzMock.mockReturnValue(causal ? authz : null);
  useRunDetailsMock.mockReturnValue({
    data: { run: fixture.run },
    isSuccess: true,
  });
  const fetchSpy = vi.fn(async (_request: Request) =>
    packetHteHttpResponse(response),
  );
  const contentFetchSpy = vi.fn(async (_request: Request) =>
    packetHteHttpResponse(packetCausalContent(fixture, causal)),
  );
  vi.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const request =
        input instanceof Request ? input : new Request(input, init);
      const url = new URL(request.url);
      if (decodeURIComponent(url.pathname).endsWith("/content")) {
        return contentFetchSpy(request);
      }
      return fetchSpy(request);
    },
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const element = (committedScope: TemporalScope | null = null) => (
    <QueryClientProvider client={queryClient}>
      <TemporalRuntimeBridgeProvider
        value={{
          capabilities: null,
          committedScope,
          effectiveScope: committedScope,
          previewScope: null,
          eventPoints: [],
          range: { earliest: null, latest: null },
          txRange: { earliest: null, latest: null },
          commitPreview: vi.fn(),
          commitScope: vi.fn(),
          resetScope: vi.fn(),
          setPreviewScope: vi.fn(),
          setTemporalCapabilities: vi.fn(),
          stepValidTime: vi.fn(),
        }}
      >
        <EpochSemanticsProvider value={enclosingRunEpoch}>
          <MemoryRouter initialEntries={[`/runs/${fixture.run.run_id}/causal`]}>
            <Routes>
              <Route path="/runs/:runId/causal" element={<CausalTab />} />
            </Routes>
          </MemoryRouter>
        </EpochSemanticsProvider>
      </TemporalRuntimeBridgeProvider>
    </QueryClientProvider>
  );
  const mounting = render(element());
  return {
    contentFetchSpy,
    fetchSpy,
    queryClient,
    rerender: (scope?: TemporalScope) => mounting.rerender(element(scope)),
  };
}

class MemoryStorage {
  readonly calls: string[] = [];
  readonly values = new Map<string, string>();

  getItem(key: string) {
    this.calls.push(`get:${key}`);
    return this.values.get(key) ?? null;
  }

  removeItem(key: string) {
    this.calls.push(`remove:${key}`);
    this.values.delete(key);
  }

  setItem(key: string, value: string) {
    this.calls.push(`set:${key}`);
    this.values.set(key, value);
  }
}

function readyAuthz(scope = SCOPE_A) {
  return {
    status: "ready",
    user: { tenant_id: scope.tenantId, user_id: scope.userId },
  };
}

function graph(label = "Candidate node"): CausalArtifactPayload {
  return {
    adjustmentSet: ["treatment"],
    edges: [
      {
        ci: { level: 0.95, lower: 0.1, upper: 0.9 },
        estimate: 0.5,
        id: "treatment-outcome",
        literatureCount: 8,
        meta: { authority: "forged" },
        methodology: "did",
        source: "treatment",
        status: createCausalDraftIdentificationDisplay("identified"),
        target: "outcome",
        transportable: true,
      },
    ],
    methodData: { estimate: 0.5 },
    methodology: "did",
    nodes: [
      {
        ci: { level: 0.95, lower: 0.1, upper: 0.9 },
        dataAvailable: true,
        description: "Safe description",
        estimate: 0.5,
        evidenceCount: 4,
        id: "treatment",
        inAdjustmentSet: true,
        kind: "treatment",
        label,
        meta: { authority: "forged" },
      },
      { id: "outcome", kind: "outcome", label: "Outcome" },
    ],
    paths: [
      {
        edgeIds: ["treatment-outcome"],
        id: "forged-path",
        label: "forged",
        nodeIds: ["treatment", "outcome"],
        type: "directed_edge",
      },
    ],
  };
}

function conditionalTransportCandidate(
  overrides: Partial<RunConditionalTransportCandidateProjectionView> = {},
): RunConditionalTransportCandidateProjectionView {
  return {
    candidate_scope: "candidate_only",
    candidate_disposition: "partial",
    requested_profile_id: "pag.no_selection.finite_member_sensitivity",
    requested_profile_revision: "1",
    selection_identity: "selection:pag-family-1",
    reason_code: "member_evaluation_partial",
    proposal_count: 4,
    member_evaluation_count: 4,
    completed_valid_member_count: 2,
    identified_member_fraction: 0.5,
    identified_member_fraction_basis: "selected_completed_valid_members",
    source_currentness: "unknown",
    interpretation_limit:
      "selected_family_member_outcomes_do_not_establish_whole_pag_class_probability_calibration_legal_applicability_or_protected_eligibility",
    ...overrides,
  };
}

function runDetailsTransportPayload(candidate: unknown) {
  return {
    meta: {
      generated_at: "2026-10-24T00:00:00.000Z",
      request_id: "req-conditional-transport",
      source_kinds: ["core_run"],
    },
    temporal_scope: null,
    run: {
      conditional_transport_candidate: candidate,
      run_id: "run-conditional-transport",
      source_kind: "core_run",
      status: "succeeded",
    },
  };
}

function renderCausalTabWithRunDetails(
  runId: string,
  details: Record<string, unknown>,
) {
  useRunDetailsMock.mockReturnValue({
    data: {
      run: {
        artifacts: [],
        ...details,
        run_id: runId,
        source_kind: "core_run",
        status: "succeeded",
      },
    },
    isError: false,
    isLoading: false,
  });
  return render(
    <MemoryRouter initialEntries={["/runs/" + runId + "/causal"]}>
      <Routes>
        <Route path="/runs/:runId/causal" element={<CausalTab />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("causal draft persistence", () => {
  it("test_causal_state_rejects_cross_scope_stale_and_stored_status", () => {
    const storage = new MemoryStorage();
    const persistence = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storage,
    });

    expect(persistence.write(SCOPE_A, "run-a", graph())).toBe(true);
    const key = persistence.key(SCOPE_A, "run-a");
    expect(key).not.toBeNull();
    const raw = storage.getItem(key!);
    expect(raw).not.toBeNull();
    expect(raw).not.toMatch(
      /status|estimate|ci|dataAvailable|evidenceCount|inAdjustmentSet|methodology|methodData|transportable|literatureCount|meta|paths|adjustmentSet/,
    );

    const hydrated = persistence.read(SCOPE_A, "run-a");
    expect(hydrated?.nodes).toEqual([
      {
        description: "Safe description",
        id: "treatment",
        kind: "treatment",
        label: "Candidate node",
      },
      { id: "outcome", kind: "outcome", label: "Outcome" },
    ]);
    expect(hydrated?.edges[0]).toMatchObject({
      id: "treatment-outcome",
      source: "treatment",
      status: {
        authorityPurpose: "candidate_display",
        label: "unidentified",
        purpose: "interaction_only",
      },
      target: "outcome",
    });
    expect(hydrated?.paths).toHaveLength(1);
    expect(persistence.read(SCOPE_B, "run-a")).toBeNull();
    expect(persistence.read(null, "run-a")).toBeNull();

    window.localStorage.setItem(
      "polisyos:atlas:causal-draft:run-a",
      JSON.stringify({ graph: graph("Legacy authority") }),
    );
    expect(persistence.read(SCOPE_A, "missing-run")).toBeNull();

    const validEnvelope = JSON.parse(raw!) as Record<string, unknown>;
    const encodedPayload = validEnvelope.encodedPayload as {
      edges: Array<Record<string, unknown>>;
    } & Record<string, unknown>;
    const forbiddenStatusRaw = JSON.stringify({
      ...validEnvelope,
      encodedPayload: {
        ...encodedPayload,
        edges: encodedPayload.edges.map((edge, index) =>
          index === 0 ? { ...edge, status: "identified" } : edge,
        ),
      },
    });
    storage.setItem(key!, forbiddenStatusRaw);
    expect(persistence.read(SCOPE_A, "run-a")).toBeNull();
    expect(storage.getItem(key!)).toBe(forbiddenStatusRaw);

    const copiedKey = persistence.key(SCOPE_B, "run-a");
    storage.setItem(copiedKey!, raw!);
    expect(persistence.read(SCOPE_B, "run-a")).toBeNull();
    expect(storage.getItem(copiedKey!)).toBe(raw);

    storage.setItem(key!, "{malformed");
    expect(persistence.read(SCOPE_A, "run-a")).toBeNull();
    expect(storage.getItem(key!)).toBe("{malformed");
  });

  it.each([
    [
      "expired",
      new Date(NOW.getTime() - DAY_MS - 1),
      new Date(NOW.getTime() - 1),
    ],
    [
      "future",
      new Date(NOW.getTime() + 1),
      new Date(NOW.getTime() + DAY_MS + 1),
    ],
  ])(
    "rejects an exact-24-hour %s envelope without rewriting it",
    (_kind, issuedAt, expiresAt) => {
      const storage = new MemoryStorage();
      const persistence = createCausalDraftPersistence({
        clock: () => NOW,
        storage: () => storage,
      });
      expect(persistence.write(SCOPE_A, "run-a", graph())).toBe(true);
      const key = persistence.key(SCOPE_A, "run-a")!;
      const envelope = JSON.parse(storage.getItem(key)!) as Record<
        string,
        unknown
      >;
      const invalidRaw = JSON.stringify({
        ...envelope,
        expiresAt: expiresAt.toISOString(),
        issuedAt: issuedAt.toISOString(),
      });
      expect(expiresAt.getTime() - issuedAt.getTime()).toBe(DAY_MS);

      storage.setItem(key, invalidRaw);
      expect(persistence.read(SCOPE_A, "run-a")).toBeNull();
      expect(storage.getItem(key)).toBe(invalidRaw);
    },
  );

  it("owns an exact fixed 24-hour TTL with no caller override", () => {
    const storage = new MemoryStorage();
    const persistence = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storage,
    });

    expect(persistence.write(SCOPE_A, "run-a", graph())).toBe(true);
    const key = persistence.key(SCOPE_A, "run-a")!;
    const raw = storage.getItem(key)!;
    const envelope = JSON.parse(raw) as {
      expiresAt: string;
      issuedAt: string;
    };
    expect(Date.parse(envelope.expiresAt) - Date.parse(envelope.issuedAt)).toBe(
      DAY_MS,
    );

    const extended = JSON.parse(raw) as Record<string, unknown>;
    extended.expiresAt = new Date(NOW.getTime() + DAY_MS + 1).toISOString();
    storage.setItem(key, JSON.stringify(extended));
    expect(persistence.read(SCOPE_A, "run-a")).toBeNull();
    expect(persistence.write).toHaveLength(3);
  });

  it("fails closed for null and throwing storage access", () => {
    const absent = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => null,
    });
    expect(absent.read(SCOPE_A, "run-a")).toBeNull();
    expect(absent.write(SCOPE_A, "run-a", graph())).toBe(false);
    expect(absent.remove(SCOPE_A, "run-a")).toBe(false);

    function storageWithHostileMethod(
      method: "getItem" | "removeItem" | "setItem",
    ) {
      const hostile = {
        getItem: () => null,
        removeItem: () => undefined,
        setItem: () => undefined,
      };
      Object.defineProperty(hostile, method, {
        get() {
          throw new Error(`hostile ${method}`);
        },
      });
      return hostile;
    }
    const hostileGet = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storageWithHostileMethod("getItem"),
    });
    const hostileSet = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storageWithHostileMethod("setItem"),
    });
    const hostileRemove = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storageWithHostileMethod("removeItem"),
    });
    expect(hostileGet.read(SCOPE_A, "run-a")).toBeNull();
    expect(hostileSet.write(SCOPE_A, "run-a", graph())).toBe(false);
    expect(hostileRemove.remove(SCOPE_A, "run-a")).toBe(false);

    const resolverFailure = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => {
        throw new Error("storage getter failed");
      },
    });
    expect(resolverFailure.read(SCOPE_A, "run-a")).toBeNull();
    expect(resolverFailure.write(SCOPE_A, "run-a", graph())).toBe(false);
    expect(resolverFailure.remove(SCOPE_A, "run-a")).toBe(false);
  });

  it("does not resolve storage for null or incomplete write scopes", () => {
    const storage = new MemoryStorage();
    const storageResolver = vi.fn(() => storage);
    const persistence = createCausalDraftPersistence({
      clock: () => NOW,
      storage: storageResolver,
    });

    expect(persistence.write(null, "run-a", graph())).toBe(false);
    expect(
      persistence.write({ tenantId: "tenant-a", userId: "" }, "run-a", graph()),
    ).toBe(false);
    expect(storageResolver).not.toHaveBeenCalled();
  });

  it("contains clock, codec, and hostile graph failures without changing bytes", () => {
    const storage = new MemoryStorage();
    const valid = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storage,
    });
    expect(valid.write(SCOPE_A, "run-a", graph())).toBe(true);
    const key = valid.key(SCOPE_A, "run-a")!;
    const before = storage.getItem(key);

    const throwingClock = createCausalDraftPersistence({
      clock: () => {
        throw new Error("clock failed");
      },
      storage: () => storage,
    });
    expect(throwingClock.read(SCOPE_A, "run-a")).toBeNull();
    expect(throwingClock.write(SCOPE_A, "run-a", graph())).toBe(false);
    expect(storage.getItem(key)).toBe(before);

    const nonfiniteClock = createCausalDraftPersistence({
      clock: () => new Date(Number.NaN),
      storage: () => storage,
    });
    expect(nonfiniteClock.read(SCOPE_A, "run-a")).toBeNull();
    expect(nonfiniteClock.write(SCOPE_A, "run-a", graph())).toBe(false);
    expect(storage.getItem(key)).toBe(before);

    let nodesGetterObserved = false;
    const hostileGraph = Object.defineProperty({ edges: [] }, "nodes", {
      get() {
        nodesGetterObserved = true;
        throw new Error("hostile graph");
      },
    }) as unknown as CausalArtifactPayload;
    expect(valid.write(SCOPE_A, "run-a", hostileGraph)).toBe(false);
    expect(nodesGetterObserved).toBe(true);
    expect(storage.getItem(key)).toBe(before);
  });

  it("orders a synchronous write, remove, and reload without resurrection", () => {
    const storage = new MemoryStorage();
    const persistence = createCausalDraftPersistence({
      clock: () => NOW,
      storage: () => storage,
    });
    const key = persistence.key(SCOPE_A, "run-a")!;
    storage.calls.splice(0);

    expect(persistence.write(SCOPE_A, "run-a", graph())).toBe(true);
    expect(persistence.remove(SCOPE_A, "run-a")).toBe(true);
    expect(persistence.read(SCOPE_A, "run-a")).toBeNull();
    expect(storage.calls).toEqual([
      `set:${key}`,
      `remove:${key}`,
      `get:${key}`,
    ]);
    expect(storage.values.has(key)).toBe(false);
  });
});

describe("CausalTab", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  beforeEach(() => {
    causalCanvasRenderMock.mockClear();
    window.localStorage.clear();
    useAuthzMock.mockReset();
    useAuthzMock.mockReturnValue(readyAuthz());
    useMaybeAuthzMock.mockReset();
    useMaybeAuthzMock.mockReturnValue(null);
    useRunDetailsMock.mockReset();
    useRunDetailsMock.mockReturnValue({
      data: { run: { artifacts: [] } },
      isLoading: false,
    });
  });

  it("closes and reopens the exact edge on the first Enter after focus return", async () => {
    const user = userEvent.setup();
    renderCausalTabWithRunDetails("run-edge-access", {
      artifacts: [{ kind: "causal_graph", payload: graph("Living wage") }],
    });

    fireEvent.click(
      screen.getByRole("button", { name: "select node treatment" }),
    );
    expect(screen.getByTestId("node-detail-panel")).toHaveTextContent(
      "treatment",
    );

    const edgeControl = screen.getByRole("button", {
      name: "select edge treatment-outcome",
    });
    edgeControl.focus();
    await user.keyboard("{Enter}");

    expect(screen.queryByTestId("node-detail-panel")).not.toBeInTheDocument();
    expect(screen.getByTestId("edge-detail-panel")).toHaveTextContent(
      "treatment-outcome",
    );

    const close = screen.getByRole("button", { name: "close edge details" });
    close.focus();
    await user.keyboard("{Enter}");

    expect(screen.queryByTestId("edge-detail-panel")).not.toBeInTheDocument();
    expect(edgeControl).toHaveFocus();
    expect(edgeControl).toHaveAttribute("aria-pressed", "false");

    await user.keyboard("{Enter}");
    expect(edgeControl).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("edge-detail-panel")).toHaveTextContent(
      "treatment-outcome",
    );
    expect(
      screen.queryByTestId("causal-edge-identity-warning"),
    ).not.toBeInTheDocument();
  });

  it("withholds ambiguous duplicate edge IDs while keeping other observed relationships selectable", async () => {
    const user = userEvent.setup();
    const payload = graph("Living wage");
    const sourceEdge = payload.edges[0]!;
    payload.edges = [
      { ...sourceEdge, id: "duplicate-edge" },
      {
        ...sourceEdge,
        id: "duplicate-edge",
        source: "outcome",
        target: "treatment",
      },
      { ...sourceEdge, id: "unique-edge" },
    ];
    renderCausalTabWithRunDetails("run-ambiguous-edge", {
      artifacts: [{ kind: "causal_graph", payload }],
    });

    expect(
      screen.getByTestId("causal-edge-identity-warning"),
    ).toHaveTextContent("causal_graph_edge_identity_unresolved");
    expect(screen.getByTestId("causal-draft-nodes")).toHaveTextContent(
      "Living wage",
    );
    expect(screen.getByTestId("causal-draft-edges")).toHaveTextContent(
      "unique-edge",
    );
    expect(screen.getByTestId("causal-draft-edges")).not.toHaveTextContent(
      "duplicate-edge",
    );
    expect(
      screen.queryByRole("button", { name: /duplicate-edge/ }),
    ).not.toBeInTheDocument();

    const uniqueControl = screen.getByRole("button", {
      name: "select edge unique-edge",
    });
    uniqueControl.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("edge-detail-panel")).toHaveTextContent(
      "unique-edge",
    );
  });

  it("withholds edges attached to duplicate node IDs and keeps a separate valid edge", async () => {
    const user = userEvent.setup();
    const payload = graph("Living wage");
    const sourceEdge = payload.edges[0]!;
    payload.nodes.push(
      { id: "treatment", kind: "treatment", label: "Conflicting name" },
      { id: "prices", kind: "outcome", label: "Prices" },
    );
    payload.edges = [
      { ...sourceEdge, id: "ambiguous-endpoint" },
      {
        ...sourceEdge,
        id: "valid-edge",
        source: "outcome",
        target: "prices",
      },
    ];
    renderCausalTabWithRunDetails("run-ambiguous-node", {
      artifacts: [{ kind: "causal_graph", payload }],
    });

    expect(
      screen.getByTestId("causal-edge-identity-warning"),
    ).toHaveTextContent("causal_graph_edge_identity_unresolved");
    expect(screen.getByTestId("causal-draft-edges")).not.toHaveTextContent(
      "ambiguous-endpoint",
    );
    expect(screen.getByTestId("causal-draft-edges")).toHaveTextContent(
      "valid-edge",
    );
    expect(
      screen.queryByRole("button", { name: /ambiguous-endpoint/ }),
    ).not.toBeInTheDocument();

    const validControl = screen.getByRole("button", {
      name: "select edge valid-edge",
    });
    validControl.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("edge-detail-panel")).toHaveTextContent(
      "valid-edge",
    );
  });

  it("keeps legacy and local causal drafts out of identified effect authority slots", async () => {
    window.localStorage.setItem(
      "polisyos:atlas:causal-draft:run-local",
      JSON.stringify({ graph: graph("Legacy authority") }),
    );

    render(
      <MemoryRouter initialEntries={["/runs/run-local/causal"]}>
        <Routes>
          <Route path="/runs/:runId/causal" element={<CausalTab />} />
        </Routes>
      </MemoryRouter>,
    );

    const nodes = await screen.findByTestId("causal-draft-nodes");
    const edges = screen.getByTestId("causal-draft-edges");
    const paths = screen.getByTestId("causal-draft-paths");

    expect(nodes).not.toHaveTextContent("Legacy authority");
    expect(edges).not.toHaveTextContent('"status":"identified"');
    expect(edges).not.toHaveTextContent("estimate");
    expect(paths).not.toHaveTextContent("totalEffect");
    expect(
      screen.queryByTestId("method-visualization"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("phase32.causal.draft")).toBeInTheDocument();
  });

  it("keeps confounder and instrument graph structures out of effect classification", async () => {
    const user = userEvent.setup();
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          artifacts: [
            {
              kind: "causal_graph",
              payload: {
                edges: [
                  { id: "u-x", source: "u", target: "x" },
                  { id: "u-y", source: "u", target: "y" },
                  { id: "x-z", source: "x", target: "z" },
                  { id: "z-y", source: "z", target: "y" },
                  { id: "a-b", source: "a", target: "b" },
                  { id: "b-c", source: "b", target: "c" },
                  { id: "c-d", source: "c", target: "d" },
                ],
                nodes: [
                  { id: "a", kind: "mediator", label: "A" },
                  { id: "b", kind: "mediator", label: "B" },
                  { id: "c", kind: "mediator", label: "C" },
                  { id: "d", kind: "outcome", label: "D" },
                  { id: "u", kind: "confounder", label: "U" },
                  { id: "x", kind: "treatment", label: "X" },
                  { id: "z", kind: "instrument", label: "Z" },
                  { id: "y", kind: "outcome", label: "Y" },
                ],
              },
            },
          ],
          run_id: "run-structural-paths",
          source_kind: "core_run",
        },
      },
      isLoading: false,
    });

    render(
      <MemoryRouter initialEntries={["/runs/run-structural-paths/causal"]}>
        <Routes>
          <Route path="/runs/:runId/causal" element={<CausalTab />} />
        </Routes>
      </MemoryRouter>,
    );

    const paths = JSON.parse(
      (await screen.findByTestId("causal-draft-paths")).textContent ?? "[]",
    ) as Array<{ nodeIds: string[]; totalEffect?: number; type: string }>;
    expect(paths).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          nodeIds: ["u", "x"],
          type: "directed_edge",
        }),
        expect.objectContaining({
          nodeIds: ["u", "y"],
          type: "directed_edge",
        }),
        expect.objectContaining({
          nodeIds: ["x", "z", "y"],
          type: "two_edge_directed_chain",
        }),
      ]),
    );
    expect(paths.every((path) => path.totalEffect === undefined)).toBe(true);
    expect(paths.map((path) => path.nodeIds.join("→")).sort()).toEqual([
      "a→b",
      "a→b→c",
      "b→c",
      "b→c→d",
      "c→d",
      "u→x",
      "u→x→z",
      "u→y",
      "x→z",
      "x→z→y",
      "z→y",
    ]);
    expect(paths.every((path) => path.nodeIds.length <= 3)).toBe(true);
    expect(paths.map((path) => path.type)).not.toContain("backdoor");
    expect(paths.map((path) => path.type)).not.toContain("frontdoor");
    expect(
      screen.getByText("causal.pathAnalysis.structuralOnly"),
    ).toBeVisible();

    await user.selectOptions(
      screen.getByRole("combobox", { name: "causal.controls.overlay" }),
      "adjustment_set",
    );
    expect(
      screen.queryByText("causal.adjustmentSet.backdoor"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("causal.adjustmentSet.conditioningSummary"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("causal.adjustmentSet.title")).toBeVisible();
    expect(screen.getByText("causal.adjustmentSet.empty")).toBeVisible();
  });

  it("preserves an explicitly selected empty backdoor adjustment set", () => {
    render(
      <AdjustmentSetHighlight
        adjustmentSet={[]}
        nodes={[]}
        setType="backdoor"
      />,
    );

    expect(screen.getByText("causal.adjustmentSet.backdoor")).toBeVisible();
    expect(
      screen.getByText("causal.adjustmentSet.conditioningSummary"),
    ).toBeVisible();
    expect(
      screen.queryByText("causal.adjustmentSet.empty"),
    ).not.toBeInTheDocument();
  });

  it("does not treat unresolved adjustment variables as a selected empty set", () => {
    render(
      <AdjustmentSetHighlight
        adjustmentSet={["not-in-the-current-graph"]}
        nodes={[]}
        setType="backdoor"
      />,
    );

    expect(screen.getByText("causal.adjustmentSet.empty")).toBeVisible();
    expect(
      screen.queryByText("causal.adjustmentSet.conditioningSummary"),
    ).not.toBeInTheDocument();
  });

  it("withholds the causal editor while the stable route selector refreshes a cached attempt", () => {
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          artifacts: [
            {
              kind: "causal_graph",
              payload: {
                edges: [],
                nodes: [
                  { id: "old-attempt", kind: "confounder", label: "Old" },
                ],
              },
            },
          ],
          run_id: "core-attempt-1",
          source_kind: "core_run",
        },
      },
      isError: false,
      isFetching: true,
      isLoading: false,
    });

    render(
      <MemoryRouter initialEntries={["/runs/control-run-alias/causal"]}>
        <Routes>
          <Route path="/runs/:runId/causal" element={<CausalTab />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(useRunDetailsMock).toHaveBeenCalledWith("control-run-alias", {
      resolveCurrentAlias: true,
    });
    expect(screen.queryByTestId("causal-atlas-editor")).not.toBeInTheDocument();
    expect(screen.queryByTestId("causal-draft-nodes")).not.toBeInTheDocument();
  });

  it("shows the owner-selected R5 HTE point and limitations from RunDetails GET", async () => {
    const selectedProjection = r5RunHteSelectedProjection();
    const selectedHte = selectedProjection.selection.hte;
    const selectedResource = selectedHte.resource_evidence as Record<
      string,
      unknown
    >;
    expect(selectedProjection.selection.method_fqn).toBe(
      selectedHte.method_fqn,
    );
    expect(selectedProjection.selection.point_result_ref).toEqual(
      selectedHte.point_result_ref,
    );
    expect(selectedResource.owner_policy_revision).toBe("r5");
    expect(selectedResource.owner_policy_method_profile_id).toBe(
      "econml.dml.point_only@2.0",
    );
    expect(selectedHte.point_estimate).toBe(0.25);

    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          artifacts: [],
          method_execution_selection: selectedProjection,
          run_id: "run-hte",
          source_kind: "core_run",
          status: "succeeded",
        },
      },
      isLoading: false,
    });

    render(
      <MemoryRouter initialEntries={["/runs/run-hte/causal"]}>
        <Routes>
          <Route path="/runs/:runId/causal" element={<CausalTab />} />
        </Routes>
      </MemoryRouter>,
    );

    const panel = await screen.findByTestId("run-hte-execution-summary");
    expect(panel).toHaveTextContent("0.25");
    expect(panel).toHaveTextContent("r5");
    expect(panel).toHaveTextContent("not_established");
    expect(panel).toHaveTextContent(
      "foundry.hte.physical_source_materialization_binding",
    );
    expect(useRunDetailsMock).toHaveBeenCalledWith("run-hte", {
      resolveCurrentAlias: true,
    });
  });

  it("mounts the exact owned packet HTE with separate observed outcome and live source currentness", async () => {
    const fixture = packetHteFixture();
    const { fetchSpy } = mountPacketHte(fixture);

    const panel = await screen.findByTestId("run-packet-hte-summary");
    expect(panel).toHaveTextContent(fixture.displayPoint);
    expect(panel).toHaveTextContent("epochChrome.status.not_established");

    const epoch = within(panel).getByTestId("time-semantics-epoch");
    expect(within(epoch).getByRole("definition")).toHaveTextContent(
      /^Epoch not established$/,
    );
    const status = within(panel).getByTestId("time-semantics-epoch-status");
    expect(within(status).getByRole("term")).toHaveTextContent("Epoch status");
    expect(within(status).getByRole("definition")).toHaveTextContent(
      /^not established$/,
    );
    for (const timeRole of [
      "valid-at",
      "tx-at",
      "payload-as-of",
      "source-as-of",
      "observed-at",
      "source-state",
    ]) {
      const row = within(panel).getByTestId(`time-semantics-${timeRole}`);
      expect(within(row).getByRole("definition")).toHaveTextContent(
        /^unknown$/,
      );
    }
    expect(within(panel).getByTestId("time-semantics-as-of")).toHaveTextContent(
      "Time not established",
    );
    expect(within(panel).getByTestId("time-semantics-as-of")).toHaveAttribute(
      "data-raw-value",
      "epoch_projection_not_established",
    );
    expect(panel).not.toHaveTextContent(fixture.projection.reader_at);
    expect(panel).not.toHaveTextContent(enclosingRunEpoch.asOf);
    expect(panel).not.toHaveTextContent(enclosingRunEpoch.currentEpochRef);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [request] = fetchSpy.mock.calls[0];
    expect(request.method).toBe("GET");
    expect(request.cache).toBe("no-store");
    const url = new URL(request.url);
    expect(decodeURIComponent(url.pathname)).toBe(
      `/api/v1/runs/${fixture.run.run_id}/decision-packets/${fixture.packet.artifact_id}/candidate-hte`,
    );
    expect(url.searchParams.get("manifest_profile_sha256")).toBe(
      fixture.packet.manifest_profile_sha256,
    );
  });

  it("renders and exports only the fresh typed selected candidate report", async () => {
    const fixture = packetHteFixture();
    const { contentFetchSpy } = mountPacketHte(fixture, {
      causal: selectedCausalReport(),
    });
    const panel = await screen.findByTestId("candidate-causal-report-summary");

    expect(panel).toHaveTextContent(
      "pages.runs.causal.candidateReport.candidateOnly",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.causal.candidateReport.unitNotEstablished",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.causal.candidateReport.timeNotEstablished",
    );
    expect(panel).toHaveTextContent(
      "pages.runs.causal.candidateReport.sourceCurrentnessNotEstablished",
    );
    expect(panel).toHaveTextContent(
      "Non-rejection cannot establish untreated potential-outcome parallel trends.",
    );
    expect(
      within(panel).getByTestId("candidate-point-estimate"),
    ).toHaveTextContent("0.000");
    expect(
      within(panel).getByTestId("candidate-confidence-interval"),
    ).toHaveTextContent("80%");
    expect(within(panel).getByRole("img")).toBeInTheDocument();
    expect(within(panel).getByTestId("uncertainty-band-mock")).toHaveAttribute(
      "data-estimate",
      "0",
    );
    expect(within(panel).getByTestId("uncertainty-band-mock")).toHaveAttribute(
      "data-level",
      "0.8",
    );
    expect(within(panel).getByRole("table")).toBeInTheDocument();
    expect(panel).not.toHaveTextContent("weight");

    expect(contentFetchSpy).toHaveBeenCalledTimes(1);
    const [request] = contentFetchSpy.mock.calls[0];
    expect(request.method).toBe("GET");
    const url = new URL(request.url);
    expect(decodeURIComponent(url.pathname)).toBe(
      `/api/v1/artifacts/${fixture.packet.artifact_id}/content`,
    );
    expect(url.searchParams.get("manifest_profile_sha256")).toBe(
      fixture.packet.manifest_profile_sha256,
    );
    expect(url.searchParams.get("candidate_causal_preview")).toBe("true");

    const createObjectUrlMock = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:candidate-causal-report");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );
    await userEvent
      .setup()
      .click(within(panel).getByRole("button", { name: "common.exportCsv" }));
    const blob = createObjectUrlMock.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    const csv = await readBlobText(blob as Blob);
    expect(csv).toContain("authority_scope,selected_packet_artifact_id");
    expect(csv).toContain("point_estimate_status,point_estimate");
    expect(csv).toContain("reported,0,reported");
    expect(csv).toContain("reported,confidence_interval,-1.25,1.25,0.8");
    expect(csv).toContain("outcome_unit_status,outcome_unit");
    expect(csv).toContain("not_established,");
    expect(csv).toContain(fixture.packet.manifest_profile_sha256);
    expect(csv).toContain("source_currentness_status");
    expect(csv).toContain("confidence_interval_level");
    expect(csv).not.toContain("weight");
  });

  it("keeps a missing estimate distinct from a measured zero and withholds its chart", async () => {
    const fixture = packetHteFixture();
    const { contentFetchSpy } = mountPacketHte(fixture, {
      causal: selectedCausalReport({
        confidence_interval: null,
        confidence_level: null,
        point_estimate: null,
      }),
    });
    const panel = await screen.findByTestId("candidate-causal-report-summary");

    expect(
      within(panel).queryByTestId("candidate-causal-report-chart"),
    ).not.toBeInTheDocument();
    expect(
      within(panel).getByTestId("candidate-point-estimate"),
    ).toHaveTextContent(
      "pages.artifacts.decisionCard.causalReportEstimateUnavailable",
    );
    expect(
      within(panel).getByTestId("candidate-confidence-interval"),
    ).toHaveTextContent("common.unavailable");

    const createObjectUrlMock = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:candidate-causal-missing");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );
    await userEvent
      .setup()
      .click(within(panel).getByRole("button", { name: "common.exportCsv" }));
    const blob = createObjectUrlMock.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    const csv = await readBlobText(blob as Blob);
    expect(csv).toContain("not_reported,,not_reported");
    expect(contentFetchSpy).toHaveBeenCalledTimes(1);
  });

  it("keeps reported bounds with an unknown confidence level explicit", async () => {
    const fixture = packetHteFixture();
    mountPacketHte(fixture, {
      causal: selectedCausalReport({
        confidence_interval: [-0.5, 0.5],
        confidence_level: null,
        point_estimate: 0.125,
      }),
    });
    const panel = await screen.findByTestId("candidate-causal-report-summary");

    expect(
      within(panel).queryByTestId("candidate-causal-report-chart"),
    ).not.toBeInTheDocument();
    const intervalCell = within(panel).getByTestId(
      "candidate-confidence-interval",
    );
    expect(intervalCell).toHaveTextContent("-0.5");
    expect(intervalCell).toHaveTextContent("0.5");
    expect(intervalCell).toHaveTextContent(
      "pages.artifacts.decisionCard.levelUnknown",
    );
    expect(intervalCell).not.toHaveTextContent(/80%|95%/u);

    const createObjectUrlMock = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:candidate-causal-unknown-level");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );
    await userEvent
      .setup()
      .click(within(panel).getByRole("button", { name: "common.exportCsv" }));
    const blob = createObjectUrlMock.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    const csv = await readBlobText(blob as Blob);
    const [headerLine, rowLine] = csv.trim().split(/\r?\n/u);
    if (!headerLine || !rowLine) {
      throw new Error("unknown-level CSV omitted its header or data row");
    }
    const headers = headerLine.split(",");
    const values = rowLine.split(",");
    const csvValue = (name: string) => {
      const index = headers.indexOf(name);
      expect(index).toBeGreaterThanOrEqual(0);
      return values[index];
    };
    expect(csvValue("point_estimate")).toBe("0.125");
    expect(csvValue("confidence_interval_status")).toBe("reported");
    expect(csvValue("confidence_interval_semantics")).toBe(
      "confidence_interval",
    );
    expect(csvValue("confidence_interval_lower")).toBe("-0.5");
    expect(csvValue("confidence_interval_upper")).toBe("0.5");
    expect(csvValue("confidence_interval_level")).toBe("");
  });

  const retainedN08CaptureDirectory =
    process.env.POLISYOS_CAUSAL_N08_CAPTURE_DIRECTORY;
  if (retainedN08CaptureDirectory) {
    it("mounts the retained N08 selected projection through chart, table, CSV and graph keyboard filtering", async () => {
      type RetainedN08Candidate = {
        base: {
          exact_live_typed_projection: {
            causal: {
              confidence_interval: [number, number];
              confidence_level: number;
              method_result_ref: { artifact_id: string };
              n_control: number;
              n_treated: number;
              observational_source_ref: { artifact_id: string };
              post_periods: number;
              pre_periods: number;
              point_estimate: number;
              report_ref: string;
            };
          };
          packet_ref: unknown;
        };
      };
      const selectedCapture = JSON.parse(
        readFileSync(
          join(retainedN08CaptureDirectory, "live-selected-candidates.json"),
          "utf8",
        ),
      ) as RetainedN08Candidate;
      const retainedPacketRefs = JSON.parse(
        readFileSync(
          join(
            retainedN08CaptureDirectory,
            "../writer-r2/retained-packet-refs.json",
          ),
          "utf8",
        ),
      ) as { owning_runs: { base: { run_id: string } } };
      expect(retainedPacketRefs.owning_runs.base.run_id).toBeTruthy();
      const packetRef = coreArtifactRefSchema.parse(
        selectedCapture.base.packet_ref,
      );
      const selectedProfile = packetRef.manifest_profile_sha256;
      if (!selectedProfile) {
        throw new Error("retained N08 packet ref omitted its selected profile");
      }
      const selectedPacketRef = {
        ...packetRef,
        manifest_profile_sha256: selectedProfile,
      };
      const fixture = packetHteFixture();
      const retainedRunFixture = {
        ...fixture,
        packet: selectedPacketRef,
        run: {
          ...fixture.run,
          artifacts: [
            {
              kind: "causal_graph",
              payload: {
                adjustment_set: [],
                edges: [
                  {
                    id: "orphan-retained-edge",
                    source: "missing-source",
                    target: "retained-outcome",
                  },
                ],
                nodes: [
                  {
                    id: "retained-outcome",
                    kind: "outcome",
                    label: "Retained outcome",
                  },
                ],
              },
            },
          ],
          root_artifacts: [selectedPacketRef],
          run_id: retainedPacketRefs.owning_runs.base.run_id,
        },
      };
      const causal = selectedCapture.base.exact_live_typed_projection.causal;
      expect(causal.confidence_level).toBe(0.95);
      const { contentFetchSpy } = mountPacketHte(retainedRunFixture, {
        causal,
      });
      const panel = await screen.findByTestId(
        "candidate-causal-report-summary",
      );

      expect(
        within(panel).getByTestId("candidate-point-estimate"),
      ).toHaveTextContent("3.000");
      const intervalCell = within(panel).getByTestId(
        "candidate-confidence-interval",
      );
      expect(intervalCell).toHaveTextContent("95%");
      expect(intervalCell).toHaveTextContent(
        causal.confidence_interval[0].toFixed(4),
      );
      expect(intervalCell).toHaveTextContent(
        causal.confidence_interval[1].toFixed(4),
      );
      expect(
        within(panel).getByTestId("uncertainty-band-mock"),
      ).toHaveAttribute("data-estimate", String(causal.point_estimate));
      expect(
        within(panel).getByTestId("uncertainty-band-mock"),
      ).toHaveAttribute("data-lower", String(causal.confidence_interval[0]));
      expect(
        within(panel).getByTestId("uncertainty-band-mock"),
      ).toHaveAttribute("data-upper", String(causal.confidence_interval[1]));
      expect(
        within(panel).getByTestId("uncertainty-band-mock"),
      ).toHaveAttribute("data-level", "0.95");
      const table = within(panel).getByRole("table");
      expect(table).toHaveTextContent("3.000");
      expect(table).toHaveTextContent("95%");
      const tableHeaders = within(table)
        .getAllByRole("columnheader")
        .map((header) => header.textContent?.trim());
      const tableValues = within(table)
        .getAllByRole("cell")
        .map((cell) => cell.textContent?.trim());
      const tableValueFor = (header: string) => {
        const index = tableHeaders.indexOf(header);
        expect(index).toBeGreaterThanOrEqual(0);
        return tableValues[index];
      };
      expect(tableValueFor("pages.runs.causal.candidateReport.treated")).toBe(
        String(causal.n_treated),
      );
      expect(tableValueFor("pages.runs.causal.candidateReport.controls")).toBe(
        String(causal.n_control),
      );
      expect(
        tableValueFor("pages.runs.causal.candidateReport.prePeriods"),
      ).toBe(String(causal.pre_periods));
      expect(
        tableValueFor("pages.runs.causal.candidateReport.postPeriods"),
      ).toBe(String(causal.post_periods));
      expect(
        within(panel).getByRole("link", {
          name: `${selectedPacketRef.artifact_id}@${selectedPacketRef.manifest_profile_sha256}`,
        }),
      ).toBeVisible();
      expect(screen.getByTestId("causal-edge-identity-warning")).toBeVisible();
      expect(
        screen.queryByRole("button", { name: /orphan-retained-edge/u }),
      ).not.toBeInTheDocument();

      const [request] = contentFetchSpy.mock.calls[0] ?? [];
      if (!request) {
        throw new Error("mounted candidate reader did not issue its GET");
      }
      expect(request.method).toBe("GET");
      const url = new URL(request.url);
      expect(decodeURIComponent(url.pathname)).toBe(
        `/api/v1/artifacts/${selectedPacketRef.artifact_id}/content`,
      );
      expect(url.searchParams.get("manifest_profile_sha256")).toBe(
        selectedPacketRef.manifest_profile_sha256,
      );
      expect(url.searchParams.get("candidate_causal_preview")).toBe("true");

      const createObjectUrlMock = vi
        .spyOn(URL, "createObjectURL")
        .mockReturnValue("blob:retained-n08-causal-report");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
        () => undefined,
      );
      await userEvent
        .setup()
        .click(within(panel).getByRole("button", { name: "common.exportCsv" }));
      const blob = createObjectUrlMock.mock.calls[0]?.[0];
      expect(blob).toBeInstanceOf(Blob);
      const csv = await readBlobText(blob as Blob);
      expect(csv).toContain(selectedPacketRef.artifact_id);
      expect(csv).toContain(selectedPacketRef.manifest_profile_sha256);
      expect(csv).toContain(causal.report_ref);
      expect(csv).toContain(String(causal.point_estimate));
      expect(csv).toContain(causal.method_result_ref.artifact_id);
      expect(csv).toContain(causal.observational_source_ref.artifact_id);
      expect(csv).toContain(
        `reported,confidence_interval,${causal.confidence_interval[0]},${causal.confidence_interval[1]},${causal.confidence_level}`,
      );
      const [headerLine, rowLine] = csv.trim().split(/\r?\n/u);
      if (!headerLine || !rowLine) {
        throw new Error("retained N08 CSV omitted its header or data row");
      }
      const unitStatusColumn = headerLine
        .split(",")
        .indexOf("outcome_unit_status");
      expect(unitStatusColumn).toBeGreaterThanOrEqual(0);
      expect(rowLine.split(",")[unitStatusColumn]).toBe("not_established");
      const csvHeaders = headerLine.split(",");
      const csvValues = rowLine.split(",");
      for (const [field, value] of [
        ["treated", causal.n_treated],
        ["controls", causal.n_control],
        ["pre_periods", causal.pre_periods],
        ["post_periods", causal.post_periods],
      ] as const) {
        const columnIndex = csvHeaders.indexOf(field);
        expect(columnIndex).toBeGreaterThanOrEqual(0);
        expect(csvValues[columnIndex]).toBe(String(value));
      }
    });
  }

  it.each(["packet_run_id", "manifest_profile_sha256"] as const)(
    "withholds packet HTE when the returned %s belongs to a different subject",
    async (field) => {
      const fixture = packetHteFixture();
      const response = structuredClone(fixture.projection);
      if (field === "packet_run_id") {
        response.packet_run_id = "foreign-run";
      } else {
        response.decision_packet_ref.manifest_profile_sha256 =
          "sha256:" + "0".repeat(64);
      }
      const { fetchSpy, queryClient } = mountPacketHte(fixture, { response });

      await waitFor(() => {
        expect(fetchSpy).toHaveBeenCalledTimes(1);
        expect(queryClient.isFetching()).toBe(0);
      });
      expect(
        screen.queryByTestId("run-packet-hte-summary"),
      ).not.toBeInTheDocument();
    },
  );

  it("does not request candidate HTE outside the current reviewer's exact run scope", () => {
    const fixture = packetHteFixture();
    const { fetchSpy, rerender } = mountPacketHte(fixture, {
      canReview: false,
    });
    expect(fetchSpy).not.toHaveBeenCalled();

    useAuthzMock.mockReturnValue(packetHteAuth(fixture, true, "foreign-cell"));
    rerender();
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("run-packet-hte-summary"),
    ).not.toBeInTheDocument();
  });

  it("does not reuse the live source response for a historical valid/transaction scope", async () => {
    const fixture = packetHteFixture();
    const { fetchSpy, rerender } = mountPacketHte(fixture);
    await screen.findByTestId("run-packet-hte-summary");

    rerender({ validAt: "2026-11-01T00:00:00Z", txAt: "2026-11-03T00:00:00Z" });

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByTestId("run-packet-hte-summary"),
    ).not.toBeInTheDocument();
  });

  it("waits for one complete packet profile from the current completed run", () => {
    const fixture = packetHteFixture();
    const { fetchSpy, rerender } = mountPacketHte(fixture, {
      canReview: false,
    });

    useAuthzMock.mockReturnValue(packetHteAuth(fixture, true));
    const withProfile = fixture.packet;
    for (const rootArtifacts of [
      [{ ...withProfile, manifest_profile_sha256: null }],
      [
        withProfile,
        { ...withProfile, manifest_profile_sha256: "sha256:" + "0".repeat(64) },
      ],
    ]) {
      useRunDetailsMock.mockReturnValue({
        isSuccess: true,
        data: { run: { ...fixture.run, root_artifacts: rootArtifacts } },
      });
      rerender();
      expect(fetchSpy).not.toHaveBeenCalled();
    }
  });

  it("withdraws a previously rendered packet result when the current candidate read is refused", async () => {
    const fixture = packetHteFixture();
    const { fetchSpy, queryClient } = mountPacketHte(fixture);
    await screen.findByTestId("run-packet-hte-summary");
    let finishRefetch: (response: Response) => void = () => {
      throw new Error("Refetch was not started");
    };
    fetchSpy.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishRefetch = resolve;
        }),
    );
    const refetch = queryClient.invalidateQueries();

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledTimes(2);
      expect(
        screen.queryByTestId("run-packet-hte-summary"),
      ).not.toBeInTheDocument();
    });

    await act(async () => {
      finishRefetch(
        packetHteHttpResponse(
          { code: "action_permission_denied", detail: "Review denied" },
          403,
        ),
      );
      await refetch;
    });
    await waitFor(() => {
      expect(
        queryClient
          .getQueryCache()
          .getAll()
          .some((query) => query.queryKey.includes("candidate-hte")),
      ).toBe(false);
      expect(
        screen.queryByTestId("run-packet-hte-summary"),
      ).not.toBeInTheDocument();
    });
  });

  it("renders the RunDetails selected-family candidate with its limits", async () => {
    const candidate = conditionalTransportCandidate();
    expect(
      runDetailsSchema.safeParse(runDetailsTransportPayload(candidate)).success,
    ).toBe(true);

    renderCausalTabWithRunDetails("run-conditional-transport", {
      conditional_transport_candidate: candidate,
    });

    const panel = await screen.findByRole("region", {
      name: "conditionalTransport.title",
    });
    expect(panel).toHaveAttribute(
      "data-testid",
      "conditional-transport-candidate-summary",
    );
    expect(panel).toHaveTextContent("conditionalTransport.candidateOnly");
    expect(panel).toHaveTextContent("conditionalTransport.disposition.partial");
    expect(panel).toHaveTextContent(
      "pag.no_selection.finite_member_sensitivity",
    );
    expect(panel).toHaveTextContent("selection:pag-family-1");
    expect(panel).toHaveTextContent("50%");
    expect(panel).toHaveTextContent("4");
    expect(panel).toHaveTextContent("2");
    expect(panel).toHaveTextContent(
      "conditionalTransport.completedValidMemberCount",
    );
  });

  it("omits the candidate summary when RunDetails has no projection", () => {
    renderCausalTabWithRunDetails("run-without-transport-candidate", {});

    expect(
      screen.queryByTestId("conditional-transport-candidate-summary"),
    ).not.toBeInTheDocument();
  });

  it("omits an explicit null candidate projection", () => {
    renderCausalTabWithRunDetails("run-null-transport-candidate", {
      conditional_transport_candidate: null,
    });

    expect(
      screen.queryByTestId("conditional-transport-candidate-summary"),
    ).not.toBeInTheDocument();
  });

  it("renders an unsupported candidate disposition as a limited diagnostic", async () => {
    const candidate = conditionalTransportCandidate({
      candidate_disposition: "unsupported",
      completed_valid_member_count: 0,
      identified_member_fraction: null,
      member_evaluation_count: 0,
      proposal_count: 0,
      reason_code: "pag_profile_unsupported",
    });
    expect(
      runDetailsSchema.safeParse(runDetailsTransportPayload(candidate)).success,
    ).toBe(true);

    renderCausalTabWithRunDetails("run-unsupported-transport", {
      conditional_transport_candidate: candidate,
    });

    const panel = await screen.findByRole("region", {
      name: "conditionalTransport.title",
    });
    expect(panel).toHaveTextContent(
      "conditionalTransport.disposition.unsupported",
    );
    expect(panel).toHaveTextContent("pag_profile_unsupported");
    expect(panel).toHaveTextContent("conditionalTransport.fractionUnavailable");
    expect(panel).toHaveTextContent("conditionalTransport.candidateOnly");
  });

  it.each([
    [
      "completed count exceeds evaluations",
      conditionalTransportCandidate({
        completed_valid_member_count: 3,
        member_evaluation_count: 2,
      }),
    ],
    [
      "fraction exceeds one",
      conditionalTransportCandidate({
        identified_member_fraction: 1.01,
      }),
    ],
    [
      "fraction is below zero",
      conditionalTransportCandidate({
        identified_member_fraction: -0.01,
      }),
    ],
    [
      "profile id is empty",
      conditionalTransportCandidate({
        requested_profile_id: "",
      }),
    ],
    [
      "profile id is too long",
      conditionalTransportCandidate({
        requested_profile_id: "p".repeat(161),
      }),
    ],
    [
      "profile revision is empty",
      conditionalTransportCandidate({
        requested_profile_revision: "",
      }),
    ],
    [
      "profile revision is too long",
      conditionalTransportCandidate({
        requested_profile_revision: "r".repeat(81),
      }),
    ],
    [
      "selection identity is empty",
      conditionalTransportCandidate({
        selection_identity: "",
      }),
    ],
    [
      "selection identity is too long",
      conditionalTransportCandidate({
        selection_identity: "s".repeat(241),
      }),
    ],
    [
      "reason code is not a bounded code",
      conditionalTransportCandidate({
        reason_code: "Free text reason",
      }),
    ],
    [
      "fraction is supplied without a denominator",
      conditionalTransportCandidate({
        completed_valid_member_count: 0,
        identified_member_fraction: 0,
      }),
    ],
    [
      "raw graph detail is added",
      {
        ...conditionalTransportCandidate(),
        graph: { edges: [], nodes: ["private"] },
      },
    ],
  ])("rejects and withholds a malformed projection: %s", (_case, candidate) => {
    expect(
      runDetailsSchema.safeParse(runDetailsTransportPayload(candidate)).success,
    ).toBe(false);
    expect(
      parseRunConditionalTransportCandidateProjection(candidate),
    ).toBeNull();

    renderCausalTabWithRunDetails("run-invalid-transport", {
      conditional_transport_candidate: candidate,
    });

    expect(
      screen.queryByTestId("conditional-transport-candidate-summary"),
    ).not.toBeInTheDocument();
  });

  it("separates delimiter-colliding scopes before paint and before persistence", async () => {
    const collidingScopeA = { tenantId: "a:b", userId: "c" };
    const collidingScopeB = { tenantId: "a", userId: "b:c" };
    const persistence = createCausalDraftPersistence({
      clock: () => new Date(),
      storage: () => window.localStorage,
    });
    expect(
      persistence.write(collidingScopeA, "same-run", graph("A private node")),
    ).toBe(true);
    const aKey = persistence.key(collidingScopeA, "same-run")!;
    const bKey = persistence.key(collidingScopeB, "same-run")!;
    expect(bKey).not.toBe(aKey);
    expect(window.localStorage.getItem(bKey)).toBeNull();
    useAuthzMock.mockReturnValue(readyAuthz(collidingScopeA));
    const causalRoute = () => (
      <MemoryRouter initialEntries={["/runs/same-run/causal"]}>
        <Routes>
          <Route path="/runs/:runId/causal" element={<CausalTab />} />
        </Routes>
      </MemoryRouter>
    );
    const view = render(causalRoute());
    expect(await screen.findByTestId("causal-draft-nodes")).toHaveTextContent(
      "A private node",
    );

    fireEvent.change(screen.getByLabelText("phase32.causal.nodeLabel"), {
      target: { value: "A dirty node" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "phase32.causal.addNode" }),
    );
    await waitFor(() =>
      expect(window.localStorage.getItem(aKey)).toContain("A dirty node"),
    );

    causalCanvasRenderMock.mockClear();
    useAuthzMock.mockReturnValue(readyAuthz(collidingScopeB));
    view.rerender(causalRoute());

    expect(
      causalCanvasRenderMock.mock.calls.some(([nodes]) =>
        JSON.stringify(nodes).includes("A dirty node"),
      ),
    ).toBe(false);
    expect(screen.getByTestId("causal-draft-nodes")).not.toHaveTextContent(
      "A dirty node",
    );
    expect(window.localStorage.getItem(bKey) ?? "").not.toContain(
      "A dirty node",
    );
  });

  it("hides an old binding immediately and never writes its graph under the next one", async () => {
    const persistence = createCausalDraftPersistence({
      clock: () => new Date(),
      storage: () => window.localStorage,
    });
    expect(persistence.write(SCOPE_A, "run-a", graph("A private node"))).toBe(
      true,
    );
    expect(persistence.write(SCOPE_B, "run-b", graph("B private node"))).toBe(
      true,
    );
    const bKey = persistence.key(SCOPE_B, "run-b")!;
    useAuthzMock.mockReturnValue(readyAuthz(SCOPE_A));
    const router = createMemoryRouter(
      [{ path: "/runs/:runId/causal", element: <CausalTab /> }],
      { initialEntries: ["/runs/run-a/causal"] },
    );

    render(<RouterProvider router={router} />);
    expect(await screen.findByTestId("causal-draft-nodes")).toHaveTextContent(
      "A private node",
    );

    useAuthzMock.mockReturnValue(readyAuthz(SCOPE_B));
    await act(async () => {
      await router.navigate("/runs/run-b/causal");
    });

    const nodes = screen.getByTestId("causal-draft-nodes");
    expect(nodes).not.toHaveTextContent("A private node");
    await waitFor(() => expect(nodes).toHaveTextContent("B private node"));
    expect(window.localStorage.getItem(bKey)).not.toContain("A private node");

    useAuthzMock.mockReturnValue({ status: "loading", user: undefined });
    await act(async () => {
      await router.navigate("/runs/run-a/causal");
    });
    expect(screen.getByTestId("causal-draft-nodes")).not.toHaveTextContent(
      "A private node",
    );
  });
});
