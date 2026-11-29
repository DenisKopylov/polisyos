import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import type { ControlPreAdmissionRecoveryData } from "@/api/hooks/useControlPreAdmissionRecovery";
import { useControlJobStatus } from "@/api/hooks/useControlJobStatus";
import { runDetailsQueryOptions } from "@/api/hooks/useRunDetails";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";

export function ControlPreAdmissionRecoveryNotice({
  data,
  error,
}: {
  data: ControlPreAdmissionRecoveryData | null;
  error: unknown;
}) {
  const { t } = useI18n();
  const authz = useMaybeAuthz();
  const attempt = data?.attempt ?? null;
  const recoveredRunId =
    attempt?.status === "admitted" && attempt.job_id ? attempt.run_id : null;
  const canReadRuns = authz?.status === "ready" && authz.can("runs.view");
  const jobStatus = useControlJobStatus(
    recoveredRunId && canReadRuns && !error ? attempt?.job_id : null,
  );
  const completedJob =
    jobStatus.isSuccess &&
    jobStatus.isFetchedAfterMount &&
    !jobStatus.isFetching &&
    jobStatus.data?.job_id === attempt?.job_id &&
    jobStatus.data?.run_id === recoveredRunId &&
    jobStatus.data?.kind === "natural_language_run" &&
    jobStatus.data?.state === "completed";
  const runAccess = useQuery({
    ...runDetailsQueryOptions(recoveredRunId ?? "unknown"),
    queryKey: [
      "control",
      "pre-admission-recovered-run-access",
      authz?.user?.tenant_id,
      authz?.user?.cell_id,
      authz?.user?.user_id,
      attempt?.attempt_id,
      recoveredRunId,
    ],
    enabled: Boolean(recoveredRunId && canReadRuns && !error && completedJob),
    refetchOnMount: "always",
    refetchInterval: false,
    staleTime: 0,
  });
  if (data === null && !error) return null;
  const record = data?.record ?? null;
  const status = attempt?.status ?? record?.status ?? "unknown";
  const attemptId = attempt?.attempt_id ?? record?.attemptId;
  const jobId = attempt?.job_id ?? record?.jobId;
  const runId = attempt?.run_id ?? record?.runId;
  const events = attempt?.producer_event_ids ?? record?.producerEventIds ?? [];
  const readableRun = runAccess.data?.run;
  const selectedRunId = readableRun?.run_id;
  const canOpenRun =
    !error &&
    recoveredRunId !== null &&
    canReadRuns &&
    completedJob &&
    runAccess.isSuccess &&
    runAccess.isFetchedAfterMount &&
    !runAccess.isFetching &&
    readableRun !== undefined &&
    typeof selectedRunId === "string" &&
    selectedRunId.trim().length > 0 &&
    readableRun.tenant_id === authz?.user?.tenant_id &&
    readableRun.cell_id === authz?.user?.cell_id &&
    readableRun.control_job_id === attempt?.job_id;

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
      </dl>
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
