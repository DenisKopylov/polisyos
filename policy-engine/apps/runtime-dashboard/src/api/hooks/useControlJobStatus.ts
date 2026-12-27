import { useQuery } from "@tanstack/react-query";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys, type ControlJobStatusScope } from "../queryKeys";
import type { components } from "../types";

export type ControlJobResponse = components["schemas"]["ControlJobResponse"];

async function fetchControlJobStatus(
  jobId: string,
): Promise<ControlJobResponse> {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/control/jobs/{job_id}",
    { cache: "no-store", params: { path: { job_id: jobId } } },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to fetch control job status",
    );
  }
  return data as ControlJobResponse;
}

export function useControlJobStatus(
  jobId: string | null | undefined,
  scope?: ControlJobStatusScope | null,
) {
  return useQuery({
    queryKey: queryKeys.controlJobStatus(jobId ?? "", scope),
    queryFn: () => fetchControlJobStatus(jobId!),
    enabled: Boolean(jobId) && scope !== null,
    // A previous observer cannot establish this session’s current job state.
    ...(scope ? { refetchOnMount: "always" as const } : {}),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      if (state === "pending" || state === "running") {
        return 3000;
      }
      return false;
    },
  });
}
