import { useMemo } from "react";

import {
  ExplainabilityCard,
  type ExplainabilityGovernance,
  type ExplainabilityLevel,
} from "@/shared/ui/compounds/ExplainabilityCard";
import {
  GovernancePassGrid,
  type GovernancePass,
} from "@/shared/ui/compounds/GovernancePassGrid";
import {
  ProvenanceChain,
  type ProvenanceStep,
} from "@/shared/ui/compounds/ProvenanceChain";
import {
  ReasoningChainDisplay,
  type ReasoningStep,
} from "@/shared/ui/compounds/ReasoningChainDisplay";
import type { RunInspectorSummary } from "@/features/runs/context/RunInspectorContext";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import { governanceBlockerStatusMessage } from "@/features/runs/domain/governanceStatusPresentation";
import { BlockerCard } from "@/shared/ui/compounds/BlockerCard";
import { Quantity } from "@/shared/ui/quantity";
import { Card } from "@polisyos/atlas-ui";

type RunExplainabilityPanelProps = {
  summary: RunInspectorSummary;
  level?: ExplainabilityLevel;
};

function buildRecordedExplainabilityCard(summary: RunInspectorSummary) {
  if (summary.decisionScore.lineage.status !== "verified") {
    return null;
  }
  return {
    confidence: summary.decisionScore,
    decisionGrade: summary.decisionView?.verdict ?? null,
    summary:
      summary.decisionView?.policySummary ??
      summary.primaryIssue?.message ??
      summary.decisionHeadline,
  };
}

function buildProvenanceSteps(
  summary: RunInspectorSummary,
  t: ReturnType<typeof useI18n>["t"],
): ProvenanceStep[] {
  const steps: ProvenanceStep[] = [];

  if (summary.evidenceContext?.dataNeeds?.length) {
    steps.push({
      detail: `${summary.evidenceContext.dataNeeds.length} evidence needs mapped to the run.`,
      id: "evidence-needs",
      label: "Evidence needs identified",
      source: "diagnostic-summary",
      type: "dataset",
    });
  }

  if (summary.evidenceContext?.fetchPlans?.length) {
    steps.push({
      detail: `${summary.evidenceContext.fetchPlans.length} fetch plans prepared for supporting evidence.`,
      id: "fetch-plans",
      label: "Evidence collection planned",
      source: "diagnostic-summary",
      type: "method",
    });
  }

  const started = readExplicitInstant(summary.run?.started_at);
  const finished = readExplicitInstant(summary.run?.finished_at);
  steps.push({
    detail: [
      t("pages.runs.report.paper.fields.startedAt") +
        " " +
        (started ?? t("common.unknown")),
      t("pages.runs.report.paper.fields.finishedAt") +
        " " +
        (finished ?? t("common.unknown")),
    ].join(" · "),
    id: "analysis-status",
    label: t("shell.routes.runAnalysisEyebrow"),
    diagnosticLabel: summary.run?.status ?? null,
    source: "diagnostic-summary",
    type: "result",
  });

  if (summary.governanceSummary) {
    steps.push({
      detail: governanceBlockerStatusMessage(
        summary.governanceBlockerProjection,
        t,
      ),
      id: "governance-review",
      label: "Governance review",
      source: "diagnostic-summary",
      type: "artifact",
    });
  }

  return steps;
}

function buildGovernancePasses(summary: RunInspectorSummary): GovernancePass[] {
  const passes: GovernancePass[] = [];

  if (summary.pipeline?.preflight) {
    const firstDiagnostic = summary.pipeline.preflight.diagnostics?.[0];
    passes.push({
      detail:
        firstDiagnostic?.message ??
        summary.pipeline.preflight.notes?.[0] ??
        undefined,
      id: "preflight",
      label: "Preflight",
      status: firstDiagnostic?.severity ?? null,
      vocabulary: "preflight_diagnostic",
    });
  }

  if (summary.pipeline?.evaluator) {
    passes.push({
      detail:
        summary.pipeline.evaluator.reasons?.[0] ??
        summary.pipeline.evaluator.diagnostics?.[0]?.message ??
        undefined,
      id: "evaluator",
      label: "Evaluator",
      status: summary.pipeline.evaluator.verdict ?? null,
      vocabulary: "evaluator_verdict",
    });
  }

  if (summary.pipeline?.reproducibility) {
    passes.push({
      detail:
        summary.pipeline.reproducibility.why_partial?.[0] ??
        summary.pipeline.reproducibility.suggested_next_step ??
        summary.pipeline.reproducibility.notes?.[0] ??
        undefined,
      id: "reproducibility",
      label: "Reproducibility",
      status: summary.pipeline.reproducibility.readiness ?? null,
      vocabulary: "reproducibility_readiness",
    });
  }

  return passes;
}

function buildExplainabilityGovernance(
  passes: GovernancePass[],
  summary: RunInspectorSummary,
): ExplainabilityGovernance | undefined {
  const projection = summary.run?.policy_design_case_projection;
  const blockers = projection ? projection.closeout_truth.blockers : [];
  const blockerProjection = summary.governanceBlockerProjection;
  if (
    blockerProjection.blockerCount === null ||
    blockerProjection.warningCount === null ||
    (passes.length === 0 &&
      summary.governanceIssues.length === 0 &&
      blockers.length === 0)
  ) {
    return undefined;
  }

  return {
    blockers,
    failed: blockerProjection.blockerCount,
    warnings: blockerProjection.warningCount,
  };
}

function buildReasoningSteps(summary: RunInspectorSummary): ReasoningStep[] {
  const steps: ReasoningStep[] = [
    {
      id: "question",
      summary:
        summary.decisionView?.policySummary ??
        "Policy run requested for review.",
      title: summary.decisionHeadline,
      type: "question",
    },
  ];

  if (summary.evidenceContext) {
    steps.push({
      id: "retrieval",
      metadata: {
        artifacts: String(summary.artifactRefs.length),
        fetchPlans: String(summary.evidenceContext.fetchPlans.length),
      },
      summary:
        "Evidence needs, plans, and supporting artifacts were assembled.",
      title: "Evidence gathered",
      type: "retrieval",
    });
  }

  if (summary.pipeline?.evaluator) {
    steps.push({
      detail: summary.pipeline.evaluator.reasons?.join("\n"),
      durationMs: summary.run?.duration_ms ?? undefined,
      id: "analysis",
      summary:
        summary.pipeline.evaluator.verdict ?? "Evaluator verdict unavailable",
      title: "Evaluator synthesized the evidence",
      type: "analysis",
    });
  }

  return steps;
}

export function RunExplainabilityPanel({
  summary,
  level = "summary",
}: RunExplainabilityPanelProps) {
  const { t } = useI18n();
  const explainabilityCard = useMemo(
    () => buildRecordedExplainabilityCard(summary),
    [summary],
  );
  const provenanceSteps = useMemo(
    () => buildProvenanceSteps(summary, t),
    [summary, t],
  );
  const governancePasses = useMemo(
    () => buildGovernancePasses(summary),
    [summary],
  );
  const governance = useMemo(
    () => buildExplainabilityGovernance(governancePasses, summary),
    [governancePasses, summary],
  );
  const reasoningSteps = useMemo(() => buildReasoningSteps(summary), [summary]);
  const hasCandidateMetrics =
    (summary.decisionView?.keyMetrics.length ?? 0) > 0 ||
    (summary.impactRows?.length ?? 0) > 0;
  const producerBlockers =
    summary.run?.policy_design_case_projection?.closeout_truth.blockers ?? [];

  return (
    <div className="space-y-4">
      {explainabilityCard ? (
        <ExplainabilityCard
          governance={governance}
          level={level}
          methodology={summary.pipeline?.source ?? undefined}
          verdict={explainabilityCard}
        />
      ) : null}
      <div data-quantity-metric-id={summary.decisionScore.metric_id}>
        <Quantity value={summary.decisionScore} variant="dense" />
      </div>

      {(!explainabilityCard || !governance) && producerBlockers.length > 0 ? (
        <Card className="space-y-3 p-4">
          <p className="text-sm font-semibold">
            {t("pages.runs.report.blockers")}
          </p>
          {producerBlockers.map((blocker) => (
            <BlockerCard
              blocker={blocker}
              key={`${blocker.code}:${blocker.message}`}
            />
          ))}
        </Card>
      ) : null}

      {level !== "glance" && (
        <div className="grid gap-4 lg:grid-cols-2">
          {provenanceSteps.length > 0 && (
            <Card className="p-4">
              <p className="mb-3 text-xs font-semibold">
                {t("pages.runs.explainability.provenanceChain")}
              </p>
              <ProvenanceChain steps={provenanceSteps} />
            </Card>
          )}

          {governancePasses.length > 0 && (
            <Card className="p-4">
              <p className="mb-3 text-xs font-semibold">
                {t("shared.ui.governancePassGrid.title")}
              </p>
              <GovernancePassGrid passes={governancePasses} />
            </Card>
          )}

          {hasCandidateMetrics && (
            <Card
              aria-label={t("pages.runs.explainability.attribution")}
              className="p-4"
              role="region"
            >
              <p className="mb-3 text-xs font-semibold">
                {t("pages.runs.explainability.attribution")}
              </p>
              <p className="text-muted text-sm">{t("common.unavailable")}</p>
            </Card>
          )}
        </div>
      )}

      {level === "deep" && (
        <div className="grid gap-4 lg:grid-cols-2">
          {hasCandidateMetrics && (
            <Card
              aria-label={t("pages.runs.explainability.factorImportance")}
              className="p-4"
              role="region"
            >
              <p className="mb-3 text-xs font-semibold">
                {t("pages.runs.explainability.factorImportance")}
              </p>
              <p className="text-muted text-sm">{t("common.unavailable")}</p>
            </Card>
          )}

          {reasoningSteps.length > 0 && (
            <Card className="p-4">
              <p className="mb-3 text-xs font-semibold">
                {t("pages.runs.explainability.reasoningChain")}
              </p>
              <ReasoningChainDisplay steps={reasoningSteps} />
            </Card>
          )}
        </div>
      )}
    </div>
  );
}
