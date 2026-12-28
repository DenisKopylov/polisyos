import { useQuery } from "@tanstack/react-query";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import {
  runModelInputUseN5SuccessorResponseSchema,
  type RunModelInputUseActionsProjection,
  type RunModelInputUseN5SuccessorProjection,
} from "../validators";

async function fetchRunModelInputUseN5Result(
  runId: string,
  actionJobId: string,
  expectedGeneration: number,
  signal: AbortSignal,
): Promise<RunModelInputUseN5SuccessorProjection> {
  if (readAuthSessionGeneration() !== expectedGeneration) {
    throw new Error("Model-input result reader session changed");
  }

  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}/model-input-use/{job_id}/n5-result",
    {
      cache: "no-store",
      params: {
        path: {
          run_id: runId,
          job_id: actionJobId,
        },
      },
      signal,
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load model-input use result for ${actionJobId}`,
    );
  }

  const parsed = runModelInputUseN5SuccessorResponseSchema.parse(data);
  if (
    parsed.result.run_id !== runId ||
    parsed.result.action_job_id !== actionJobId ||
    readAuthSessionGeneration() !== expectedGeneration
  ) {
    throw new Error("Model-input use result does not match its request scope");
  }
  return parsed.result;
}

export function useRunModelInputUseN5Result(
  inventory: RunModelInputUseActionsProjection | undefined,
  selectedActionJobId: string | null,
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
  const selectedAction = inventory?.actions.find(
    (action) => action.action_job_id === selectedActionJobId,
  );
  const runId = inventory?.run_id ?? "unselected-run";
  const actionJobId = selectedAction?.action_job_id ?? "unselected-action";

  const query = useQuery({
    queryKey: queryKeys.runModelInputUseN5Result(
      runId,
      actionJobId,
      readerScope,
      temporalScope,
    ),
    queryFn: ({ signal }) => {
      if (!readerScope) {
        throw new Error("Model-input result reader is not verified");
      }
      return fetchRunModelInputUseN5Result(
        runId,
        actionJobId,
        readerScope.sessionGeneration,
        signal,
      );
    },
    enabled: Boolean(inventory && selectedAction && readerScope),
    retry: false,
    staleTime: 15_000,
  });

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
    query.fetchStatus === "idle"
      ? query.data
      : undefined;

  return visibleData === query.data
    ? { ...query, authorized: readerStillMatches }
    : { ...query, data: visibleData, authorized: readerStillMatches };
}
