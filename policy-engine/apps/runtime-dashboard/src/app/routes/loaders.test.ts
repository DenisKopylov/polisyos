import type { LoaderFunctionArgs } from "react-router-dom";
import {
  QueryClient,
  type FetchQueryOptions,
  type QueryKey,
} from "@tanstack/react-query";
import { onTestFinished } from "vitest";

import {
  capabilitySearchQueryOptions,
  createCapabilitySearchRequest,
} from "@/api/hooks/useCapabilitySearch";
import { RuntimeApiRequestError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
import { ROUTE_LOADER_EVENT_NAME } from "@/app/routes/routeInstrumentation";

const ensureQueryData = vi.fn();
const fetchQuery = vi.fn();

vi.mock("@/api/queryClient", () => ({
  queryClient: {
    ensureQueryData,
    fetchQuery,
  },
}));

describe("route loaders", () => {
  const defaultTemporalScope = {
    temporal: {
      branch: null,
      scenarioId: null,
      snapshotId: null,
      txAt: null,
      validAt: null,
    },
  };

  function buildLoaderArgs(
    request: Request,
    params: Record<string, string> = {},
  ): LoaderFunctionArgs {
    return {
      context: undefined,
      params,
      request,
      unstable_pattern: "",
      unstable_url: new URL(request.url),
    };
  }

  beforeEach(() => {
    ensureQueryData.mockResolvedValue(null);
    fetchQuery.mockResolvedValue(null);
  });

  afterEach(() => {
    ensureQueryData.mockReset();
    fetchQuery.mockReset();
    vi.useRealTimers();
  });

  it("primes workspace prefetch keys and emits loader-ready events", async () => {
    const detailPromise = new Promise<CustomEvent>((resolve) => {
      window.addEventListener(
        ROUTE_LOADER_EVENT_NAME,
        (event) => resolve(event as CustomEvent),
        { once: true },
      );
    });
    const { createWorkspaceLoader } = await import("@/app/routes/loaders");

    const result = await createWorkspaceLoader("dashboard.home", [
      "capabilities",
      "health",
    ])();

    expect(result).toBeNull();
    expect(ensureQueryData).toHaveBeenCalledTimes(2);

    const detail = (await detailPromise).detail as {
      routeId: string;
      status: string;
    };
    expect(detail).toMatchObject({
      routeId: "dashboard.home",
      status: "ready",
    });
  });

  it("returns parser-only paper state without priming interactive detail", async () => {
    const { createRunPaperLoader } = await import("@/app/routes/loaders");

    const result = await createRunPaperLoader("runs.report")(
      buildLoaderArgs(
        new Request("http://localhost/runs/run-42/report?pin=1"),
        {
          runId: "run-42",
        },
      ),
    );

    expect(result).toEqual({
      rawSearch: "?pin=1",
      runId: "run-42",
    });
    expect(ensureQueryData).not.toHaveBeenCalled();
  });

  it("resolves a stable evidence link without changing its visible selector", async () => {
    fetchQuery.mockImplementation(async ({ queryKey }) =>
      JSON.stringify(queryKey) === JSON.stringify(queryKeys.run("run-42"))
        ? { run: { source_kind: "core_run", run_id: "core-17" } }
        : {},
    );
    const { loadEvidenceWorkspace } = await import("@/app/routes/loaders");

    const result = await loadEvidenceWorkspace(
      buildLoaderArgs(
        new Request(
          "http://localhost/evidence?runId=run-42&focus=promotion&promotionId=promotion-1",
        ),
      ),
    );

    expect(fetchQuery).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: queryKeys.runEvidenceContext("core-17"),
        staleTime: 0,
      }),
    );
    expect(fetchQuery).not.toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: queryKeys.runEvidenceContext("run-42"),
      }),
    );
    expect(result).toMatchObject({
      focus: "promotion",
      promotionId: "promotion-1",
      runId: "run-42",
    });
  });

  const selectedCapability = "owner-selected";
  const evidenceUrl =
    "http://localhost/evidence?runId=run-42&capability=owner-selected";
  const selectedSearch = capabilitySearchQueryOptions(
    createCapabilitySearchRequest(
      selectedCapability,
      "evidence-capability-discovery",
    ),
  ).queryKey;

  function seedEvidenceReadFailures(
    outcomes: ReadonlyArray<readonly [QueryKey, number]>,
  ) {
    const cache = new QueryClient();
    onTestFinished(() => cache.clear());
    const cachedResponse = { prior: "earlier success" };
    const errors = new Map<string, RuntimeApiRequestError>();
    for (const [key, status] of outcomes) {
      cache.setQueryData(key, cachedResponse);
      errors.set(
        JSON.stringify(key),
        new RuntimeApiRequestError(null, status, "Evidence fixture refusal"),
      );
    }
    fetchQuery.mockImplementation((options: FetchQueryOptions) =>
      cache.fetchQuery({
        ...options,
        retry: false,
        queryFn: async ({ queryKey }) => {
          const failure = errors.get(JSON.stringify(queryKey));
          if (failure) {
            throw failure;
          }
          if (
            JSON.stringify(queryKey) === JSON.stringify(queryKeys.run("run-42"))
          ) {
            return { run: { source_kind: "core_run", run_id: "run-42" } };
          }
          return {};
        },
      }),
    );
    return { cache, cachedResponse, errors };
  }

  it("revalidates cached optional Evidence reads and retains typed errors for the mounted panels", async () => {
    const connectors = queryKeys.connectors();
    const index = queryKeys.dataIndexStats();
    const { cache, cachedResponse } = seedEvidenceReadFailures([
      [connectors, 404],
      [index, 503],
      [selectedSearch, 503],
    ]);
    const { loadEvidenceWorkspace } = await import("@/app/routes/loaders");

    await expect(
      loadEvidenceWorkspace(buildLoaderArgs(new Request(evidenceUrl))),
    ).resolves.toMatchObject({
      capability: selectedCapability,
      runId: "run-42",
    });
    for (const [key, status] of [
      [connectors, 404],
      [index, 503],
      [selectedSearch, 503],
    ] as const) {
      expect(fetchQuery).toHaveBeenCalledWith(
        expect.objectContaining({ queryKey: key, staleTime: 0 }),
      );
      expect(cache.getQueryState(key)).toMatchObject({
        data: cachedResponse,
        error: { status },
        status: "error",
      });
    }
  });

  it("retains the search throttle while checking the selected evidence run", async () => {
    const { cache, errors } = seedEvidenceReadFailures([[selectedSearch, 429]]);
    const { loadEvidenceWorkspace } = await import("@/app/routes/loaders");
    await expect(
      loadEvidenceWorkspace(buildLoaderArgs(new Request(evidenceUrl))),
    ).resolves.toMatchObject({ runId: "run-42" });
    expect(cache.getQueryState(selectedSearch)?.error).toBe(
      errors.get(JSON.stringify(selectedSearch)),
    );
    expect(fetchQuery).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: queryKeys.runEvidenceContext("run-42"),
      }),
    );
  });

  it.each([
    {
      name: "expired connector session",
      key: queryKeys.connectors(),
      status: 401,
    },
    {
      name: "refused index access",
      key: queryKeys.dataIndexStats(),
      status: 403,
    },
    { name: "refused selected search", key: selectedSearch, status: 403 },
    { name: "expired search session", key: selectedSearch, status: 401 },
    {
      name: "throttled required run",
      key: queryKeys.runEvidenceContext("run-42"),
      status: 429,
    },
    {
      name: "unqualified transport failure",
      key: queryKeys.connectors(),
      status: 500,
    },
    {
      name: "unavailable required profiles",
      key: queryKeys.sourceProfiles(),
      status: 503,
    },
    {
      name: "denied alias resolution",
      key: queryKeys.run("run-42"),
      status: 403,
    },
    {
      name: "missing selected run",
      key: queryKeys.runEvidenceContext("run-42"),
      status: 404,
    },
    {
      name: "refused selected run",
      key: queryKeys.runEvidenceContext("run-42"),
      status: 403,
    },
  ])(
    "refuses Evidence entry on $name despite a cached success",
    async ({ key, status }) => {
      const { errors } = seedEvidenceReadFailures([[key, status]]);
      const { loadEvidenceWorkspace } = await import("@/app/routes/loaders");

      await expect(
        loadEvidenceWorkspace(buildLoaderArgs(new Request(evidenceUrl))),
      ).rejects.toBe(errors.get(JSON.stringify(key)));
    },
  );

  it("retains cache-first behavior when prefetching selected Evidence data", async () => {
    const { prefetchRouteHref } = await import("@/app/routes/prefetch");
    ensureQueryData.mockResolvedValue({
      run: { source_kind: "core_run", run_id: "earlier-core" },
    });
    await prefetchRouteHref(evidenceUrl);
    expect(ensureQueryData).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: queryKeys.run("run-42") }),
    );
    expect(ensureQueryData).not.toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: queryKeys.runEvidenceContext("earlier-core"),
      }),
    );
    expect(ensureQueryData).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: selectedSearch }),
    );
    expect(fetchQuery).not.toHaveBeenCalled();
  });

  it("throws a 400 response when run id params are missing", async () => {
    const { createRunDetailLoader } = await import("@/app/routes/loaders");

    await expect(
      createRunDetailLoader()(
        buildLoaderArgs(new Request("http://localhost/runs/detail")),
      ),
    ).rejects.toMatchObject({
      status: 400,
      statusText: "",
    });
  });

  it("returns bootstrap pending after repeated 404 detail misses", async () => {
    vi.useFakeTimers();
    fetchQuery.mockImplementation(() => {
      const error = Object.assign(new Error("not_found"), {
        code: "not_found",
        status: 404,
      });
      return Promise.reject(error);
    });
    const { createRunDetailLoader } = await import("@/app/routes/loaders");

    const promise = createRunDetailLoader("runs.detail")(
      buildLoaderArgs(new Request("http://localhost/runs/run-404"), {
        runId: "run-404",
      }),
    );
    await vi.runAllTimersAsync();

    await expect(promise).resolves.toEqual({
      runBootstrapPending: true,
      runId: "run-404",
    });
    expect(ensureQueryData).toHaveBeenCalledTimes(1);
    expect(fetchQuery).toHaveBeenCalledTimes(8);
  });

  it("hydrates tab-specific queries once a run is ready", async () => {
    const { createRunTabLoader } = await import("@/app/routes/loaders");

    fetchQuery.mockResolvedValueOnce({
      run: { source_kind: "core_run", run_id: "run-42" },
    });
    const result = await createRunTabLoader("overview")(
      buildLoaderArgs(new Request("http://localhost/runs/run-42/overview"), {
        runId: "run-42",
      }),
    );

    expect(result).toEqual({
      runBootstrapPending: false,
      runId: "run-42",
      tabKey: "overview",
    });
    expect(fetchQuery).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: ["runtime", "run", "run-42", defaultTemporalScope],
        staleTime: 0,
      }),
    );
    expect(ensureQueryData.mock.calls.map((call) => call[0]?.queryKey)).toEqual(
      [
        ["runtime", "run", "run-42", "agents"],
        ["runtime", "run", "run-42", "evidence-context"],
        ["runtime", "run", "run-42", "timeline", defaultTemporalScope],
      ],
    );
  });

  it("keeps the route selector but primes only the currently resolved Core run", async () => {
    const { createRunTabLoader } = await import("@/app/routes/loaders");
    const load = createRunTabLoader("overview");
    const args = buildLoaderArgs(
      new Request("http://localhost/runs/control-alias/overview"),
      { runId: "control-alias" },
    );
    for (const core of ["run-initial", "run-reissued"]) {
      fetchQuery.mockResolvedValueOnce({
        run: { source_kind: "core_run", run_id: core },
      });
      ensureQueryData.mockClear();
      expect(await load(args)).toMatchObject({
        runId: "control-alias",
        runBootstrapPending: false,
      });
      expect(fetchQuery).toHaveBeenLastCalledWith(
        expect.objectContaining({
          queryKey: ["runtime", "run", "control-alias", defaultTemporalScope],
          staleTime: 0,
        }),
      );
      expect(
        ensureQueryData.mock.calls.map(([options]) => options.queryKey),
      ).toEqual([
        ["runtime", "run", core, "agents"],
        ["runtime", "run", core, "evidence-context"],
        ["runtime", "run", core, "timeline", defaultTemporalScope],
      ]);
    }
    ensureQueryData.mockClear();
    for (const run of [
      { source_kind: "other", run_id: "run-initial" },
      { source_kind: "core_run", run_id: "  " },
      { source_kind: "core_run", run_id: " run-initial" },
    ]) {
      fetchQuery.mockResolvedValueOnce({ run });
      await expect(load(args)).rejects.toThrow("no canonical Core identity");
      expect(ensureQueryData).not.toHaveBeenCalled();
    }
    fetchQuery.mockRejectedValueOnce(
      Object.assign(new Error("withdrawn"), {
        status: 403,
        code: "authorization_binding_run_unresolved",
      }),
    );
    await expect(load(args)).rejects.toThrow("withdrawn");
    expect(ensureQueryData).not.toHaveBeenCalled();
  });

  it("bubbles non-404 bootstrap failures from run tab loaders", async () => {
    fetchQuery.mockRejectedValue(new Error("runtime_failed"));
    const { createRunTabLoader } = await import("@/app/routes/loaders");

    await expect(
      createRunTabLoader("workflow")(
        buildLoaderArgs(new Request("http://localhost/runs/run-42/workflow"), {
          runId: "run-42",
        }),
      ),
    ).rejects.toThrow("runtime_failed");
  });
});
