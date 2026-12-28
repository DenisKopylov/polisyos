import { useQueryClient } from "@tanstack/react-query";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import {
  controlPreAdmissionRecoveryRepository,
  type ControlPreAdmissionRecoveryScope,
} from "../controlPreAdmissionRecovery";
import {
  captureAuthSessionGuard,
  readAuthSessionGeneration,
} from "@/app/auth/authSession";
import { useVerifiedControlScope } from "../controlOperationIdentity";
import {
  useControlPreAdmissionRecovery,
  verifiedRecoveryScopeForRequest,
} from "./useControlPreAdmissionRecovery";
import type { components } from "../types";
import { useControlPlaneMutation } from "../useControlPlaneMutation";

type GeneratedNaturalLanguageRunRequest =
  components["schemas"]["NaturalLanguageRunRequest"];
type SelectedArtifactRef = components["schemas"]["ArtifactRef-Input"] & {
  media_type: "application/json";
  manifest_profile_sha256: string;
};
type SelectedDataSnapshotRef =
  components["schemas"]["DataSnapshotRef-Input"] & {
    kind: "fabric.data_snapshot";
    media_type: "application/json";
    manifest_profile_sha256: string;
  };

/** Exact local wire type until the canonical OpenAPI types are regenerated. */
export type NaturalLanguageRunRequest = Omit<
  GeneratedNaturalLanguageRunRequest,
  | "data_source"
  | "run_budget_scope"
  | "candidate_acquisition_intent"
  | "value_data_profile_ref"
  | "value_data_unit_id"
  | "model_spec_ref"
  | "policy_spec_ref"
  | "calibration_rule_ref"
> & {
  /** Exact enabled runtime profile selected for this launch. */
  llm_profile_ids?: string[] | null;
  candidate_acquisition_intent?: "bounded_experiment_voi_unknown" | null;
  run_budget_scope?:
    | "hard_total_usd"
    | "metered_paid_producers_and_bounded_candidate"
    | null;
  data_source?:
    | (Omit<components["schemas"]["DataSourceBinding"], "data_snapshot_ref"> & {
        data_snapshot_ref?: string | SelectedDataSnapshotRef | null;
      })
    | null;
  value_data_profile_ref?: SelectedArtifactRef | null;
  value_data_unit_id?: string | null;
  model_spec_ref?: SelectedArtifactRef | null;
  policy_spec_ref?: SelectedArtifactRef | null;
  calibration_rule_ref?: SelectedArtifactRef | null;
};
export type NaturalLanguageRunLaunchRequest = NaturalLanguageRunRequest & {
  /** Reuse only to replay this exact immutable launch intent. */
  idempotencyKey?: string;
};
export type RunLaunchResponse = components["schemas"]["RunLaunchResponse"];
export type RunLaunchWithAdmissionAttempt = RunLaunchResponse & {
  pre_admission_attempt_id?: string;
};

async function launchNlRun(
  body: NaturalLanguageRunRequest,
  idempotencyKey: string,
): Promise<RunLaunchWithAdmissionAttempt> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/runs/nl",
    {
      // The server schema already accepts typed profile refs; API5 regenerates
      // this client contract from the source DTO in the next source boundary.
      body: body as GeneratedNaturalLanguageRunRequest,
      params: { header: { "Idempotency-Key": idempotencyKey } },
    },
  );
  if (error || !response.ok || !data) {
    const launchError = createRuntimeApiError(
      response,
      error,
      "Failed to launch natural-language run",
    );
    const payloadAttemptId =
      typeof error === "object" &&
      error !== null &&
      "pre_admission_attempt_id" in error &&
      typeof error.pre_admission_attempt_id === "string"
        ? error.pre_admission_attempt_id
        : null;
    const attemptId =
      response.headers.get("X-Control-Admission-Attempt-ID") ??
      payloadAttemptId;
    if (attemptId !== null) {
      Object.assign(launchError, { preAdmissionAttemptId: attemptId });
    } else if (
      response.status >= 400 &&
      response.status < 500 &&
      !response.redirected &&
      response.headers.get("X-Control-Pre-Admission-Outcome") === "not_created"
    ) {
      Object.assign(launchError, { preAdmissionNoAttempt: true });
    }
    throw launchError;
  }
  const attemptId = response.headers.get("X-Control-Admission-Attempt-ID");
  return {
    ...data,
    ...(attemptId ? { pre_admission_attempt_id: attemptId } : {}),
  };
}

export function useLaunchNlRun(scope: ControlPreAdmissionRecoveryScope | null) {
  const queryClient = useQueryClient();
  const verifiedScope = useVerifiedControlScope();
  const renderedSessionGeneration = readAuthSessionGeneration();
  const effectiveScope = verifiedRecoveryScopeForRequest(scope, verifiedScope);
  const recovery = useControlPreAdmissionRecovery(effectiveScope);
  const mutation = useControlPlaneMutation<
    RunLaunchWithAdmissionAttempt,
    NaturalLanguageRunLaunchRequest
  >({
    blockWhenOffline: true,
    errorToast: {
      title: "Natural-language launch failed",
      description: "Existing run data remains unchanged.",
      tone: "error",
    },
    mutationId: "runs.launch.nl",
    mutationFn: async (input) => {
      if (
        effectiveScope === null ||
        renderedSessionGeneration !== readAuthSessionGeneration()
      ) {
        throw new Error("control_operation_scope_not_established");
      }
      const requireCurrentSession = captureAuthSessionGuard();
      requireCurrentSession();
      const { idempotencyKey, ...body } = input;
      const record = await controlPreAdmissionRecoveryRepository.claim(
        effectiveScope,
        body,
        idempotencyKey,
      );
      requireCurrentSession();
      if (record.idempotencyKey === null) {
        throw new Error("control_pre_admission_recovery_key_missing");
      }
      const stableIdempotencyKey = record.idempotencyKey;
      const recoveryQueryKey =
        queryKeys.controlPreAdmissionRecovery(effectiveScope);
      try {
        requireCurrentSession();
        const result = await launchNlRun(body, stableIdempotencyKey);
        requireCurrentSession();
        if (result.pre_admission_attempt_id) {
          await controlPreAdmissionRecoveryRepository.rememberAttemptId(
            effectiveScope,
            result.pre_admission_attempt_id,
            record,
          );
          requireCurrentSession();
        }
        return result;
      } catch (error) {
        requireCurrentSession();
        const attemptId =
          typeof error === "object" &&
          error !== null &&
          "preAdmissionAttemptId" in error &&
          typeof error.preAdmissionAttemptId === "string"
            ? error.preAdmissionAttemptId
            : null;
        if (attemptId) {
          await controlPreAdmissionRecoveryRepository.rememberAttemptId(
            effectiveScope,
            attemptId,
            record,
          );
          requireCurrentSession();
        } else if (
          typeof error === "object" &&
          error !== null &&
          "preAdmissionNoAttempt" in error &&
          error.preAdmissionNoAttempt === true
        ) {
          await controlPreAdmissionRecoveryRepository.releaseKnownNoAttempt(
            effectiveScope,
            body,
            stableIdempotencyKey,
            record.claimId,
          );
          requireCurrentSession();
        }
        throw error;
      } finally {
        void queryClient.invalidateQueries({ queryKey: recoveryQueryKey });
      }
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.runsRoot() });
    },
    successToast: (data) => ({
      title:
        data.status === "accepted"
          ? "Scenario launch accepted"
          : "Scenario launch rejected",
      description: data.message,
      tone: data.status === "accepted" ? "success" : "warning",
    }),
  });
  return { ...mutation, recovery };
}
