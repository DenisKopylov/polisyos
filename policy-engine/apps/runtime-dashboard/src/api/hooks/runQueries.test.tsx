import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterAll, afterEach, describe, expect, it, vi } from "vitest";

import { runAgentsQueryOptions, useRunAgents } from "@/api/hooks/useRunAgents";
import {
  runDetailsQueryOptions,
  useRunModelInputInventoryPage,
  useRunDetails,
} from "@/api/hooks/useRunDetails";
import { runErrorsQueryOptions, useRunErrors } from "@/api/hooks/useRunErrors";
import {
  runEvidenceContextQueryOptions,
  useRunEvidenceContext,
} from "@/api/hooks/useRunEvidenceContext";
import { runNodesQueryOptions, useRunNodes } from "@/api/hooks/useRunNodes";
import { runsQueryOptions, useRuns } from "@/api/hooks/useRuns";
import {
  runWorkflowQueryOptions,
  useRunWorkflow,
} from "@/api/hooks/useRunWorkflow";
import { createRuntimeApiError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
import type { components } from "@/api/types";
import {
  runAgentsSchema,
  runDetailsSchema,
  runNodesSchema,
  runWorkflowSchema,
} from "@/api/validators";
import {
  RUN_ACTIVE_REFETCH_MS,
  RUN_ACTIVE_STALE_MS,
  RUN_BOOTSTRAP_REFETCH_MS,
  RUNS_DEFAULT_LIMIT,
  RUNS_SAMPLE_LIMIT,
  RUNS_SAMPLE_STALE_MS,
  RUN_TERMINAL_STALE_MS,
} from "@/shared/lib/constants";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { createQueryHookWrapper } from "@/test/queryHook";
import { createAppRenderHarness } from "@/test/render";
import { mockRuntimeGetSuccess } from "@/test/runtimeApi";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const runId = "R_core_api_001";
const meta = {
  generated_at: "2026-03-09T10:00:00Z",
  request_id: "req-1",
  source_kinds: ["core_run"],
};

const runsPayload = {
  meta,
  page: {
    count: 1,
    cursor: null,
    limit: RUNS_DEFAULT_LIMIT,
    next_cursor: null,
    total: 1,
  },
  runs: [
    {
      duration_ms: 1_000,
      root_artifact_count: 2,
      run_id: runId,
      run_terminality: "not_established",
      source_kind: "core_run",
      started_at: "2026-03-09T10:00:00Z",
      status: "running",
    },
  ],
};

const runDetailsPayload = {
  meta,
  run: {
    run_id: runId,
    source_kind: "core_run",
    started_at: "2026-03-09T10:00:00Z",
    status: "running",
  },
};

// Exact candidate projection served by the retained Workflow acceptance case.
const retainedScope = {
  projection_ref: {
    artifact_id:
      "sha256:9b9f10b6739c0def1ff70e0e2671073f650e17b98d1bda17a89131aa09556141",
    kind: "scientist.retained_fabric_input_scope",
    manifest_profile_sha256:
      "sha256:a0d29510d3a646af49e214b1aacd15985e6fe47611024b17af53b2e093a49417",
    media_type: "application/json",
  },
  projection: {
    schema_version: "1.0",
    run_id: "R_082987df5af155bb",
    authoritative_for: [],
    authority_purpose: "candidate_input_scope_review",
    input_bindings_ref: {
      artifact_id:
        "sha256:cdb8077c43afffcfc140b9aed21f812d3ab846967d266abde8378184dd1cc77c",
      kind: "foundry.input_bindings",
      manifest_profile_sha256:
        "sha256:d9ca15ef6403540b2caf025ad63da2ed2d35f7e7dd3cfbeab65ca09e94319b17",
      media_type: "application/json",
    },
    resolved_binding_manifest_ref: {
      artifact_id:
        "sha256:c5d6b9569e3a8ccb658b053ee1ba464d8b373fb2fdec63ddf4f5cca38863521e",
      kind: "foundry.resolved_input_binding_manifest",
      manifest_profile_sha256:
        "sha256:2ce2ba3624cb836b6cb6d957457c9c0fe2c3e45a742e95bac230174feb9d0b60",
      media_type: "application/json",
    },
    simulation_result_ref: {
      artifact_id:
        "sha256:3c2e02d60e2939af1132d2c92071bfa3a5fab633326682faacd436979d3b0d06",
      kind: "foundry.simulation_result",
      manifest_profile_sha256:
        "sha256:0c3572b8db821e22a99a8b5a5e60480fa96bc83bf6c5510291c8b971394010c8",
      media_type: "application/json",
    },
    observations: [
      {
        binding_id: "fabric-opening-stock",
        scope: {
          geography_ref: "UA",
          jurisdiction_ref: "UA",
          period_basis: "calendar_year",
          period_start: "2022-01-01",
          period_end: "2022-12-31",
          population_ref: "population:treasury",
          time_role: "observation_time",
        },
        unit_id: "usd",
      },
    ],
    may_not_use_for: [
      "evidence_admission",
      "source_currentness",
      "publication",
    ],
    predicate_provenance: "recomputed",
    source_currentness_status: "not_established",
  },
} satisfies components["schemas"]["RunRetainedFabricInputScope"];

const runErrorsPayload = {
  meta,
  run_id: runId,
};

const runAgentsPayload = {
  meta,
  pipeline: {
    performance_summary: {
      llm: {
        latency_ms: 125_000,
      },
      phase_budgets: [
        {
          budget_ms: 10_000,
          duration_ms: 15_000,
          phase: "retrieval.materialize",
          status: "over_budget",
        },
      ],
    },
    run_id: runId,
    source_kind: "core_run",
    total_attempts: 1,
  },
};

const runNodesPayload = {
  meta,
  run_id: runId,
  source_kind: "core_run",
  notes: ["workflow_report_missing_or_unavailable"],
};

const runWorkflowPayload = {
  meta,
  workflow: {
    run_id: runId,
    source_kind: "core_run",
    summary: {
      edge_count: 0,
      fail_count: 0,
      max_depth: 0,
      node_count: 0,
      ok_count: 0,
      skip_count: 0,
    },
  },
};

const runEvidenceContextPayload = {
  meta,
  context: {
    run_id: runId,
    source_kind: "core_run",
  },
};

function useRunErrorsHook() {
  return useRunErrors(runId);
}

function useRunAgentsHook() {
  return useRunAgents(runId);
}

function useRunNodesHook() {
  return useRunNodes(runId);
}

function useRunWorkflowHook() {
  return useRunWorkflow(runId);
}

function useRunEvidenceContextHook() {
  return useRunEvidenceContext(runId);
}

describe("run query hooks", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("keeps the retained input scope in its reviewer read and removes it after a permission downgrade", async () => {
    const retainedRunId = retainedScope.projection.run_id;
    const run = {
      ...runDetailsPayload.run,
      run_id: retainedRunId,
      status: "ok",
      finished_at: "2026-12-02T15:00:55Z",
      tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
      cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
      root_artifacts: [
        retainedScope.projection_ref,
        retainedScope.projection.simulation_result_ref,
      ],
    };
    let identity: components["schemas"]["AuthMeResponse"] =
      TEST_AUTH_ME_RESPONSE;
    const reads: (string | null)[] = [];
    server.use(
      http.get("*/api/v1/auth/me", () => HttpResponse.json(identity)),
      http.get(`*/api/v1/runs/${retainedRunId}`, ({ request }) => {
        const optIn = new URL(request.url).searchParams.get(
          "include_retained_fabric_input_scope",
        );
        reads.push(optIn);
        return HttpResponse.json({
          meta,
          temporal_scope: null,
          run:
            optIn === "true" && identity.permissions?.includes("runs.review")
              ? { ...run, retained_fabric_input_scope: retainedScope }
              : run,
        });
      }),
    );
    const { queryClient, baseWrapper } = createAppRenderHarness();
    await queryClient.fetchQuery(runDetailsQueryOptions(retainedRunId));
    expect(reads).toEqual([null]);
    const options = { includeRetainedFabricInputScope: true };
    const { result } = renderHook(
      () => ({
        authz: useAuthz(),
        scope: useRunDetails(retainedRunId, options),
      }),
      { wrapper: baseWrapper },
    );
    await waitFor(() =>
      expect(
        result.current.scope.data?.run.retained_fabric_input_scope,
      ).toEqual(retainedScope),
    );
    expect(reads).toEqual([null, "true"]);
    const generation = result.current.authz.sessionGeneration;
    if (generation === null) throw new Error("Reviewer generation missing");
    const reader = {
      tenantId: run.tenant_id,
      cellId: run.cell_id,
      userId: TEST_AUTH_ME_RESPONSE.user_id,
      generation,
    };
    const optedInKey = runDetailsQueryOptions(
      retainedRunId,
      options,
      null,
      reader,
    ).queryKey;
    expect(optedInKey).not.toEqual(queryKeys.run(retainedRunId));
    expect(
      runDetailsQueryOptions(retainedRunId, options, null, {
        ...reader,
        generation: generation + 1,
      }).queryKey,
    ).not.toEqual(optedInKey);
    expect(queryClient.getQueryData(optedInKey)).toMatchObject({
      run: { retained_fabric_input_scope: retainedScope },
    });

    identity = { ...identity, permissions: ["runs.view"], roles: ["viewer"] };
    await act(async () => {
      await queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.authMe(),
      });
    });
    await waitFor(() => {
      expect(result.current.authz.status).toBe("ready");
      expect(result.current.authz.can("runs.review")).toBe(false);
      expect(result.current.scope.data?.run.retained_fabric_input_scope).toBe(
        undefined,
      );
    });
    expect(reads).toEqual([null, "true"]);
    expect(
      runDetailsSchema.safeParse({
        meta,
        temporal_scope: null,
        run: {
          ...run,
          root_artifacts: [retainedScope.projection.simulation_result_ref],
          retained_fabric_input_scope: retainedScope,
        },
      }).success,
    ).toBe(false);
  });

  it("loads the runs list and keeps sample queries on the longer stale window", async () => {
    const getSpy = mockRuntimeGetSuccess(runsPayload);
    const filters = { limit: RUNS_SAMPLE_LIMIT };
    const { result } = renderHook(() => useRuns(filters), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(result.current.data?.runs).toHaveLength(1);
    });

    expect(result.current.data?.runs[0]?.run_id).toBe(runId);
    expect(getSpy).toHaveBeenCalledWith("/api/v1/runs", {
      cache: "no-store",
      params: {
        query: {
          cursor: null,
          from_ts: null,
          limit: RUNS_SAMPLE_LIMIT,
          q: null,
          status: null,
          to_ts: null,
        },
      },
    });

    expect(runsQueryOptions(filters).queryKey).toEqual(queryKeys.runs(filters));
    expect(runsQueryOptions(filters).staleTime).toBe(RUNS_SAMPLE_STALE_MS);
    expect(
      runsQueryOptions({ cursor: "cursor-2", limit: RUNS_SAMPLE_LIMIT })
        .staleTime,
    ).toBe(30_000);
  });

  it("includes the query filter in the request and cache key", async () => {
    const getSpy = mockRuntimeGetSuccess(runsPayload);
    const filters = { limit: 25, q: "policy", status: "completed" };
    const { result } = renderHook(() => useRuns(filters), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(result.current.data?.runs).toHaveLength(1);
    });

    expect(getSpy).toHaveBeenCalledWith("/api/v1/runs", {
      cache: "no-store",
      params: {
        query: {
          cursor: null,
          from_ts: null,
          limit: 25,
          q: "policy",
          status: "completed",
          to_ts: null,
        },
      },
    });
    expect(runsQueryOptions(filters).queryKey).toEqual(queryKeys.runs(filters));
  });

  it("loads run details and derives retry/refetch policy from run state", async () => {
    mockRuntimeGetSuccess(runDetailsPayload);
    const { result } = renderHook(() => useRunDetails(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(result.current.data?.run.run_id).toBe(runId);
    });

    const options = runDetailsQueryOptions(runId);
    const notFoundError = createRuntimeApiError(
      new Response(
        JSON.stringify({
          code: "not_found",
          detail: "Run not found",
          status: 404,
        }),
        { status: 404 },
      ),
      {
        code: "not_found",
        detail: "Run not found",
        status: 404,
      },
      "Missing run",
    );

    expect(options.queryKey).toEqual(queryKeys.run(runId));
    expect(
      options.staleTime({
        state: {
          data: {
            run: {
              status: "running",
            },
          },
        },
      }),
    ).toBe(RUN_ACTIVE_STALE_MS);
    expect(
      options.staleTime({
        state: {
          data: {
            run: {
              finished_at: "2026-03-09T10:05:00Z",
              status: "completed",
            },
          },
        },
      }),
    ).toBe(RUN_TERMINAL_STALE_MS);
    expect(options.retry(0, notFoundError)).toBe(true);
    expect(options.retry(6, notFoundError)).toBe(false);
    expect(options.retry(0, new Error("boom"))).toBe(false);
    expect(
      options.refetchInterval({
        state: {
          error: notFoundError,
        },
      }),
    ).toBe(RUN_BOOTSTRAP_REFETCH_MS);
    expect(
      options.refetchInterval({
        state: {
          data: {
            run: {
              status: "running",
            },
          },
        },
      }),
    ).toBe(RUN_ACTIVE_REFETCH_MS);
    expect(
      options.refetchInterval({
        state: {
          data: {
            run: {
              finished_at: "2026-03-09T10:05:00Z",
              status: "completed",
            },
          },
        },
      }),
    ).toBe(false);
    expect(
      runDetailsQueryOptions(runId, { liveTransport: true }).refetchInterval({
        state: {
          data: {
            run: {
              status: "running",
            },
          },
        },
      }),
    ).toBe(false);
  });

  it("keys model-input pages and results by reader roles, permissions, and temporal edition", () => {
    const reader = {
      tenantId: "tenant-1",
      cellId: "cell-1",
      userId: "reviewer-1",
      sessionGeneration: 12,
      roles: ["reviewer"],
      permissions: ["runs.review"],
    };
    const temporal = {
      validAt: "2026-12-01T00:00:00.000Z",
      txAt: "2026-12-01T00:00:00.000Z",
      branch: "baseline",
      snapshotId: null,
      scenarioId: null,
    };
    const inventoryKey = queryKeys.runModelInputInventoryPage(
      runId,
      temporal,
      reader,
      "actions",
      "cursor-1",
      128,
    );
    const resultKey = queryKeys.runModelInputUseN5Result(
      runId,
      "action-1",
      reader,
      temporal,
    );

    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        temporal,
        { ...reader, userId: "reviewer-2" },
        "actions",
        "cursor-1",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        temporal,
        { ...reader, roles: ["viewer"] },
        "actions",
        "cursor-1",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        temporal,
        { ...reader, permissions: ["runs.view"] },
        "actions",
        "cursor-1",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        { ...temporal, snapshotId: "snapshot-2" },
        reader,
        "actions",
        "cursor-1",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        temporal,
        reader,
        "observations",
        "cursor-1",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputInventoryPage(
        runId,
        temporal,
        reader,
        "actions",
        "cursor-2",
        128,
      ),
    ).not.toEqual(inventoryKey);
    expect(
      queryKeys.runModelInputUseN5Result(
        runId,
        "action-1",
        { ...reader, userId: "reviewer-2" },
        temporal,
      ),
    ).not.toEqual(resultKey);
    expect(
      queryKeys.runModelInputUseN5Result(runId, "action-1", reader, {
        ...temporal,
        snapshotId: "snapshot-2",
      }),
    ).not.toEqual(resultKey);
  });

  it("withholds a loaded model-input page after review access is removed", async () => {
    let identity: components["schemas"]["AuthMeResponse"] =
      TEST_AUTH_ME_RESPONSE;
    let detailReads = 0;
    const inventory = {
      run_id: runId,
      source_job_id: "source-job-1",
      scope: "discovery_only" as const,
      actions: [{ action_job_id: "action-1", job_state: "completed" as const }],
      inventory_status: "limited" as const,
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated" as const],
      page: {
        cursor: null,
        next_cursor: "next-1",
        limit: 128,
        count: 128,
        total: 129,
      },
    };
    server.use(
      http.get("*/api/v1/auth/me", () => HttpResponse.json(identity)),
      http.get(`*/api/v1/runs/${runId}`, () => {
        detailReads += 1;
        return HttpResponse.json({
          meta,
          temporal_scope: null,
          run: {
            run_id: runId,
            source_kind: "core_run",
            status: "completed",
            tenant_id: identity.tenant_id,
            cell_id: identity.cell_id,
            model_input_use_actions: inventory,
          },
        });
      }),
    );
    const { queryClient, baseWrapper } = createAppRenderHarness();
    const { result } = renderHook(
      () => useRunModelInputInventoryPage(runId, "actions", null),
      { wrapper: baseWrapper },
    );
    await waitFor(() => {
      expect(result.current.data?.kind).toBe("actions");
      expect(result.current.authorized).toBe(true);
    });
    const inventoryPages = () =>
      queryClient.getQueryCache().findAll({
        predicate: (query) =>
          query.queryKey.includes("model-input-inventory-page") &&
          query.state.data !== undefined,
      });
    expect(inventoryPages()).toHaveLength(1);
    expect(inventoryPages()[0]?.gcTime).toBe(0);
    expect(detailReads).toBe(1);

    identity = { ...identity, permissions: ["runs.view"], roles: ["viewer"] };
    await act(async () => {
      await queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.authMe(),
      });
    });
    await waitFor(() => {
      expect(result.current.authorized).toBe(false);
      expect(result.current.data).toBeUndefined();
      expect(inventoryPages()).toHaveLength(0);
    });
    expect(detailReads).toBe(1);
  });

  it("refreshes a stable selector until a current direct Core response is validated", () => {
    const alias = "control-run-alias";
    const options = runDetailsQueryOptions(alias, {
      liveTransport: true,
      resolveCurrentAlias: true,
    });
    const currentCoreAttempt = {
      state: {
        data: {
          run: {
            finished_at: "2026-03-09T10:05:00Z",
            run_id: "core-attempt-1",
            source_kind: "core_run",
            status: "completed",
          },
        },
      },
    };
    const directCoreRun = {
      state: {
        data: {
          run: {
            finished_at: "2026-03-09T10:05:00Z",
            run_id: alias,
            source_kind: "core_run",
            status: "completed",
          },
        },
      },
    };
    const sameIdControlRun = {
      state: {
        data: {
          run: {
            finished_at: "2026-03-09T10:05:00Z",
            run_id: alias,
            source_kind: "control_run",
            status: "completed",
          },
        },
      },
    };
    const latestGetFailure = new Error(
      "latest run-details GET failed with 503",
    );
    const failedLatestSameIdCoreRun = {
      state: {
        data: { run: directCoreRun.state.data.run },
        error: latestGetFailure,
      },
    };
    const failedLatestRemappedCoreRun = {
      state: {
        data: { run: currentCoreAttempt.state.data.run },
        error: latestGetFailure,
      },
    };

    expect(
      typeof options.refetchOnMount === "function"
        ? options.refetchOnMount(currentCoreAttempt)
        : options.refetchOnMount,
    ).toBe("always");
    expect(
      typeof options.refetchOnWindowFocus === "function"
        ? options.refetchOnWindowFocus(currentCoreAttempt)
        : options.refetchOnWindowFocus,
    ).toBe("always");
    expect(
      typeof options.refetchOnReconnect === "function"
        ? options.refetchOnReconnect(currentCoreAttempt)
        : options.refetchOnReconnect,
    ).toBe("always");
    expect(options.refetchInterval(currentCoreAttempt)).toBe(
      RUN_ACTIVE_REFETCH_MS,
    );
    expect(options.staleTime(sameIdControlRun)).toBe(RUN_ACTIVE_STALE_MS);
    expect(options.refetchInterval(sameIdControlRun)).toBe(
      RUN_ACTIVE_REFETCH_MS,
    );
    expect(
      typeof options.refetchOnMount === "function"
        ? options.refetchOnMount(sameIdControlRun)
        : options.refetchOnMount,
    ).toBe("always");
    expect(
      typeof options.refetchOnWindowFocus === "function"
        ? options.refetchOnWindowFocus(sameIdControlRun)
        : options.refetchOnWindowFocus,
    ).toBe("always");
    expect(
      typeof options.refetchOnReconnect === "function"
        ? options.refetchOnReconnect(sameIdControlRun)
        : options.refetchOnReconnect,
    ).toBe("always");
    expect(options.staleTime(failedLatestSameIdCoreRun)).toBe(
      RUN_ACTIVE_STALE_MS,
    );
    expect(options.refetchInterval(failedLatestSameIdCoreRun)).toBe(
      RUN_ACTIVE_REFETCH_MS,
    );
    expect(
      typeof options.refetchOnMount === "function"
        ? options.refetchOnMount(failedLatestSameIdCoreRun)
        : options.refetchOnMount,
    ).toBe("always");
    expect(
      typeof options.refetchOnWindowFocus === "function"
        ? options.refetchOnWindowFocus(failedLatestSameIdCoreRun)
        : options.refetchOnWindowFocus,
    ).toBe("always");
    expect(
      typeof options.refetchOnReconnect === "function"
        ? options.refetchOnReconnect(failedLatestSameIdCoreRun)
        : options.refetchOnReconnect,
    ).toBe("always");
    expect(options.refetchInterval(failedLatestRemappedCoreRun)).toBe(
      RUN_ACTIVE_REFETCH_MS,
    );
    expect(options.staleTime(directCoreRun)).toBe(RUN_TERMINAL_STALE_MS);
    expect(options.refetchInterval(directCoreRun)).toBe(false);
    expect(
      typeof options.refetchOnMount === "function"
        ? options.refetchOnMount(directCoreRun)
        : options.refetchOnMount,
    ).toBe(false);
    expect(
      typeof options.refetchOnWindowFocus === "function"
        ? options.refetchOnWindowFocus(directCoreRun)
        : options.refetchOnWindowFocus,
    ).toBe(false);
    expect(
      typeof options.refetchOnReconnect === "function"
        ? options.refetchOnReconnect(directCoreRun)
        : options.refetchOnReconnect,
    ).toBe(false);
  });

  it("fetches a stable route selector and accepts identity only from its validated response", async () => {
    const alias = "control-run-alias";
    const getSpy = mockRuntimeGetSuccess({
      ...runDetailsPayload,
      run: {
        ...runDetailsPayload.run,
        run_id: "core-attempt-1",
      },
    });
    const { result } = renderHook(
      () => useRunDetails(alias, { resolveCurrentAlias: true }),
      { wrapper: createQueryHookWrapper() },
    );

    await waitFor(() => {
      expect(result.current.data?.run.run_id).toBe("core-attempt-1");
    });
    expect(getSpy).toHaveBeenCalledWith(
      "/api/v1/runs/{run_id}",
      expect.objectContaining({
        params: expect.objectContaining({
          path: { run_id: alias },
        }),
      }),
    );
  });

  it("polls until producer finished_at instead of guessing terminality from status text", () => {
    const options = runDetailsQueryOptions(runId);
    const opaqueStatusOnly = {
      state: {
        data: {
          run: {
            status: "completed_future",
          },
        },
      },
    };
    const producerFinished = {
      state: {
        data: {
          run: {
            finished_at: "2026-03-09T10:05:00Z",
            status: "awaiting_external_attestation",
          },
        },
      },
    };

    expect(options.staleTime(opaqueStatusOnly)).toBe(RUN_ACTIVE_STALE_MS);
    expect(options.refetchInterval(opaqueStatusOnly)).toBe(
      RUN_ACTIVE_REFETCH_MS,
    );
    expect(options.staleTime(producerFinished)).toBe(RUN_TERMINAL_STALE_MS);
    expect(options.refetchInterval(producerFinished)).toBe(false);
  });

  it("keeps legacy workflow responses readable and preserves observed timing", async () => {
    const workflowResponse = {
      ...runWorkflowPayload,
      workflow: {
        ...runWorkflowPayload.workflow,
        nodes: [
          {
            alias: "legacy-zero",
            depth: 0,
            duration_ms: 0,
            status: "ok",
          },
          {
            alias: "legacy-positive",
            depth: 0,
            duration_ms: 75,
            status: "ok",
          },
          {
            alias: "observed-null",
            depth: 0,
            duration_ms: 75,
            observed_duration_ms: null,
            status: "ok",
          },
          {
            alias: "observed-zero",
            depth: 0,
            duration_ms: 0,
            observed_duration_ms: 0,
            status: "ok",
          },
        ],
      },
    };
    mockRuntimeGetSuccess(workflowResponse);

    const { result } = renderHook(() => useRunWorkflow(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(result.current.data?.workflow.nodes).toHaveLength(4);
    });
    expect(
      result.current.data?.workflow.nodes?.map((node) => [
        node.alias,
        node.observed_duration_ms,
      ]),
    ).toEqual([
      ["legacy-zero", undefined],
      ["legacy-positive", undefined],
      ["observed-null", null],
      ["observed-zero", 0],
    ]);

    expect(
      runWorkflowSchema.safeParse({
        ...workflowResponse,
        workflow: {
          ...workflowResponse.workflow,
          nodes: [
            {
              alias: "malformed",
              depth: 0,
              duration_ms: 0,
              observed_duration_ms: -1,
              status: "ok",
            },
          ],
        },
      }).success,
    ).toBe(false);
  });

  it("preserves observed node durations through the /nodes API consumer", async () => {
    const nodesResponse = {
      ...runNodesPayload,
      nodes: [
        { alias: "legacy-zero", duration_ms: 0, status: "ok" },
        { alias: "legacy-positive", duration_ms: 75, status: "ok" },
        {
          alias: "observed-null",
          duration_ms: 75,
          observed_duration_ms: null,
          status: "ok",
        },
        {
          alias: "observed-zero",
          duration_ms: 0,
          observed_duration_ms: 0,
          status: "ok",
        },
        {
          alias: "observed-positive",
          duration_ms: 0,
          observed_duration_ms: 120,
          status: "ok",
        },
      ],
    };
    mockRuntimeGetSuccess(nodesResponse);

    const { result } = renderHook(() => useRunNodes(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(result.current.data?.nodes).toHaveLength(5);
    });
    expect(
      result.current.data?.nodes.map((node) => [
        node.alias,
        node.observed_duration_ms,
      ]),
    ).toEqual([
      ["legacy-zero", undefined],
      ["legacy-positive", undefined],
      ["observed-null", null],
      ["observed-zero", 0],
      ["observed-positive", 120],
    ]);
    expect(
      runNodesSchema.safeParse({
        ...nodesResponse,
        nodes: [
          {
            alias: "malformed",
            duration_ms: 0,
            observed_duration_ms: -1,
            status: "ok",
          },
        ],
      }).success,
    ).toBe(false);
  });

  it("preserves optional phase budget sample counts from the API", async () => {
    const agentsResponse = {
      ...runAgentsPayload,
      pipeline: {
        ...runAgentsPayload.pipeline,
        performance_summary: {
          ...runAgentsPayload.pipeline.performance_summary,
          phase_budgets: [
            {
              measured_sample_count: 3,
              phase: "retrieval.materialize",
              sample_count: 7,
              status: "over_budget",
            },
          ],
        },
      },
    };
    mockRuntimeGetSuccess(agentsResponse);

    const { result } = renderHook(() => useRunAgents(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(
        result.current.data?.pipeline.performance_summary?.phase_budgets,
      ).toHaveLength(1);
    });
    expect(
      result.current.data?.pipeline.performance_summary?.phase_budgets?.[0],
    ).toMatchObject({
      measured_sample_count: 3,
      phase: "retrieval.materialize",
      sample_count: 7,
      status: "over_budget",
    });

    expect(
      runAgentsSchema.safeParse({
        ...agentsResponse,
        pipeline: {
          ...agentsResponse.pipeline,
          performance_summary: {
            ...agentsResponse.pipeline.performance_summary,
            phase_budgets: [{ phase: "legacy.v1" }],
          },
        },
      }).success,
    ).toBe(true);
    expect(
      runAgentsSchema.safeParse({
        ...agentsResponse,
        pipeline: {
          ...agentsResponse.pipeline,
          performance_summary: {
            ...agentsResponse.pipeline.performance_summary,
            phase_budgets: [
              {
                measured_sample_count: -1,
                phase: "retrieval.materialize",
                sample_count: 7,
              },
            ],
          },
        },
      }).success,
    ).toBe(false);
  });

  it("normalizes secondary run detail tabs into stable arrays", async () => {
    const scenarios = [
      {
        endpoint: "/api/v1/debug/runs/{run_id}/errors",
        hook: useRunErrorsHook,
        queryOptions: runErrorsQueryOptions(runId),
        assertData: (data: { errors: unknown[]; notes?: unknown[] }) => {
          expect(data.errors).toEqual([]);
          expect(data.notes).toBeUndefined();
        },
        payload: runErrorsPayload,
      },
      {
        endpoint: "/api/v1/runs/{run_id}/agents",
        hook: useRunAgentsHook,
        queryOptions: runAgentsQueryOptions(runId),
        assertData: (data: {
          pipeline: {
            attempts: unknown[];
            performance_summary?: {
              phase_budgets?: Array<{ phase?: string }>;
            };
          };
        }) => {
          expect(data.pipeline.attempts).toEqual([]);
          expect(
            data.pipeline.performance_summary?.phase_budgets?.[0]?.phase,
          ).toBe("retrieval.materialize");
        },
        payload: runAgentsPayload,
      },
      {
        endpoint: "/api/v1/runs/{run_id}/nodes",
        hook: useRunNodesHook,
        queryOptions: runNodesQueryOptions(runId),
        assertData: (data: { nodes: unknown[]; notes?: unknown[] }) => {
          expect(data.nodes).toEqual([]);
          expect(data.notes).toEqual([
            "workflow_report_missing_or_unavailable",
          ]);
        },
        payload: runNodesPayload,
      },
      {
        endpoint: "/api/v1/runs/{run_id}/workflow",
        hook: useRunWorkflowHook,
        queryOptions: runWorkflowQueryOptions(runId),
        assertData: (data: {
          workflow: { edges: unknown[]; nodes: unknown[]; notes: unknown[] };
        }) => {
          expect(data.workflow.nodes).toEqual([]);
          expect(data.workflow.edges).toEqual([]);
          expect(data.workflow.notes).toEqual([]);
        },
        payload: runWorkflowPayload,
      },
      {
        endpoint: "/api/v1/runs/{run_id}/evidence-context",
        hook: useRunEvidenceContextHook,
        queryOptions: runEvidenceContextQueryOptions(runId),
        assertData: (data: {
          context: {
            data_needs: unknown[];
            fetch_plans: unknown[];
            promotion_candidates: unknown[];
            related_artifacts: unknown[];
            warnings: unknown[];
          };
        }) => {
          expect(data.context.related_artifacts).toEqual([]);
          expect(data.context.data_needs).toEqual([]);
          expect(data.context.fetch_plans).toEqual([]);
          expect(data.context.promotion_candidates).toEqual([]);
          expect(data.context.warnings).toEqual([]);
        },
        payload: runEvidenceContextPayload,
      },
    ] as const;

    for (const scenario of scenarios) {
      const getSpy = mockRuntimeGetSuccess(scenario.payload);
      const { result, unmount } = renderHook(() => scenario.hook(), {
        wrapper: createQueryHookWrapper(),
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      scenario.assertData(result.current.data as never);
      expect(getSpy.mock.calls[0]?.[0]).toBe(scenario.endpoint);
      expect(scenario.queryOptions.queryKey[2]).toBe(runId);

      unmount();
      vi.restoreAllMocks();
    }
  });

  it("accepts matching Core identities and rejects mismatched child responses", async () => {
    const { runTimelineQueryOptions } =
      await import("@/api/hooks/useRunTimeline");
    const otherRunId = "R_core_api_other";
    const timelinePayload = (selectedRunId: string) => ({
      meta,
      temporal_scope: null,
      timeline: {
        run_id: selectedRunId,
        source_kind: "core_run",
        summary: { run_id: selectedRunId, total_events: 0 },
      },
    });
    const { queryClient } = createAppRenderHarness();
    const cases = [
      {
        name: "errors",
        read: () => queryClient.fetchQuery(runErrorsQueryOptions(runId)),
        key: runErrorsQueryOptions(runId).queryKey,
        payload: (selectedRunId: string) => ({
          ...runErrorsPayload,
          run_id: selectedRunId,
        }),
        observedRunId: (data: unknown) => (data as { run_id: string }).run_id,
      },
      {
        name: "agents",
        read: () => queryClient.fetchQuery(runAgentsQueryOptions(runId)),
        key: runAgentsQueryOptions(runId).queryKey,
        payload: (selectedRunId: string) => ({
          ...runAgentsPayload,
          pipeline: { ...runAgentsPayload.pipeline, run_id: selectedRunId },
        }),
        observedRunId: (data: unknown) =>
          (data as { pipeline: { run_id: string } }).pipeline.run_id,
      },
      {
        name: "nodes",
        read: () => queryClient.fetchQuery(runNodesQueryOptions(runId)),
        key: runNodesQueryOptions(runId).queryKey,
        payload: (selectedRunId: string) => ({
          ...runNodesPayload,
          run_id: selectedRunId,
        }),
        observedRunId: (data: unknown) => (data as { run_id: string }).run_id,
      },
      {
        name: "workflow",
        read: () => queryClient.fetchQuery(runWorkflowQueryOptions(runId)),
        key: runWorkflowQueryOptions(runId).queryKey,
        payload: (selectedRunId: string) => ({
          ...runWorkflowPayload,
          workflow: { ...runWorkflowPayload.workflow, run_id: selectedRunId },
        }),
        observedRunId: (data: unknown) =>
          (data as { workflow: { run_id: string } }).workflow.run_id,
      },
      {
        name: "evidence context",
        read: () =>
          queryClient.fetchQuery(runEvidenceContextQueryOptions(runId)),
        key: runEvidenceContextQueryOptions(runId).queryKey,
        payload: (selectedRunId: string) => ({
          ...runEvidenceContextPayload,
          context: {
            ...runEvidenceContextPayload.context,
            run_id: selectedRunId,
          },
        }),
        observedRunId: (data: unknown) =>
          (data as { context: { run_id: string } }).context.run_id,
      },
      {
        name: "timeline",
        read: () => queryClient.fetchQuery(runTimelineQueryOptions(runId)),
        key: runTimelineQueryOptions(runId).queryKey,
        payload: timelinePayload,
        observedRunId: (data: unknown) =>
          (data as { timeline: { run_id: string } }).timeline.run_id,
      },
    ] as const;

    for (const scenario of cases) {
      const selectedReply = mockRuntimeGetSuccess(scenario.payload(runId));
      const selectedData = await scenario.read();
      expect(scenario.observedRunId(selectedData)).toBe(runId);
      expect(selectedReply.mock.calls[0]?.[1]).toMatchObject({
        params: { path: { run_id: runId } },
      });
      expect(queryClient.getQueryData(scenario.key)).toBeDefined();
      queryClient.clear();
      selectedReply.mockRestore();

      const foreignReply = mockRuntimeGetSuccess(scenario.payload(otherRunId));
      await expect(scenario.read()).rejects.toThrow(
        "Run response does not match the selected Core run",
      );
      expect(foreignReply.mock.calls[0]?.[1]).toMatchObject({
        params: { path: { run_id: runId } },
      });
      expect(queryClient.getQueryState(scenario.key)).toMatchObject({
        data: undefined,
        status: "error",
      });
      queryClient.clear();
      foreignReply.mockRestore();
    }
    const inconsistent = timelinePayload(runId);
    inconsistent.timeline.summary.run_id = otherRunId;
    const summaryReply = mockRuntimeGetSuccess(inconsistent);
    await expect(
      queryClient.fetchQuery(runTimelineQueryOptions(runId)),
    ).rejects.toThrow("Run response does not match the selected Core run");
    expect(
      queryClient.getQueryData(runTimelineQueryOptions(runId).queryKey),
    ).toBeUndefined();
    summaryReply.mockRestore();
    queryClient.clear();
  });

  it("withholds cached Evidence context after a foreign Core run is returned", async () => {
    let returnedRunId = runId;
    server.use(
      http.get("*/api/v1/runs/:runId/evidence-context", () =>
        HttpResponse.json({
          ...runEvidenceContextPayload,
          context: {
            ...runEvidenceContextPayload.context,
            run_id: returnedRunId,
          },
        }),
      ),
    );
    const { queryClient, baseWrapper } = createAppRenderHarness();
    const { result } = renderHook(() => useRunEvidenceContext(runId), {
      wrapper: baseWrapper,
    });

    await waitFor(() => {
      expect(result.current.isSuccess).toBe(true);
      expect(result.current.data?.context.run_id).toBe(runId);
    });

    returnedRunId = "R_core_api_foreign";
    await act(async () => {
      await queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.runEvidenceContext(runId),
      });
    });

    await waitFor(() => {
      expect(result.current.isError).toBe(true);
      expect(result.current.isFetching).toBe(false);
    });
    expect(result.current.error).toHaveProperty(
      "message",
      "Run response does not match the selected Core run",
    );
    expect(result.current.data).toBeUndefined();
    expect(
      queryClient.getQueryData(queryKeys.runEvidenceContext(runId)),
    ).toBeUndefined();
  });
});
