import { runtimeApiClient } from "../client";
import { useControlOperation } from "../controlOperationIdentity";
import { createRuntimeApiError } from "../http";
import type { components } from "../types";
import { useControlPlaneMutation } from "../useControlPlaneMutation";

export type LexTriggerRequest = components["schemas"]["LexTriggerRequest"];
export type LexTriggerResponse = components["schemas"]["LexTriggerResponse"];

async function triggerLexPipeline(
  body: LexTriggerRequest,
  idempotencyKey: string,
): Promise<LexTriggerResponse> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/lex/trigger",
    {
      body,
      headers: { "Idempotency-Key": idempotencyKey },
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to trigger Lex pipeline",
    );
  }
  return data as LexTriggerResponse;
}

export function useLexTrigger() {
  const dispatch = useControlOperation();
  return useControlPlaneMutation({
    blockWhenOffline: true,
    mutationId: "lex.trigger",
    mutationFn: (body: LexTriggerRequest) =>
      dispatch("lex.trigger", body, triggerLexPipeline),
    retry: false,
  });
}
