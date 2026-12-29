import { useEffect, useMemo, useState, type SubmitEvent } from "react";
import { Link, useParams } from "react-router-dom";

import { useSuspenseArtifactContent } from "@/api/hooks/useArtifactContent";
import { useSuspenseGovernanceDebug } from "@/api/hooks/useGovernanceDebug";
import { useSuspenseRunEvidenceContext } from "@/api/hooks/useRunEvidenceContext";
import { useSuspenseRunTimeline } from "@/api/hooks/useRunTimeline";
import {
  useCreateRunPredictiveCalibration,
  useRunPredictiveCalibration,
  type PredictiveCalibrationRequest,
} from "@/api/hooks/useRunPredictiveCalibration";
import type {
  RunArtifactRef,
  RunDetailsView,
  RunCandidateSimulationCurrentOccurrenceView,
  RunCandidateSourceCurrentProjectionView,
} from "@/api/validators";
import {
  runCandidateSimulationAcquisitionHistoryEntrySchema,
  runCandidateSimulationAcquisitionHistoryEntryV3Schema,
  runCandidateSimulationAcquisitionHistoryEntryV4Schema,
  runCandidateSimulationAcquisitionHistoryEntryV5Schema,
  runCandidateBlockedAcquisitionHistoryEntryV1Schema,
  runNativeGenericAcquisitionHistoryEntryV1Schema,
  runNativeGenericBlockedAcquisitionHistoryEntryV1Schema,
  runCandidateSourceCurrentProjectionSchema,
  supportsPredictiveCalibrationSourceReconciliation,
} from "@/api/validators";
import { isRuntimeApiNotFound } from "@/api/http";
import { usePermission } from "@/app/authz/AuthzProvider";
import { buildArtifactHref } from "@/features/artifacts";
import { useFeatureFlag } from "@/app/providers/FeatureFlagProvider";
import { useRunInspector } from "@/features/runs/context/RunInspectorContext";
import { normalizeGenericCycleSimulation } from "../../domain/genericCycleSimulation";
import { MetricCard } from "@/features/runs/components/MetricCard";
import { ScenarioWorkbench } from "@/features/whatif";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import {
  evidenceArtifactRefKey,
  type EvidenceArtifactRef,
  findRunEvidenceNeed,
  findRunEvidencePlan,
  findRunEvidencePromotion,
  normalizeRunEvidenceContext,
} from "@/shared/lib/domain/evidence";
import { coreRunIdFromDetails } from "@/features/runs/routes/useRunDetailSummary";
import {
  normalizeGovernanceIssues,
  resolveGovernanceBlockerProjection,
} from "@/shared/lib/domain/governance";
import { GovernanceBlockerStatus } from "@/features/runs/components/GovernanceBlockerStatus";
import { governanceBlockerStatusMessage } from "@/features/runs/domain/governanceStatusPresentation";
import {
  formatDate,
  formatDuration,
  formatNumber,
  formatPercent,
} from "@/shared/lib/utils";
import { FeatureAsyncBoundary } from "@/shared/components/FeatureAsyncBoundary";
import {
  markUiMilestone,
  measureUiLatency,
} from "@/shared/telemetry/performance";
import { Badge, Card, EmptyState, PanelSkeleton } from "@polisyos/atlas-ui";
import { AuthoredText } from "@/shared/ui/authored-text";
import { ApiErrorAlert } from "@/shared/ui/ApiErrorAlert";
import { Quantity, untracedDecisionQuantity } from "@/shared/ui/quantity";

import {
  authorityStatusBadgeProps,
  issueOpaqueAuthorityStatusPresentation,
} from "@/shared/ui/AuthorityStatusPresentation";
import { RunExplainabilityPanel } from "@/features/runs/components/RunExplainabilityPanel";
import {
  ModelInputInitialObservationHistory,
  ModelInputUseN5ResultHistory,
} from "@/features/runs/components/ModelInputUseN5ResultHistory";
import { RunOverviewProfileLineage } from "./RunOverviewProfileLineage";

function DecisionPanelContent({
  artifactRef,
}: {
  artifactRef: EvidenceArtifactRef;
}) {
  const artifactId = artifactRef.artifact_id;
  const { t, label } = useI18n();
  const summary = useRunInspector();
  const evaluatorVerdict = summary.pipeline?.evaluator?.verdict;
  const decisionArtifactQuery = useSuspenseArtifactContent(artifactRef, {
    maxBytes: 256 * 1024,
  });
  const decisionArtifact = decisionArtifactQuery.data.artifact;
  const artifactMatchesRef =
    decisionArtifact.artifact_id === artifactRef.artifact_id &&
    (artifactRef.kind == null || decisionArtifact.kind === artifactRef.kind) &&
    (artifactRef.media_type == null ||
      decisionArtifact.media_type === artifactRef.media_type) &&
    (artifactRef.manifest_profile_sha256 == null ||
      decisionArtifact.manifest_profile_sha256 ===
        artifactRef.manifest_profile_sha256);
  const decisionView = decisionArtifact.truncated ? null : summary.decisionView;

  useEffect(() => {
    if (!artifactMatchesRef) {
      return;
    }
    markUiMilestone("runs.overview.decision.ready", {
      routeId: "runs.detail.overview",
      surface: "overview",
    });
    measureUiLatency({
      context: {
        routeId: "runs.detail.overview",
        surface: "overview",
      },
      endMark: "runs.overview.decision.ready",
      metric: "time_to_decision_ms",
    });
  }, [artifactMatchesRef]);

  if (!artifactMatchesRef) {
    return (
      <p role="alert" data-testid="overview-artifact-profile-mismatch">
        {t("pages.runs.artifactProfileMismatch")}
      </p>
    );
  }
  const pipelineDecisionRef = summary.pipeline?.decision_packet_ref;
  const isDecisionPacket =
    (pipelineDecisionRef !== null &&
      pipelineDecisionRef !== undefined &&
      evidenceArtifactRefKey(pipelineDecisionRef) ===
        evidenceArtifactRefKey(artifactRef)) ||
    decisionArtifact.kind === "scientist.decision_packet";
  const readingViewHref = isDecisionPacket
    ? buildArtifactHref(artifactId, {
        tab: "content",
        view: "reading",
        artifactRef,
      })
    : null;

  if (decisionView) {
    return (
      <div className="space-y-4">
        {readingViewHref ? (
          <div className="flex justify-end">
            <Link
              to={readingViewHref}
              data-testid="overview-reading-view-link"
              className="text-accent text-xs font-semibold underline"
            >
              {t("common.readingView")}
            </Link>
          </div>
        ) : null}
        <AuthoredText
          author="drafter"
          timestamp={
            decisionView.generatedAt ??
            summary.run?.finished_at ??
            summary.run?.started_at ??
            undefined
          }
        >
          {decisionView.policySummary}
        </AuthoredText>
        <div className="grid gap-3 md:grid-cols-2">
          <MetricCard
            label={t("pages.runs.evaluator")}
            value={
              <span
                data-testid="overview-evaluator-grade"
                data-owner-verdict-diagnostic={evaluatorVerdict ?? undefined}
              >
                {evaluatorVerdict?.trim()
                  ? evaluatorVerdict
                  : t("common.unknown")}
              </span>
            }
          />
          <MetricCard
            label={t("pages.runs.score", {
              score: formatNumber(summary.decisionScore.point, {
                maximumFractionDigits: 2,
              }),
            })}
            value={
              <Quantity
                value={summary.decisionScore}
                format="percent"
                precision={0}
                data-testid="overview-summary-decision-score"
              />
            }
          />
        </div>
      </div>
    );
  }

  return (
    <div className="bg-surface/75 border-line rounded-2xl border p-4">
      {decisionArtifact.truncated ? (
        <div
          className="border-line bg-surface/80 mb-3 rounded-xl border p-3 text-sm"
          data-testid="overview-artifact-preview-limited"
          role="status"
        >
          {t("pages.runs.artifactPreviewTruncated")}
        </div>
      ) : null}
      {readingViewHref ? (
        <div className="mb-3 flex justify-end">
          <Link
            to={readingViewHref}
            data-testid="overview-reading-view-link"
            className="text-accent text-xs font-semibold underline"
          >
            {t("common.readingView")}
          </Link>
        </div>
      ) : null}
      <p className="font-semibold">
        {label("artifactKinds", decisionArtifact.kind, decisionArtifact.kind)}
      </p>
      <p className="text-muted mt-2 text-sm">
        {formatDuration(summary.run?.duration_ms)} · {decisionArtifact.mode}
      </p>
    </div>
  );
}

function GovernancePanelContent({ runId }: { runId: string }) {
  const { t } = useI18n();
  const governanceQuery = useSuspenseGovernanceDebug(runId);
  const governance = governanceQuery.data.debug;
  const governanceIssues = normalizeGovernanceIssues(governance.issues);
  const blockerProjection = resolveGovernanceBlockerProjection(governance);
  const blockerCount = blockerProjection.blockerCount;
  const transportStatus = String(
    governance.transport_summary?.status ?? "not_available",
  );
  const blockerCountQuantity = untracedDecisionQuantity({
    point: blockerCount,
    metricId: "overview_governance_blocker_count",
    label: governanceBlockerStatusMessage(blockerProjection, t),
    unit: { code: "{blocker}", system: "ucum", display: "blockers" },
  });

  return (
    <>
      <GovernanceBlockerStatus projection={blockerProjection} />
      <div className="grid gap-3 md:grid-cols-2">
        <MetricCard
          label={t("pages.runs.governance")}
          value={<Quantity value={blockerCountQuantity} />}
        />
        <MetricCard label={t("pages.runs.transport")} value={transportStatus} />
      </div>
      <div className="space-y-2">
        {governanceIssues.slice(0, 4).map((issue) => (
          <div
            key={`${issue.code}-${issue.passId ?? "pass"}`}
            className="bg-surface/75 border-line rounded-2xl border p-4"
          >
            <div className="flex items-center justify-between gap-3">
              <strong>{issue.message}</strong>
              <Badge
                {...authorityStatusBadgeProps(
                  issueOpaqueAuthorityStatusPresentation(issue.severity),
                )}
                data-owner-severity={issue.severity ?? undefined}
                data-presentation="owner-label-neutral"
                data-testid={`overview-governance-severity-${issue.code}`}
              >
                {issue.severity ?? t("common.unknown")}
              </Badge>
            </div>
            <p className="text-muted mt-2 text-xs">
              {issue.passId ?? issue.code}
            </p>
          </div>
        ))}
        {governanceIssues.length === 0 ? (
          <EmptyState
            title={t("pages.runs.governanceEmptyTitle")}
            body={t("pages.runs.governanceEmptyBody")}
          />
        ) : null}
      </div>
    </>
  );
}

function EvidencePanelContent({ runId }: { runId: string }) {
  const { t, label } = useI18n();
  const evidenceContextQuery = useSuspenseRunEvidenceContext(runId);
  const evidenceContext = normalizeRunEvidenceContext(
    evidenceContextQuery.data.context,
  );

  const selectedNeed = evidenceContext
    ? findRunEvidenceNeed(
        evidenceContext,
        evidenceContext.dataNeeds[0]?.needId ?? null,
      )
    : null;
  const selectedPlan = evidenceContext
    ? findRunEvidencePlan(
        evidenceContext,
        evidenceContext.fetchPlans[0]?.planId ?? null,
      )
    : null;
  const selectedPromotion = evidenceContext
    ? findRunEvidencePromotion(
        evidenceContext,
        evidenceContext.promotionCandidates[0]?.promotionId ?? null,
      )
    : null;

  return (
    <>
      <div className="grid gap-3 md:grid-cols-3">
        <MetricCard
          label={t("pages.runs.evidenceNeeds")}
          value={formatNumber(evidenceContext?.dataNeeds.length ?? 0)}
        />
        <MetricCard
          label={t("pages.runs.fetchPlans")}
          value={formatNumber(evidenceContext?.fetchPlans.length ?? 0)}
        />
        <MetricCard
          label={t("pages.runs.promotionCandidates")}
          value={formatNumber(evidenceContext?.promotionCandidates.length ?? 0)}
        />
      </div>
      <div className="space-y-3">
        {selectedNeed && (
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <strong>{selectedNeed.metric}</strong>
            <p className="text-muted mt-2 text-sm">
              {selectedNeed.geography ?? "-"} · {selectedNeed.timeStart ?? "-"}{" "}
              - {selectedNeed.timeEnd ?? "-"}
            </p>
          </div>
        )}
        {selectedPlan && (
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <strong>
              {selectedPlan.connectorId} / {selectedPlan.datasetId}
            </strong>
            <p className="text-muted mt-2 text-sm">{selectedPlan.metricId}</p>
          </div>
        )}
        {selectedPromotion && (
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <strong>{selectedPromotion.metricId}</strong>
            <p className="text-muted mt-2 text-sm">
              {t("pages.runs.promotionMeta", {
                lane: label(
                  "retrievalLane",
                  selectedPromotion.sourceLane,
                  selectedPromotion.sourceLane,
                ),
                confidence: formatPercent(selectedPromotion.confidence, {
                  maximumFractionDigits: 1,
                }),
                status: selectedPromotion.status,
              })}
            </p>
          </div>
        )}
      </div>
    </>
  );
}

function TimelinePanelContent({ runId }: { runId: string }) {
  const { t } = useI18n();
  const timelineQuery = useSuspenseRunTimeline(runId);
  const timelineEvents = timelineQuery.data.timeline.events ?? [];

  if (timelineEvents.length === 0) {
    return (
      <EmptyState
        title={t("pages.runs.overviewTimelineEmptyTitle")}
        body={t("pages.runs.overviewTimelineEmptyBody")}
      />
    );
  }

  return (
    <div className="space-y-3">
      {timelineEvents.slice(0, 5).map((event) => (
        <div
          key={`${event.index}-${event.event}`}
          className="bg-surface/75 border-line rounded-2xl border p-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
            <strong className="min-w-0 [overflow-wrap:anywhere]">
              {event.event}
            </strong>
            <span className="text-muted text-xs">
              {formatDate(event.timestamp)}
            </span>
          </div>
          <p className="text-muted mt-2 text-sm">{event.phase}</p>
        </div>
      ))}
    </div>
  );
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function textList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}

function SearchStopScope({ terminal }: { terminal: string }) {
  const { t } = useI18n();
  return terminal === "frontier_stable" ? (
    <span className="block">
      {t("pages.runs.genericCycleSimulation.frontierStopScope")}
    </span>
  ) : null;
}

function leafTerminalKindRows(value: unknown): Array<[string, string]> {
  const terminalKinds = asRecord(value);
  if (terminalKinds === null) {
    return [];
  }
  return Object.entries(terminalKinds).map(
    ([nodeRef, kind]): [string, string] => [nodeRef, String(kind)],
  );
}

function isArtifactRef(value: unknown, kind: string): boolean {
  const ref = asRecord(value);
  const profile = ref?.manifest_profile_sha256;
  return (
    ref !== null &&
    typeof ref.artifact_id === "string" &&
    /^sha256:[0-9a-f]{64}$/.test(ref.artifact_id) &&
    ref.kind === kind &&
    ref.media_type === "application/json" &&
    (profile == null ||
      (typeof profile === "string" && /^sha256:[0-9a-f]{64}$/.test(profile)))
  );
}

function sameCoreArtifactRefView(left: unknown, right: unknown): boolean {
  const l = asRecord(left);
  const r = asRecord(right);
  return (
    l !== null &&
    r !== null &&
    isArtifactRef(l, "runtime.quality.n4_candidate_scenario_source") &&
    isArtifactRef(r, "runtime.quality.n4_candidate_scenario_source") &&
    l.artifact_id === r.artifact_id &&
    l.kind === r.kind &&
    l.media_type === r.media_type &&
    (l.manifest_profile_sha256 ?? null) === (r.manifest_profile_sha256 ?? null)
  );
}

function hasContinuationCandidate(
  value: unknown,
  candidateId: string,
): boolean {
  const c = asRecord(value);
  const rows = c?.current_candidate_occurrences;
  return (
    typeof c?.continued_cycle_index === "number" &&
    Array.isArray(rows) &&
    rows.some((value) => {
      const row = asRecord(value);
      return (
        row !== null &&
        row.candidate_id === candidateId &&
        row.cycle_index === c.continued_cycle_index
      );
    })
  );
}

type CandidateNumericalBody = NonNullable<
  NonNullable<
    RunDetailsView["candidate_simulation"]
  >["n5_observations"][number]["result_body"]
>;
type GenericNumericalBody = NonNullable<
  NonNullable<
    RunDetailsView["generic_cycle_simulation"]
  >["n5_observations"][number]["simulation_result_body"]
>;

type N5NumericalBody = Pick<
  CandidateNumericalBody,
  "horizon" | "trajectories"
> &
  Partial<
    Pick<CandidateNumericalBody, "unit_provenance" | "model_declaration_ref">
  > & {
    outcome_units?:
      | CandidateNumericalBody["outcome_units"]
      | GenericNumericalBody["outcome_units"];
  } & Partial<
    Pick<
      GenericNumericalBody,
      | "outcome_units_status"
      | "outcome_unit_registry_ref"
      | "outcome_units_limitation_code"
    >
  >;

type SelectedN5ObservationArtifactReferences = {
  n5_input_ref?: RunArtifactRef | null;
  n5_execution_ref?: RunArtifactRef | null;
  simulation_result_ref?: RunArtifactRef | null;
};

function SelectedN5ArtifactReferenceLinks({
  observation,
  testIdPrefix,
}: {
  observation: SelectedN5ObservationArtifactReferences;
  testIdPrefix: string;
}) {
  const refs = [
    observation.n5_input_ref,
    observation.n5_execution_ref,
    observation.simulation_result_ref,
  ].filter((ref): ref is RunArtifactRef => ref != null);
  if (refs.length !== 3) {
    return null;
  }
  const labels = ["input", "execution", "result"] as const;
  return (
    <div className="space-y-1" data-testid={testIdPrefix + "-refs"}>
      {refs.map((ref, index) => (
        <p key={labels[index]}>
          <Link
            className="text-accent text-xs break-all underline"
            to={buildArtifactHref(ref.artifact_id, {
              tab: "content",
              artifactRef: ref,
            })}
            data-testid={testIdPrefix + "-ref-" + labels[index]}
          >
            {ref.kind}: {ref.artifact_id}
          </Link>
        </p>
      ))}
    </div>
  );
}

function N5NumericalResultBody({
  body,
  testIdPrefix,
}: {
  body: N5NumericalBody;
  testIdPrefix: string;
}) {
  const { t } = useI18n();
  return (
    <div
      className="mt-2 space-y-2 border-t pt-2"
      data-testid={testIdPrefix + "-result-body"}
    >
      <h6>{t("pages.runs.genericCycleSimulation.resultBodyTitle")}</h6>
      <p>{t("pages.runs.genericCycleSimulation.resultCandidate")}</p>
      <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
      <p>
        {t("pages.runs.genericCycleSimulation.horizon", {
          start: body.horizon.start,
          end: body.horizon.end,
          step: body.horizon.step,
        })}
      </p>
      {body.unit_provenance === "declared_candidate_model" ? (
        Object.entries(body.outcome_units ?? {}).map(([name, unit]) => (
          <p key={name} data-testid={testIdPrefix + "-outcome-unit"}>
            {t("pages.runs.genericCycleSimulation.outcomeUnit", {
              name,
              unit,
              provenance: body.unit_provenance,
            })}
          </p>
        ))
      ) : body.outcome_units_status === "resolved" ? (
        Object.entries(body.outcome_units ?? {}).map(([name, unit]) => (
          <p key={name} data-testid={testIdPrefix + "-outcome-unit"}>
            {t("pages.runs.genericCycleSimulation.outcomeUnit", {
              name,
              unit,
              provenance: "selected_registry",
            })}
          </p>
        ))
      ) : (
        <p>
          {t("pages.runs.genericCycleSimulation.outcomeUnitsNotEstablished")}
        </p>
      )}
      {body.outcome_units_status === "not_established" ? (
        <p data-testid={testIdPrefix + "-outcome-units-limitation"}>
          {body.outcome_units_limitation_code}
        </p>
      ) : null}
      {body.outcome_units_status === "resolved" &&
      body.outcome_unit_registry_ref ? (
        <Link
          className="text-accent text-xs break-all underline"
          to={buildArtifactHref(body.outcome_unit_registry_ref.artifact_id, {
            tab: "content",
            artifactRef: body.outcome_unit_registry_ref,
          })}
          data-testid={testIdPrefix + "-outcome-unit-registry-ref"}
        >
          {body.outcome_unit_registry_ref.artifact_id}
        </Link>
      ) : null}
      {body.model_declaration_ref ? (
        <Link
          className="text-accent text-xs break-all underline"
          to={buildArtifactHref(body.model_declaration_ref.artifact_id, {
            tab: "content",
            artifactRef: body.model_declaration_ref,
          })}
        >
          {t("pages.runs.genericCycleSimulation.modelDeclaration", {
            ref: body.model_declaration_ref.artifact_id,
          })}
        </Link>
      ) : null}
      {body.trajectories.map((trajectory, index) => (
        <section
          key={
            trajectory.run_level +
            ":" +
            trajectory.atom_ids.join(":") +
            ":" +
            index.toString()
          }
          data-testid={testIdPrefix + "-trajectory"}
        >
          <p>
            {t("pages.runs.genericCycleSimulation.trajectory", {
              scope: trajectory.run_level,
            })}
          </p>
          <p>
            {t("pages.runs.genericCycleSimulation.trajectoryAtoms", {
              atomIds: trajectory.atom_ids.join(", "),
            })}
          </p>
          {trajectory.points.map((point) => (
            <div key={point.step}>
              <p>
                {t("pages.runs.genericCycleSimulation.step", {
                  step: point.step,
                })}
              </p>
              {Object.entries(point.outcomes).map(([name, value]) => (
                <p key={"outcome:" + name}>
                  {t("pages.runs.genericCycleSimulation.outcome", {
                    name,
                    value:
                      formatNumber(value) +
                      (body.unit_provenance !== "declared_candidate_model" &&
                      body.outcome_units_status === "resolved" &&
                      body.outcome_units?.[name]
                        ? " " + body.outcome_units[name]
                        : ""),
                  })}
                </p>
              ))}
              {Object.entries(point.effects).map(([name, value]) => (
                <p key={"effect:" + name}>
                  {t("pages.runs.genericCycleSimulation.effect", {
                    name,
                    value: formatNumber(value),
                  })}
                </p>
              ))}
            </div>
          ))}
        </section>
      ))}
    </div>
  );
}

type RecordedCandidateAttempt = NonNullable<
  NonNullable<
    RunDetailsView["generic_cycle_simulation"]
  >["candidate_evaluation_attempts"]
>[number];

function CandidateEvaluationAttemptHistory({
  rows = [],
  limitation,
}: {
  rows?: readonly RecordedCandidateAttempt[];
  limitation?: string | null;
}) {
  const { t } = useI18n();
  if (rows.length === 0 && limitation == null) return null;
  return (
    <section
      className="space-y-2"
      data-testid="overview-candidate-attempt-history"
    >
      <h5>{t("pages.runs.candidateSimulation.attemptHistoryTitle")}</h5>
      <p>{t("pages.runs.candidateSimulation.attemptHistoryScope")}</p>
      {limitation ? (
        <p data-testid="overview-candidate-attempt-history-limited">
          {limitation}
        </p>
      ) : null}
      {rows.map((row) => (
        <div
          className="space-y-1 border-t pt-2"
          data-testid="overview-candidate-attempt"
          key={[row.node_ref, row.attempt_ref].join(":")}
        >
          <p>
            {t("pages.runs.candidateSimulation.attemptSubject", {
              candidate: row.candidate_id,
              cycle: String(row.cycle_index),
              stage: row.failure_stage,
            })}
          </p>
          <p>
            {t("pages.runs.candidateSimulation.attemptStatuses", {
              simulation: row.simulation_status,
              value: row.value_status,
              grade: row.value_decision_grade ?? "not_established",
            })}
          </p>
          <p className="text-xs break-all">
            {t("pages.runs.candidateSimulation.attemptBasis", {
              problem: row.problem_ref,
              attempt: row.attempt_ref,
            })}
          </p>
          {row.selected_method_fqn ? (
            <p
              className="text-xs break-all"
              data-testid="overview-candidate-attempt-selected-method-fqn"
            >
              {row.selected_method_fqn}
            </p>
          ) : null}
          {row.candidate_value_method_ref ? (
            <p
              className="text-xs break-all"
              data-testid="overview-candidate-attempt-value-method-ref"
            >
              <Link
                className="text-accent underline"
                to={buildArtifactHref(
                  row.candidate_value_method_ref.artifact_id,
                  {
                    tab: "content",
                    artifactRef: row.candidate_value_method_ref,
                  },
                )}
              >
                {row.candidate_value_method_ref.kind}:{" "}
                {row.candidate_value_method_ref.artifact_id}
              </Link>
            </p>
          ) : null}
          {row.candidate_value_method_local_refusal ? (
            <p data-testid="overview-candidate-attempt-value-method-local-refusal">
              {row.candidate_value_method_local_refusal}
            </p>
          ) : null}
          {Array.from(
            new Set([
              ...row.simulation_authority_blockers,
              ...row.value_authority_blockers,
            ]),
          ).map((blocker) => (
            <p key={blocker}>{blocker}</p>
          ))}
          {[
            row.n4_source_ref,
            row.context_job_ref,
            row.n5_input_ref,
            row.n5_execution_ref,
            row.simulation_result_ref,
          ].map((ref, index) =>
            ref ? (
              <p key={index} className="text-xs break-all">
                <Link
                  className="text-accent underline"
                  to={buildArtifactHref(ref.artifact_id, {
                    tab: "content",
                    artifactRef: ref,
                  })}
                >
                  {ref.kind}: {ref.artifact_id}
                </Link>
              </p>
            ) : null,
          )}
        </div>
      ))}
    </section>
  );
}

function CandidateCurrentOccurrence({
  row,
}: {
  row: RunCandidateSimulationCurrentOccurrenceView;
}) {
  const { t } = useI18n();
  return (
    <div className="space-y-1">
      <p
        data-testid="overview-acquisition-current-occurrence"
        className="text-xs break-all"
      >
        {t("pages.runs.candidateSimulation.acquisitionCurrentOccurrence", {
          candidate: row.candidate_id,
          cycle: String(row.cycle_index),
          hash: row.content_hash,
          front: row.front,
        })}
      </p>
      {row.candidate_basis_status != null ? (
        <div
          data-testid="overview-candidate-basis-occurrence"
          className="text-xs break-all"
        >
          <p>
            {t("pages.runs.candidateSimulation.occurrenceBasis", {
              cycle: String(row.candidate_basis_cycle_index),
              hash: row.candidate_basis_content_hash ?? "not_established",
              status: row.candidate_basis_status,
            })}
          </p>
          <p data-testid="overview-candidate-basis-historical">
            {t("pages.runs.candidateSimulation.occurrenceHistorical", {
              front: row.historical_front ?? "not_established",
              certified:
                row.historical_certified_by_n9 == null
                  ? t("common.unknown")
                  : t(
                      row.historical_certified_by_n9
                        ? "common.yes"
                        : "common.no",
                    ),
              status: row.historical_value_status ?? "not_established",
              grade: row.historical_value_decision_grade ?? "not_established",
              ref: row.historical_value_ref ?? "not_established",
            })}
          </p>
          <p data-testid="overview-candidate-basis-effective">
            {t("pages.runs.candidateSimulation.occurrenceCurrent", {
              status: row.value_status ?? "not_established",
              grade: row.value_decision_grade ?? "not_established",
              certified: t(row.certified_by_n9 ? "common.yes" : "common.no"),
              ref: row.value_ref ?? "not_established",
            })}
          </p>
          {Array.from(
            new Set([
              ...(row.candidate_basis_limitation_code
                ? [row.candidate_basis_limitation_code]
                : []),
              ...(row.value_blockers ?? []),
            ]),
          ).map((code) => (
            <p key={code}>{code}</p>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function CandidateSourceCurrentView({
  view: suppliedView,
}: {
  view: RunCandidateSourceCurrentProjectionView;
}) {
  const { t } = useI18n();
  const parsed =
    runCandidateSourceCurrentProjectionSchema.safeParse(suppliedView);
  if (!parsed.success)
    return (
      <section data-testid="overview-candidate-source-current">
        <h5>{t("pages.runs.candidateSimulation.candidateCurrentTitle")}</h5>
        <p data-testid="overview-candidate-source-current-unavailable">
          {t("pages.runs.candidateSimulation.candidateCurrentUnavailable", {
            issues: "candidate_source_current_projection_contract_invalid",
          })}
        </p>
      </section>
    );
  const view = parsed.data;
  return (
    <section
      className="space-y-2"
      data-testid="overview-candidate-source-current"
    >
      <h5>{t("pages.runs.candidateSimulation.candidateCurrentTitle")}</h5>
      <p>{t("pages.runs.candidateSimulation.candidateCurrentScope")}</p>
      {view.status === "not_established" ? (
        <p data-testid="overview-candidate-source-current-unavailable">
          {t("pages.runs.candidateSimulation.candidateCurrentUnavailable", {
            issues: view.issues.join(", "),
          })}
        </p>
      ) : (
        <>
          <p className="text-xs break-all">
            {t("pages.runs.candidateSimulation.candidateCurrentHash", {
              hash: view.generation_run_content_hash ?? "not_established",
            })}
          </p>
          {view.occurrences.map((row) => (
            <CandidateCurrentOccurrence
              key={[row.candidate_id, row.cycle_index, row.content_hash].join(
                ":",
              )}
              row={row}
            />
          ))}
        </>
      )}
    </section>
  );
}

function AcquisitionHistorySection({
  rows,
  limitation,
  projectionKnown,
  artifactStatus,
  testIdPrefix = "overview-acquisition",
  allowCandidateBlockedHistory = false,
}: {
  rows: readonly unknown[];
  limitation?: string | null;
  projectionKnown: boolean;
  artifactStatus: NonNullable<
    | RunDetailsView["candidate_simulation"]
    | RunDetailsView["generic_cycle_simulation"]
  >["artifact_status"];
  testIdPrefix?: string;
  allowCandidateBlockedHistory?: boolean;
}) {
  const { t } = useI18n();
  const acquisitionHistory = rows;
  const acquisitionHistoryLimitation = limitation;
  return (
    <>
      {acquisitionHistory.length > 0 ||
      typeof acquisitionHistoryLimitation === "string" ? (
        <div
          className="space-y-2 border-t pt-3"
          data-testid={testIdPrefix + "-history"}
        >
          <h5>{t("pages.runs.candidateSimulation.acquisitionHistoryTitle")}</h5>
          <p className="text-muted text-sm">
            {t("pages.runs.candidateSimulation.acquisitionHistoryAuthority")}
          </p>
          {typeof acquisitionHistoryLimitation === "string" ? (
            <p data-testid={testIdPrefix + "-history-limitation"}>
              {acquisitionHistoryLimitation ===
              "acquisition_action_history_terminal_projection_unavailable"
                ? t("pages.runs.candidateSimulation.acquisitionHistoryPartial")
                : acquisitionHistoryLimitation}
            </p>
          ) : null}
          {acquisitionHistory.map((value, index) => {
            const row = asRecord(value);
            if (
              row?.schema_version ===
              "policyos.runtime.run_candidate_blocked_acquisition_history.v1"
            ) {
              const parsed =
                runCandidateBlockedAcquisitionHistoryEntryV1Schema.safeParse(
                  row,
                );
              if (
                !allowCandidateBlockedHistory ||
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const blocked = parsed.data;
              const refs = {
                "route-receipt": {
                  label: "Route receipt",
                  ref: blocked.route_receipt_ref,
                },
                "reentry-receipt": {
                  label: "Re-entry receipt",
                  ref: blocked.reentry_receipt_ref,
                },
                "evaluation-decision": {
                  label: "Evaluation decision",
                  ref: blocked.evaluation_decision_ref,
                },
                "selected-basis": {
                  label: "Selected basis",
                  ref: blocked.selected_basis_ref,
                },
                "previous-n4-source": {
                  label: "Previous N4 source",
                  ref: blocked.previous_n4_source_ref,
                },
                "origin-source": {
                  label: "Original origin source",
                  ref: blocked.origin_source_ref,
                },
                "new-candidate-source": {
                  label: "New candidate source",
                  ref: blocked.new_candidate_source_ref,
                },
                "expected-origin-source": {
                  label: "Expected origin source",
                  ref: blocked.expected_origin_source_ref,
                },
              };
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-candidate-blocked"}
                >
                  <p className="font-medium">
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: blocked.route_id,
                      generation: String(blocked.action_generation),
                    })}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationN6Deferred",
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationSimulation",
                      { status: blocked.simulation_status },
                    )}
                  </p>
                  <p>
                    <code>{blocked.blocker_code}</code>
                  </p>
                  <p data-testid={testIdPrefix + "-candidate-blocked-boundary"}>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationBoundary",
                      {
                        purpose: blocked.authority_purpose,
                        currentness: blocked.currentness_status,
                        publication: String(blocked.publication_authority),
                      },
                    )}
                  </p>
                  <ul className="space-y-1">
                    {Object.entries(refs).map(([name, { label, ref }]) => (
                      <li key={name}>
                        <span>{label}: </span>
                        <Link
                          className="text-accent text-xs break-all underline"
                          to={buildArtifactHref(ref.artifact_id, {
                            tab: "content",
                            artifactRef: ref,
                          })}
                          data-testid={
                            testIdPrefix + "-candidate-blocked-" + name + "-ref"
                          }
                        >
                          {ref.kind}: {ref.artifact_id}
                        </Link>
                      </li>
                    ))}
                  </ul>
                </div>
              );
            }
            if (
              row?.schema_version ===
              "policyos.runtime.run_native_generic_blocked_acquisition_history.v1"
            ) {
              const parsed =
                runNativeGenericBlockedAcquisitionHistoryEntryV1Schema.safeParse(
                  row,
                );
              if (
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const blocked = parsed.data;
              const receipts = {
                "route-receipt": blocked.route_receipt_ref,
                "reentry-receipt": blocked.reentry_receipt_ref,
                "source-compiled": blocked.source_compiled_ref,
                "pending-action-phase": blocked.pending_action_phase_ref,
              };
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-native-blocked"}
                >
                  <p className="font-medium">
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: blocked.route_id,
                      generation: String(blocked.action_generation),
                    })}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationN6Deferred",
                    )}
                  </p>
                  <p>
                    <code>{blocked.blocker_code}</code>
                  </p>
                  <p data-testid={testIdPrefix + "-native-blocked-boundary"}>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationBoundary",
                      {
                        purpose: blocked.authority_purpose,
                        currentness: blocked.currentness_status,
                        publication: String(blocked.publication_authority),
                      },
                    )}
                  </p>
                  <ul className="space-y-1">
                    {Object.entries(receipts).map(([name, ref]) => (
                      <li key={name}>
                        <Link
                          className="text-accent text-xs break-all underline"
                          to={buildArtifactHref(ref.artifact_id, {
                            tab: "content",
                            artifactRef: ref,
                          })}
                          data-testid={
                            testIdPrefix + "-native-blocked-" + name + "-ref"
                          }
                        >
                          {ref.kind}: {ref.artifact_id}
                        </Link>
                      </li>
                    ))}
                  </ul>
                </div>
              );
            }
            if (
              row?.schema_version ===
              "policyos.runtime.run_native_generic_acquisition_history.v1"
            ) {
              const parsed =
                runNativeGenericAcquisitionHistoryEntryV1Schema.safeParse(row);
              if (
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const native = parsed.data;
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-native"}
                >
                  <p className="font-medium">
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationTitle",
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationScope",
                    )}
                  </p>
                  <p data-testid={testIdPrefix + "-native-boundary"}>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationBoundary",
                      {
                        purpose: native.authority_purpose,
                        currentness: native.currentness_status,
                        publication: String(native.publication_authority),
                      },
                    )}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: native.route_id,
                      generation: String(native.action_generation),
                    })}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionOutcome", {
                      outcome: native.terminal_outcome,
                    })}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationSimulation",
                      { status: native.simulation_status },
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationLimitations",
                    )}
                  </p>
                  {native.limitations.map((limitation) => (
                    <p key={limitation}>{limitation}</p>
                  ))}
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationBlockers",
                    )}
                  </p>
                  {native.simulation_authority_blockers.length > 0 ? (
                    native.simulation_authority_blockers.map((blocker) => (
                      <p key={blocker}>{blocker}</p>
                    ))
                  ) : (
                    <p>
                      {t(
                        "pages.runs.candidateSimulation.modelInputContinuationNoBlockers",
                      )}
                    </p>
                  )}
                  <Link
                    className="text-accent text-xs break-all underline"
                    to={buildArtifactHref(native.n5_result_ref.artifact_id, {
                      tab: "content",
                      artifactRef: native.n5_result_ref,
                    })}
                    data-testid={testIdPrefix + "-native-result-ref"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.modelInputContinuationResultRef",
                      { ref: native.n5_result_ref.artifact_id },
                    )}
                  </Link>
                  <N5NumericalResultBody
                    body={native.simulation_result_body}
                    testIdPrefix={testIdPrefix + "-native-n5"}
                  />
                </div>
              );
            }
            if (
              row?.schema_version ===
              "policyos.runtime.run_candidate_simulation_acquisition_history.v5"
            ) {
              const parsed =
                runCandidateSimulationAcquisitionHistoryEntryV5Schema.safeParse(
                  row,
                );
              if (
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const candidate = parsed.data;
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-candidate-v5"}
                >
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: candidate.route_id,
                      generation: String(candidate.action_generation),
                    })}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.candidateHistoryScope")}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.candidateHistoryFrontier",
                      {
                        status: candidate.frontier_selection,
                        revision: String(candidate.frontier_revision),
                      },
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.candidateHistoryComparison",
                      {
                        result: candidate.comparison_result,
                        provenance: candidate.predicate_provenance,
                      },
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.candidateHistoryProvenance",
                      { provenance: candidate.evaluation_provenance },
                    )}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.candidateHistoryBasis", {
                      current: candidate.current_basis_provenance,
                      selected: candidate.selected_basis_provenance,
                    })}
                  </p>
                  {candidate.reentry ? (
                    <p>
                      {t(
                        "pages.runs.candidateSimulation.candidateHistorySimulation",
                        { status: candidate.reentry.simulation_status },
                      )}
                    </p>
                  ) : null}
                  {[
                    ...candidate.comparison_reason_codes,
                    ...candidate.current_basis_limitations,
                    ...candidate.selected_basis_limitations,
                    ...(candidate.reentry?.limitations ?? []),
                    ...(candidate.reentry?.simulation_authority_blockers ?? []),
                  ].map((issue, issueIndex) => (
                    <p key={`${issue}-${issueIndex}`}>{issue}</p>
                  ))}
                  {candidate.current_cheap_consequences ? (
                    <p>
                      {t(
                        "pages.runs.candidateSimulation.candidateHistoryCheap",
                        {
                          grounding:
                            candidate.current_cheap_consequences
                              .grounding_status,
                          value:
                            candidate.current_cheap_consequences.value_status,
                          action:
                            candidate.current_cheap_consequences
                              .voi_next_action,
                        },
                      )}
                    </p>
                  ) : null}
                  {candidate.selected_n5_observation?.result_body ? (
                    <>
                      <SelectedN5ArtifactReferenceLinks
                        observation={candidate.selected_n5_observation}
                        testIdPrefix="overview-candidate-v5-n5"
                      />
                      <N5NumericalResultBody
                        body={candidate.selected_n5_observation.result_body}
                        testIdPrefix="overview-candidate-v5-n5"
                      />
                    </>
                  ) : null}
                  {[
                    candidate.candidate_action_ref,
                    candidate.candidate_source_ref,
                    candidate.evaluation_decision_ref,
                    candidate.current_basis_ref,
                    candidate.selected_basis_ref,
                    candidate.selected_evaluation_witness_ref,
                    candidate.current_continuation_ref,
                  ]
                    .filter((ref) => ref != null)
                    .map((ref, refIndex) => (
                      <p
                        className="text-xs break-all"
                        key={`${ref.artifact_id}-${refIndex}`}
                      >
                        {ref.kind}: {ref.artifact_id}
                      </p>
                    ))}
                </div>
              );
            }
            if (
              row?.schema_version ===
              "policyos.runtime.run_candidate_simulation_acquisition_history.v4"
            ) {
              const parsed =
                runCandidateSimulationAcquisitionHistoryEntryV4Schema.safeParse(
                  row,
                );
              if (
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const candidate = parsed.data;
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-candidate"}
                >
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: candidate.route_id,
                      generation: String(candidate.action_generation),
                    })}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionOutcome", {
                      outcome: candidate.terminal_outcome,
                    })}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.candidateHistoryScope")}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.candidateHistorySimulation",
                      { status: candidate.simulation_status },
                    )}
                  </p>
                  {[
                    ...candidate.limitations,
                    ...candidate.simulation_authority_blockers,
                  ].map((issue) => (
                    <p key={issue}>{issue}</p>
                  ))}
                  {[
                    candidate.candidate_action_ref,
                    candidate.candidate_source_ref,
                    candidate.data_snapshot_ref,
                    candidate.world_model_ref,
                    candidate.context_job_ref,
                    candidate.model_declaration_ref,
                    candidate.ncm_ref,
                    candidate.n4_source_ref,
                    candidate.n5_input_ref,
                    candidate.n5_execution_ref,
                    candidate.n5_result_ref,
                  ]
                    .filter((ref) => ref != null)
                    .map((ref) => (
                      <p className="text-xs break-all" key={ref.artifact_id}>
                        {ref.kind}: {ref.artifact_id}
                      </p>
                    ))}
                </div>
              );
            }
            if (
              row?.schema_version ===
              "policyos.runtime.run_candidate_simulation_acquisition_history.v3"
            ) {
              const parsed =
                runCandidateSimulationAcquisitionHistoryEntryV3Schema.safeParse(
                  row,
                );
              if (
                !projectionKnown ||
                artifactStatus !== "resolved" ||
                !parsed.success
              ) {
                return (
                  <p
                    key={index}
                    data-testid={testIdPrefix + "-history-refused"}
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                    )}
                  </p>
                );
              }
              const retained = parsed.data;
              const evaluation = retained.retained_evaluation;
              const numerical = retained.selected_n5_observation;
              const cheap = retained.current_cheap_consequences;
              return (
                <div
                  key={index}
                  className="space-y-1 border-t pt-2"
                  data-testid={testIdPrefix + "-history-retained"}
                >
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionRoute", {
                      route: retained.route_id,
                      generation: String(retained.action_generation),
                    })}
                  </p>
                  <p>
                    {t("pages.runs.candidateSimulation.acquisitionOutcome", {
                      outcome: retained.terminal_outcome,
                    })}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.acquisitionRetainedExplanation",
                    )}
                  </p>
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.candidateSimulation.acquisitionAdmittedSource",
                      {
                        ref: retained.admitted_source_ref.artifact_id,
                      },
                    )}
                  </p>
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.candidateSimulation.acquisitionRetainedSource",
                      {
                        ref: evaluation.n4_source_ref.artifact_id,
                      },
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.acquisitionRetainedCandidate",
                      {
                        candidate: evaluation.candidate_id,
                      },
                    )}
                  </p>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.acquisitionRetainedOccurrence",
                      {
                        run: evaluation.evaluation_run_id,
                        job: evaluation.evaluation_job_id,
                        cycle: String(evaluation.cycle_index),
                      },
                    )}
                  </p>
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.candidateSimulation.acquisitionRetentionDecision",
                      {
                        ref: retained.evaluation_decision_ref.artifact_id,
                      },
                    )}
                  </p>
                  <Link
                    to={buildArtifactHref(
                      retained.current_continuation_ref.artifact_id,
                      {
                        tab: "content",
                        artifactRef: retained.current_continuation_ref,
                      },
                    )}
                    data-testid={testIdPrefix + "-source-reaction-link"}
                    className="text-accent text-xs font-semibold break-all underline"
                  >
                    {t(
                      "pages.runs.candidateSimulation.acquisitionSourceReaction",
                      {
                        ref: retained.current_continuation_ref.artifact_id,
                      },
                    )}
                  </Link>
                  <p>
                    {t(
                      "pages.runs.candidateSimulation.acquisitionCurrentness",
                      {
                        status: retained.currentness_status,
                      },
                    )}
                  </p>
                  {numerical?.result_body_status === "resolved" &&
                  numerical.result_body ? (
                    <>
                      <p data-testid={testIdPrefix + "-numerical-provenance"}>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionNumericalProvenance",
                          {
                            provenance: retained.evaluation_provenance,
                            cycle: String(numerical.cycle_index),
                          },
                        )}
                      </p>
                      <SelectedN5ArtifactReferenceLinks
                        observation={numerical}
                        testIdPrefix={testIdPrefix + "-retained-n5"}
                      />
                      <N5NumericalResultBody
                        body={numerical.result_body}
                        testIdPrefix={testIdPrefix + "-retained-n5"}
                      />
                    </>
                  ) : null}
                  {cheap ? (
                    <div
                      data-testid={testIdPrefix + "-current-cheap-consequences"}
                      className="space-y-1"
                    >
                      <p>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionCheapConsequences",
                        )}
                      </p>
                      <p>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionCheapGrounding",
                          {
                            status: cheap.grounding_status,
                            valid: String(cheap.grounding_current_valid),
                          },
                        )}
                      </p>
                      <p>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionCheapValue",
                          {
                            status: cheap.value_status,
                            grade:
                              cheap.value_decision_grade ?? "not_established",
                          },
                        )}
                      </p>
                      {cheap.value_authority_blockers.map((code) => (
                        <p key={code}>{code}</p>
                      ))}
                      <p>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionCheapAction",
                          {
                            action: cheap.voi_next_action,
                            terminal: cheap.terminal_kind,
                            refinement: cheap.refinement_decision,
                            search: cheap.search_iteration_status,
                          },
                        )}
                      </p>
                      <SearchStopScope terminal={cheap.terminal_kind} />
                      <p>{cheap.voi_reason}</p>
                      {cheap.current_planner_report_ref ? (
                        <Link
                          className="text-accent text-xs break-all underline"
                          to={buildArtifactHref(
                            cheap.current_planner_report_ref.artifact_id,
                            {
                              tab: "content",
                              artifactRef: cheap.current_planner_report_ref,
                            },
                          )}
                        >
                          {cheap.current_planner_report_ref.artifact_id}
                        </Link>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              );
            }
            const reentry = row && asRecord(row.reentry_receipt_ref);
            const newSource = row && asRecord(row.new_candidate_source_ref);
            const originSource = row && asRecord(row.origin_source_ref);
            const continuation = row && asRecord(row.continuation);
            const sameCandidate =
              row?.old_candidate_id != null &&
              row.old_candidate_id === row.new_candidate_id;
            const lineageMetadataPresent =
              row?.schema_version != null ||
              row?.reentry_receipt_schema_version != null ||
              row?.continuation_join_status != null ||
              row?.origin_source_binding_status != null;
            const expectedOriginMatches = sameCoreArtifactRefView(
              row?.origin_source_ref,
              row?.expected_origin_source_ref,
            );
            const lineageMetadataValid =
              row == null
                ? false
                : !lineageMetadataPresent
                  ? row.expected_origin_source_ref == null
                  : row.schema_version ===
                      "policyos.runtime.run_candidate_simulation_acquisition_history.v2" &&
                    (sameCandidate
                      ? row.origin_source_binding_status ===
                          "verified_same_candidate_root" &&
                        expectedOriginMatches
                      : row.origin_source_binding_status ===
                          (row.origin_source_ref == null
                            ? "not_supplied"
                            : "observed_only") &&
                        row.expected_origin_source_ref == null) &&
                    (row.reentry_receipt_schema_version ===
                    "policyos.runtime.acquisition_overlay_reentry.v3"
                      ? row.continuation_join_status ===
                          "v3_occurrence_joined" && continuation != null
                      : row.reentry_receipt_schema_version != null &&
                        row.continuation_join_status ===
                          "legacy_occurrence_unbound" &&
                        continuation == null);
            const commonKnown =
              projectionKnown &&
              artifactStatus === "resolved" &&
              row !== null &&
              isArtifactRef(
                row.route_receipt_ref,
                "runtime_quality.acquisition_route_loop_receipt",
              ) &&
              typeof row.route_id === "string" &&
              Number.isInteger(row.action_generation) &&
              row.currentness_status === "not_established" &&
              row.authority_purpose === "candidate_observation_only" &&
              row.publication_authority === false;
            const parsedHistory =
              runCandidateSimulationAcquisitionHistoryEntrySchema.safeParse(
                row,
              );
            const reentryKnown =
              row?.terminal_outcome === "reentry_completed" &&
              isArtifactRef(
                row.reentry_receipt_ref,
                "runtime_quality.acquisition_overlay_reentry_receipt",
              ) &&
              typeof row.old_candidate_id === "string" &&
              typeof row.new_candidate_id === "string" &&
              lineageMetadataValid &&
              isArtifactRef(
                row.new_candidate_source_ref,
                "runtime.quality.n4_candidate_scenario_source",
              ) &&
              (row.origin_source_ref == null ||
                isArtifactRef(
                  row.origin_source_ref,
                  "runtime.quality.n4_candidate_scenario_source",
                )) &&
              (row.expected_origin_source_ref == null ||
                isArtifactRef(
                  row.expected_origin_source_ref,
                  "runtime.quality.n4_candidate_scenario_source",
                )) &&
              (sameCandidate || row.expected_origin_source_ref == null) &&
              (continuation == null ||
                (sameCoreArtifactRefView(
                  row.new_candidate_source_ref,
                  continuation.selected_n4_source_ref,
                ) &&
                  typeof row.new_candidate_id === "string" &&
                  hasContinuationCandidate(
                    continuation,
                    row.new_candidate_id,
                  )));
            const expectedQuarantineOriginStatus =
              row?.origin_source_ref == null ? "not_supplied" : "observed_only";
            const quarantineKnown =
              row?.terminal_outcome === "quarantined_no_growth" &&
              row.reentry_receipt_ref == null &&
              row.old_candidate_id == null &&
              row.new_candidate_id == null &&
              row.new_candidate_source_ref == null &&
              row.expected_origin_source_ref == null &&
              (row.origin_source_ref == null ||
                isArtifactRef(
                  row.origin_source_ref,
                  "runtime.quality.n4_candidate_scenario_source",
                )) &&
              (lineageMetadataPresent
                ? row.schema_version ===
                    "policyos.runtime.run_candidate_simulation_acquisition_history.v2" &&
                  row.reentry_receipt_schema_version == null &&
                  row.continuation_join_status === "not_applicable" &&
                  row.origin_source_binding_status ===
                    expectedQuarantineOriginStatus
                : row.continuation_join_status == null &&
                  row.origin_source_binding_status == null);
            const legacyLimited =
              !lineageMetadataPresent ||
              row?.continuation_join_status === "legacy_occurrence_unbound";
            const verifiedRoot =
              row?.origin_source_binding_status ===
                "verified_same_candidate_root" && expectedOriginMatches;
            if (
              !commonKnown ||
              !parsedHistory.success ||
              (!reentryKnown && !quarantineKnown)
            ) {
              return (
                <p key={index} data-testid={testIdPrefix + "-history-refused"}>
                  {t(
                    "pages.runs.candidateSimulation.acquisitionHistoryRefused",
                  )}
                </p>
              );
            }
            const selectedContinuation = parsedHistory.data.continuation;
            const numerical = parsedHistory.data.selected_n5_observation;
            const modelRevision = selectedContinuation?.model_revision;
            const outcomeRevision =
              selectedContinuation?.acquired_outcome_revision;
            const basisRevision = modelRevision ?? outcomeRevision;
            return (
              <div key={index} className="space-y-1 border-t pt-2">
                <p>
                  {t("pages.runs.candidateSimulation.acquisitionRoute", {
                    route: String(row.route_id),
                    generation: String(row.action_generation),
                  })}
                </p>
                <p>
                  {t("pages.runs.candidateSimulation.acquisitionOutcome", {
                    outcome: String(row.terminal_outcome),
                  })}
                </p>
                <p>
                  {t("pages.runs.candidateSimulation.acquisitionCurrentness", {
                    status: String(row.currentness_status),
                  })}
                </p>
                {legacyLimited ? (
                  <p data-testid={testIdPrefix + "-history-limited"}>
                    {t(
                      "pages.runs.candidateSimulation.acquisitionHistoryLimited",
                    )}
                  </p>
                ) : null}
                {reentryKnown ? (
                  <>
                    {row.continuation_join_status != null ? (
                      <p>
                        {t(
                          "pages.runs.candidateSimulation.acquisitionJoinStatus",
                          { status: String(row.continuation_join_status) },
                        )}
                      </p>
                    ) : null}
                    <p>
                      {t(
                        "pages.runs.candidateSimulation.acquisitionOldCandidate",
                        {
                          candidate: String(row.old_candidate_id),
                        },
                      )}
                    </p>
                    <p>
                      {t(
                        "pages.runs.candidateSimulation.acquisitionNewCandidate",
                        {
                          candidate: String(row.new_candidate_id),
                        },
                      )}
                    </p>
                    <p className="text-xs break-all">
                      {t("pages.runs.candidateSimulation.acquisitionSource", {
                        ref: String(newSource?.artifact_id),
                      })}
                    </p>
                    <p className="text-xs break-all">
                      {t(
                        "pages.runs.candidateSimulation.acquisitionOriginObserved",
                        {
                          ref:
                            typeof originSource?.artifact_id === "string"
                              ? originSource.artifact_id
                              : t(
                                  "pages.runs.candidateSimulation.acquisitionOriginUnlinked",
                                ),
                        },
                      )}
                    </p>
                    {verifiedRoot ? (
                      <p className="text-xs break-all">
                        {t(
                          "pages.runs.candidateSimulation.acquisitionOriginVerified",
                          {
                            ref: String(
                              asRecord(row.expected_origin_source_ref)
                                ?.artifact_id,
                            ),
                          },
                        )}
                      </p>
                    ) : null}
                    {selectedContinuation?.current_candidate_occurrences.map(
                      (occurrence) => (
                        <CandidateCurrentOccurrence
                          key={JSON.stringify([
                            occurrence.candidate_id,
                            occurrence.cycle_index,
                            occurrence.content_hash,
                          ])}
                          row={occurrence}
                        />
                      ),
                    )}
                    {selectedContinuation ? (
                      <div data-testid={testIdPrefix + "-selected-simulation"}>
                        <p>
                          {t(
                            "pages.runs.candidateSimulation.acquisitionSelectedSimulation",
                            {
                              status:
                                selectedContinuation.selected_simulation_status ??
                                numerical?.status ??
                                "not_established",
                            },
                          )}
                        </p>
                        {selectedContinuation.selected_simulation_authority_blockers.map(
                          (blocker) => (
                            <p key={blocker}>{blocker}</p>
                          ),
                        )}
                      </div>
                    ) : null}
                    {basisRevision ? (
                      <div data-testid={testIdPrefix + "-model-revision"}>
                        <p>
                          {outcomeRevision
                            ? t(
                                "pages.runs.candidateSimulation.acquisitionOutcomeRevision",
                                {
                                  slot: outcomeRevision.outcome_world_slot,
                                },
                              )
                            : t(
                                "pages.runs.candidateSimulation.acquisitionModelRevision",
                                {
                                  field: basisRevision.changed_field,
                                },
                              )}
                        </p>
                        <Link
                          className="text-accent text-xs break-all underline"
                          to={buildArtifactHref(
                            basisRevision.evaluation_decision_ref.artifact_id,
                            {
                              tab: "content",
                              artifactRef:
                                basisRevision.evaluation_decision_ref,
                            },
                          )}
                        >
                          {t(
                            "pages.runs.candidateSimulation.acquisitionModelDecision",
                            {
                              ref: basisRevision.evaluation_decision_ref
                                .artifact_id,
                            },
                          )}
                        </Link>
                      </div>
                    ) : null}
                    {numerical?.result_body_status === "resolved" &&
                    numerical.result_body ? (
                      <>
                        <p data-testid={testIdPrefix + "-numerical-provenance"}>
                          {t(
                            "pages.runs.candidateSimulation.acquisitionNumericalProvenance",
                            {
                              provenance:
                                parsedHistory.data.evaluation_provenance ??
                                "not_established",
                              cycle: String(numerical.cycle_index),
                            },
                          )}
                        </p>
                        <SelectedN5ArtifactReferenceLinks
                          observation={numerical}
                          testIdPrefix={testIdPrefix + "-selected-n5"}
                        />
                        <N5NumericalResultBody
                          body={numerical.result_body}
                          testIdPrefix={testIdPrefix + "-selected-n5"}
                        />
                      </>
                    ) : null}
                  </>
                ) : null}
                {quarantineKnown && originSource ? (
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.candidateSimulation.acquisitionOriginObserved",
                      { ref: String(originSource.artifact_id) },
                    )}
                  </p>
                ) : null}
                <p className="text-xs break-all">
                  {t("pages.runs.candidateSimulation.acquisitionReceipt", {
                    ref: String(asRecord(row.route_receipt_ref)?.artifact_id),
                  })}
                </p>
                {reentry ? (
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.candidateSimulation.acquisitionReentryReceipt",
                      {
                        ref: String(reentry.artifact_id),
                      },
                    )}
                  </p>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </>
  );
}

function CandidateSimulationPanel({ run }: { run: RunDetailsView }) {
  const { t } = useI18n();
  const projection = run.candidate_simulation;
  const values = projection?.n5_observations ?? [];
  const compiledProjection =
    projection?.schema_version ===
    "policyos.runtime.run_candidate_simulation_projection.v1"
      ? projection
      : null;
  const failedProjection =
    projection?.schema_version ===
    "policyos.runtime.run_failed_candidate_simulation_projection.v1"
      ? projection
      : null;
  const checkpoint = compiledProjection?.recursive_cycle_checkpoint ?? null;
  const failedBranches = checkpoint?.failed_branches ?? [];
  const acquisitionHistory = compiledProjection?.acquisition_history ?? [];
  const acquisitionHistoryLimitation =
    compiledProjection?.acquisition_history_limitation_code;
  const checkpointKnown = checkpoint !== null;
  if (projection == null) {
    return null;
  }
  const projectionKnown = projection.run_id === run.run_id;
  return (
    <Card className="space-y-4" data-testid="overview-candidate-simulation">
      <h4>{t("pages.runs.candidateSimulation.title")}</h4>
      <p className="text-muted text-sm">
        {t("pages.runs.candidateSimulation.authority")}
      </p>
      {projectionKnown && failedProjection ? (
        <div
          className="space-y-1"
          data-testid="overview-candidate-cycle-incomplete"
        >
          {failedProjection.artifact_status === "resolved" ? (
            <p>{t("pages.runs.candidateSimulation.retainedAfterFailure")}</p>
          ) : null}
          <p>{t("pages.runs.candidateSimulation.cycleIncomplete")}</p>
          {failedProjection.failed_stage != null ? (
            <p>
              {t("pages.runs.candidateSimulation.failedStage", {
                stage: t(
                  failedProjection.failed_stage === "value_projection"
                    ? "pages.runs.candidateSimulation.valueProjectionStage"
                    : "pages.runs.candidateSimulation.revisionStage",
                ),
              })}
            </p>
          ) : null}
          <Link
            className="text-accent text-sm underline"
            to={`/runs/${encodeURIComponent(run.run_id)}/debug`}
          >
            {t("panels.nodeDebug.errorDetails")}
          </Link>
        </div>
      ) : null}
      {!projectionKnown || projection.artifact_status !== "resolved" ? (
        <p data-testid="overview-simulation-refused">
          {typeof projection.limitation_code === "string"
            ? projection.limitation_code
            : t("pages.runs.candidateSimulation.refused")}
        </p>
      ) : null}
      {projectionKnown && typeof projection.limitation_code === "string" ? (
        <p data-testid="overview-simulation-limitation">
          {projection.limitation_code}
        </p>
      ) : null}
      {projectionKnown &&
      compiledProjection?.candidate_source_current_projection ? (
        <CandidateSourceCurrentView
          view={compiledProjection.candidate_source_current_projection}
        />
      ) : null}
      {projectionKnown && compiledProjection?.artifact_status === "resolved" ? (
        <CandidateEvaluationAttemptHistory
          rows={compiledProjection.candidate_evaluation_attempts}
          limitation={
            compiledProjection.candidate_evaluation_attempts_limitation_code
          }
        />
      ) : null}
      <AcquisitionHistorySection
        rows={acquisitionHistory}
        limitation={acquisitionHistoryLimitation}
        projectionKnown={projectionKnown}
        artifactStatus={projection.artifact_status}
        allowCandidateBlockedHistory
      />
      {values.map((value, index) => {
        const observation = asRecord(value);
        if (
          !projectionKnown ||
          projection.artifact_status !== "resolved" ||
          !observation ||
          typeof observation.node_ref !== "string" ||
          typeof observation.design_problem_ref !== "string" ||
          ![
            "joint_simulated",
            "simulation_pending_n5",
            "simulation_blocked",
          ].includes(String(observation.status))
        ) {
          return (
            <p key={index} data-testid="overview-simulation-refused">
              {t("pages.runs.candidateSimulation.refused")}
            </p>
          );
        }
        const n5Ref = asRecord(observation.simulation_result_ref);
        return (
          <div key={index} className="space-y-2 border-t pt-3">
            <strong>
              {typeof observation.candidate_id === "string"
                ? observation.candidate_id
                : observation.node_ref}
            </strong>
            <p data-testid="overview-simulation-status">
              {typeof observation.status === "string"
                ? observation.status
                : t("pages.runs.candidateSimulation.notEstablished")}
            </p>
            <p>{observation.design_problem_ref}</p>
            <ul>
              {textList(observation.authority_blockers).map((blocker) => (
                <li key={blocker}>{blocker}</li>
              ))}
            </ul>
            {typeof observation.world_model_record_content_hash === "string" ? (
              <p className="text-xs break-all">
                {t("pages.runs.candidateSimulation.worldModel", {
                  ref: observation.world_model_record_content_hash,
                })}
              </p>
            ) : null}
            {n5Ref && typeof n5Ref.artifact_id === "string" ? (
              <p
                className="text-xs break-all"
                data-testid="overview-simulation-ref"
              >
                {n5Ref.artifact_id}
              </p>
            ) : null}
            {textList(observation.atom_ids).length > 0 ? (
              <p>{textList(observation.atom_ids).join(", ")}</p>
            ) : null}
            {textList(observation.selected_outcomes).length > 0 ? (
              <p>{textList(observation.selected_outcomes).join(", ")}</p>
            ) : null}
            {value.result_body ? (
              <N5NumericalResultBody
                body={value.result_body}
                testIdPrefix="overview-candidate-n5"
              />
            ) : value.result_body_status === "not_established" ? (
              <p data-testid="overview-candidate-n5-result-body-limited">
                {t("pages.runs.genericCycleSimulation.bodyUnavailable")}
              </p>
            ) : null}
          </div>
        );
      })}
      {checkpointKnown && checkpoint ? (
        <div data-testid="overview-recursive-checkpoint" className="space-y-2">
          <h5>{t("pages.runs.candidateSimulation.checkpointTitle")}</h5>
          <p>{t("pages.runs.candidateSimulation.checkpointBody")}</p>
          <p>
            {t("pages.runs.candidateSimulation.frontier", {
              refs: textList(checkpoint.pending_frontier).join(", "),
            })}
          </p>
          {typeof checkpoint.budget_stop_node_ref === "string" ? (
            <p>{checkpoint.budget_stop_node_ref}</p>
          ) : null}
          <p>
            {t("pages.runs.candidateSimulation.completed", {
              refs: textList(checkpoint.completed_design_refs).join(", "),
            })}
          </p>
          <p>
            {t("pages.runs.candidateSimulation.rootN9", {
              status: String(
                checkpoint.root_n9_status ??
                  t("pages.runs.candidateSimulation.notEstablished"),
              ),
            })}
          </p>
          {leafTerminalKindRows(checkpoint.leaf_terminal_kinds).map(
            ([child, kind]) => (
              <p key={child}>
                {child + ": " + kind}
                <SearchStopScope terminal={kind} />
              </p>
            ),
          )}
          {failedBranches.map((branch, index) => {
            const failure = asRecord(branch);
            if (
              !failure ||
              typeof failure.failed_branch_ref !== "string" ||
              typeof failure.origin_node_ref !== "string" ||
              typeof failure.stage !== "string" ||
              typeof failure.exception_type !== "string" ||
              typeof failure.error_message !== "string"
            ) {
              return (
                <p key={index} data-testid="overview-checkpoint-refused">
                  {t("pages.runs.candidateSimulation.checkpointRefused")}
                </p>
              );
            }
            return (
              <div key={index} data-testid="overview-recursive-failure">
                <p>{failure.failed_branch_ref}</p>
                <p>{failure.origin_node_ref}</p>
                <p>{failure.stage}</p>
                <p>{failure.exception_type}</p>
                {typeof failure.error_code === "string" ? (
                  <p>{failure.error_code}</p>
                ) : null}
                <p>{failure.error_message}</p>
              </div>
            );
          })}
        </div>
      ) : checkpoint ? (
        <p data-testid="overview-checkpoint-refused">
          {t("pages.runs.candidateSimulation.checkpointRefused")}
        </p>
      ) : null}
    </Card>
  );
}

function GenericCycleSimulationPanel({
  presentation,
}: {
  presentation: ReturnType<typeof normalizeGenericCycleSimulation>;
}) {
  const { t } = useI18n();
  if (presentation.kind === "absent") {
    return null;
  }
  if (presentation.kind === "refused") {
    return (
      <Card
        className="space-y-3"
        data-testid="overview-generic-cycle-simulation"
      >
        <h4>{t("pages.runs.genericCycleSimulation.title")}</h4>
        <p>{t("pages.runs.genericCycleSimulation.authority")}</p>
        <p role="alert" data-testid="overview-generic-cycle-simulation-refused">
          {t("pages.runs.genericCycleSimulation.refused", {
            reason: presentation.reason,
          })}
        </p>
      </Card>
    );
  }

  const { projection } = presentation;
  const observations =
    projection.artifact_status === "resolved" ? projection.n5_observations : [];
  const cycleHistory = projection.n6_cycle_history ?? [];
  const profileBindings =
    projection.artifact_status === "resolved"
      ? projection.child_profile_bindings
      : [];
  const checkpoint =
    projection.artifact_status === "resolved"
      ? projection.recursive_cycle_checkpoint
      : null;
  const leafTerminalKinds = checkpoint
    ? leafTerminalKindRows(checkpoint.leaf_terminal_kinds)
    : [];

  return (
    <Card className="space-y-4" data-testid="overview-generic-cycle-simulation">
      <CandidateEvaluationAttemptHistory
        rows={projection.candidate_evaluation_attempts}
        limitation={projection.candidate_evaluation_attempts_limitation_code}
      />
      <h4>{t("pages.runs.genericCycleSimulation.title")}</h4>
      <p className="text-muted text-sm">
        {t("pages.runs.genericCycleSimulation.authority")}
      </p>
      <div
        className="space-y-1"
        data-testid="overview-generic-cycle-simulation-status"
      >
        <p>
          {t("pages.runs.genericCycleSimulation.artifactStatus", {
            status: projection.artifact_status,
          })}
        </p>
        <p>
          {t("pages.runs.genericCycleSimulation.childProfileStatus", {
            status: projection.child_profile_status,
          })}
        </p>
        <p>
          {t("pages.runs.genericCycleSimulation.currentnessStatus", {
            status: projection.currentness_status,
          })}
        </p>
        {projection.n4_source_status ? (
          <p>
            {t("pages.runs.genericCycleSimulation.n4SourceStatus", {
              status: projection.n4_source_status,
            })}
          </p>
        ) : null}
      </div>
      <AcquisitionHistorySection
        rows={projection.acquisition_history ?? []}
        limitation={projection.acquisition_history_limitation_code}
        projectionKnown={true}
        artifactStatus={projection.artifact_status}
        testIdPrefix="overview-generic-acquisition"
      />
      {projection.n6_cycle_history_status ? (
        <div
          className="space-y-2 border-t pt-3"
          data-testid="overview-generic-cycle-history"
        >
          <h5>{t("pages.runs.genericCycleSimulation.cycleHistoryTitle")}</h5>
          <p data-testid="overview-generic-cycle-history-status">
            {t("pages.runs.genericCycleSimulation.cycleHistoryStatus", {
              status: projection.n6_cycle_history_status,
            })}
          </p>
          {projection.n6_cycle_history_limitation_code ? (
            <p data-testid="overview-generic-cycle-history-limitation">
              {t("pages.runs.genericCycleSimulation.cycleHistoryLimitation", {
                reason: projection.n6_cycle_history_limitation_code,
              })}
            </p>
          ) : null}
          {cycleHistory.map((cycle) => (
            <article
              className="space-y-1 break-all"
              data-testid="overview-generic-cycle-history-row"
              key={JSON.stringify([cycle.node_ref, cycle.cycle_index])}
            >
              <p>
                {t("pages.runs.genericCycleSimulation.cycleHistoryEntry", {
                  nodeRef: cycle.node_ref,
                  cycleIndex: cycle.cycle_index,
                  candidateRef: cycle.selected_candidate_ref,
                })}
              </p>
              <p>
                {t("pages.runs.genericCycleSimulation.cycleHistoryOutcome", {
                  generationStatus: cycle.generation_cycle_run_terminal_status,
                  terminal: cycle.terminal_kind,
                  refinement: cycle.refinement_decision,
                  search: cycle.search_iteration_status,
                })}
                <SearchStopScope terminal={cycle.terminal_kind} />
              </p>
              <p>
                {t("pages.runs.genericCycleSimulation.cycleHistorySignals", {
                  grounding: cycle.grounding_status,
                  groundingCurrentValid: String(cycle.grounding_current_valid),
                  value: cycle.value_status,
                  nextAction: cycle.voi_next_action,
                  blockers: cycle.value_authority_blockers.join(", "),
                })}
              </p>
            </article>
          ))}
        </div>
      ) : null}
      {projection.artifact_status !== "resolved" ? (
        <p data-testid="overview-generic-cycle-simulation-unavailable">
          {t("pages.runs.genericCycleSimulation.unavailable", {
            reason:
              projection.limitation_code ??
              projection.n4_source_limitation_code ??
              projection.n5_limitation_code ??
              "not_established",
          })}
        </p>
      ) : null}
      {projection.limitation_code ? (
        <p data-testid="overview-generic-cycle-simulation-limitation">
          {projection.limitation_code}
        </p>
      ) : null}
      {projection.child_profile_limitation_code ? (
        <p data-testid="overview-generic-cycle-simulation-profile-limitation">
          {projection.child_profile_limitation_code}
        </p>
      ) : null}
      {projection.n4_source_limitation_code ? (
        <p data-testid="overview-generic-cycle-simulation-n4-limitation">
          {projection.n4_source_limitation_code}
        </p>
      ) : null}
      {projection.n5_limitation_code ? (
        <p data-testid="overview-generic-cycle-simulation-n5-limitation">
          {projection.n5_limitation_code}
        </p>
      ) : null}

      {projection.joint_parent_status ? (
        <section
          className="space-y-2 border-t pt-3"
          data-testid="overview-generic-cycle-joint-parent"
        >
          <h5>{t("pages.runs.genericCycleSimulation.jointParentTitle")}</h5>
          <p>{t("pages.runs.genericCycleSimulation.jointParentAuthority")}</p>
          <p>
            {t("pages.runs.genericCycleSimulation.jointParentStatus", {
              status: projection.joint_parent_status,
            })}
          </p>
          {projection.joint_parent_limitation_code ? (
            <p data-testid="overview-generic-cycle-joint-parent-limitation">
              {projection.joint_parent_limitation_code}
            </p>
          ) : null}
          {(projection.joint_parent_observations ?? []).map((parent) => (
            <article
              className="space-y-1 rounded border p-3"
              key={parent.node_ref}
              data-testid="overview-generic-cycle-joint-parent-row"
            >
              <p>{parent.node_ref}</p>
              <p>{parent.status}</p>
              <p>
                {t("pages.runs.genericCycleSimulation.jointParentValue", {
                  status: parent.n8_status ?? "not_established",
                  grade:
                    parent.n8_candidate_decision_grade ?? "not_established",
                })}
              </p>
              <p>
                {t("pages.runs.genericCycleSimulation.jointParentSelection", {
                  status:
                    parent.n8_candidate_joint_selection_status ??
                    "not_established",
                  relationship:
                    parent.n8_source_candidate_relationship ??
                    "not_established",
                })}
              </p>
              {parent.n8_selected_member_relationship === "joint_components" ? (
                <div
                  data-testid="overview-authored-joint-components"
                  className="space-y-1"
                >
                  <p>
                    {t(
                      "pages.runs.genericCycleSimulation.jointParentAuthoredComposition",
                      {
                        selected: parent.n8_selected_member_relationship,
                        composition:
                          parent.n8_policy_composition_status ??
                          "not_established",
                        refinement:
                          parent.n8_child_to_parent_refinement_status ??
                          "not_established",
                      },
                    )}
                  </p>
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.genericCycleSimulation.jointParentSourceAtoms",
                      {
                        atoms: parent.n8_candidate_parent_atom_ids.join(", "),
                      },
                    )}
                  </p>
                  <p className="text-xs break-all">
                    {t(
                      "pages.runs.genericCycleSimulation.jointParentDerivedAtoms",
                      {
                        atoms: parent.n8_candidate_derived_atom_ids.join(", "),
                      },
                    )}
                  </p>
                  {parent.n8_policy_composition_limitation_code ? (
                    <p>{parent.n8_policy_composition_limitation_code}</p>
                  ) : null}
                  {parent.n8_authored_joint_intent_digest ? (
                    <p className="text-xs break-all">
                      {parent.n8_authored_joint_intent_digest}
                    </p>
                  ) : null}
                  {parent.n8_authored_joint_relation_ref ? (
                    <Link
                      className="text-accent text-xs break-all underline"
                      to={buildArtifactHref(
                        parent.n8_authored_joint_relation_ref.artifact_id,
                        {
                          tab: "content",
                          artifactRef: parent.n8_authored_joint_relation_ref,
                        },
                      )}
                    >
                      {t(
                        "pages.runs.genericCycleSimulation.jointParentAuthoredRelation",
                        {
                          ref: parent.n8_authored_joint_relation_ref
                            .artifact_id,
                        },
                      )}
                    </Link>
                  ) : null}
                  {parent.n8_authored_joint_request_payload_ref ? (
                    <Link
                      className="text-accent text-xs break-all underline"
                      to={buildArtifactHref(
                        parent.n8_authored_joint_request_payload_ref
                          .artifact_id,
                        {
                          tab: "content",
                          artifactRef:
                            parent.n8_authored_joint_request_payload_ref,
                        },
                      )}
                    >
                      {t(
                        "pages.runs.genericCycleSimulation.jointParentAuthoredRequest",
                        {
                          ref: parent.n8_authored_joint_request_payload_ref
                            .artifact_id,
                        },
                      )}
                    </Link>
                  ) : null}
                </div>
              ) : null}
              {parent.simulation_result_ref ? (
                <p
                  className="text-xs break-all"
                  data-testid="overview-generic-cycle-joint-parent-ref"
                >
                  {parent.simulation_result_ref.artifact_id}
                </p>
              ) : null}
              {parent.n5_interaction_evidence ? (
                <div data-testid="overview-generic-cycle-joint-parent-evidence">
                  <p>
                    {t(
                      "pages.runs.genericCycleSimulation.jointParentInteraction",
                      {
                        classification:
                          parent.n5_interaction_evidence.schema_version ===
                          "policyos.runtime.joint_simulation_horizon.v4"
                            ? "unsupported"
                            : parent.n5_interaction_evidence
                                .numeric_interaction,
                        basis:
                          parent.n5_interaction_evidence
                            .numeric_interaction_basis,
                        sampling:
                          parent.n5_interaction_evidence
                            .interaction_sampling_status,
                      },
                    )}
                  </p>
                  {parent.n5_interaction_evidence.schema_version ===
                  "policyos.runtime.joint_simulation_horizon.v4" ? (
                    <p data-testid="overview-v4-interaction-classification-limitation">
                      {t(
                        "pages.runs.genericCycleSimulation.v4InteractionClassificationUnsupported",
                      )}
                    </p>
                  ) : null}
                  <p>
                    {t("pages.runs.genericCycleSimulation.jointParentOrders", {
                      orders:
                        parent.n5_interaction_evidence.checked_interaction_orders.join(
                          ", ",
                        ),
                    })}
                  </p>
                  {Object.entries(
                    parent.n5_interaction_evidence.higher_order_residuals,
                  ).flatMap(([outcome, byStep]) =>
                    Object.entries(byStep).map(([step, value]) => (
                      <p key={`${outcome}:${step}`}>
                        {t(
                          "pages.runs.genericCycleSimulation.jointParentResidual",
                          {
                            outcome,
                            step,
                            value: formatNumber(value),
                          },
                        )}
                      </p>
                    )),
                  )}
                </div>
              ) : null}
              {parent.authority_blockers.map((blocker) => (
                <p key={`n5:${blocker}`}>{blocker}</p>
              ))}
              {parent.n8_authority_blockers.map((blocker) => (
                <p key={`n8:${blocker}`}>{blocker}</p>
              ))}
            </article>
          ))}
        </section>
      ) : null}

      {projection.artifact_status === "resolved" ? (
        <section
          className="space-y-2 border-t pt-3"
          data-testid="overview-generic-cycle-n5-observations"
        >
          <h5>{t("pages.runs.genericCycleSimulation.observationsTitle")}</h5>
          {observations.length === 0 ? (
            <p>{t("pages.runs.genericCycleSimulation.observationsEmpty")}</p>
          ) : null}
          <ul className="space-y-3">
            {observations.map((observation) => (
              <li
                className="space-y-1 rounded border p-3"
                key={`${observation.node_ref}:${observation.cycle_index}:${observation.candidate_id}`}
                data-testid="overview-generic-cycle-n5-row"
              >
                <p>{observation.candidate_id}</p>
                <p>{observation.node_ref}</p>
                <p>{observation.status}</p>
                <p>{observation.n5_request_binding_status}</p>
                {observation.n5_owner_join_status ? (
                  <p data-testid="overview-generic-cycle-n5-owner-join">
                    {t("pages.runs.genericCycleSimulation.ownerJoinStatus", {
                      status: observation.n5_owner_join_status,
                    })}
                  </p>
                ) : null}
                {observation.n5_owner_join_limitation_code ? (
                  <p>{observation.n5_owner_join_limitation_code}</p>
                ) : null}
                {observation.n5_request_content_hash ? (
                  <p>{observation.n5_request_content_hash}</p>
                ) : null}
                <p>{observation.n8_status}</p>
                <p>{observation.n8_lineage_status}</p>
                <p>
                  {t("pages.runs.genericCycleSimulation.currentnessStatus", {
                    status: observation.currentness_status,
                  })}
                </p>
                <p>{observation.profile_selection_ref}</p>
                {observation.n8_limitation_code ? (
                  <p>{observation.n8_limitation_code}</p>
                ) : null}
                {observation.authority_blockers.map((blocker) => (
                  <p key={blocker}>{blocker}</p>
                ))}
                {observation.n8_authority_blockers.map((blocker) => (
                  <p key={blocker}>{blocker}</p>
                ))}
                {observation.simulation_result_ref ? (
                  <p data-testid="overview-generic-cycle-simulation-result-ref">
                    {observation.simulation_result_ref.artifact_id}
                  </p>
                ) : null}
                {observation.simulation_result_body ? (
                  <N5NumericalResultBody
                    body={observation.simulation_result_body}
                    testIdPrefix="overview-generic-cycle-n5"
                  />
                ) : observation.simulation_result_body_status ===
                  "not_established" ? (
                  <p data-testid="overview-generic-cycle-n5-result-body-limited">
                    {t("pages.runs.genericCycleSimulation.bodyUnavailable")}
                  </p>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {profileBindings.length > 0 ? (
        <section
          className="space-y-2 border-t pt-3"
          data-testid="overview-generic-cycle-profile-bindings"
        >
          <h5>{t("pages.runs.genericCycleSimulation.profileBindingsTitle")}</h5>
          <ul className="space-y-3">
            {profileBindings.map((binding) => (
              <li
                className="space-y-1 rounded border p-3"
                key={`${binding.node_ref}:${binding.profile_id}`}
                data-testid="overview-generic-cycle-profile-binding"
              >
                <p>{binding.node_ref}</p>
                <p>{binding.profile_id}</p>
                <p>{binding.historical_binding_status}</p>
                <p>
                  {t("pages.runs.genericCycleSimulation.currentnessStatus", {
                    status: binding.currentness_status,
                  })}
                </p>
                <p>{binding.profile_selection_ref}</p>
                <p>{binding.profile_ref.artifact_id}</p>
                <p>{binding.context_job_ref.artifact_id}</p>
                <p>{binding.source_result_ref}</p>
                {binding.limitation_code ? (
                  <p>{binding.limitation_code}</p>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {checkpoint ? (
        <section
          className="space-y-2 border-t pt-3"
          data-testid="overview-generic-cycle-checkpoint"
        >
          <h5>{t("pages.runs.candidateSimulation.checkpointTitle")}</h5>
          <p>{checkpoint.status}</p>
          {checkpoint.schema_version ===
          "policyos.runtime.recursive_cycle_checkpoint.v3" ? (
            <div data-testid="overview-recursive-capacity-stop">
              <p>{t("pages.runs.candidateSimulation.capacityStop")}</p>
              <p>{checkpoint.capacity_stop_parent_node_ref}</p>
              <p>
                {checkpoint.capacity_pending_child_node_ref} (
                {checkpoint.capacity_pending_child_index})
              </p>
              <p>{checkpoint.capacity_source_content_hash}</p>
              <p>{checkpoint.capacity_limitation_code}</p>
            </div>
          ) : null}
          <p>
            {t("pages.runs.candidateSimulation.rootN9", {
              status: checkpoint.root_n9_status,
            })}
          </p>
          <p>
            {t("pages.runs.candidateSimulation.frontier", {
              refs: checkpoint.pending_frontier.join(", ") || "—",
            })}
          </p>
          <p>
            {t("pages.runs.candidateSimulation.completed", {
              refs: checkpoint.completed_design_refs.join(", ") || "—",
            })}
          </p>
          {leafTerminalKinds.length > 0 ? (
            leafTerminalKinds.map(([nodeRef, kind]) => (
              <p
                key={nodeRef}
                data-testid="overview-generic-cycle-terminal-kind"
              >
                {nodeRef + ": " + kind}
                <SearchStopScope terminal={kind} />
              </p>
            ))
          ) : (
            <p data-testid="overview-generic-cycle-terminal-kinds-not-established">
              {t("pages.runs.candidateSimulation.notEstablished")}
            </p>
          )}
          {checkpoint.failed_branches.length > 0 ? (
            <ul
              className="space-y-2"
              data-testid="overview-generic-cycle-failed-branches"
            >
              {checkpoint.failed_branches.map((failure) => (
                <li
                  className="rounded border p-3"
                  key={`${failure.failed_branch_ref}:${failure.stage}:${failure.exception_type}`}
                >
                  <p>{failure.failed_branch_ref}</p>
                  <p>{failure.stage}</p>
                  <p>{failure.exception_type}</p>
                  {failure.error_code ? <p>{failure.error_code}</p> : null}
                  <p>{failure.error_message}</p>
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : null}
    </Card>
  );
}

type RunDetailsPayload = RunDetailsView;

function fullRunArtifactRefKey(ref: RunArtifactRef): string {
  return JSON.stringify([
    ref.artifact_id,
    ref.kind,
    ref.media_type,
    ref.manifest_profile_sha256 ?? null,
  ]);
}

type SelectedValueDataProfileRef = RunArtifactRef & {
  media_type: "application/json";
  manifest_profile_sha256: string;
};

function hasSelectedValueDataProfile(
  ref: RunArtifactRef,
): ref is SelectedValueDataProfileRef {
  return (
    ref.media_type === "application/json" &&
    typeof ref.manifest_profile_sha256 === "string"
  );
}

function selectedValueRef<TRef extends RunArtifactRef>(
  options: readonly TRef[],
  key: string,
): TRef | undefined {
  return options.find((ref) => fullRunArtifactRefKey(ref) === key);
}

function PredictiveCalibrationPanel({
  runId,
  run,
}: {
  runId: string;
  run: RunDetailsPayload;
}) {
  const { t } = useI18n();
  const query = useRunPredictiveCalibration(runId);
  const mutation = useCreateRunPredictiveCalibration(runId);
  const canCreate = usePermission("runs.feedback.evaluate");
  const [lastIntent, setLastIntent] = useState<{
    runId: string;
    request: PredictiveCalibrationRequest;
  } | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  const candidateProjection = run.candidate_simulation;
  const candidateSourceRefs = (
    candidateProjection?.artifact_status === "resolved" &&
    candidateProjection.run_id === run.run_id
      ? candidateProjection.n5_observations
      : []
  ).flatMap((observation): RunArtifactRef[] => {
    const ref = observation.n4_source_ref;
    return observation.status === "joint_simulated" &&
      observation.lineage_status === "resolved" &&
      ref?.kind === "runtime.quality.n4_candidate_scenario_source" &&
      ref.media_type === "application/json" &&
      Boolean(ref.manifest_profile_sha256)
      ? [ref]
      : [];
  });
  const rootInputs = (run.root_input_artifacts ?? []).filter((ref) =>
    Boolean(ref.manifest_profile_sha256),
  );
  const rootArtifacts = [...(run.root_artifacts ?? []), ...rootInputs].filter(
    (ref) => Boolean(ref.manifest_profile_sha256),
  );
  const observedSourceRefs = rootInputs.filter(
    (ref) => ref.kind === "fabric.data_snapshot",
  );
  const valueDataProfileRefs = rootInputs.filter(
    (ref): ref is SelectedValueDataProfileRef =>
      ref.kind === "runtime.value_data_profile" &&
      hasSelectedValueDataProfile(ref),
  );
  const modelSpecRefs = rootArtifacts.filter(
    (ref) => ref.kind === "ir.model_spec",
  );
  const policySpecRefs = rootArtifacts.filter(
    (ref) => ref.kind === "ir.policy_spec",
  );
  const calibrationRuleRefs = rootArtifacts.filter(
    (ref) => ref.kind === "ir.forecast_calibration_rule",
  );
  const queryUnresolved = query.isPending;
  const noSavedAssociation = Boolean(
    query.error && isRuntimeApiNotFound(query.error),
  );
  const queryRefused = Boolean(query.error && !noSavedAssociation);
  const canOfferForm = canCreate && !queryRefused;

  const submit = (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    setFormError(null);
    const form = new FormData(event.currentTarget);
    const candidateSourceRef = selectedValueRef(
      candidateSourceRefs,
      String(form.get("candidate_source_ref") ?? ""),
    );
    const observedSourceRef = selectedValueRef(
      observedSourceRefs,
      String(form.get("observed_source_ref") ?? ""),
    );
    const modelSpecRef = selectedValueRef(
      modelSpecRefs,
      String(form.get("model_spec_ref") ?? ""),
    );
    const policySpecRef = selectedValueRef(
      policySpecRefs,
      String(form.get("policy_spec_ref") ?? ""),
    );
    const calibrationRuleRef = selectedValueRef(
      calibrationRuleRefs,
      String(form.get("calibration_rule_ref") ?? ""),
    );
    const valueDataProfileRef = selectedValueRef(
      valueDataProfileRefs,
      String(form.get("value_data_profile_ref") ?? ""),
    );
    const textValue = (name: string) => String(form.get(name) ?? "").trim();
    const valueDataUnitId = textValue("value_data_unit_id");
    const integerValue = (name: string): number | null => {
      const raw = textValue(name);
      if (!raw) return null;
      const value = Number(raw);
      return Number.isSafeInteger(value) && value >= 0 ? value : null;
    };
    const decimalValue = (name: string): number | null => {
      const raw = textValue(name);
      if (!raw) return null;
      const value = Number(raw);
      return Number.isFinite(value) ? value : null;
    };
    const timeValue = (name: string): string | null => {
      const value = textValue(name);
      if (!value) return null;
      const parsed = new Date(value);
      return Number.isNaN(parsed.valueOf()) ? null : parsed.toISOString();
    };
    const split = {
      train_start: integerValue("train_start"),
      train_end: integerValue("train_end"),
      holdout_start: integerValue("holdout_start"),
      holdout_end: integerValue("holdout_end"),
      horizon: integerValue("horizon"),
    };
    const methodAlpha = decimalValue("alpha");
    const methodBeta = decimalValue("beta");
    const threshold = decimalValue("calibration_threshold");
    const seed = integerValue("seed");
    const temporalRoles = {
      data_valid_time: timeValue("data_valid_time"),
      calibration_window_start: timeValue("calibration_window_start"),
      calibration_window_end: timeValue("calibration_window_end"),
      policy_effective_time: timeValue("policy_effective_time"),
      prediction_time: timeValue("prediction_time"),
      observation_time: timeValue("observation_time"),
    };
    const splitValues = Object.values(split);
    const splitIsValid =
      splitValues.every((value) => value !== null) &&
      split.train_start! < split.train_end! &&
      split.holdout_start === split.train_end &&
      split.holdout_start! < split.holdout_end! &&
      split.horizon === split.holdout_end! - split.holdout_start!;
    const roleValues = Object.values(temporalRoles);
    const rolesAreValid =
      roleValues.every((value) => value !== null) &&
      new Set(roleValues).size === roleValues.length &&
      temporalRoles.data_valid_time! <
        temporalRoles.calibration_window_start! &&
      temporalRoles.calibration_window_start! <
        temporalRoles.calibration_window_end! &&
      temporalRoles.calibration_window_end! <= temporalRoles.prediction_time! &&
      temporalRoles.prediction_time! < temporalRoles.observation_time! &&
      temporalRoles.policy_effective_time! <= temporalRoles.prediction_time!;
    if (
      !candidateSourceRef ||
      !observedSourceRef ||
      !modelSpecRef ||
      !policySpecRef ||
      !calibrationRuleRef ||
      threshold === null ||
      threshold <= 0 ||
      threshold > 1 ||
      !splitIsValid ||
      methodAlpha === null ||
      methodAlpha <= 0 ||
      methodAlpha > 1 ||
      methodBeta === null ||
      methodBeta <= 0 ||
      methodBeta > 1 ||
      seed === null ||
      !rolesAreValid ||
      Boolean(valueDataProfileRef) !== Boolean(valueDataUnitId) ||
      !textValue("target_metric")
    ) {
      setFormError(t("pages.runs.predictiveCalibration.formIncomplete"));
      return;
    }
    const intentId = globalThis.crypto.randomUUID();
    const request: PredictiveCalibrationRequest = {
      intent_id: intentId,
      candidate_source_ref: candidateSourceRef,
      observed_source_ref: observedSourceRef,
      model_spec_ref: modelSpecRef,
      policy_spec_ref: policySpecRef,
      calibration_rule_ref: calibrationRuleRef,
      calibration_threshold: threshold,
      split: {
        train_start: split.train_start!,
        train_end: split.train_end!,
        holdout_start: split.holdout_start!,
        holdout_end: split.holdout_end!,
        horizon: split.horizon!,
      },
      target_metric: textValue("target_metric"),
      method_params: {
        horizon: split.horizon!,
        alpha: methodAlpha,
        beta: methodBeta,
      },
      temporal_roles: {
        data_valid_time: temporalRoles.data_valid_time!,
        calibration_window_start: temporalRoles.calibration_window_start!,
        calibration_window_end: temporalRoles.calibration_window_end!,
        policy_effective_time: temporalRoles.policy_effective_time!,
        prediction_time: temporalRoles.prediction_time!,
        observation_time: temporalRoles.observation_time!,
      },
      seed,
    };
    if (valueDataProfileRef) {
      request.value_data_profile_ref = valueDataProfileRef;
      request.value_data_unit_id = valueDataUnitId;
    }
    setLastIntent({ runId, request });
    mutation.mutate(request);
  };

  const retrySameIntent = () => {
    if (canRetrySameIntent && lastIntent) {
      mutation.mutate(lastIntent.request);
    }
  };

  const { association } = query.data ?? {};
  const readbackScopeMatches = Boolean(
    association &&
    association.run_id === runId &&
    typeof run.control_job_id === "string" &&
    association.job_id === run.control_job_id,
  );
  const canRetrySameIntent = Boolean(
    lastIntent?.runId === runId &&
    canCreate &&
    mutation.isError &&
    !mutation.isPending &&
    !queryUnresolved &&
    !query.isFetching &&
    (noSavedAssociation ||
      (query.isSuccess && !query.error && readbackScopeMatches)),
  );
  const savedLastIntent = Boolean(
    lastIntent?.runId === runId &&
    mutation.isError &&
    !mutation.isPending &&
    mutation.submittedAt > 0 &&
    query.isSuccess &&
    !query.isFetching &&
    !query.error &&
    query.dataUpdatedAt > mutation.submittedAt &&
    readbackScopeMatches &&
    association?.intent_id === lastIntent.request.intent_id,
  );
  const outcomeLevel = query.error
    ? undefined
    : query.data?.observed_outcome_level;
  const seriesCoverage = query.error
    ? undefined
    : association?.s10.observed_series_coverage;
  const seriesInterval =
    seriesCoverage && outcomeLevel?.status === "not_established"
      ? association?.s10.interval_support
      : undefined;
  const selectedOutcome =
    outcomeLevel?.status === "matched_candidate"
      ? outcomeLevel.support
      : undefined;
  const lastHoldoutYear = selectedOutcome?.holdout_years.at(-1);
  const firstHoldoutYear = selectedOutcome?.holdout_years[0];
  const holdoutYears =
    firstHoldoutYear === lastHoldoutYear
      ? String(firstHoldoutYear ?? "")
      : `${firstHoldoutYear}–${lastHoldoutYear}`;
  const sourceReconciliationSupported =
    supportsPredictiveCalibrationSourceReconciliation(
      association?.schema_version,
    );
  const backtestSourceNotEstablished = Boolean(
    association?.evidence_reason_codes?.includes(
      "backtest_source_not_established",
    ),
  );
  const observedSourceCoverage =
    sourceReconciliationSupported &&
    !backtestSourceNotEstablished &&
    typeof association?.observed_numerator === "number" &&
    Number.isFinite(association.observed_numerator) &&
    typeof association.observed_denominator === "number" &&
    Number.isFinite(association.observed_denominator) &&
    typeof association.observed_hit_rate === "number" &&
    Number.isFinite(association.observed_hit_rate)
      ? {
          denominator: association.observed_denominator,
          hitRate: association.observed_hit_rate,
          numerator: association.observed_numerator,
        }
      : null;
  const observedCoverage = seriesCoverage
    ? {
        denominator: seriesCoverage.holdout_denominator,
        hitRate: seriesCoverage.holdout_coverage,
        numerator: seriesCoverage.holdout_numerator,
      }
    : observedSourceCoverage;
  const observedCoverageLimitation =
    observedCoverage === null && association
      ? backtestSourceNotEstablished
        ? "Observed forecast outcomes are unavailable because the backtest source has not been established."
        : !sourceReconciliationSupported
          ? "This historical diagnostic has no source-reconciliation status; its stored counts are unverified and are not reported as observed."
          : "Verified observed outcome counts and hit rate are unavailable."
      : null;
  return (
    <Card className="space-y-4" data-testid="overview-predictive-calibration">
      <div>
        <p className="eyebrow">
          {t("pages.runs.predictiveCalibration.eyebrow")}
        </p>
        <h4>{t("pages.runs.predictiveCalibration.title")}</h4>
        <p className="text-muted text-sm">
          {t("pages.runs.predictiveCalibration.authority")}
        </p>
      </div>
      {queryUnresolved ? (
        <p role="status">{t("pages.runs.predictiveCalibration.loading")}</p>
      ) : null}
      {queryRefused ? (
        <p role="alert" data-testid="overview-predictive-calibration-refused">
          {t("pages.runs.predictiveCalibration.unavailable")}
        </p>
      ) : null}
      {savedLastIntent ? (
        <p
          role="status"
          data-testid="overview-predictive-calibration-intent-accepted"
        >
          {t("pages.runs.predictiveCalibration.intentAccepted")}
        </p>
      ) : null}
      {mutation.isError && !savedLastIntent ? (
        <div
          role="alert"
          data-testid="overview-predictive-calibration-mutation-error"
        >
          <ApiErrorAlert error={mutation.error} mutationOutcome="unconfirmed" />
          {canRetrySameIntent ? (
            <button
              type="button"
              onClick={retrySameIntent}
              data-testid="overview-predictive-calibration-retry"
            >
              {t("pages.runs.predictiveCalibration.retrySameIntent")}
            </button>
          ) : null}
        </div>
      ) : null}
      {association ? (
        <>
          <div className="grid gap-3 md:grid-cols-2">
            <MetricCard
              label={t(
                seriesCoverage
                  ? "pages.runs.predictiveCalibration.seriesCoverage"
                  : "pages.runs.predictiveCalibration.observedCoverage",
              )}
              value={
                observedCoverage
                  ? t("pages.runs.predictiveCalibration.coverageCount", {
                      numerator: formatNumber(observedCoverage.numerator),
                      denominator: formatNumber(observedCoverage.denominator),
                    })
                  : t("pages.runs.predictiveCalibration.unavailable")
              }
            />
            <MetricCard
              label={t("pages.runs.predictiveCalibration.s10Status")}
              value={association.s10.calibration_status}
            />
          </div>
          {seriesInterval ? (
            <dl
              className="text-muted flex flex-wrap gap-x-2 text-sm"
              data-testid="overview-predictive-calibration-series-metric"
            >
              <dt>{t("pages.runs.predictiveCalibration.targetMetric")}</dt>
              <dd>
                {seriesInterval.target_metric}
                {seriesInterval.measurement_unit
                  ? ` (${seriesInterval.measurement_unit})`
                  : ""}
              </dd>
            </dl>
          ) : null}
          {observedCoverageLimitation ? (
            <p
              className="text-muted text-sm"
              data-testid="overview-predictive-calibration-observation-limitation"
              role="status"
            >
              {observedCoverageLimitation}
            </p>
          ) : null}
          {selectedOutcome ? (
            <div
              className="space-y-1 text-sm"
              data-testid="overview-predictive-calibration-outcome-level"
            >
              <p>
                {t("pages.runs.predictiveCalibration.selectedOutcomeLevel", {
                  observed: selectedOutcome.observed_target_metric,
                  target: selectedOutcome.target_variable,
                  unit: selectedOutcome.measurement_unit,
                })}
              </p>
              <p className="text-muted">
                {t("pages.runs.predictiveCalibration.holdoutYears", {
                  years: holdoutYears,
                })}
              </p>
              <Link
                to={buildArtifactHref(
                  selectedOutcome.relation_ref.artifact_id,
                  {
                    tab: "content",
                    artifactRef: selectedOutcome.relation_ref,
                  },
                )}
                className="text-accent font-semibold underline"
                data-testid="overview-predictive-calibration-outcome-relation"
              >
                {t("pages.runs.predictiveCalibration.outcomeRelationRef")}
              </Link>
            </div>
          ) : outcomeLevel?.status === "not_established" ? (
            <p
              className="text-muted text-sm"
              role="status"
              data-testid="overview-predictive-calibration-outcome-unresolved"
            >
              {t("pages.runs.predictiveCalibration.outcomeRelationUnavailable")}
            </p>
          ) : null}
          <dl className="grid gap-2 text-sm md:grid-cols-2">
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.assessment")}
              </dt>
              <dd>{association.assessment}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.authorityScope")}
              </dt>
              <dd>{association.authority_scope}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t(
                  seriesCoverage
                    ? "pages.runs.predictiveCalibration.seriesRate"
                    : "pages.runs.predictiveCalibration.observedRate",
                )}
              </dt>
              <dd>
                {observedCoverage
                  ? formatPercent(observedCoverage.hitRate)
                  : t("pages.runs.predictiveCalibration.unavailable")}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.forecastTier")}
              </dt>
              <dd>{association.s10.forecast_tier}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.issuerStatus")}
              </dt>
              <dd>{association.issuer_status}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.sourceTimeStatus")}
              </dt>
              <dd>{association.source_time_status}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.populationStatus")}
              </dt>
              <dd>{association.population_scope_status}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.predictiveCalibration.counterfactualStatus")}
              </dt>
              <dd>{association.counterfactual_credibility_status}</dd>
            </div>
          </dl>
          <p className="text-muted text-xs break-all">
            {t("pages.runs.predictiveCalibration.evidenceRef", {
              ref: association.empirical_evidence_ref.artifact_id,
            })}
          </p>
          <p className="text-muted text-xs break-all">
            {t("pages.runs.predictiveCalibration.intent", {
              intent: association.intent_id,
            })}
          </p>
          <Link
            to={buildArtifactHref(
              association.uncertainty_bundle_ref.artifact_id,
              {
                tab: "content",
                artifactRef: association.uncertainty_bundle_ref,
              },
            )}
            data-testid="overview-predictive-uncertainty-bundle"
            className="text-accent text-sm font-semibold underline"
          >
            {t("pages.runs.predictiveCalibration.uncertaintyBundle")}
          </Link>
        </>
      ) : null}
      {!canCreate ? (
        <p
          role="status"
          data-testid="overview-predictive-calibration-permission"
        >
          {t("pages.runs.predictiveCalibration.permissionRequired")}
        </p>
      ) : null}
      {canOfferForm ? (
        <form
          className="border-subtle space-y-3 border-t pt-4"
          data-testid="overview-predictive-calibration-form"
          onSubmit={submit}
        >
          <h5>{t("pages.runs.predictiveCalibration.formTitle")}</h5>
          <p className="text-muted text-sm">
            {t("pages.runs.predictiveCalibration.formBoundary")}
          </p>
          <div className="grid gap-3 md:grid-cols-2">
            <label className="space-y-1 text-sm">
              <span>
                {t("pages.runs.predictiveCalibration.candidateSource")}
              </span>
              <select
                name="candidate_source_ref"
                required
                defaultValue=""
                data-testid="predictive-candidate-source"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.chooseRef")}
                </option>
                {candidateSourceRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.kind} · {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>
                {t("pages.runs.predictiveCalibration.observedSource")}
              </span>
              <select
                name="observed_source_ref"
                required
                defaultValue=""
                data-testid="predictive-observed-source"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.chooseRef")}
                </option>
                {observedSourceRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.kind} · {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>
                {t("pages.runs.predictiveCalibration.valueDataProfile")}
              </span>
              <select
                name="value_data_profile_ref"
                defaultValue=""
                data-testid="predictive-value-data-profile"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.profilelessOption")}
                </option>
                {valueDataProfileRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.kind} · {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.valueDataUnit")}</span>
              <input
                name="value_data_unit_id"
                maxLength={256}
                data-testid="predictive-value-data-unit"
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.modelSpec")}</span>
              <select
                name="model_spec_ref"
                required
                defaultValue=""
                data-testid="predictive-model-spec"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.chooseRef")}
                </option>
                {modelSpecRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.policySpec")}</span>
              <select
                name="policy_spec_ref"
                required
                defaultValue=""
                data-testid="predictive-policy-spec"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.chooseRef")}
                </option>
                {policySpecRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>
                {t("pages.runs.predictiveCalibration.calibrationRule")}
              </span>
              <select
                name="calibration_rule_ref"
                required
                defaultValue=""
                data-testid="predictive-calibration-rule"
              >
                <option value="">
                  {t("pages.runs.predictiveCalibration.chooseRef")}
                </option>
                {calibrationRuleRefs.map((ref) => (
                  <option
                    key={fullRunArtifactRefKey(ref)}
                    value={fullRunArtifactRefKey(ref)}
                  >
                    {ref.artifact_id}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.targetMetric")}</span>
              <input
                name="target_metric"
                required
                maxLength={200}
                data-testid="predictive-target-metric"
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.threshold")}</span>
              <input
                name="calibration_threshold"
                type="number"
                min="0.000001"
                max="1"
                step="any"
                required
                data-testid="predictive-threshold"
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.seed")}</span>
              <input
                name="seed"
                type="number"
                min="0"
                step="1"
                required
                data-testid="predictive-seed"
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.trainStart")}</span>
              <input
                name="train_start"
                type="number"
                min="0"
                step="1"
                required
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.trainEnd")}</span>
              <input name="train_end" type="number" min="0" step="1" required />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.holdoutStart")}</span>
              <input
                name="holdout_start"
                type="number"
                min="0"
                step="1"
                required
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.holdoutEnd")}</span>
              <input
                name="holdout_end"
                type="number"
                min="0"
                step="1"
                required
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.horizon")}</span>
              <input name="horizon" type="number" min="1" step="1" required />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.alpha")}</span>
              <input
                name="alpha"
                type="number"
                min="0"
                max="1"
                step="any"
                required
              />
            </label>
            <label className="space-y-1 text-sm">
              <span>{t("pages.runs.predictiveCalibration.beta")}</span>
              <input
                name="beta"
                type="number"
                min="0"
                max="1"
                step="any"
                required
              />
            </label>
          </div>
          <fieldset className="grid gap-3 md:grid-cols-2">
            <legend>
              {t("pages.runs.predictiveCalibration.temporalRoles")}
            </legend>
            {(
              [
                "data_valid_time",
                "calibration_window_start",
                "calibration_window_end",
                "policy_effective_time",
                "prediction_time",
                "observation_time",
              ] as const
            ).map((name) => (
              <label key={name} className="space-y-1 text-sm">
                <span>{t(`pages.runs.predictiveCalibration.${name}`)}</span>
                <input name={name} type="datetime-local" required />
              </label>
            ))}
          </fieldset>
          {candidateSourceRefs.length === 0 ||
          observedSourceRefs.length === 0 ||
          modelSpecRefs.length === 0 ||
          policySpecRefs.length === 0 ||
          calibrationRuleRefs.length === 0 ? (
            <p
              role="status"
              data-testid="overview-predictive-calibration-inputs-missing"
            >
              {t("pages.runs.predictiveCalibration.runInputsRequired")}
            </p>
          ) : null}
          {formError ? <p role="alert">{formError}</p> : null}
          <p className="text-muted text-xs">
            {t("pages.runs.predictiveCalibration.newIntentHint")}
          </p>
          <button
            type="submit"
            disabled={
              !canCreate ||
              queryUnresolved ||
              queryRefused ||
              mutation.isPending ||
              candidateSourceRefs.length === 0 ||
              observedSourceRefs.length === 0
            }
            data-testid="overview-predictive-calibration-submit"
          >
            {mutation.isPending
              ? t("pages.runs.predictiveCalibration.submitting")
              : t("pages.runs.predictiveCalibration.submit")}
          </button>
        </form>
      ) : null}
    </Card>
  );
}

export default function OverviewTab() {
  const { t } = useI18n();
  const whatIfEnabled = useFeatureFlag("enableWhatIfAnalysis");
  const canReviewCycleBoard = usePermission("runs.review");
  const { runId } = useParams();
  const summary = useRunInspector();
  const coreRunId = coreRunIdFromDetails(summary.run);
  const genericCycleSimulation = useMemo(
    () =>
      normalizeGenericCycleSimulation(
        summary.run?.run_id ?? runId ?? "unknown-run",
        summary.run?.generic_cycle_simulation,
      ),
    [runId, summary.run?.run_id, summary.run?.generic_cycle_simulation],
  );

  if (!summary.run || !coreRunId || !runId) {
    return null;
  }

  return (
    <div className="space-y-5" data-testid="run-tab-overview">
      <PredictiveCalibrationPanel runId={coreRunId} run={summary.run} />
      <CandidateSimulationPanel run={summary.run} />
      <GenericCycleSimulationPanel presentation={genericCycleSimulation} />
      {summary.run.model_input_use_actions ? (
        <ModelInputUseN5ResultHistory runId={coreRunId} />
      ) : null}
      {summary.run.model_input_initial_observations ? (
        <ModelInputInitialObservationHistory runId={coreRunId} />
      ) : null}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-2">
        <Card className="space-y-4">
          <div className="panel-header">
            <div>
              <p className="eyebrow">{t("pages.runs.sections.decision")}</p>
              <h4>{summary.decisionHeadline}</h4>
            </div>
          </div>
          {summary.primaryDecisionArtifactRef ? (
            <FeatureAsyncBoundary
              feature="runs.overview.decision"
              title={t("pages.runs.decisionLoadError")}
              body={t("common.pageErrorBody")}
              loading={
                <PanelSkeleton
                  rows={4}
                  className="border-0 bg-transparent p-0"
                />
              }
              resetKeys={[
                evidenceArtifactRefKey(summary.primaryDecisionArtifactRef),
              ]}
            >
              <DecisionPanelContent
                artifactRef={summary.primaryDecisionArtifactRef}
              />
            </FeatureAsyncBoundary>
          ) : (
            <EmptyState
              title={t("pages.runs.decisionCandidatesEmptyTitle")}
              body={t("pages.runs.decisionCandidatesEmptyBody")}
            />
          )}
        </Card>

        <Card className="space-y-4">
          <div className="panel-header">
            <div>
              <p className="eyebrow">{t("pages.runs.sections.governance")}</p>
              <h4>{t("pages.runs.governance")}</h4>
            </div>
          </div>
          <FeatureAsyncBoundary
            feature="runs.overview.governance"
            title={t("pages.runs.governanceLoadError")}
            body={t("common.pageErrorBody")}
            loading={
              <PanelSkeleton rows={6} className="border-0 bg-transparent p-0" />
            }
            resetKeys={[runId]}
          >
            <GovernancePanelContent runId={coreRunId} />
          </FeatureAsyncBoundary>
        </Card>
      </div>

      <div className="grid grid-cols-1 gap-5 xl:grid-cols-[minmax(0,1.05fr)_minmax(320px,0.95fr)]">
        <Card className="space-y-4">
          <div className="panel-header">
            <div>
              <p className="eyebrow">{t("pages.runs.sections.evidence")}</p>
              <h4>
                {t("pages.runs.evidenceSummary", {
                  plans: formatNumber(
                    summary.evidenceContext?.fetchPlans.length ?? 0,
                  ),
                  promotions: formatNumber(
                    summary.evidenceContext?.promotionCandidates.length ?? 0,
                  ),
                })}
              </h4>
            </div>
            <Link
              to={`/runs/${runId}/evidence`}
              className="text-accent text-xs font-semibold underline"
            >
              {t("pages.runs.openEvidence")}
            </Link>
          </div>
          <FeatureAsyncBoundary
            feature="runs.overview.evidence"
            title={t("pages.runs.evidenceLoadError")}
            body={t("common.pageErrorBody")}
            loading={
              <PanelSkeleton rows={5} className="border-0 bg-transparent p-0" />
            }
            resetKeys={[runId]}
          >
            <EvidencePanelContent runId={coreRunId} />
          </FeatureAsyncBoundary>
        </Card>

        <Card className="space-y-4">
          <div className="panel-header">
            <div>
              <p className="eyebrow">{t("pages.runs.timelineEvents")}</p>
              <h4>{t("pages.runs.overviewTimelineTitle")}</h4>
            </div>
          </div>
          <FeatureAsyncBoundary
            feature="runs.overview.timeline"
            title={t("pages.runs.timelineLoadError")}
            body={t("common.pageErrorBody")}
            loading={
              <PanelSkeleton rows={4} className="border-0 bg-transparent p-0" />
            }
            resetKeys={[runId]}
          >
            <TimelinePanelContent runId={coreRunId} />
          </FeatureAsyncBoundary>
        </Card>
      </div>

      {whatIfEnabled ? (
        <Card className="space-y-4" data-testid="overview-scenario-workbench">
          <ScenarioWorkbench runId={coreRunId} />
        </Card>
      ) : null}

      <RunOverviewProfileLineage runId={coreRunId} />

      {/* Explainability & Trust (XAI) */}
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.runs.sections.explainability")}</p>
            <h4>{t("pages.runs.explainabilitySubtitle")}</h4>
          </div>
          {canReviewCycleBoard ? (
            <Link
              className="text-accent text-xs font-semibold underline"
              to="/runs/cycle-board"
            >
              {t("pages.cycleBoard.globalCohortLink")}
            </Link>
          ) : null}
        </div>
        <RunExplainabilityPanel level="summary" summary={summary} />
      </Card>
    </div>
  );
}
