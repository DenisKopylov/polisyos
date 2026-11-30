import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { Dispatch, SetStateAction } from "react";
import {
  createMemoryRouter,
  MemoryRouter,
  Route,
  RouterProvider,
  Routes,
} from "react-router-dom";

import type { GraphInteractionState } from "@/features/causal";

const { causalCanvasRenderMock, useAuthzMock, useRunDetailsMock } = vi.hoisted(
  () => ({
    causalCanvasRenderMock: vi.fn(),
    useAuthzMock: vi.fn(),
    useRunDetailsMock: vi.fn(),
  }),
);

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();

  return {
    ...actual,
    useAuthz: () => useAuthzMock(),
  };
});

vi.mock("@/shared/i18n/LocaleProvider", () => ({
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
    AdjustmentSetHighlight: () => null,
    CausalGraphCanvas: ({
      edges,
      interaction,
      nodes,
      onEdgeSelect,
      onInteractionChange,
      onNodeSelect,
    }: {
      edges: Array<Record<string, unknown>>;
      interaction: GraphInteractionState;
      nodes: Array<Record<string, unknown>>;
      onEdgeSelect?: (id: string | null) => void;
      onInteractionChange?: Dispatch<SetStateAction<GraphInteractionState>>;
      onNodeSelect?: (id: string | null) => void;
    }) => {
      causalCanvasRenderMock(nodes);
      return (
        <>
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
                  interaction.selectedNodeId === String(node.id)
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
              aria-pressed={interaction.selectedEdgeId === String(edge.id)}
              data-causal-edge-control={String(edge.id)}
              onClick={() => {
                const next =
                  interaction.selectedEdgeId === String(edge.id)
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
    PathAnalysisPanel: ({
      paths,
    }: {
      paths: Array<Record<string, unknown>>;
    }) => (
      <output data-testid="causal-draft-paths">{JSON.stringify(paths)}</output>
    ),
    TransportOverlay: () => null,
  };
});

import { createCausalDraftIdentificationDisplay } from "@/features/causal";
import {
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
  beforeEach(() => {
    causalCanvasRenderMock.mockClear();
    window.localStorage.clear();
    useAuthzMock.mockReset();
    useAuthzMock.mockReturnValue(readyAuthz());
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
                ],
                nodes: [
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
    expect(paths.map((path) => path.type)).not.toContain("backdoor");
    expect(paths.map((path) => path.type)).not.toContain("frontdoor");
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
