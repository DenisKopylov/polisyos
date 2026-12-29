import type { AcquisitionGrowthPayload } from "@polisyos/runtime-api-client";

import type { ControlJobResponse } from "@/api/hooks/useControlJobStatus";
import type {
  AcquisitionDecisionRequestResponseCurrent,
  AcquisitionExecutionResponseCurrent,
  AcquisitionRouteProjection,
} from "@/features/runs/api/acquisitionRouteValidators";
import type { HumanDecisionSubmissionResult } from "@/features/runs/api/useHumanDecisions";
import type { HumanDecisionCreateReceipt } from "@/api/validators";
import { presentRunAcquisitionRoute } from "@/features/runs/domain/acquisitionRoutePresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Badge, Card } from "@polisyos/atlas-ui";

export type AcquisitionExecutionTimelineProps = Readonly<{
  expectedJobId?: string;
  decision?: AcquisitionDecisionRequestResponseCurrent | null;
  execution?: AcquisitionExecutionResponseCurrent | null;
  growthHistory?: AcquisitionGrowthPayload["n13b_history"] | null;
  humanDecision?: HumanDecisionCreateReceipt | null;
  humanDecisionSubmissionKind?: HumanDecisionSubmissionResult["kind"] | null;
  job?: ControlJobResponse | null;
  route: AcquisitionRouteProjection;
}>;

type TimelineFact = Readonly<{
  phase: string;
  raw: Readonly<Record<string, unknown>>;
  receiptRef?: string;
  receiptProfileSha256?: string;
  scope: "run_route" | "global_n13b_history";
  status: string;
}>;

function recordValue(value: unknown): Readonly<Record<string, unknown>> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Readonly<Record<string, unknown>>)
    : {};
}

function jobPhase(job: ControlJobResponse): string {
  const phase = recordValue(job.progress).receipt_phase;
  return typeof phase === "string" ? phase : job.state;
}

function terminalReceiptRef(job: ControlJobResponse): string | undefined {
  const value = recordValue(job.progress).terminal_receipt_ref;
  return typeof value === "string" ? value : undefined;
}

function decisionAction(receipt: HumanDecisionCreateReceipt): string {
  const action = recordValue(receipt.record).action;
  return typeof action === "string" ? action : "recorded";
}

function executionFactPhase(
  execution: AcquisitionExecutionResponseCurrent,
): string {
  // Preserve the original v1 acceptance presentation while exposing phases
  // added by the authorization-refresh response contract.
  return execution.receipt_phase === "requested"
    ? "executing"
    : execution.receipt_phase;
}

function executionFactStatus(
  execution: AcquisitionExecutionResponseCurrent,
): string {
  if (execution.receipt_phase === "authorization_refreshed") {
    return `${execution.status}:${execution.receipt_phase} (recorded renewal; pending)`;
  }
  if (execution.status === "completed") {
    return "completed:terminal (historical execution)";
  }
  return `${execution.status}:${execution.receipt_phase}`;
}

function assertSameCase(
  route: AcquisitionRouteProjection,
  candidate: Readonly<{ route_id?: string; run_id?: string }>,
) {
  if (
    candidate.run_id !== route.run_id ||
    (candidate.route_id !== undefined && candidate.route_id !== route.route_id)
  ) {
    throw new TypeError("DS15-SAME-CASE-MISMATCH");
  }
}

function timelineFacts({
  decision,
  expectedJobId,
  execution,
  growthHistory,
  humanDecision,
  humanDecisionSubmissionKind,
  job,
  route,
}: AcquisitionExecutionTimelineProps): readonly TimelineFact[] {
  const facts: TimelineFact[] = [
    {
      phase: "refusal_with_path",
      raw: route as Readonly<Record<string, unknown>>,
      scope: "run_route",
      status: route.route_status ?? "not_established",
    },
  ];
  if (decision) {
    assertSameCase(route, decision);
    facts.push({
      phase: decision.outcome,
      raw: decision as Readonly<Record<string, unknown>>,
      receiptRef: decision.authority_decision_ref,
      scope: "run_route",
      status: decision.outcome,
    });
  }
  if (humanDecision) {
    assertSameCase(route, humanDecision);
    const custodyExpired = humanDecisionSubmissionKind === "recovered_expired";
    facts.push({
      phase: custodyExpired
        ? "custody_expired"
        : decisionAction(humanDecision) === "approve"
          ? "approved"
          : "decision_recorded",
      raw: humanDecision as Readonly<Record<string, unknown>>,
      receiptRef: humanDecision.record_ref,
      scope: "run_route",
      status: custodyExpired ? "custodyExpired" : decisionAction(humanDecision),
    });
  }
  if (execution) {
    assertSameCase(route, execution);
    if (expectedJobId && execution.job_id !== expectedJobId) {
      throw new TypeError("DS15-SAME-CASE-MISMATCH");
    }
    if (!humanDecision && decision?.outcome !== "decision_available") {
      throw new TypeError("DS15-APPROVAL-WITHOUT-EXECUTION");
    }
    if (
      decision &&
      execution.authority_decision_ref !== decision.authority_decision_ref
    ) {
      // The backend's versioned selected receipt attributes a refreshed action
      // to its current decision; it does not grant permission or execution.
      const hasVersionedExecutionAttribution =
        execution.receipt_phase !== "requested" &&
        execution.selected_receipt_ref != null;
      // Preview and admission are separate persisted decisions. The request
      // binds a fresh acceptance to its independently derived job id.
      const requestedHere =
        execution.receipt_phase === "requested" &&
        decision.outcome === "decision_available" &&
        execution.job_id === expectedJobId;
      if (!hasVersionedExecutionAttribution && !requestedHere) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
    }
    facts.push({
      phase: executionFactPhase(execution),
      raw: execution as Readonly<Record<string, unknown>>,
      receiptRef:
        execution.selected_receipt_ref?.artifact_id ??
        execution.authority_decision_ref,
      receiptProfileSha256:
        execution.selected_receipt_ref?.manifest_profile_sha256 ?? undefined,
      scope: "run_route",
      status: executionFactStatus(execution),
    });
  }
  if (job) {
    if (
      !execution ||
      job.kind !== "acquisition" ||
      job.job_id !== execution.job_id ||
      job.run_id !== route.run_id
    ) {
      throw new TypeError("DS15-SAME-CASE-MISMATCH");
    }
    facts.push({
      phase: jobPhase(job) === "terminal" ? "terminal" : jobPhase(job),
      raw: job as Readonly<Record<string, unknown>>,
      receiptRef: terminalReceiptRef(job),
      scope: "run_route",
      status: `${job.state}:${jobPhase(job)}`,
    });
  }
  if (growthHistory) {
    const disposition =
      growthHistory.quarantine === "raw_terminal" &&
      growthHistory.world_growth === "no_growth"
        ? "quarantined_no_growth"
        : `${growthHistory.world_growth}:${growthHistory.reentry}`;
    facts.push({
      phase: "world_history",
      raw: growthHistory as Readonly<Record<string, unknown>>,
      scope: "global_n13b_history",
      status: disposition,
    });
  }
  return Object.freeze(facts);
}

function artifactHref(receiptRef: string, profileSha256?: string) {
  const base = `/api/v1/artifacts/${encodeURIComponent(receiptRef)}`;
  if (profileSha256 === undefined) return base;
  return `${base}?${new URLSearchParams({ manifest_profile_sha256: profileSha256 })}`;
}

export function AcquisitionExecutionTimeline(
  props: AcquisitionExecutionTimelineProps,
) {
  const { t } = useI18n();
  const facts = timelineFacts(props);
  const latestRouteStatus = facts
    .filter((fact) => fact.scope === "run_route")
    .at(-1)?.status;
  const factStatus = (status: string) =>
    status === "custodyExpired"
      ? t("pages.runs.report.humanDecision.submission.custodyExpiredTimeline")
      : status;
  const routePresentation = presentRunAcquisitionRoute(props.route);
  const historicalCostBasis =
    routePresentation.costMeaning === "historical_prior_paid_basis";
  return (
    <Card
      className="min-w-0 space-y-4"
      data-testid="acquisition-execution-timeline"
    >
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="eyebrow">
            {t("pages.cycleBoard.acquisition.action.eyebrow")}
          </p>
          <h2 className="text-xl font-semibold">
            {t("pages.cycleBoard.acquisition.action.title")}
          </h2>
        </div>
        <Badge kind="warn">{props.route.authority_badge}</Badge>
      </header>

      <div data-testid="acquisition-timeline-time-semantics">
        <TimeSemanticsLabel />
      </div>

      <p className="font-mono text-sm" aria-live="polite">
        {latestRouteStatus}
      </p>

      <ol
        className="space-y-3"
        aria-label={t("pages.cycleBoard.acquisition.action.timelineAria")}
      >
        {facts.map((fact, index) => (
          <li
            className="min-w-0 rounded-md border p-3"
            data-acquisition-phase={fact.phase}
            data-acquisition-scope={fact.scope}
            data-testid="acquisition-timeline-fact"
            key={`${fact.scope}:${fact.phase}:${String(index)}`}
          >
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 [&>*]:max-w-full [&>*]:min-w-0 [&>*]:break-all">
              <strong>
                {fact.scope === "global_n13b_history"
                  ? t(
                      "pages.cycleBoard.acquisition.action.globalHistoryScope",
                    ) + " · "
                  : null}
                {fact.phase}
              </strong>
              <Badge kind={fact.scope === "run_route" ? "outline" : "warn"}>
                {factStatus(fact.status)}
              </Badge>
            </div>
            {fact.phase === "refusal_with_path" ? (
              <dl className="mt-2 grid gap-2 text-sm sm:grid-cols-2">
                <div>
                  <dt>
                    {historicalCostBasis
                      ? t(
                          "pages.cycleBoard.acquisition.route.historicalCostBasis",
                        )
                      : t("pages.cycleBoard.acquisition.action.cost")}
                  </dt>
                  <dd>
                    {historicalCostBasis ? "USD " : ""}
                    {String(
                      props.route.cost_basis.total_amount ?? "not_established",
                    )}
                    {historicalCostBasis
                      ? ` · ${t("pages.cycleBoard.acquisition.route.historicalNotOffer")}`
                      : ""}
                  </dd>
                </div>
                <div>
                  <dt>
                    {t("pages.cycleBoard.acquisition.action.qualification")}
                  </dt>
                  <dd>
                    {props.route.qualification_status} ·{" "}
                    {props.route.qualification_predicate} ·{" "}
                    {props.route.qualification_reason}
                  </dd>
                </div>
                <div>
                  <dt>{t("pages.cycleBoard.acquisition.action.owner")}</dt>
                  <dd>{t("pages.cycleBoard.acquisition.action.ownerValue")}</dd>
                </div>
                <div>
                  <dt>
                    {t(
                      "pages.cycleBoard.acquisition.action.appointmentWouldEstablish",
                    )}
                  </dt>
                  <dd>
                    {t("pages.cycleBoard.acquisition.action.appointmentEffect")}
                  </dd>
                </div>
              </dl>
            ) : null}
            {fact.phase === "world_history" && props.growthHistory ? (
              <p className="mt-2 font-mono text-sm">
                {props.growthHistory.quarantine} ·{" "}
                {props.growthHistory.world_growth} ·{" "}
                {props.growthHistory.reentry} ·{" "}
                {props.growthHistory.epoch_qualification.code}
              </p>
            ) : null}
            {fact.phase !== "world_history" &&
            fact.phase !== "refusal_with_path" ? (
              <p
                className="mt-2 font-mono text-sm"
                data-testid={
                  fact.raw.kind === "acquisition"
                    ? "acquisition-job-phase"
                    : undefined
                }
              >
                {factStatus(fact.status)}
              </p>
            ) : null}
            {fact.receiptRef ? (
              <a
                className="mt-2 block font-mono text-xs break-all underline"
                href={artifactHref(fact.receiptRef, fact.receiptProfileSha256)}
              >
                {fact.receiptRef}
              </a>
            ) : null}
            <pre
              className="mt-2 max-w-full overflow-x-auto text-xs break-all whitespace-pre-wrap"
              data-acquisition-machine-fact={fact.phase}
            >
              {JSON.stringify(fact.raw)}
            </pre>
          </li>
        ))}
      </ol>
    </Card>
  );
}
