import { useQueryClient } from "@tanstack/react-query";

import { runtimeApiClient } from "../client";
import { useControlOperation } from "../controlOperationIdentity";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import type { components } from "../types";
import { useControlPlaneMutation } from "../useControlPlaneMutation";

export type IngestRequest = components["schemas"]["IngestRequest"];
export type IngestResponse = components["schemas"]["IngestResponse"];

async function ingestData(
  body: IngestRequest,
  idempotencyKey: string,
): Promise<IngestResponse> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/data/ingest",
    {
      body,
      headers: { "Idempotency-Key": idempotencyKey },
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(response, error, "Failed to ingest data");
  }

  if (!["completed", "partial", "failed"].includes(data.status)) {
    throw new Error("ingestion_result_not_established");
  }
  return data as IngestResponse;
}

export function useIngestData() {
  const queryClient = useQueryClient();
  const dispatch = useControlOperation();
  return useControlPlaneMutation({
    blockWhenOffline: true,
    mutationId: "data.ingest",
    mutationFn: (body: IngestRequest) =>
      // Partial describes dataset coverage. The server has already persisted
      // that response as the terminal result of this invocation.
      dispatch("data.ingest", body, ingestData),
    retry: false,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.cacheStatus() });
    },
  });
}
