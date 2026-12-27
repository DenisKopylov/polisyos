import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  toApiTemporalParams,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import { readRunObservation } from "../runIdentity";
import { runLineageSchema } from "../validators";

async function fetchRunLineage(
  runId: string,
  temporalScope?: TemporalScope | null,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}/lineage",
    {
      params: {
        path: {
          run_id: runId,
        },
        query: toApiTemporalParams(temporalScope),
      },
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load lineage for ${runId}`,
    );
  }

  const parsed = runLineageSchema.parse(data);
  if (parsed.run_id !== runId) {
    throw new Error("Run lineage response does not match the requested run ID");
  }
  return {
    ...parsed,
    lineage: {
      ...parsed.lineage,
      nodes: parsed.lineage.nodes ?? [],
      edges: parsed.lineage.edges ?? [],
      root_artifact_ids: parsed.lineage.root_artifact_ids ?? [],
      root_artifact_refs: parsed.lineage.root_artifact_refs ?? [],
      missing_artifact_ids: parsed.lineage.missing_artifact_ids ?? [],
      corrupted_artifact_ids: parsed.lineage.corrupted_artifact_ids ?? [],
    },
  };
}

export function runLineageQueryOptions(
  runId: string,
  temporalScope?: TemporalScope | null,
) {
  return queryOptions({
    queryKey: queryKeys.runLineage(runId, temporalScope),
    queryFn: (context) =>
      readRunObservation(context, () => fetchRunLineage(runId, temporalScope)),
  });
}

export function useRunLineage(runId: string | undefined, enabled = true) {
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  return useQuery({
    ...runLineageQueryOptions(runId ?? "unknown", temporalScope),
    enabled: Boolean(runId) && enabled,
  });
}

export function useSuspenseRunLineage(runId: string) {
  const temporalCursor = useMaybeTemporalCursor();
  return useSuspenseQuery(
    runLineageQueryOptions(runId, temporalCursor?.committedScope ?? null),
  );
}
