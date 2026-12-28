import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect } from "react";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import {
  RUN_ACTIVE_REFETCH_MS,
  RUN_ACTIVE_STALE_MS,
  RUN_BOOTSTRAP_REFETCH_MS,
  RUN_TERMINAL_STALE_MS,
} from "@/shared/lib/constants";
import {
  hasTemporalScope,
  compareTemporalScopes,
  fromApiTemporalScope,
  toApiTemporalParams,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { coreRunIdFromDetails } from "../runIdentity";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError, isRuntimeApiNotFound } from "../http";
import { queryKeys } from "../queryKeys";
import {
  runDetailsSchema,
  type AuthMePayload,
  type RunModelInputInitialObservationsProjection,
  type RunModelInputUseActionsProjection,
} from "../validators";
import { readAuthMeSessionGeneration } from "./useAuthMe";

async function fetchRunDetails(
  runId: string,
  temporalScope?: TemporalScope | null,
  includeRetainedFabricInputScope = false,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}",
    {
      cache: "no-store",
      params: {
        path: {
          run_id: runId,
        },
        query: {
          ...toApiTemporalParams(temporalScope),
          ...(includeRetainedFabricInputScope
            ? { include_retained_fabric_input_scope: true }
            : {}),
        },
      },
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(response, error, `Failed to load run ${runId}`);
  }
  return runDetailsSchema.parse(data);
}

type RunDetailsObservation = Awaited<ReturnType<typeof fetchRunDetails>>;
type RunDetailsOptions = {
  liveTransport?: boolean;
  resolveCurrentAlias?: boolean;
  includeRetainedFabricInputScope?: boolean;
};
type RetainedScopeReader = {
  tenantId: string;
  cellId: string;
  userId: string;
  generation: number;
};

type ModelInputInventoryReaderScope = Readonly<{
  tenantId: string;
  cellId: string;
  userId: string;
  sessionGeneration: number;
  roles: readonly string[];
  permissions: readonly string[];
}>;

export const MODEL_INPUT_INVENTORY_PAGE_SIZE = 128;

export type ModelInputInventoryKind = "actions" | "observations";

type ModelInputInventoryPage =
  | {
      kind: "actions";
      inventory: RunModelInputUseActionsProjection | undefined;
    }
  | {
      kind: "observations";
      inventory: RunModelInputInitialObservationsProjection | undefined;
    };

async function fetchRunModelInputInventoryPage(
  runId: string,
  temporalScope: TemporalScope | null,
  readerScope: ModelInputInventoryReaderScope,
  kind: ModelInputInventoryKind,
  cursor: string | null,
  pageSize: number,
  signal: AbortSignal,
): Promise<ModelInputInventoryPage> {
  const expectedGeneration = readerScope.sessionGeneration;
  if (readAuthSessionGeneration() !== expectedGeneration) {
    throw new Error("Model-input inventory reader session changed");
  }

  const cursorParam =
    kind === "actions"
      ? { model_input_actions_cursor: cursor }
      : { model_input_observations_cursor: cursor };
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}",
    {
      cache: "no-store",
      params: {
        path: { run_id: runId },
        query: {
          ...toApiTemporalParams(temporalScope),
          ...cursorParam,
          model_input_page_size: pageSize,
        },
      },
      signal,
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load the ${kind} inventory page for ${runId}`,
    );
  }

  const parsed = runDetailsSchema.parse(data);
  if (
    parsed.run.run_id !== runId ||
    parsed.run.tenant_id !== readerScope.tenantId ||
    parsed.run.cell_id !== readerScope.cellId ||
    !compareTemporalScopes(
      fromApiTemporalScope(parsed.temporal_scope),
      temporalScope,
    ) ||
    readAuthSessionGeneration() !== expectedGeneration
  ) {
    throw new Error(
      "Model-input inventory page does not match its request scope",
    );
  }

  if (kind === "actions") {
    const inventory = parsed.run.model_input_use_actions;
    if (inventory && inventory.run_id !== runId) {
      throw new Error("Model-input action inventory does not match its run");
    }
    return { kind, inventory };
  }

  const inventory = parsed.run.model_input_initial_observations ?? undefined;
  if (inventory && inventory.core_run_id !== runId) {
    throw new Error("Model-input observations do not match their core run");
  }
  return { kind, inventory };
}

function runModelInputInventoryPageQueryOptions(
  runId: string | undefined,
  temporalScope: TemporalScope | null,
  readerScope: ModelInputInventoryReaderScope | undefined,
  kind: ModelInputInventoryKind,
  cursor: string | null,
  pageSize: number,
) {
  return {
    queryKey: readerScope
      ? queryKeys.runModelInputInventoryPage(
          runId ?? "unknown-run",
          temporalScope,
          readerScope,
          kind,
          cursor,
          pageSize,
        )
      : [
          ...queryKeys.run(runId ?? "unknown-run", temporalScope),
          "model-input-inventory-page",
          "unverified-reader",
          kind,
          cursor,
          pageSize,
        ],
    queryFn: ({ signal }: { signal: AbortSignal }) => {
      if (!readerScope || !runId) {
        throw new Error("Model-input inventory reader is not verified");
      }
      return fetchRunModelInputInventoryPage(
        runId,
        temporalScope,
        readerScope,
        kind,
        cursor,
        pageSize,
        signal,
      );
    },
    enabled: Boolean(runId && readerScope),
    retry: false,
    refetchOnMount: "always",
  } as const;
}

export function useRunModelInputInventoryPage(
  runId: string | undefined,
  kind: ModelInputInventoryKind,
  cursor: string | null,
  pageSize = MODEL_INPUT_INVENTORY_PAGE_SIZE,
) {
  const authz = useMaybeAuthz();
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  const generation = readAuthSessionGeneration();
  const readerScope =
    authz?.status === "ready" &&
    authz.sessionGeneration === generation &&
    authz.can("runs.review") &&
    authz.user?.tenant_id &&
    authz.user.cell_id
      ? {
          tenantId: authz.user.tenant_id,
          cellId: authz.user.cell_id,
          userId: authz.user.user_id,
          sessionGeneration: generation,
          roles: [...authz.roles].sort(),
          permissions: [...authz.permissions].sort(),
        }
      : undefined;

  const query = useGovernedQuery(
    governedQueryOptions(
      runModelInputInventoryPageQueryOptions(
        runId,
        temporalScope,
        readerScope,
        kind,
        cursor,
        pageSize,
      ),
      { kind: "never_cache_authority" },
    ),
  );

  const readerStillMatches =
    readerScope !== undefined &&
    authz?.status === "ready" &&
    authz.sessionGeneration === generation &&
    readAuthSessionGeneration() === generation &&
    authz.can("runs.review") &&
    authz.user?.user_id === readerScope.userId &&
    authz.user.tenant_id === readerScope.tenantId &&
    authz.user.cell_id === readerScope.cellId;
  const visibleData =
    readerStillMatches &&
    query.status === "success" &&
    query.fetchStatus === "idle" &&
    query.data?.kind === kind
      ? query.data
      : undefined;

  return { ...query, data: visibleData, authorized: readerStillMatches };
}

const reviewReaders = new WeakMap<RunDetailsObservation, AuthMePayload>();

function matchesReviewScope(
  { run, temporal_scope }: RunDetailsObservation,
  reviewer: AuthMePayload,
) {
  return (
    temporal_scope === null &&
    Boolean(reviewer.tenant_id && reviewer.cell_id) &&
    run.tenant_id === reviewer.tenant_id &&
    run.cell_id === reviewer.cell_id
  );
}

function withoutReviewDetails(
  response: RunDetailsObservation,
  currentView: boolean,
) {
  const { run } = response;
  const methodSelection = run.method_execution_selection;
  const keepWithheld = currentView && response.temporal_scope === null;
  const hideMethodSelection =
    methodSelection != null &&
    (!keepWithheld || methodSelection.status !== "withheld");
  if (
    !run.conditional_transport_candidate &&
    !run.retained_fabric_input_scope &&
    !hideMethodSelection
  ) {
    return response;
  }

  const visibleRun = { ...run };
  delete visibleRun.conditional_transport_candidate;
  delete visibleRun.retained_fabric_input_scope;
  if (hideMethodSelection) delete visibleRun.method_execution_selection;
  return { ...response, run: visibleRun };
}

export function runDetailsQueryOptions(
  runId: string,
  options?: RunDetailsOptions,
  temporalScope?: TemporalScope | null,
  retainedScopeReader?: RetainedScopeReader,
) {
  const liveTransport = options?.liveTransport ?? false;
  const resolveCurrentAlias = options?.resolveCurrentAlias ?? false;
  const retainedScopeRequested =
    options?.includeRetainedFabricInputScope === true &&
    retainedScopeReader !== undefined &&
    !hasTemporalScope(temporalScope);
  const baseKey = queryKeys.run(runId, temporalScope);
  type QueryRun = {
    finished_at?: string | null | undefined;
    run_id?: string | null | undefined;
    source_kind?: string | null | undefined;
    status?: string | null | undefined;
  };
  const hasProducerFinishedAt = (run: QueryRun | undefined) =>
    typeof run?.finished_at === "string" && run.finished_at.trim().length > 0;
  type QuerySnapshot = {
    state: { data?: { run?: QueryRun }; error?: unknown };
  };
  const isResolvedDirectCoreRun = (run: QueryRun | undefined) =>
    coreRunIdFromDetails(run) === runId;
  const isResolvedCurrentAlias = (query: QuerySnapshot) =>
    resolveCurrentAlias &&
    (query.state.error === undefined || query.state.error === null) &&
    isResolvedDirectCoreRun(query.state.data?.run);
  const shouldRefreshCurrentAlias = (query: QuerySnapshot) =>
    resolveCurrentAlias && !isResolvedCurrentAlias(query)
      ? ("always" as const)
      : false;
  return {
    queryKey: retainedScopeRequested
      ? ([...baseKey, "retainedFabricInputScope", retainedScopeReader] as const)
      : baseKey,
    queryFn: () =>
      fetchRunDetails(runId, temporalScope, retainedScopeRequested),
    // An equal reply can be a new observation under a different review grant.
    structuralSharing: false,
    // A stable route selector may resolve to a newer Core run after reissue.
    ...(resolveCurrentAlias
      ? {
          refetchOnMount: shouldRefreshCurrentAlias,
          refetchOnReconnect: shouldRefreshCurrentAlias,
          refetchOnWindowFocus: shouldRefreshCurrentAlias,
        }
      : {}),
    ...(retainedScopeRequested ? { refetchOnMount: "always" as const } : {}),
    staleTime: (query: QuerySnapshot) => {
      if (retainedScopeRequested) return 0;
      const run = query.state.data?.run;
      if (resolveCurrentAlias && !isResolvedCurrentAlias(query)) {
        return RUN_ACTIVE_STALE_MS;
      }
      return hasProducerFinishedAt(run)
        ? RUN_TERMINAL_STALE_MS
        : RUN_ACTIVE_STALE_MS;
    },
    retry: (failureCount: number, error: unknown) =>
      isRuntimeApiNotFound(error) && failureCount < 6,
    retryDelay: (attempt: number) => Math.min(500 * 2 ** attempt, 2_500),
    refetchInterval: (query: QuerySnapshot) => {
      const run = query.state.data?.run;
      // The runs.byId stream requires a validated Core id matching the selector;
      // it cannot establish stable-selector identity or report alias remaps.
      if (resolveCurrentAlias && !isResolvedCurrentAlias(query)) {
        if (run === undefined && isRuntimeApiNotFound(query.state.error)) {
          return RUN_BOOTSTRAP_REFETCH_MS;
        }
        return RUN_ACTIVE_REFETCH_MS;
      }
      if (liveTransport) {
        return false;
      }
      const error = query.state.error;
      if (isRuntimeApiNotFound(error)) {
        return RUN_BOOTSTRAP_REFETCH_MS;
      }
      return hasProducerFinishedAt(run) ? false : RUN_ACTIVE_REFETCH_MS;
    },
  };
}

export function useRunDetails(
  runId: string | undefined,
  options?: RunDetailsOptions,
) {
  const authz = useMaybeAuthz();
  const queryClient = useQueryClient();
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  const currentView = !hasTemporalScope(temporalScope);
  const generation = readAuthSessionGeneration();
  const reviewer =
    currentView &&
    authz?.status === "ready" &&
    authz.sessionGeneration === generation &&
    authz.can("runs.review")
      ? authz.user
      : undefined;
  const retainedScopeReader =
    options?.includeRetainedFabricInputScope &&
    reviewer?.tenant_id &&
    reviewer.cell_id
      ? {
          tenantId: reviewer.tenant_id,
          cellId: reviewer.cell_id,
          userId: reviewer.user_id,
          generation,
        }
      : undefined;

  // The base query shares its cache with readers that only have runs.view.
  const selectReviewScope = useCallback(
    (response: RunDetailsObservation) => {
      if (
        reviewer &&
        matchesReviewScope(response, reviewer) &&
        reviewReaders.get(response) === reviewer
      ) {
        return response;
      }
      return withoutReviewDetails(response, currentView);
    },
    [currentView, reviewer],
  );

  const runOptions = runDetailsQueryOptions(
    runId ?? "unknown",
    options,
    temporalScope,
    retainedScopeReader,
  );
  const query = useQuery({
    ...runOptions,
    enabled:
      Boolean(runId) &&
      (!options?.includeRetainedFabricInputScope ||
        retainedScopeReader !== undefined),
    queryFn: async () => {
      const generation = readAuthSessionGeneration();
      const response = await runOptions.queryFn();
      if (
        reviewer &&
        readAuthMeSessionGeneration(reviewer) === generation &&
        readAuthSessionGeneration() === generation
      ) {
        reviewReaders.set(response, reviewer);
      }
      return response;
    },
    select: selectReviewScope,
  });

  const { fetchStatus, refetch, status } = query;
  useEffect(() => {
    if (
      !runId ||
      !reviewer ||
      status !== "success" ||
      fetchStatus !== "idle" ||
      readAuthMeSessionGeneration(reviewer) !== readAuthSessionGeneration()
    ) {
      return;
    }
    const snapshot = queryClient.getQueryData<RunDetailsObservation>(
      runOptions.queryKey,
    );
    if (
      snapshot &&
      matchesReviewScope(snapshot, reviewer) &&
      reviewReaders.get(snapshot) !== reviewer
    ) {
      // Let concurrent base and tab observers join the same verification read.
      void refetch({ cancelRefetch: false });
    }
  }, [
    fetchStatus,
    queryClient,
    refetch,
    reviewer,
    runId,
    runOptions.queryKey,
    status,
  ]);

  if (!query.data || (status === "success" && fetchStatus === "idle")) {
    return query;
  }
  const visibleData = withoutReviewDetails(query.data, currentView);
  return visibleData === query.data ? query : { ...query, data: visibleData };
}
