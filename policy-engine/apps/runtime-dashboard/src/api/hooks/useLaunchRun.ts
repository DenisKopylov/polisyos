import { useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import type { components } from "../types";
import { useControlPlaneMutation } from "../useControlPlaneMutation";

export type WorkflowRunRequest = components["schemas"]["WorkflowRunRequest"];
export type RunLaunchResponse = components["schemas"]["RunLaunchResponse"];

async function launchRun(
  body: WorkflowRunRequest,
  idempotencyKey?: string,
): Promise<RunLaunchResponse> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/runs",
    {
      body,
      ...(idempotencyKey
        ? { params: { header: { "Idempotency-Key": idempotencyKey } } }
        : {}),
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to launch workflow run",
    );
  }
  return data as RunLaunchResponse;
}

export function useLaunchRun() {
  const queryClient = useQueryClient();
  const pendingWorkspaceLaunch = useRef<{ digest: string; key: string } | null>(
    null,
  );
  return useControlPlaneMutation({
    blockWhenOffline: true,
    errorToast: {
      title: "Run launch failed",
      description: "Existing run data remains unchanged.",
      tone: "error",
    },
    mutationId: "runs.launch",
    mutationFn: async (body: WorkflowRunRequest) => {
      if (
        body.params?.workspace_operation_id !==
          "phase2.refine.layer2_s2_design_search" ||
        !body.params.design_workspace_base_run ||
        !body.data_source?.data_snapshot_ref
      ) {
        return launchRun(body);
      }
      const requestBytes = new TextEncoder().encode(JSON.stringify(body));
      const hash = await globalThis.crypto.subtle.digest(
        "SHA-256",
        requestBytes,
      );
      const digest = Array.from(new Uint8Array(hash), (byte) =>
        byte.toString(16).padStart(2, "0"),
      ).join("");
      const retained = pendingWorkspaceLaunch.current;
      const attempt =
        retained?.digest === digest
          ? retained
          : {
              digest,
              key: `workspace-${globalThis.crypto.randomUUID()}-${digest}`,
            };
      pendingWorkspaceLaunch.current = attempt;
      const response = await launchRun(body, attempt.key);
      if (pendingWorkspaceLaunch.current === attempt) {
        pendingWorkspaceLaunch.current = null;
      }
      return response;
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.runsRoot() });
    },
    successToast: (data) => ({
      title:
        data.status === "accepted" ? "Run launch accepted" : "Run rejected",
      description: data.message,
      tone: data.status === "accepted" ? "success" : "warning",
    }),
  });
}
