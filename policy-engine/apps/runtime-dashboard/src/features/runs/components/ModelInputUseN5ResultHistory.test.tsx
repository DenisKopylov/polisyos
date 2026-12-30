import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactElement } from "react";

import actualModelInputUseCurrentC from "@/api/__fixtures__/model-input-use-current-c.json";
import actualModelInputUseRetainedB from "@/api/__fixtures__/model-input-use-retained-b.json";
import { useRunModelInputUseN5Result } from "@/api/hooks/useRunModelInputUseN5Result";
import {
  runModelInputUseN5SuccessorResponseSchema,
  type RunModelInputInitialObservation,
  type RunModelInputInitialObservationsProjection,
  type RunModelInputUseActionsProjection,
} from "@/api/validators";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import {
  EpochSemanticsProvider,
  type EpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";
import {
  ModelInputInitialObservationHistory,
  ModelInputUseN5ResultHistory,
} from "./ModelInputUseN5ResultHistory";

const apiState = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  pages: new Map<string, unknown>(),
  results: new Map<string, unknown>(),
}));

const unrelatedCurrentEpoch: EpochSemantics = {
  asOf: "2026-11-14T08:48:08.820936Z",
  asOfReason: null,
  currentEpochRef: `sha256:${"c".repeat(64)}`,
  epochRefs: [`sha256:${"c".repeat(64)}`],
  kind: "admitted",
  projectionSemanticHash: `sha256:${"d".repeat(64)}`,
  revalidationRequired: false,
  status: "current",
  validityStatus: "active",
};

vi.mock("@/api/client", () => ({
  runtimeApiClient: {
    GET: (...args: unknown[]) => apiState.get(...args),
    POST: (...args: unknown[]) => apiState.post(...args),
  },
}));

function renderInRunOverview(
  view: ReactElement,
  runId = "control-run-owner-id",
) {
  return renderWithProviders(
    <WorkspaceBoundary workspaceKey="runsDecisions">{view}</WorkspaceBoundary>,
    { initialEntries: [`/runs/${encodeURIComponent(runId)}/overview`] },
  );
}

function actionInventory(count = 128): RunModelInputUseActionsProjection {
  return {
    run_id: "control-run-owner-id",
    source_job_id: "source-job-owner-id",
    scope: "discovery_only",
    actions: Array.from({ length: count }, (_, index) => ({
      action_job_id: `action-job-${String(index).padStart(3, "0")}`,
      job_state: "completed" as const,
    })),
    inventory_status: "complete",
    inventory_truncated: false,
    limitation_codes: [],
  };
}

function runPageResponse(
  runId: string,
  inventory:
    | RunModelInputUseActionsProjection
    | RunModelInputInitialObservationsProjection,
) {
  return {
    meta: {
      generated_at: "2026-12-15T12:00:00Z",
      request_id: "req-model-input-page",
      source_kinds: ["core_run" as const],
    },
    temporal_scope: null,
    run: {
      run_id: runId,
      source_kind: "core_run" as const,
      status: "completed",
      tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
      cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
      ...("actions" in inventory
        ? { model_input_use_actions: inventory }
        : { model_input_initial_observations: inventory }),
    },
  };
}

function pageKey(kind: "actions" | "observations", cursor: string | null) {
  return `${kind}:${cursor ?? "first"}`;
}

function installActionPage(
  inventory: RunModelInputUseActionsProjection,
  runId = inventory.run_id,
  cursor: string | null = null,
) {
  apiState.pages.set(
    pageKey("actions", cursor),
    runPageResponse(runId, inventory),
  );
}

function installObservationPage(
  inventory: RunModelInputInitialObservationsProjection,
  runId = inventory.core_run_id,
  cursor: string | null = null,
) {
  apiState.pages.set(
    pageKey("observations", cursor),
    runPageResponse(runId, inventory),
  );
}

function initialObservation(): RunModelInputInitialObservation {
  const ref = (kind: string, marker: string) => ({
    artifact_id: `sha256:${marker.repeat(64)}`,
    kind,
    media_type: "application/json" as const,
    manifest_profile_sha256: `sha256:${marker.repeat(64)}`,
  });
  return {
    subject_kind: "initial_observation",
    observation_origin: "ordinary_completion",
    execution_job_id: "initial-source-job",
    actual_run_id: "actual-source-run",
    source_run_id: "retained-source-run",
    frontier_ref: "private-frontier-locator-must-not-render",
    frontier_revision: 1,
    basis_ref: ref("runtime_quality.acquisition_evaluation_basis", "a"),
    decision_ref: ref("runtime_quality.acquisition_evaluation_decision", "b"),
    candidate_content_hash: `sha256:${"c".repeat(64)}`,
    observation_content_hash: `sha256:${"d".repeat(64)}`,
    input_ref: ref("runtime.quality.generic_cycle_simulation_n5_input", "e"),
    execution_ref: ref(
      "runtime.quality.generic_cycle_simulation_n5_execution",
      "f",
    ),
    result_ref: ref("polisyos.runtime.joint_simulation_result", "1"),
    current_method_input_bindings_ref: ref("foundry.input_bindings", "2"),
    model_input_obligation_set_ref: ref(
      "runtime.quality.model_input_obligation_set",
      "3",
    ),
    context_job_ref: ref("runtime.quality.cycle_substrate_context_job", "4"),
    n4_source_ref: ref("runtime.generation_source_handoff", "5"),
    profile_ref: ref("runtime.quality.generic_cycle_simulation_profile", "6"),
    authority_purpose: "candidate_evaluation_retention_only",
    recorded_predicate_provenance: "recomputed",
    historical_replay_status: "reconciled",
    currentness_status: "not_established",
    observed_admission: false,
    publication_authority: false,
    limitations: ["historical_source_currentness_not_established"],
    closure_residuals: ["independent replay remains unresolved"],
  };
}

function ForeignActionQueryProbe() {
  const query = useRunModelInputUseN5Result(
    actionInventory(1),
    "foreign-action-job",
  );
  return <p>{query.isFetching ? "fetching" : "idle"}</p>;
}

function actualV2Projection(value: unknown) {
  const projection =
    runModelInputUseN5SuccessorResponseSchema.parse(value).result;
  if (
    projection.schema_version !==
    "policyos.runtime.run_model_input_use_n5_successor_projection.v2"
  ) {
    throw new Error("Expected a captured V2 model-input use projection");
  }
  return projection;
}

function capturedActionInventory() {
  const currentResponse = runModelInputUseN5SuccessorResponseSchema.parse(
    actualModelInputUseCurrentC,
  );
  const retainedResponse = runModelInputUseN5SuccessorResponseSchema.parse(
    actualModelInputUseRetainedB,
  );
  const current = actualV2Projection(actualModelInputUseCurrentC);
  const retained = actualV2Projection(actualModelInputUseRetainedB);
  const responsesByActionId = new Map([
    [current.action_job_id, currentResponse],
    [retained.action_job_id, retainedResponse],
  ]);
  const actions = [current, retained]
    .map((result) => ({
      action_job_id: result.action_job_id,
      job_state:
        result.action_status === "not_established"
          ? ("completed" as const)
          : result.action_status,
    }))
    .sort((left, right) =>
      left.action_job_id < right.action_job_id
        ? -1
        : left.action_job_id > right.action_job_id
          ? 1
          : 0,
    );

  return {
    current,
    retained,
    responsesByActionId,
    inventory: {
      run_id: current.run_id,
      source_job_id: "source-job-from-run-details",
      scope: "discovery_only" as const,
      actions,
      inventory_status: "complete" as const,
      inventory_truncated: false,
      limitation_codes: [],
    } satisfies RunModelInputUseActionsProjection,
  };
}

function buttonForAction(actionJobId: string) {
  const button = screen
    .getAllByTestId("model-input-use-action-selector")
    .find((item) => item.getAttribute("data-action-job-id") === actionJobId);
  if (!button) {
    throw new Error(`Missing discovered action selector ${actionJobId}`);
  }
  return button;
}

describe("ModelInputUseN5ResultHistory", () => {
  beforeEach(() => {
    apiState.get.mockReset();
    apiState.post.mockReset();
    apiState.pages.clear();
    apiState.results.clear();
    apiState.get.mockImplementation(async (...args: unknown[]) => {
      const [path, options] = args as [
        string,
        {
          params?: {
            path?: { job_id?: string };
            query?: Record<string, unknown>;
          };
        },
      ];
      if (path === "/api/v1/runs/{run_id}") {
        const query = options.params?.query ?? {};
        const kind =
          "model_input_actions_cursor" in query ? "actions" : "observations";
        const cursor = (query[
          kind === "actions"
            ? "model_input_actions_cursor"
            : "model_input_observations_cursor"
        ] ?? null) as string | null;
        const data = apiState.pages.get(pageKey(kind, cursor));
        return data
          ? {
              data,
              error: undefined,
              response: new Response(null, { status: 200 }),
            }
          : {
              data: undefined,
              error: {},
              response: new Response(null, { status: 409 }),
            };
      }
      if (path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result") {
        const jobId = options.params?.path?.job_id;
        const result = jobId ? apiState.results.get(jobId) : undefined;
        if (
          result &&
          typeof result === "object" &&
          "status" in result &&
          typeof result.status === "number"
        ) {
          return {
            data: undefined,
            error: {},
            response: new Response(null, { status: result.status }),
          };
        }
        return result
          ? {
              data: result,
              error: undefined,
              response: new Response(null, { status: 200 }),
            }
          : {
              data: undefined,
              error: {},
              response: new Response(null, { status: 404 }),
            };
      }
      return {
        data: undefined,
        error: {},
        response: new Response(null, { status: 403 }),
      };
    });
  });

  it.each([404, 403])(
    "keeps a 128-row history readable and only reads the selected result when it returns HTTP %s",
    async (status) => {
      installActionPage(actionInventory());
      apiState.results.set("action-job-000", { status });
      renderInRunOverview(
        <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
      );

      await screen.findByTestId("model-input-use-action-list");
      expect(
        screen.getAllByTestId("model-input-use-action-selector"),
      ).toHaveLength(128);
      expect(
        apiState.get.mock.calls.filter(
          ([path]) =>
            path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
        ),
      ).toHaveLength(0);

      const row = screen.getByRole("button", { name: /action-job-000/i });
      fireEvent.click(row);
      expect(
        await screen.findByTestId("model-input-use-result-unavailable"),
      ).toBeInTheDocument();
      expect(row).toHaveAttribute("aria-expanded", "true");
      expect(row).toHaveTextContent("completed");
      expect(screen.queryByTestId("model-input-use-result-row")).toBeNull();
      expect(screen.queryByTestId("model-input-use-result-body")).toBeNull();

      fireEvent.click(row);
      expect(row).toHaveAttribute("aria-expanded", "false");
      expect(
        screen.queryByTestId("model-input-use-selected-action"),
      ).toBeNull();
      const resultCalls = apiState.get.mock.calls.filter(
        ([path]) =>
          path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
      );
      expect(resultCalls).toHaveLength(1);
      expect(resultCalls[0]?.[1]).toMatchObject({
        cache: "no-store",
        params: {
          path: { run_id: "control-run-owner-id", job_id: "action-job-000" },
        },
        signal: expect.any(AbortSignal),
      });
      expect(apiState.post).not.toHaveBeenCalled();
    },
  );

  it("does not query a job ID outside the discovered action list", async () => {
    renderInRunOverview(<ForeignActionQueryProbe />);

    expect(await screen.findByText("idle")).toBeInTheDocument();
    expect(apiState.get).not.toHaveBeenCalled();
  });

  it("renders actual selected C and superseded retained B projections from per-action GETs", async () => {
    const { current, retained, responsesByActionId, inventory } =
      capturedActionInventory();
    installActionPage(inventory);
    for (const [jobId, data] of responsesByActionId) {
      apiState.results.set(jobId, data);
    }

    const authRequested = vi.fn();
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    renderInRunOverview(
      <EpochSemanticsProvider value={unrelatedCurrentEpoch}>
        <ModelInputUseN5ResultHistory runId={inventory.run_id} />
      </EpochSemanticsProvider>,
      inventory.run_id,
    );
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(
        screen.queryByTestId("model-input-use-history"),
      ).not.toBeInTheDocument();
      expect(apiState.get).not.toHaveBeenCalled();
      expect(apiState.post).not.toHaveBeenCalled();
    } finally {
      finishAuthRead();
    }
    await screen.findByTestId("model-input-use-action-list");
    expect(
      apiState.get.mock.calls.filter(
        ([path]) =>
          path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
      ),
    ).toHaveLength(0);

    fireEvent.click(buttonForAction(current.action_job_id));
    const currentRow = await screen.findByTestId("model-input-use-result-row");
    expect(currentRow).toHaveAttribute("data-frontier-selection", "selected");
    expect(
      within(currentRow).getByTestId("model-input-use-frontier-selection"),
    ).toHaveTextContent("selection: selected");
    expect(
      within(currentRow).getByTestId("model-input-use-evaluation-provenance"),
    ).toHaveTextContent("new_execution");
    expect(
      within(currentRow).getByTestId("model-input-use-currentness"),
    ).toHaveTextContent("not established");
    expect(
      within(currentRow).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent(/not established/i);
    expect(
      within(currentRow).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
    expect(
      within(currentRow).getByTestId("time-semantics-as-of"),
    ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
    expect(
      within(currentRow).getByTestId("time-semantics-valid-at"),
    ).toHaveTextContent(/unknown/i);
    expect(
      within(currentRow).getByTestId("time-semantics-tx-at"),
    ).toHaveTextContent(/unknown/i);
    expect(
      within(currentRow).getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent(/unknown/i);
    expect(
      within(currentRow).getByTestId("model-input-use-scope"),
    ).toHaveTextContent(
      "Simulation evidence from a candidate run only (N5). It does not establish admission or publication authority.",
    );
    expect(
      within(currentRow).getByTestId("model-input-use-units-not-supplied"),
    ).toHaveTextContent("Output units are not supplied by this result.");
    expect(
      within(currentRow).getByTestId("model-input-use-limitations"),
    ).toHaveTextContent("source_currentness_not_established");
    const currentResultCalls = apiState.get.mock.calls.filter(
      ([path]) =>
        path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
    );
    expect(currentResultCalls).toHaveLength(1);
    expect(currentResultCalls[0]?.[1]).toMatchObject({
      params: {
        path: { run_id: current.run_id, job_id: current.action_job_id },
      },
    });

    expect(
      within(currentRow).getByTestId("model-input-use-references-withheld"),
    ).toBeInTheDocument();
    expect(within(currentRow).queryByText(/sha256:/)).not.toBeInTheDocument();
    fireEvent.click(
      within(currentRow).getByText("Saved candidate simulation result (N5)"),
    );
    const currentBody = await within(currentRow).findByTestId(
      "model-input-use-result-body",
    );
    expect(currentBody).toHaveTextContent("government.balance");
    expect(currentBody).toHaveTextContent("602.5");
    expect(currentBody).toHaveTextContent("565");
    expect(currentBody).not.toHaveTextContent(/\bUSD\b/);

    fireEvent.click(buttonForAction(retained.action_job_id));
    await waitFor(() => {
      expect(screen.getByTestId("model-input-use-result-row")).toHaveAttribute(
        "data-frontier-selection",
        "superseded",
      );
    });
    const retainedRow = screen.getByTestId("model-input-use-result-row");
    expect(
      within(retainedRow).getByTestId("model-input-use-evaluation-provenance"),
    ).toHaveTextContent("retained_prior");
    expect(
      within(retainedRow).getByTestId("model-input-use-frontier-selection"),
    ).toHaveTextContent("selection: superseded");
    expect(
      within(retainedRow).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent(/not established/i);
    expect(
      within(retainedRow).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
    expect(
      within(retainedRow).getByTestId("time-semantics-as-of"),
    ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
    expect(
      within(retainedRow).getByTestId("model-input-use-references-withheld"),
    ).toBeInTheDocument();
    expect(within(retainedRow).queryByText(/sha256:/)).not.toBeInTheDocument();
    fireEvent.click(
      within(retainedRow).getByText("Saved candidate simulation result (N5)"),
    );
    const retainedBody = await within(retainedRow).findByTestId(
      "model-input-use-result-body",
    );
    expect(retainedBody).toHaveTextContent("government.balance");
    expect(retainedBody).toHaveTextContent("640");
    expect(retainedBody).toHaveTextContent("602.5");
    expect(retainedBody).toHaveTextContent('"valid_time_role": "valid_time"');
    expect(retainedBody).toHaveTextContent(
      '"transaction_time_role": "transaction_time"',
    );
    expect(retainedBody).not.toHaveTextContent(/\bUSD\b/);
    expect(
      apiState.get.mock.calls.filter(
        ([path]) =>
          path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
      ),
    ).toHaveLength(2);
    expect(apiState.post).not.toHaveBeenCalled();
  });

  it("aborts the prior request when the opened action changes", async () => {
    const signals: AbortSignal[] = [];
    const inventory = actionInventory(2);
    apiState.get.mockImplementation(
      (
        path: string,
        options: {
          signal: AbortSignal;
          params?: { path?: { run_id?: string } };
        },
      ) => {
        if (path === "/api/v1/runs/{run_id}") {
          return {
            data: runPageResponse(inventory.run_id, inventory),
            error: undefined,
            response: new Response(null, { status: 200 }),
          };
        }
        signals.push(options.signal);
        return new Promise((_resolve, reject) => {
          options.signal.addEventListener(
            "abort",
            () => reject(new DOMException("Request aborted", "AbortError")),
            { once: true },
          );
        });
      },
    );

    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId={inventory.run_id} />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /action-job-000/i }),
    );
    await waitFor(() => expect(signals).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: /action-job-001/i }));

    await waitFor(() => expect(signals).toHaveLength(2));
    await waitFor(() => expect(signals[0]?.aborted).toBe(true));
  });

  it("shows bounded inventory limits without inventing an action result", async () => {
    const inventory: RunModelInputUseActionsProjection = {
      ...actionInventory(0),
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "actions-next",
        count: 128,
        total: 129,
      },
    };
    installActionPage(inventory);
    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
    );

    expect(
      await screen.findByTestId("model-input-use-inventory-limited"),
    ).toHaveTextContent("action_inventory_truncated");
    expect(
      screen.getByTestId("model-input-use-history-empty"),
    ).toHaveTextContent(
      "No action result is available from this limited discovery.",
    );
    expect(screen.queryByTestId("model-input-use-result-row")).toBeNull();
    expect(
      screen.getByText(/does not establish which result is selected/i),
    ).toBeInTheDocument();
    expect(screen.getByTestId("model-input-use-next-page")).toBeInTheDocument();
  });

  it("shows actual last-page action entries and limitations after an empty first page", async () => {
    const firstPage: RunModelInputUseActionsProjection = {
      ...actionInventory(0),
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "actions-next",
        count: 128,
        total: 129,
      },
    };
    const lastPage: RunModelInputUseActionsProjection = {
      ...actionInventory(1),
      actions: [{ action_job_id: "action-job-last", job_state: "completed" }],
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: "actions-next",
        next_cursor: null,
        count: 1,
        total: 129,
      },
    };
    installActionPage(firstPage);
    installActionPage(lastPage, "control-run-owner-id", "actions-next");

    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
    );

    expect(
      await screen.findByTestId("model-input-use-history-empty"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("model-input-use-next-page")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-use-next-page"));

    expect(
      await screen.findByRole("button", { name: /action-job-last/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("model-input-use-inventory-limited"),
    ).toHaveTextContent("action_inventory_truncated");
    expect(
      screen.getByTestId("model-input-use-page-scope-scanned"),
    ).toHaveTextContent("1");
    expect(
      screen.getByTestId("model-input-use-page-scope-total"),
    ).toHaveTextContent("129");
    const pageRequests = apiState.get.mock.calls.filter(
      ([path]) => path === "/api/v1/runs/{run_id}",
    );
    expect(pageRequests).toHaveLength(2);
    expect(pageRequests[0]?.[1]).toMatchObject({
      params: {
        query: {
          model_input_actions_cursor: null,
          model_input_page_size: 128,
        },
      },
    });
    expect(pageRequests[1]?.[1]).toMatchObject({
      params: {
        query: {
          model_input_actions_cursor: "actions-next",
          model_input_page_size: 128,
        },
      },
    });
  });

  it("shows a revalidating status while hiding a stale inventory page", async () => {
    const firstPage: RunModelInputUseActionsProjection = {
      ...actionInventory(1),
      actions: [{ action_job_id: "action-job-stale", job_state: "completed" }],
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "actions-next",
        count: 128,
        total: 129,
      },
    };
    const refreshedPage: RunModelInputUseActionsProjection = {
      ...firstPage,
      actions: [
        { action_job_id: "action-job-refreshed", job_state: "completed" },
      ],
    };
    installActionPage(firstPage);
    const defaultGet = apiState.get.getMockImplementation();
    let detailReads = 0;
    let markRefreshStarted!: () => void;
    const refreshStarted = new Promise<void>((resolve) => {
      markRefreshStarted = resolve;
    });
    let finishRefresh!: () => void;
    const refreshGate = new Promise<void>((resolve) => {
      finishRefresh = resolve;
    });
    apiState.get.mockImplementation(async (...args: unknown[]) => {
      const [path] = args as [string];
      if (path === "/api/v1/runs/{run_id}") {
        detailReads += 1;
        if (detailReads === 2) {
          markRefreshStarted();
          await refreshGate;
          return {
            data: runPageResponse("control-run-owner-id", refreshedPage),
            error: undefined,
            response: new Response(null, { status: 200 }),
          };
        }
        return {
          data: runPageResponse("control-run-owner-id", firstPage),
          error: undefined,
          response: new Response(null, { status: 200 }),
        };
      }
      return defaultGet?.(...args);
    });

    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
    );
    expect(
      await screen.findByRole("button", { name: /action-job-stale/i }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-use-restart-page"));
    await refreshStarted;

    expect(
      screen.getByTestId("model-input-use-page-loading"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/action-job-stale/i)).not.toBeInTheDocument();

    finishRefresh();
    expect(
      await screen.findByRole("button", { name: /action-job-refreshed/i }),
    ).toBeInTheDocument();
  });

  it("shows a result-loading status while hiding cached result data during revalidation", async () => {
    const { current, responsesByActionId, inventory } =
      capturedActionInventory();
    const currentOnlyInventory: RunModelInputUseActionsProjection = {
      ...inventory,
      actions: [
        { action_job_id: current.action_job_id, job_state: "completed" },
      ],
    };
    installActionPage(currentOnlyInventory);
    apiState.results.set(
      current.action_job_id,
      responsesByActionId.get(current.action_job_id),
    );
    const defaultGet = apiState.get.getMockImplementation();
    let resultReads = 0;
    let markRefreshStarted!: () => void;
    const refreshStarted = new Promise<void>((resolve) => {
      markRefreshStarted = resolve;
    });
    let finishRefresh!: () => void;
    const refreshGate = new Promise<void>((resolve) => {
      finishRefresh = resolve;
    });
    apiState.get.mockImplementation(async (...args: unknown[]) => {
      const [path, options] = args as [
        string,
        { params?: { path?: { job_id?: string } } },
      ];
      if (path === "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result") {
        if (options.params?.path?.job_id === current.action_job_id) {
          resultReads += 1;
        }
        if (resultReads === 2) {
          markRefreshStarted();
          await refreshGate;
          return {
            data: responsesByActionId.get(current.action_job_id),
            error: undefined,
            response: new Response(null, { status: 200 }),
          };
        }
      }
      return defaultGet?.(...args);
    });

    const { queryClient } = renderInRunOverview(
      <ModelInputUseN5ResultHistory runId={inventory.run_id} />,
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: new RegExp(current.action_job_id, "i"),
      }),
    );
    expect(
      await screen.findByTestId("model-input-use-result-row"),
    ).toBeVisible();
    expect(resultReads).toBe(1);

    let refresh!: Promise<void>;
    await act(async () => {
      refresh = queryClient.refetchQueries({
        predicate: (query) =>
          query.queryKey.includes("model-input-use-n5-result"),
      });
      await refreshStarted;
    });
    expect(
      await screen.findByTestId("model-input-use-result-loading"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("model-input-use-result-unavailable"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("model-input-use-result-row")).toBeNull();

    finishRefresh();
    await act(async () => {
      await refresh;
    });
    expect(
      await screen.findByTestId("model-input-use-result-row"),
    ).toBeVisible();
  });

  it("shows late initial observations as candidate-only without exposing locators", async () => {
    const firstPage: RunModelInputInitialObservationsProjection = {
      scope: "exact_source_job",
      source_job_id: "initial-source-job",
      core_run_id: "control-run-owner-id",
      actual_run_id: "actual-source-run",
      observations: [],
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["initial_observation_frontier_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "observations-next",
        count: 128,
        total: 129,
      },
    };
    const lastPage: RunModelInputInitialObservationsProjection = {
      ...firstPage,
      observations: [initialObservation()],
      page: {
        limit: 128,
        cursor: "observations-next",
        next_cursor: null,
        count: 1,
        total: 129,
      },
    };
    installObservationPage(firstPage);
    installObservationPage(
      lastPage,
      "control-run-owner-id",
      "observations-next",
    );

    renderInRunOverview(
      <EpochSemanticsProvider value={unrelatedCurrentEpoch}>
        <ModelInputInitialObservationHistory runId="control-run-owner-id" />
      </EpochSemanticsProvider>,
    );
    expect(
      await screen.findByTestId("model-input-observations-empty"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-observations-next-page"));

    const row = await screen.findByTestId(
      "model-input-initial-observation-row",
    );
    expect(row).toHaveTextContent("retained-source-run");
    expect(row).toHaveTextContent("reconciled");
    expect(row).toHaveTextContent(/observed admission: false/i);
    expect(row).toHaveTextContent(/publication authority: false/i);
    expect(row).toHaveTextContent("independent replay remains unresolved");
    const timeSemantics = screen.getByTestId("time-semantics");
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(
      within(timeSemantics).getByTestId("time-semantics-as-of"),
    ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
    expect(
      within(timeSemantics).getByTestId("time-semantics-payload-as-of"),
    ).toHaveAttribute("data-raw-value", "");
    expect(row).not.toHaveTextContent(
      "private-frontier-locator-must-not-render",
    );
    expect(row).not.toHaveTextContent(/sha256:/);
    expect(row).not.toHaveTextContent("artifact_id");
    expect(
      screen.getByTestId("model-input-observations-inventory-limited"),
    ).toHaveTextContent("initial_observation_frontier_inventory_truncated");
    const pageRequests = apiState.get.mock.calls.filter(
      ([path]) => path === "/api/v1/runs/{run_id}",
    );
    expect(pageRequests).toHaveLength(2);
    expect(pageRequests[0]?.[1]).toMatchObject({
      params: {
        query: {
          model_input_observations_cursor: null,
          model_input_page_size: 128,
        },
      },
    });
    expect(pageRequests[1]?.[1]).toMatchObject({
      params: {
        query: {
          model_input_observations_cursor: "observations-next",
          model_input_page_size: 128,
        },
      },
    });
  });

  it("clears an expired page and restarts at a fresh first page", async () => {
    const firstPage: RunModelInputUseActionsProjection = {
      ...actionInventory(1),
      actions: [{ action_job_id: "action-job-old", job_state: "completed" }],
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "expired-cursor",
        count: 128,
        total: 129,
      },
    };
    const freshFirstPage: RunModelInputUseActionsProjection = {
      ...firstPage,
      actions: [{ action_job_id: "action-job-fresh", job_state: "completed" }],
    };
    const detailReads: unknown[] = [];
    const defaultGet = apiState.get.getMockImplementation();
    apiState.get.mockImplementation(async (...args: unknown[]) => {
      const [path, options] = args as [
        string,
        { params?: { query?: Record<string, unknown> } },
      ];
      if (path === "/api/v1/runs/{run_id}") {
        const cursor =
          options.params?.query?.model_input_actions_cursor ?? null;
        detailReads.push(cursor);
        if (cursor === "expired-cursor") {
          return {
            data: undefined,
            error: {},
            response: new Response(null, { status: 409 }),
          };
        }
        if (cursor === null) {
          const inventory =
            detailReads.filter((value) => value === null).length === 1
              ? firstPage
              : freshFirstPage;
          return {
            data: runPageResponse("control-run-owner-id", inventory),
            error: undefined,
            response: new Response(null, { status: 200 }),
          };
        }
      }
      return defaultGet?.(...args);
    });

    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
    );
    expect(
      await screen.findByRole("button", { name: /action-job-old/i }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-use-next-page"));
    expect(
      await screen.findByTestId("model-input-use-page-unavailable"),
    ).toBeVisible();
    expect(screen.queryByText(/action-job-old/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-use-restart-page"));
    expect(
      await screen.findByRole("button", { name: /action-job-fresh/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/action-job-old/i)).not.toBeInTheDocument();
    expect(detailReads).toEqual([null, "expired-cursor", null]);
  });

  it("refuses a continuation whose exact source job changes between pages", async () => {
    const firstPage: RunModelInputUseActionsProjection = {
      ...actionInventory(1),
      actions: [{ action_job_id: "action-job-owner", job_state: "completed" }],
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
      page: {
        limit: 128,
        cursor: null,
        next_cursor: "actions-next",
        count: 128,
        total: 129,
      },
    };
    const changedSourcePage: RunModelInputUseActionsProjection = {
      ...firstPage,
      source_job_id: "different-source-job",
      actions: [
        { action_job_id: "action-job-foreign", job_state: "completed" },
      ],
      page: {
        limit: 128,
        cursor: "actions-next",
        next_cursor: null,
        count: 1,
        total: 129,
      },
    };
    installActionPage(firstPage);
    installActionPage(
      changedSourcePage,
      "control-run-owner-id",
      "actions-next",
    );

    renderInRunOverview(
      <ModelInputUseN5ResultHistory runId="control-run-owner-id" />,
    );
    expect(
      await screen.findByRole("button", { name: /action-job-owner/i }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("model-input-use-next-page"));
    expect(
      await screen.findByTestId("model-input-use-page-unavailable"),
    ).toBeVisible();
    expect(
      screen.queryByText(/action-job-owner|action-job-foreign/i),
    ).not.toBeInTheDocument();
  });
});
