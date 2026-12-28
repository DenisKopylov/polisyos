import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Card } from "@polisyos/atlas-ui";

import { controlPreAdmissionRecoveryRepository } from "@/api/controlPreAdmissionRecovery";
import { useVerifiedControlScope } from "@/api/controlOperationIdentity";
import { fetchControlPreAdmissionAttemptStatus } from "@/api/hooks/useControlPreAdmissionAttemptStatus";
import { queryKeys } from "@/api/queryKeys";
import { useControlJobStatus } from "@/api/hooks/useControlJobStatus";
import {
  useControlPreAdmissionRecovery,
  verifiedRecoveryScopeForRequest,
} from "@/api/hooks/useControlPreAdmissionRecovery";
import {
  captureAuthSessionGuard,
  readAuthSessionGeneration,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import {
  matchedNlJob,
  nlJobScope,
  scopedAttempt,
} from "@/features/runs/api/currentNlJob";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { hasTemporalScope } from "@/shared/lib/domain/temporal";
import { asRecord } from "@/shared/lib/parsing";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";

// Navigation state is a hint. Only an admitted receipt in this session can
// identify the job to read. The job never authorizes the run or supplies its ID.
export function launchedJobId(state: unknown, runId: string): string | null {
  const launch = asRecord(asRecord(state)?.acceptedNlRun);
  const job = launch?.jobId;
  return launch?.runId === runId &&
    typeof job === "string" &&
    job.trim() === job &&
    job
    ? job
    : null;
}

export function launchedAttemptId(
  state: unknown,
  runId: string,
): string | null {
  const launch = asRecord(asRecord(state)?.acceptedNlRun);
  const attempt = launch?.attemptId;
  return launchedJobId(state, runId) &&
    typeof attempt === "string" &&
    /^[a-f0-9]{32}$/.test(attempt)
    ? attempt
    : null;
}

export function LaunchedNlRun({
  runId,
  jobId: expectedJobId,
  attemptId = null,
  waiting,
  completed,
  children,
}: {
  runId: string;
  jobId: string | null;
  attemptId?: string | null;
  waiting: ReactNode;
  completed?: ReactNode;
  children: ReactNode;
}) {
  const { t, label } = useI18n();
  const authz = useMaybeAuthz();
  const verifiedScope = useVerifiedControlScope();
  const cursor = useMaybeTemporalCursor();
  const scope =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    authz.can("runs.view") &&
    authz.sessionGeneration === readAuthSessionGeneration() &&
    !hasTemporalScope(cursor?.committedScope) &&
    !hasTemporalScope(cursor?.effectiveScope)
      ? nlJobScope(authz)
      : null;
  const owner = verifiedRecoveryScopeForRequest(scope, verifiedScope);
  const recovery = useControlPreAdmissionRecovery(owner);
  const attempt = scopedAttempt(recovery.data, recovery.error, scope);
  const current =
    recovery.isSuccess && recovery.isFetchedAfterMount && !recovery.isPaused;
  const matches =
    current &&
    attempt?.status === "admitted" &&
    attempt.run_id === runId &&
    (attemptId === null || attempt.attempt_id === attemptId) &&
    (expectedJobId === null || expectedJobId === attempt.job_id);
  // Another tab can displace the single recovery record. Re-read this tab's
  // attempt without replacing the newer record or accepting navigation data.
  const revision = authz?.user?.auth_session_revision;
  const displaced = Boolean(
    current &&
    owner &&
    revision &&
    attemptId &&
    expectedJobId &&
    !matches &&
    recovery.data?.record?.attemptId !== attemptId,
  );
  const historical = useQuery({
    queryKey: [
      ...queryKeys.controlPreAdmissionAttempt(attemptId ?? ""),
      "displaced",
      displaced ? { scope: owner, revision, expectedJobId, runId } : null,
    ],
    enabled: displaced,
    queryFn: async ({ signal }) => {
      if (!owner || !scope || !attemptId || !expectedJobId) return false;
      if (scope.sessionGeneration !== readAuthSessionGeneration()) return false;
      const requireCurrentSession = captureAuthSessionGuard();
      const response = await fetchControlPreAdmissionAttemptStatus(attemptId);
      signal.throwIfAborted();
      requireCurrentSession();
      if (!response) return false;
      await controlPreAdmissionRecoveryRepository.verifyAdmitted(
        owner,
        response,
        {
          attemptId,
          jobId: expectedJobId,
          runId,
        },
      );
      signal.throwIfAborted();
      requireCurrentSession();
      return readAuthSessionGeneration() === scope.sessionGeneration;
    },
    staleTime: 0,
    refetchOnMount: "always",
    retry: false,
  });
  const rechecked =
    displaced &&
    historical.isSuccess &&
    historical.isFetchedAfterMount &&
    !historical.isPaused &&
    historical.data;
  const jobId = matches ? attempt.job_id : rechecked ? expectedJobId : null;
  const selected = Boolean(jobId);
  const status = useControlJobStatus(jobId, scope);
  if (!scope) return children;
  if (
    recovery.isLoading ||
    (recovery.isFetching && !recovery.isFetchedAfterMount) ||
    (displaced &&
      (historical.isLoading ||
        (historical.isFetching && !historical.isFetchedAfterMount))) ||
    (selected &&
      (status.isLoading || (status.isFetching && !status.isFetchedAfterMount)))
  ) {
    return <Card role="status">{t("common.loading")}</Card>;
  }
  const job =
    selected &&
    status.isSuccess &&
    status.isFetchedAfterMount &&
    !status.isPaused
      ? matchedNlJob(status.data, jobId, runId)
      : null;
  if (job?.state === "pending" || job?.state === "running") return waiting;
  if (
    job?.state === "failed" ||
    job?.state === "cancelled" ||
    job?.state === "paused"
  ) {
    return (
      <Card className="space-y-3" data-testid="nl-launch-stopped">
        <h2>{t("pages.runs.detailTitle", { runId })}</h2>
        <p role="status">
          {t("controlJob.execution")} ·{" "}
          {label("runStatuses", job.state, job.state)}
        </p>
        <Link to="/compose?mode=nl">{t("pages.dashboard.openComposer")}</Link>
      </Card>
    );
  }
  if (job?.state === "completed") return completed ?? children;
  // Preserve real denials for missing, mismatched, or unverifiable receipts.
  return children;
}
