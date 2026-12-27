import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import { readRunObservation, requireSelectedRun } from "../runIdentity";
import { runWorkflowSchema } from "../validators";

async function fetchRunWorkflow(runId: string) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}/workflow",
    {
      params: {
        path: {
          run_id: runId,
        },
      },
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load workflow for ${runId}`,
    );
  }

  const parsed = runWorkflowSchema.parse(data);
  requireSelectedRun(runId, parsed.workflow.run_id);
  return {
    ...parsed,
    workflow: {
      ...parsed.workflow,
      nodes: parsed.workflow.nodes ?? [],
      edges: parsed.workflow.edges ?? [],
      notes: parsed.workflow.notes ?? [],
    },
  };
}

export function runWorkflowQueryOptions(runId: string) {
  return queryOptions({
    queryKey: queryKeys.runWorkflow(runId),
    queryFn: (context) =>
      readRunObservation(context, () => fetchRunWorkflow(runId)),
  });
}

export function useRunWorkflow(runId: string | undefined, enabled = true) {
  return useQuery({
    ...runWorkflowQueryOptions(runId ?? "unknown"),
    enabled: Boolean(runId) && enabled,
  });
}

export function useSuspenseRunWorkflow(runId: string) {
  return useSuspenseQuery(runWorkflowQueryOptions(runId));
}
