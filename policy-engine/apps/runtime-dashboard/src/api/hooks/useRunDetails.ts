import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect } from "react";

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
  toApiTemporalParams,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError, isRuntimeApiNotFound } from "../http";
import { queryKeys } from "../queryKeys";
import { runDetailsSchema, type AuthMePayload } from "../validators";
import { readAuthMeSessionGeneration } from "./useAuthMe";

async function fetchRunDetails(
  runId: string,
  temporalScope?: TemporalScope | null,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}",
    {
      cache: "no-store",
      params: {
        path: {
          run_id: runId,
        },
        query: toApiTemporalParams(temporalScope),
      },
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(response, error, `Failed to load run ${runId}`);
  }
  return runDetailsSchema.parse(data);
}

type RunDetailsObservation = Awaited<ReturnType<typeof fetchRunDetails>>;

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
  if (!run.conditional_transport_candidate && !hideMethodSelection) {
    return response;
  }

  const visibleRun = { ...run };
  delete visibleRun.conditional_transport_candidate;
  if (hideMethodSelection) delete visibleRun.method_execution_selection;
  return { ...response, run: visibleRun };
}

export function runDetailsQueryOptions(
  runId: string,
  options?: { liveTransport?: boolean; resolveCurrentAlias?: boolean },
  temporalScope?: TemporalScope | null,
) {
  const liveTransport = options?.liveTransport ?? false;
  const resolveCurrentAlias = options?.resolveCurrentAlias ?? false;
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
    run?.source_kind === "core_run" &&
    typeof run.run_id === "string" &&
    run.run_id.trim().length > 0 &&
    run.run_id === runId;
  const isResolvedCurrentAlias = (query: QuerySnapshot) =>
    resolveCurrentAlias &&
    (query.state.error === undefined || query.state.error === null) &&
    isResolvedDirectCoreRun(query.state.data?.run);
  const shouldRefreshCurrentAlias = (query: QuerySnapshot) =>
    resolveCurrentAlias && !isResolvedCurrentAlias(query)
      ? ("always" as const)
      : false;
  return {
    queryKey: queryKeys.run(runId, temporalScope),
    queryFn: () => fetchRunDetails(runId, temporalScope),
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
    staleTime: (query: QuerySnapshot) => {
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
  options?: { liveTransport?: boolean; resolveCurrentAlias?: boolean },
) {
  const authz = useMaybeAuthz();
  const queryClient = useQueryClient();
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  const currentView = !hasTemporalScope(temporalScope);
  const reviewer =
    currentView &&
    authz?.status === "ready" &&
    authz.sessionGeneration === readAuthSessionGeneration() &&
    authz.can("runs.review")
      ? authz.user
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
  );
  const query = useQuery({
    ...runOptions,
    enabled: Boolean(runId),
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
      queryKeys.run(runId, temporalScope),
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
    status,
    temporalScope,
  ]);

  if (!query.data || (status === "success" && fetchStatus === "idle")) {
    return query;
  }
  const visibleData = withoutReviewDetails(query.data, currentView);
  return visibleData === query.data ? query : { ...query, data: visibleData };
}
