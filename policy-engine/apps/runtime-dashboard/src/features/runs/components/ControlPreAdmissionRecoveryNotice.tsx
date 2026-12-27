import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { z } from "zod";

import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import type { ControlPreAdmissionRecoveryData } from "@/api/hooks/useControlPreAdmissionRecovery";
import {
  useControlJobStatus,
  type ControlJobResponse,
} from "@/api/hooks/useControlJobStatus";
import { queryKeys, type ControlJobStatusScope } from "@/api/queryKeys";
import { useControlPlaneMutation } from "@/api/useControlPlaneMutation";
import { runDetailsQueryOptions } from "@/api/hooks/useRunDetails";
import {
  matchedNlJob,
  nlJobScope,
  scopedAttempt,
} from "@/features/runs/api/currentNlJob";
import {
  programPlanning,
  type ProgramChoice,
} from "@/features/runs/api/programPlanning";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  coreArtifactRefSchema,
  sameCoreArtifactRefView,
} from "@/shared/lib/domain/evidence";
import { asRecord } from "@/shared/lib/parsing";

function selectedFailedOutput(job: ControlJobResponse | null) {
  if (job?.state !== "failed") return null;
  const progress = asRecord(job.progress);
  const partial = asRecord(progress?.partial_candidate_simulation);
  const coreRunId = progress?.core_run_id;
  const attempt = progress?.core_run_attempt;
  const failedStage = partial?.failed_stage;
  if (
    progress?.job_id !== job.job_id ||
    progress.run_id !== job.run_id ||
    progress.core_terminal_status !== "error" ||
    typeof coreRunId !== "string" ||
    coreRunId.trim().length === 0 ||
    coreRunId === job.run_id ||
    typeof attempt !== "number" ||
    !Number.isSafeInteger(attempt) ||
    attempt < 1 ||
    progress.attempt !== attempt ||
    partial?.artifact_status !== "resolved" ||
    partial.authority_purpose !== "candidate_scenario_n5_only" ||
    partial.cycle_completed !== false ||
    partial.publication_authority !== false ||
    (failedStage !== "value_projection" && failedStage !== "revision")
  ) {
    return null;
  }
  const execution = coreArtifactRefSchema.safeParse(partial.execution_ref);
  const result = coreArtifactRefSchema.safeParse(partial.simulation_result_ref);
  if (
    !execution.success ||
    !result.success ||
    !execution.data.manifest_profile_sha256 ||
    !result.data.manifest_profile_sha256
  ) {
    return null;
  }
  return {
    coreRunId,
    failedStage,
    execution: execution.data,
    result: result.data,
  };
}

const continuationAttemptSchema = z
  .number()
  .int()
  .positive()
  .refine(Number.isSafeInteger);

const profiledJsonArtifactRefSchema = coreArtifactRefSchema
  .extend({
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  })
  .strict();

const n5CheckpointRefSchema = profiledJsonArtifactRefSchema
  .extend({
    kind: z.literal("runtime.control.nl_candidate_n5_checkpoint"),
  })
  .strict();
const n5SimulationResultRefSchema = profiledJsonArtifactRefSchema
  .extend({
    kind: z.literal("polisyos.runtime.joint_simulation_result"),
  })
  .strict();

const candidateContinuationSchema = z.discriminatedUnion("status", [
  z
    .object({
      status: z.enum(["pause_available", "pause_requested"]),
      originating_attempt: continuationAttemptSchema,
    })
    .strict(),
  z
    .object({
      status: z.literal("paused"),
      originating_attempt: continuationAttemptSchema,
      checkpoint_ref: n5CheckpointRefSchema,
      simulation_result_ref: n5SimulationResultRefSchema,
      authority_purpose: z.literal("candidate_scenario_n5_only"),
    })
    .strict(),
]);

function selectedCandidateContinuation(job: ControlJobResponse | null) {
  if (!job || job.kind !== "natural_language_run") return null;
  const result = candidateContinuationSchema.safeParse(
    job.candidate_continuation,
  );
  if (!result.success) return null;
  if (job.state === "running" && result.data.status !== "paused") {
    return result.data;
  }
  if (job.state === "paused" && result.data.status === "paused") {
    return result.data;
  }
  return null;
}

type CandidateContinuationMutation = Readonly<{
  jobId: string;
  originatingAttempt: number;
  scope: ControlJobStatusScope;
}>;

function sameStatusScope(
  left: ControlJobStatusScope,
  right: ControlJobStatusScope,
) {
  return (
    left.tenantId === right.tenantId &&
    left.cellId === right.cellId &&
    left.userId === right.userId &&
    left.sessionGeneration === right.sessionGeneration
  );
}

function sameContinuationSelection(
  variables: CandidateContinuationMutation | undefined,
  selection: CandidateContinuationMutation | null,
) {
  return (
    variables !== undefined &&
    selection !== null &&
    variables.jobId === selection.jobId &&
    variables.originatingAttempt === selection.originatingAttempt &&
    sameStatusScope(variables.scope, selection.scope)
  );
}

function continuationOperationId(
  action: "pause" | "resume",
  jobId: string,
  originatingAttempt: number,
) {
  return `runtime-dashboard:${action}:${jobId}:${originatingAttempt}`;
}

async function requestCandidatePause({
  jobId,
  originatingAttempt,
}: CandidateContinuationMutation): Promise<ControlJobResponse> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/jobs/{job_id}/pause",
    {
      params: { path: { job_id: jobId } },
      body: {
        expected_attempt: originatingAttempt,
        operation_id: continuationOperationId(
          "pause",
          jobId,
          originatingAttempt,
        ),
      },
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to request a candidate checkpoint pause",
    );
  }
  return data;
}

async function requestCandidateResume({
  jobId,
  originatingAttempt,
  checkpointRef,
}: CandidateContinuationMutation & {
  checkpointRef: z.infer<typeof n5CheckpointRefSchema>;
}): Promise<ControlJobResponse> {
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/jobs/{job_id}/resume",
    {
      params: { path: { job_id: jobId } },
      body: {
        expected_attempt: originatingAttempt,
        operation_id: continuationOperationId(
          "resume",
          jobId,
          originatingAttempt,
        ),
        checkpoint_ref: checkpointRef,
      },
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to resume the selected candidate run",
    );
  }
  return data;
}

export function ControlPreAdmissionRecoveryNotice({
  data,
  error,
  onChooseProgram,
  choiceDisabled = false,
}: {
  onChooseProgram?: ((choice: ProgramChoice) => void) | undefined;
  choiceDisabled?: boolean;
  data: ControlPreAdmissionRecoveryData | null;
  error: unknown;
}) {
  const { t, label } = useI18n();
  const authz = useMaybeAuthz();
  const statusScope = nlJobScope(authz);
  // The parent is a retry source only. Never attach it as the child's receipt.
  const retryParent =
    data && !data.attempt && data.record.idempotencyKey
      ? data.retryParent
      : null;
  const attempt = scopedAttempt(
    data && retryParent ? { ...data, attempt: retryParent } : data,
    error,
    statusScope,
  );
  const recoveredRunId =
    attempt?.status === "admitted" && attempt.job_id ? attempt.run_id : null;
  const canReadRuns = statusScope !== null && authz?.can("runs.view") === true;
  const jobStatus = useControlJobStatus(
    recoveredRunId && canReadRuns ? attempt?.job_id : null,
    statusScope,
  );
  const currentJob =
    recoveredRunId &&
    canReadRuns &&
    jobStatus.isSuccess &&
    jobStatus.isFetchedAfterMount &&
    !jobStatus.isFetching
      ? matchedNlJob(jobStatus.data, attempt?.job_id, recoveredRunId)
      : null;
  const candidateContinuation = selectedCandidateContinuation(currentJob);
  const pausedContinuation =
    candidateContinuation?.status === "paused" ? candidateContinuation : null;
  const canManageRuns =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    authz.can("runs.launch");
  const canRequestPause =
    canManageRuns &&
    currentJob?.state === "running" &&
    candidateContinuation?.status === "pause_available";
  const canResume =
    canManageRuns &&
    currentJob?.state === "paused" &&
    pausedContinuation !== null;
  const pauseRequest =
    statusScope !== null &&
    currentJob?.state === "running" &&
    candidateContinuation?.status === "pause_available"
      ? {
          jobId: currentJob.job_id,
          originatingAttempt: candidateContinuation.originating_attempt,
          scope: statusScope,
        }
      : null;
  const resumeRequest =
    statusScope !== null &&
    currentJob?.state === "paused" &&
    pausedContinuation !== null
      ? {
          jobId: currentJob.job_id,
          originatingAttempt: pausedContinuation.originating_attempt,
          checkpointRef: pausedContinuation.checkpoint_ref,
          scope: statusScope,
        }
      : null;
  const queryClient = useQueryClient();
  const invalidateCurrentStatus = (
    selectedJobId: string,
    selectedScope: ControlJobStatusScope,
  ) => {
    void queryClient.invalidateQueries({
      queryKey: queryKeys.controlJobStatus(selectedJobId, selectedScope),
      exact: true,
    });
  };
  const pauseMutation = useControlPlaneMutation<
    ControlJobResponse,
    CandidateContinuationMutation
  >({
    mutationId: "control.job.pause_after_candidate_n5",
    mutationFn: requestCandidatePause,
    blockWhenOffline: true,
    onSettled: (_data, _error, variables) => {
      invalidateCurrentStatus(variables.jobId, variables.scope);
    },
  });
  const resumeMutation = useControlPlaneMutation<
    ControlJobResponse,
    CandidateContinuationMutation & {
      checkpointRef: z.infer<typeof n5CheckpointRefSchema>;
    }
  >({
    mutationId: "control.job.resume_candidate_n5",
    mutationFn: requestCandidateResume,
    blockWhenOffline: true,
    onSettled: (_data, _error, variables) => {
      invalidateCurrentStatus(variables.jobId, variables.scope);
    },
  });
  const pauseMutationMatchesCurrent = sameContinuationSelection(
    pauseMutation.variables,
    pauseRequest,
  );
  const resumeMutationMatchesCurrent =
    sameContinuationSelection(resumeMutation.variables, resumeRequest) &&
    resumeMutation.variables !== undefined &&
    resumeRequest !== null &&
    sameCoreArtifactRefView(
      resumeMutation.variables.checkpointRef,
      resumeRequest.checkpointRef,
    );
  const pausePendingForCurrent =
    pauseMutation.isPending && pauseMutationMatchesCurrent;
  const resumePendingForCurrent =
    resumeMutation.isPending && resumeMutationMatchesCurrent;
  const continuationActionNotObserved =
    (pauseMutation.isError &&
      pauseMutationMatchesCurrent &&
      currentJob?.state === "running" &&
      candidateContinuation?.status === "pause_available") ||
    (resumeMutation.isError &&
      resumeMutationMatchesCurrent &&
      currentJob?.state === "paused" &&
      pausedContinuation !== null);
  const completedJob = currentJob?.state === "completed";
  const partial = selectedFailedOutput(currentJob);
  const lookupRunId = completedJob
    ? recoveredRunId
    : (partial?.coreRunId ?? null);
  const runAccess = useQuery({
    ...runDetailsQueryOptions(lookupRunId ?? "unknown"),
    queryKey: [
      "control",
      "pre-admission-recovered-run-access",
      authz?.user?.tenant_id,
      authz?.user?.cell_id,
      authz?.user?.user_id,
      authz?.sessionGeneration,
      attempt?.attempt_id,
      lookupRunId,
    ],
    enabled: lookupRunId !== null,
    refetchOnMount: "always",
    refetchInterval: false,
    staleTime: 0,
  });
  if (data === null && !error) return null;
  const status = attempt?.status ?? "unknown";
  const attemptId = attempt?.attempt_id;
  const jobId = attempt?.job_id;
  const runId = attempt?.run_id;
  const events = attempt?.producer_event_ids ?? [];
  const readableRun = runAccess.data?.run;
  const selectedRunId = readableRun?.run_id;
  const currentRunRead =
    lookupRunId !== null &&
    runAccess.isSuccess &&
    runAccess.isFetchedAfterMount &&
    !runAccess.isFetching &&
    readableRun !== undefined &&
    typeof selectedRunId === "string" &&
    selectedRunId.trim().length > 0 &&
    readableRun.tenant_id === authz?.user?.tenant_id &&
    readableRun.cell_id === authz?.user?.cell_id &&
    readableRun.control_job_id === attempt?.job_id;
  const projection = readableRun?.candidate_simulation;
  const canOpenPartial =
    currentRunRead &&
    partial !== null &&
    selectedRunId === partial.coreRunId &&
    readableRun.status === "error" &&
    projection?.schema_version ===
      "policyos.runtime.run_failed_candidate_simulation_projection.v1" &&
    projection.run_id === partial.coreRunId &&
    projection.artifact_status === "resolved" &&
    projection.failed_stage === partial.failedStage &&
    sameCoreArtifactRefView(projection.source_ref, partial.execution) &&
    projection.n5_observations.some(
      (observation) =>
        observation.result_body_status === "resolved" &&
        observation.result_body != null &&
        sameCoreArtifactRefView(
          observation.n5_execution_ref,
          partial.execution,
        ) &&
        sameCoreArtifactRefView(
          observation.simulation_result_ref,
          partial.result,
        ),
    );
  const canOpenCompleted =
    currentRunRead &&
    completedJob &&
    selectedRunId === asRecord(currentJob?.progress)?.core_run_id;
  const canOpenRun = canOpenCompleted || canOpenPartial;
  const program =
    canOpenCompleted && currentJob ? programPlanning(currentJob) : null;
  const choose =
    canManageRuns && attempt?.effective_execution_profile === "dev"
      ? onChooseProgram
      : undefined;

  return (
    <section
      aria-live="polite"
      className="rounded-xl border border-amber-500/40 bg-amber-50/70 p-4 text-sm"
      data-testid="control-pre-admission-recovery"
      role="status"
    >
      <h3 className="font-semibold">{t("common.admissionRecovery.title")}</h3>
      <p className="mt-1">
        {error
          ? t("common.admissionRecovery.unverified")
          : retryParent && attempt
            ? t("common.admissionRecovery.program.pendingChoice")
            : attempt
              ? t("common.admissionRecovery.serverObserved")
              : t("common.admissionRecovery.pending")}
      </p>
      <dl className="mt-3 grid gap-1">
        <div>
          <dt className="inline font-medium">
            {t("common.admissionRecovery.status")}:{" "}
          </dt>
          <dd className="inline" data-testid="pre-admission-recovery-status">
            {status}
          </dd>
        </div>
        {currentJob ? (
          <div>
            <dt className="inline font-medium">
              {t("controlJob.execution")}:{" "}
            </dt>
            <dd className="inline" data-testid="recovery-job-execution">
              {label("runStatuses", currentJob.state, currentJob.state)}
            </dd>
          </div>
        ) : null}
        {attemptId ? (
          <div>
            <dt className="inline font-medium">
              {t("common.admissionRecovery.attempt")}:{" "}
            </dt>
            <dd className="inline">{attemptId}</dd>
          </div>
        ) : null}
        {runId ? (
          <div>
            <dt className="inline font-medium">
              {t("common.admissionRecovery.run")}:{" "}
            </dt>
            <dd className="inline">{runId}</dd>
          </div>
        ) : null}
        {jobId ? (
          <div>
            <dt className="inline font-medium">
              {t("common.admissionRecovery.job")}:{" "}
            </dt>
            <dd className="inline">{jobId}</dd>
          </div>
        ) : null}
        {events.length > 0 ? (
          <div>
            <dt className="font-medium">
              {t("common.admissionRecovery.producerEvents")}
            </dt>
            <dd>
              <ul className="list-disc pl-5">
                {events.map((eventId) => (
                  <li key={eventId}>{eventId}</li>
                ))}
              </ul>
            </dd>
          </div>
        ) : null}
        {candidateContinuation?.status === "pause_requested" ? (
          <p data-testid="candidate-pause-requested">
            {t("common.admissionRecovery.continuation.pauseRequested")}
          </p>
        ) : null}
        {pausedContinuation ? (
          <>
            <p data-testid="candidate-paused-after-n5">
              {t("common.admissionRecovery.continuation.pausedAfterN5")}
            </p>
            <div>
              <dt className="inline font-medium">
                {t("common.admissionRecovery.continuation.selectedCheckpoint")}
                :{" "}
              </dt>
              <dd
                className="inline"
                data-testid="candidate-selected-checkpoint"
              >
                <code>{pausedContinuation.checkpoint_ref.artifact_id}</code>
              </dd>
            </div>
          </>
        ) : currentJob?.state === "paused" ? (
          <p data-testid="candidate-checkpoint-unavailable">
            {t("common.admissionRecovery.continuation.checkpointUnavailable")}
          </p>
        ) : null}
      </dl>
      {program?.kind === "limited" ? (
        <div className="mt-3 space-y-1">
          <p>{t("common.admissionRecovery.program.limited")}</p>
          {program.unresolved.length > 0 && (
            <p>
              {t("common.admissionRecovery.program.unresolved")} ·{" "}
              {program.unresolved.join(", ")}
            </p>
          )}
        </div>
      ) : null}
      {program?.kind === "review" ? (
        <div className="mt-3 space-y-2">
          <h4 className="font-semibold">
            {t("common.admissionRecovery.program.review")}
          </h4>
          <p>{t(`common.admissionRecovery.program.${program.relation}`)}</p>
          {choose && !retryParent && (
            <p>{t("common.admissionRecovery.program.exact")}</p>
          )}
          <ol className="list-decimal space-y-2 pl-5">
            {program.choices.map((choice) => {
              const members = choice.member_ids.join(" + ");
              return (
                <li key={JSON.stringify(choice.member_ids)}>
                  <span className="break-words">{members}</span>
                  {choose && (
                    <button
                      type="button"
                      className="ml-2 rounded-md border px-3 py-2 font-medium disabled:opacity-60"
                      disabled={choiceDisabled}
                      aria-label={`${t("common.admissionRecovery.program.choose")} · ${members}`}
                      onClick={() => choose(choice)}
                    >
                      {t("common.admissionRecovery.program.choose")}
                    </button>
                  )}
                </li>
              );
            })}
          </ol>
        </div>
      ) : null}
      {program?.kind === "selected" ? (
        <div className="mt-3 space-y-2">
          <h4 className="font-semibold">
            {t("common.admissionRecovery.program.selected")}
          </h4>
          <p className="break-words">{program.choice.member_ids.join(" + ")}</p>
          <dl className="space-y-1">
            <div>
              <dt>{t("common.admissionRecovery.program.parent")}</dt>
              <dd className="break-all">{program.choice.parent_job_id}</dd>
            </div>
            <div>
              <dt>{t("common.admissionRecovery.program.source")}</dt>
              <dd className="break-all">{program.selectionRef.artifact_id}</dd>
            </div>
            <div>
              <dt>{t("common.admissionRecovery.program.profile")}</dt>
              <dd className="break-all">
                {program.selectionRef.manifest_profile_sha256}
              </dd>
            </div>
          </dl>
        </div>
      ) : null}
      {canRequestPause && pauseRequest ? (
        <button
          className="mt-3 inline-flex rounded-md border border-amber-600/50 px-3 py-2 font-medium disabled:cursor-not-allowed disabled:opacity-60"
          data-testid="candidate-pause-action"
          aria-busy={pausePendingForCurrent}
          disabled={pausePendingForCurrent}
          onClick={() => pauseMutation.mutate(pauseRequest)}
          type="button"
        >
          {t("common.admissionRecovery.continuation.requestPause")}
        </button>
      ) : null}
      {canResume && resumeRequest ? (
        <button
          className="mt-3 inline-flex rounded-md border border-amber-600/50 px-3 py-2 font-medium disabled:cursor-not-allowed disabled:opacity-60"
          data-testid="candidate-resume-action"
          aria-busy={resumePendingForCurrent}
          disabled={resumePendingForCurrent}
          onClick={() => resumeMutation.mutate(resumeRequest)}
          type="button"
        >
          {t("common.admissionRecovery.continuation.resumeSameRun")}
        </button>
      ) : null}
      {continuationActionNotObserved ? (
        <p className="mt-2" data-testid="candidate-continuation-action-error">
          {t("common.requestFailed")}
        </p>
      ) : null}
      {canOpenPartial ? (
        <div className="mt-2 space-y-1">
          <p>{t("pages.runs.candidateSimulation.retainedAfterFailure")}</p>
          <p>{t("pages.runs.candidateSimulation.cycleIncomplete")}</p>
        </div>
      ) : null}
      {canOpenRun && selectedRunId ? (
        <Link
          className="mt-3 inline-flex rounded-md border border-amber-600/50 px-3 py-2 font-medium"
          to={`/runs/${encodeURIComponent(selectedRunId)}/overview`}
        >
          {t("common.admissionRecovery.openRun")}
        </Link>
      ) : null}
    </section>
  );
}
