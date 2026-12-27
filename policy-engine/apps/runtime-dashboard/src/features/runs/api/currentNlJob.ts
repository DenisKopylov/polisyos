import type { ControlJobStatusScope } from "@/api/queryKeys";
import type { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import type { ControlPreAdmissionRecoveryData } from "@/api/hooks/useControlPreAdmissionRecovery";
import type { ControlJobResponse } from "@/api/hooks/useControlJobStatus";

export function nlJobScope(
  authz: ReturnType<typeof useMaybeAuthz>,
): ControlJobStatusScope | null {
  const verifiedIdentity = authz?.user;
  const tenantId = verifiedIdentity?.tenant_id;
  const cellId = verifiedIdentity?.cell_id;
  const userId = verifiedIdentity?.user_id;
  const sessionGeneration = authz?.sessionGeneration;
  return authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    typeof tenantId === "string" &&
    tenantId.trim().length > 0 &&
    typeof cellId === "string" &&
    cellId.trim().length > 0 &&
    typeof userId === "string" &&
    userId.trim().length > 0 &&
    typeof sessionGeneration === "number" &&
    Number.isSafeInteger(sessionGeneration)
    ? {
        tenantId,
        cellId,
        userId,
        sessionGeneration,
      }
    : null;
}

export function scopedAttempt(
  data: ControlPreAdmissionRecoveryData | null | undefined,
  error: unknown,
  scope: ControlJobStatusScope | null,
) {
  const attempt = data?.attempt;
  return !error &&
    attempt &&
    scope &&
    attempt.owner_binding.tenant_id === scope.tenantId &&
    attempt.owner_binding.cell_id === scope.cellId &&
    attempt.owner_binding.run_id === attempt.run_id
    ? attempt
    : null;
}

export function matchedNlJob(
  job: ControlJobResponse | undefined,
  jobId: string | null | undefined,
  runId: string | null | undefined,
) {
  return jobId &&
    runId &&
    job?.job_id === jobId &&
    job.run_id === runId &&
    job.kind === "natural_language_run"
    ? job
    : null;
}
