import { useId, useMemo, useState, type ReactNode } from "react";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  normalizeAgentPipeline,
  summarizeAgentCostEvents,
  type AgentCostEventView,
  type AgentCostSummary,
} from "@/shared/lib/domain/agents";
import { readNonNegativeDurationMs } from "@/shared/lib/parsing";
import {
  formatBytes,
  formatCurrency,
  formatDate,
  formatDuration,
  formatNumber,
} from "@/shared/lib/utils";
import { Badge, EmptyState } from "@polisyos/atlas-ui";
import { Quantity, untracedDecisionQuantity } from "@/shared/ui/quantity";

type AgentPipelinePanelProps = {
  payload: unknown;
};

function AgentPipelineStatusLabel({
  className,
  fallback,
  ownerStatus,
}: {
  className?: string;
  fallback: string;
  ownerStatus: unknown;
}) {
  const { t } = useI18n();
  const statusValue =
    typeof ownerStatus === "string" && ownerStatus.trim() ? ownerStatus : null;
  const isWarning = statusValue === "warn";

  return (
    <span
      className={className}
      data-owner-verdict-caution={isWarning ? "true" : undefined}
      data-owner-verdict-diagnostic={statusValue ?? undefined}
    >
      {isWarning
        ? t("panels.agentPipeline.verdictWarning")
        : (statusValue ?? fallback)}
    </span>
  );
}

function AgentCostBreakdown({
  summary,
  reportedLabel,
  estimatedLabel,
  reuseEventsLabel,
  unknownLabel,
  groupLabel,
}: {
  summary: AgentCostSummary;
  reportedLabel: string;
  estimatedLabel: string;
  reuseEventsLabel: string;
  unknownLabel: string;
  groupLabel: string;
}) {
  const parts: Array<{ key: string; content: ReactNode }> = [];
  if (summary.reportedCostUsd !== null) {
    parts.push({
      key: "reported",
      content: (
        <span data-cost-origin="reported">
          {reportedLabel}:{" "}
          {formatCurrency(summary.reportedCostUsd, "USD", undefined, {
            maximumFractionDigits: 6,
          })}
        </span>
      ),
    });
  }
  if (summary.estimatedCostUsd !== null) {
    parts.push({
      key: "estimated",
      content: (
        <span data-cost-origin="estimated">
          {estimatedLabel}:{" "}
          {formatCurrency(summary.estimatedCostUsd, "USD", undefined, {
            maximumFractionDigits: 6,
          })}
        </span>
      ),
    });
  }
  if ((summary.costOriginCounts.reuse ?? 0) > 0) {
    parts.push({
      key: "reuse",
      content: (
        <span data-cost-origin="reuse">
          {reuseEventsLabel}: {formatNumber(summary.costOriginCounts.reuse)}
        </span>
      ),
    });
  }
  if (summary.costUnknown) {
    parts.push({
      key: "unknown",
      content: <span data-cost-origin="unknown">{unknownLabel}</span>,
    });
  }

  return (
    <div
      role="group"
      aria-label={groupLabel}
      data-cost-completeness={summary.costCompleteness}
    >
      {parts.length > 0
        ? parts.map((part, index) => (
            <span key={part.key}>
              {index > 0 ? " · " : ""}
              {part.content}
            </span>
          ))
        : "-"}
    </div>
  );
}

function PipelineScoreQuantity({
  point,
  metricId,
  label,
}: {
  point: number | null | undefined;
  metricId: string;
  label: string;
}) {
  return (
    <Quantity
      value={untracedDecisionQuantity({
        point,
        metricId,
        label,
        reasonCode: "agent_pipeline_without_lineage",
      })}
      precision={3}
      variant="dense"
    />
  );
}

export default function AgentPipelinePanel({
  payload,
}: AgentPipelinePanelProps) {
  const { t, label } = useI18n();
  const pipeline = useMemo(() => normalizeAgentPipeline(payload), [payload]);
  const performanceBudgetTitleId = useId();
  const [selectedKey, setSelectedKey] = useState<string | null>(null);

  const modelSummary = useMemo(() => {
    const bucket = new Map<
      string,
      {
        key: string;
        model: string;
        provider: string | null;
        modelVariantId: string | null;
        steps: number;
        promptTokens: number;
        completionTokens: number;
        totalTokens: number;
        providerLatencyMs: number | null;
        costEvents: AgentCostEventView[];
        unknownClaim: boolean;
        costSummary: AgentCostSummary;
      }
    >();

    for (const attempt of pipeline.attempts) {
      for (const step of attempt.steps) {
        const model = step.model ?? "mock";
        const key = step.modelVariantId ?? model;
        const existing = bucket.get(key) ?? {
          key,
          model,
          provider: step.provider,
          modelVariantId: step.modelVariantId,
          steps: 0,
          promptTokens: 0,
          completionTokens: 0,
          totalTokens: 0,
          providerLatencyMs: 0,
          costEvents: [],
          unknownClaim: false,
          costSummary: summarizeAgentCostEvents(
            [],
            pipeline.ownerControlJobAttempt,
          ),
        };
        existing.steps += 1;
        existing.promptTokens += step.promptTokens ?? 0;
        existing.completionTokens += step.completionTokens ?? 0;
        existing.totalTokens +=
          step.totalTokens ??
          (step.promptTokens ?? 0) + (step.completionTokens ?? 0);
        existing.providerLatencyMs =
          existing.providerLatencyMs === null || step.providerLatencyMs == null
            ? null
            : readNonNegativeDurationMs(
                existing.providerLatencyMs + step.providerLatencyMs,
              );
        existing.unknownClaim ||=
          step.ownerCostUnknown ||
          (pipeline.ownerControlJobAttempt === null &&
            (step.costEvents.length > 0 ||
              step.unattributedCostScalars.length > 0));
        existing.costEvents.push(...step.costEvents);
        if (!existing.provider && step.provider) {
          existing.provider = step.provider;
        }
        bucket.set(key, existing);
      }
    }

    const modelBucketsByEventId = new Map<string, Set<string>>();
    for (const row of bucket.values()) {
      for (const event of row.costEvents) {
        if (!event.currentOwnerEligible) {
          continue;
        }
        if (
          event.eventIdentityPresent === false ||
          event.eventId.length === 0
        ) {
          row.unknownClaim = true;
          continue;
        }
        const modelKeys = modelBucketsByEventId.get(event.eventId) ?? new Set();
        modelKeys.add(row.key);
        modelBucketsByEventId.set(event.eventId, modelKeys);
      }
    }

    // A producer event has one global identity. If the same identity is
    // projected into multiple model buckets, the input does not establish
    // which variant owns it; leave it unresolved in every affected row.
    for (const [eventId, modelKeys] of modelBucketsByEventId) {
      if (modelKeys.size < 2) {
        continue;
      }
      for (const modelKey of modelKeys) {
        const row = bucket.get(modelKey);
        if (!row) {
          continue;
        }
        row.unknownClaim = true;
        row.costEvents = row.costEvents.filter(
          (event) => event.eventId !== eventId,
        );
      }
    }

    return Array.from(bucket.values())
      .map((row) => ({
        ...row,
        costSummary: summarizeAgentCostEvents(
          row.costEvents,
          pipeline.ownerControlJobAttempt,
          row.unknownClaim,
        ),
      }))
      .sort((left, right) => right.totalTokens - left.totalTokens);
  }, [pipeline.attempts]);

  const selectedStep = useMemo(() => {
    if (!selectedKey) {
      return null;
    }
    for (const attempt of pipeline.attempts) {
      const found = attempt.steps.find(
        (step) =>
          `${attempt.attempt}:${step.agent}:${step.action}:${step.timestamp ?? "na"}` ===
          selectedKey,
      );
      if (found) {
        return found;
      }
    }
    return null;
  }, [pipeline.attempts, selectedKey]);

  if (
    !pipeline.attempts.length &&
    !pipeline.unattributedCostEvents.length &&
    !pipeline.unattributedCostScalars.length &&
    !pipeline.preflight
  ) {
    return (
      <EmptyState
        title={t("panels.agentPipeline.unavailableTitle")}
        body={t("panels.agentPipeline.unavailableBody")}
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="grid gap-2 md:grid-cols-4">
        <div className="border-line rounded-xl border p-2 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.agentPipeline.attempts")}
          </p>
          <p className="font-semibold">
            {formatNumber(pipeline.totalAttempts)}
          </p>
        </div>
        <div className="border-line rounded-xl border p-2 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.agentPipeline.latestVerdict")}
          </p>
          <p className="font-semibold">
            <AgentPipelineStatusLabel
              fallback={t("common.unknown")}
              ownerStatus={pipeline.latestVerdict}
            />
          </p>
        </div>
        <div className="border-line rounded-xl border p-2 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.agentPipeline.source")}
          </p>
          <p className="font-semibold">{pipeline.source ?? "-"}</p>
        </div>
        <div className="border-line rounded-xl border p-2 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.agentPipeline.promptData")}
          </p>
          <p className="font-semibold">
            {pipeline.hasPromptData ? t("common.yes") : t("common.no")}
          </p>
        </div>
      </div>

      {pipeline.notes.length ? (
        <div className="border-warning/30 bg-warning/5 text-warning rounded-xl border p-2 text-xs">
          {pipeline.notes.join(" · ")}
        </div>
      ) : null}

      {pipeline.unattributedCostEvents.length ? (
        <section className="bg-warning/5 border-warning/30 rounded-xl border p-3">
          <h4 className="mb-2 text-sm font-semibold">
            {t("panels.agentPipeline.unattributedCostEvents")}
          </h4>
          <p className="text-muted mb-2 text-xs">
            {t("panels.agentPipeline.unassignedAttemptScope")}
          </p>
          <ul className="space-y-1 text-xs">
            {pipeline.unattributedCostEvents.map((event) => (
              <li key={event.eventId}>
                <span className="font-mono">{event.eventId}</span>
                {" · "}
                <span className="font-medium">{event.costOrigin}</span>
                {" · "}
                {event.settlementStatus}
                {" · "}
                {event.costUsd != null
                  ? formatCurrency(event.costUsd, "USD", undefined, {
                      maximumFractionDigits: 6,
                    })
                  : t("panels.agentPipeline.costUnknown")}
                {event.preAdmissionAttemptId
                  ? ` · ${t("panels.agentPipeline.preAdmissionAttempt")}: ${event.preAdmissionAttemptId}`
                  : ""}
                {event.originEventId ? ` · ${event.originEventId}` : ""}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {pipeline.unattributedCostScalars.length ? (
        <section className="bg-warning/5 border-warning/30 rounded-xl border p-3">
          <h4 className="mb-2 text-sm font-semibold">
            {t("panels.agentPipeline.unattributedCostScalars")}
          </h4>
          <p className="text-muted mb-2 text-xs">
            {t("panels.agentPipeline.unassignedScalarScope")}
          </p>
          <ul className="space-y-1 text-xs">
            {pipeline.unattributedCostScalars.map((scalar, index) => (
              <li
                key={`${scalar.sourceKind}:${scalar.sourceField}:${scalar.attempt ?? "na"}:${scalar.sourceIndex ?? index}`}
              >
                <span className="font-mono">
                  {scalar.sourceKind}.{scalar.sourceField}
                </span>
                {" · "}
                {formatCurrency(scalar.claimedValueUsd, "USD", undefined, {
                  maximumFractionDigits: 6,
                })}
                {" · "}
                {scalar.scope}
                {scalar.modelVariantId ? ` · ${scalar.modelVariantId}` : ""}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {pipeline.performanceSummary ? (
        <section
          aria-labelledby={performanceBudgetTitleId}
          className="bg-panel/65 border-line rounded-xl border p-3"
        >
          <div className="mb-2 flex items-center justify-between gap-2">
            <h4 id={performanceBudgetTitleId} className="text-sm font-semibold">
              {t("panels.agentPipeline.performanceBudget")}
            </h4>
            <Badge
              kind={
                pipeline.performanceSummary.overBudgetCount > 0
                  ? "warn"
                  : pipeline.performanceSummary.withinBudget
                    ? "ok"
                    : "neutral"
              }
            >
              {pipeline.performanceSummary.overBudgetCount > 0
                ? t("panels.agentPipeline.overBudget", {
                    count: formatNumber(
                      pipeline.performanceSummary.overBudgetCount,
                    ),
                  })
                : pipeline.performanceSummary.withinBudget
                  ? t("panels.agentPipeline.withinBudget")
                  : t("common.unknown")}
            </Badge>
          </div>
          <div className="grid gap-2 md:grid-cols-4">
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.variantsCompleted")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.performanceSummary.variantsCompleted)} /{" "}
                {formatNumber(pipeline.performanceSummary.variantsTotal)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.failedVariants")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.performanceSummary.variantsFailed)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.llmLatency")}
              </p>
              <p className="text-sm font-semibold">
                {formatDuration(pipeline.performanceSummary.llmLatencyMs)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.totalTokens")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.performanceSummary.totalTokens)}
              </p>
            </div>
          </div>
          {pipeline.performanceSummary.phaseBudgets.length > 0 ? (
            <div className="mt-3 space-y-2">
              {pipeline.performanceSummary.phaseBudgets.map((row, idx) => (
                <div
                  key={`${row.phase}:${idx}`}
                  className={
                    row.status.label === "over_budget"
                      ? "border-warning/35 bg-warning/5 grid gap-2 rounded-lg border p-2 text-xs md:grid-cols-5"
                      : "bg-canvas/30 border-line grid gap-2 rounded-lg border p-2 text-xs md:grid-cols-5"
                  }
                >
                  <div className="md:col-span-2">
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.phase")}
                    </p>
                    <p className="font-semibold break-words">{row.phase}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.category")}
                    </p>
                    <p>{row.category}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.observed")}
                    </p>
                    <p>{formatDuration(row.durationMs)}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.budget")}
                    </p>
                    <p>{formatDuration(row.budgetMs)}</p>
                  </div>
                  <div className="md:col-span-5">
                    <Badge
                      kind={
                        row.status.label === "over_budget"
                          ? "warn"
                          : row.status.label === "within_budget"
                            ? "ok"
                            : "neutral"
                      }
                    >
                      {row.status.label}
                    </Badge>
                  </div>
                </div>
              ))}
            </div>
          ) : null}
        </section>
      ) : null}

      {pipeline.retrieval ? (
        <section className="bg-panel/65 border-line rounded-xl border p-3">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h4 className="text-sm font-semibold">
              {t("panels.agentPipeline.retrievalTelemetry")}
            </h4>
            <p className="text-muted text-xs">
              {pipeline.retrieval.mode} /{" "}
              {label(
                "retrievalLane",
                pipeline.retrieval.laneUsed,
                pipeline.retrieval.laneUsed,
              )}
            </p>
          </div>
          <div className="grid gap-2 md:grid-cols-4">
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.metadataDocs")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.retrieval.metadataDocsFetched)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.indexSize")}
              </p>
              <p className="text-sm font-semibold">
                {formatBytes(pipeline.retrieval.localIndexSizeBytes)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.indexDocs")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.retrieval.localIndexDocsTotal)}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.filteredPromoted")}
              </p>
              <p className="text-sm font-semibold">
                {formatNumber(pipeline.retrieval.candidatesFiltered)} /{" "}
                {formatNumber(pipeline.retrieval.candidatesPromoted)}
              </p>
            </div>
          </div>
          {pipeline.retrieval.phases.length > 0 ? (
            <div className="mt-3 space-y-2">
              {pipeline.retrieval.phases.map((phase) => (
                <div
                  key={`${phase.phase}:${phase.lane ?? "none"}`}
                  className="bg-canvas/20 border-line grid gap-2 rounded-lg border p-2 text-xs md:grid-cols-6"
                >
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.phase")}
                    </p>
                    <p className="font-semibold">{phase.phase}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.lane")}
                    </p>
                    <p>
                      {label("retrievalLane", phase.lane, phase.lane ?? "-")}
                    </p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.duration")}
                    </p>
                    <p>{formatDuration(phase.durationMs)}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.candidates")}
                    </p>
                    <p>{formatNumber(phase.candidatesTotal)}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.selected")}
                    </p>
                    <p>{formatNumber(phase.candidatesSelected)}</p>
                  </div>
                  <div>
                    <p className="text-muted uppercase">
                      {t("panels.agentPipeline.docsFetched")}
                    </p>
                    <p>{formatNumber(phase.docsFetched)}</p>
                  </div>
                </div>
              ))}
            </div>
          ) : null}
          {pipeline.retrieval.notes.length > 0 ? (
            <p className="text-warning mt-2 text-xs">
              {pipeline.retrieval.notes.join(" · ")}
            </p>
          ) : null}
        </section>
      ) : null}

      <section className="bg-panel/65 border-line rounded-xl border p-3">
        <div className="mb-2 flex items-center justify-between gap-2">
          <h4 className="text-sm font-semibold">
            {t("panels.agentPipeline.preflightDiagnostics")}
          </h4>
          <Badge
            kind={
              pipeline.preflight?.readyToRun === true
                ? "ok"
                : pipeline.preflight?.readyToRun === false
                  ? "warn"
                  : "neutral"
            }
          >
            <span data-testid="agent-preflight-status">
              {pipeline.preflight?.readyToRun === true
                ? t("common.ready")
                : pipeline.preflight?.readyToRun === false
                  ? t("common.blocked")
                  : t("common.unknown")}
            </span>
          </Badge>
        </div>
        <p
          className="text-muted text-xs"
          data-testid="agent-preflight-diagnostic-count"
          data-count={pipeline.preflight?.diagnostics?.length ?? "unknown"}
        >
          {t("panels.agentPipeline.diagnostics", {
            count:
              pipeline.preflight?.diagnostics === null ||
              pipeline.preflight === null
                ? t("common.unknown")
                : formatNumber(pipeline.preflight.diagnostics.length),
          })}
        </p>
        {pipeline.preflight?.diagnostics &&
        pipeline.preflight.diagnostics.length > 0 ? (
          <div className="mt-2 space-y-2">
            {pipeline.preflight.diagnostics.map((diag, idx) => (
              <div
                key={`${diag.code}:${idx}`}
                className="bg-canvas/30 border-line rounded-lg border p-2 text-xs"
              >
                <p className="font-semibold">
                  {diag.code} (
                  {label("governanceSeverity", diag.severity, diag.severity)})
                </p>
                <p>{diag.message}</p>
                {diag.replanningHints.length > 0 ? (
                  <p className="text-muted mt-1">
                    {t("panels.agentPipeline.hints", {
                      hints: diag.replanningHints.join(" · "),
                    })}
                  </p>
                ) : null}
              </div>
            ))}
          </div>
        ) : null}
      </section>

      {pipeline.evaluator ? (
        <section className="bg-panel/65 border-line rounded-xl border p-3">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h4 className="text-sm font-semibold">
              {t("panels.agentPipeline.evaluatorVerdict")}
            </h4>
            <Badge kind="neutral">
              <AgentPipelineStatusLabel
                fallback={t("common.unknown")}
                ownerStatus={pipeline.evaluator.verdict}
              />
            </Badge>
          </div>
          <div className="grid gap-2 text-xs md:grid-cols-3">
            <div className="bg-canvas/30 border-line rounded-lg border p-2">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.totalScore")}
              </p>
              <p className="text-sm font-semibold">
                <PipelineScoreQuantity
                  point={pipeline.evaluator.scores.totalScore}
                  metricId="agent_pipeline_total_score"
                  label={t("panels.agentPipeline.totalScore")}
                />
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.kpiConstraints")}
              </p>
              <p className="text-sm font-semibold">
                <PipelineScoreQuantity
                  point={pipeline.evaluator.scores.kpiScore}
                  metricId="agent_pipeline_kpi_score"
                  label={t("panels.agentPipeline.kpiConstraints")}
                />{" "}
                /{" "}
                <PipelineScoreQuantity
                  point={pipeline.evaluator.scores.constraintsScore}
                  metricId="agent_pipeline_constraints_score"
                  label={t("panels.agentPipeline.kpiConstraints")}
                />
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.dataBudget")}
              </p>
              <p className="text-sm font-semibold">
                <PipelineScoreQuantity
                  point={pipeline.evaluator.scores.dataQualityScore}
                  metricId="agent_pipeline_data_quality_score"
                  label={t("panels.agentPipeline.dataBudget")}
                />{" "}
                /{" "}
                <PipelineScoreQuantity
                  point={pipeline.evaluator.scores.budgetScore}
                  metricId="agent_pipeline_budget_score"
                  label={t("panels.agentPipeline.dataBudget")}
                />
              </p>
            </div>
          </div>
          {pipeline.evaluator.reasons.length > 0 ? (
            <p className="text-muted mt-2 text-xs">
              {t("panels.agentPipeline.reasons", {
                reasons: pipeline.evaluator.reasons.join(" · "),
              })}
            </p>
          ) : null}
        </section>
      ) : null}

      {pipeline.iterationLifecycle || pipeline.reproducibility ? (
        <section className="bg-panel/65 border-line rounded-xl border p-3">
          <h4 className="mb-2 text-sm font-semibold">
            {t("panels.agentPipeline.iterationAndRepro")}
          </h4>
          <div className="grid gap-2 md:grid-cols-2">
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.state")}
              </p>
              <p className="font-semibold">
                {label(
                  "workflowStates",
                  pipeline.iterationLifecycle?.state,
                  pipeline.iterationLifecycle?.state ?? "-",
                )}{" "}
                (
                {t("panels.agentPipeline.iteration", {
                  count:
                    pipeline.iterationLifecycle?.iteration == null
                      ? t("common.unavailable")
                      : formatNumber(pipeline.iterationLifecycle.iteration),
                })}
                )
              </p>
              <p className="text-muted">
                {t("panels.agentPipeline.stop", {
                  reason: pipeline.iterationLifecycle?.stopReason ?? "-",
                })}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted uppercase">
                {t("panels.agentPipeline.seedPlanHash")}
              </p>
              <p className="font-semibold">
                {formatNumber(pipeline.reproducibility?.seed ?? 0)}
              </p>
              <p className="text-muted break-all">
                {pipeline.reproducibility?.planHash ?? "-"}
              </p>
            </div>
          </div>
        </section>
      ) : null}

      {modelSummary.length > 0 ? (
        <section className="bg-panel/65 border-line rounded-xl border p-3">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h4 className="text-sm font-semibold">
              {t("panels.agentPipeline.modelComparison")}
            </h4>
            <p className="text-muted text-xs">
              {t("panels.agentPipeline.variants", {
                count: formatNumber(modelSummary.length),
              })}
            </p>
          </div>
          <p className="text-muted mb-2 text-xs">
            {pipeline.ownerControlJobAttempt !== null
              ? t("panels.agentPipeline.ownerAttemptScope", {
                  attempt: pipeline.ownerControlJobAttempt,
                })
              : t("panels.agentPipeline.ownerAttemptUnknown")}
          </p>
          <div className="space-y-2">
            {modelSummary.map((row) => (
              <div
                key={row.key}
                role="group"
                aria-label={
                  t("panels.agentPipeline.variant") +
                  ": " +
                  (row.modelVariantId ?? row.model)
                }
                data-model-variant-id={row.modelVariantId ?? undefined}
                className="bg-canvas/30 border-line grid gap-2 rounded-lg border p-2 text-xs md:grid-cols-7"
              >
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.model")}
                  </p>
                  <p className="font-semibold">{row.model}</p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.variant")}
                  </p>
                  <p>{row.modelVariantId ?? "-"}</p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.provider")}
                  </p>
                  <p>{row.provider ?? "-"}</p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.tokens")}
                  </p>
                  <p>{formatNumber(row.totalTokens)}</p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.promptCompletion")}
                  </p>
                  <p>
                    {formatNumber(row.promptTokens)} /{" "}
                    {formatNumber(row.completionTokens)}
                  </p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.providerLatency")}
                  </p>
                  <p>{formatDuration(row.providerLatencyMs)}</p>
                </div>
                <div>
                  <p className="text-muted text-[10px] uppercase">
                    {t("panels.agentPipeline.cost")}
                  </p>
                  <AgentCostBreakdown
                    summary={row.costSummary}
                    groupLabel={t("panels.agentPipeline.cost")}
                    reportedLabel={t("panels.agentPipeline.reportedCost")}
                    estimatedLabel={t("panels.agentPipeline.estimatedCost")}
                    reuseEventsLabel={t("panels.agentPipeline.reuseEvents")}
                    unknownLabel={t("panels.agentPipeline.costUnknown")}
                  />
                </div>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      <div className="grid gap-3 lg:grid-cols-[1.7fr_1fr]">
        <div className="space-y-3">
          {pipeline.attempts.map((attempt) => (
            <section
              key={attempt.attempt}
              className="bg-panel/70 border-line rounded-xl border p-3"
            >
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <h4 className="text-sm font-semibold">
                    {t("panels.agentPipeline.attempt", {
                      attempt: attempt.attempt,
                    })}
                  </h4>
                  <Badge
                    data-kind="neutral"
                    data-owner-status={attempt.status}
                    kind="neutral"
                  >
                    {attempt.status}
                  </Badge>
                  {attempt.verdict ? (
                    <AgentPipelineStatusLabel
                      className="bg-canvas/60 border-line rounded-full border px-2 py-0.5 text-xs"
                      fallback={t("common.unknown")}
                      ownerStatus={attempt.verdict}
                    />
                  ) : null}
                </div>
                <p className="text-muted text-xs">
                  {t("panels.agentPipeline.observedActivitySpan")}
                  {attempt.startedAt
                    ? ` · ${formatDate(attempt.startedAt)}`
                    : ""}
                  {attempt.finishedAt
                    ? ` → ${formatDate(attempt.finishedAt)}`
                    : ""}{" "}
                  ·{" "}
                  {attempt.durationMs === null
                    ? t("common.unknown")
                    : formatDuration(attempt.durationMs)}
                </p>
              </div>

              <div className="flex flex-wrap gap-2">
                {attempt.steps.map((step) => {
                  const key = `${attempt.attempt}:${step.agent}:${step.action}:${step.timestamp ?? "na"}`;
                  const isSelected = key === selectedKey;
                  return (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={isSelected}
                      onClick={() => setSelectedKey(key)}
                      className={
                        isSelected
                          ? "border-text/35 bg-text/5 rounded-xl border px-3 py-2 text-left"
                          : "border-line bg-panel rounded-xl border px-3 py-2 text-left"
                      }
                    >
                      <div className="mb-1 flex items-center gap-2">
                        <span className="text-xs font-semibold uppercase">
                          {step.agentLabel}
                        </span>
                        <Badge
                          data-kind="neutral"
                          data-owner-status={step.status}
                          kind="neutral"
                        >
                          {step.status}
                        </Badge>
                      </div>
                      <p className="text-sm font-semibold">
                        {step.actionLabel}
                      </p>
                      <p className="text-muted text-xs">
                        {formatDate(step.timestamp)}
                      </p>
                    </button>
                  );
                })}
              </div>
            </section>
          ))}
        </div>

        <section className="bg-panel/85 border-line rounded-xl border p-3">
          {selectedStep ? (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-2">
                <h4 className="text-sm font-semibold">
                  {selectedStep.agentLabel}
                </h4>
                <Badge
                  data-kind="neutral"
                  data-owner-status={selectedStep.status}
                  kind="neutral"
                >
                  {selectedStep.status}
                </Badge>
              </div>
              <div className="text-sm">
                <p className="text-muted text-xs uppercase">
                  {t("panels.agentPipeline.action")}
                </p>
                <p className="font-semibold">{selectedStep.actionLabel}</p>
              </div>
              <div className="text-sm">
                <p className="text-muted text-xs uppercase">
                  {t("panels.agentPipeline.summary")}
                </p>
                <p>{selectedStep.summary ?? "-"}</p>
              </div>
              <div className="grid gap-2 text-sm md:grid-cols-2">
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.model")}
                  </p>
                  <p>{selectedStep.model ?? "-"}</p>
                </div>
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.provider")}
                  </p>
                  <p>{selectedStep.provider ?? "-"}</p>
                </div>
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.variant")}
                  </p>
                  <p>{selectedStep.modelVariantId ?? "-"}</p>
                </div>
                {selectedStep.recordedLatencyMs != null ? (
                  <div>
                    <p className="text-muted text-xs uppercase">
                      {t("panels.agentPipeline.latency")}
                    </p>
                    <p>{formatDuration(selectedStep.recordedLatencyMs)}</p>
                  </div>
                ) : (
                  <>
                    <div>
                      <p className="text-muted text-xs uppercase">
                        {t("panels.agentPipeline.observedStepDuration")}
                      </p>
                      <p>{formatDuration(selectedStep.observedDurationMs)}</p>
                    </div>
                    <div>
                      <p className="text-muted text-xs uppercase">
                        {t("panels.agentPipeline.providerLatency")}
                      </p>
                      <p>{formatDuration(selectedStep.providerLatencyMs)}</p>
                    </div>
                  </>
                )}
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.promptTokens")}
                  </p>
                  <p>{formatNumber(selectedStep.promptTokens)}</p>
                </div>
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.completionTokens")}
                  </p>
                  <p>{formatNumber(selectedStep.completionTokens)}</p>
                </div>
                <div>
                  <p className="text-muted text-xs uppercase">
                    {t("panels.agentPipeline.cost")}
                  </p>
                  <AgentCostBreakdown
                    groupLabel={t("panels.agentPipeline.cost")}
                    summary={summarizeAgentCostEvents(
                      selectedStep.costEvents,
                      pipeline.ownerControlJobAttempt,
                      selectedStep.ownerCostUnknown,
                    )}
                    reportedLabel={t("panels.agentPipeline.reportedCost")}
                    estimatedLabel={t("panels.agentPipeline.estimatedCost")}
                    reuseEventsLabel={t("panels.agentPipeline.reuseEvents")}
                    unknownLabel={t("panels.agentPipeline.costUnknown")}
                  />
                </div>
              </div>
              {selectedStep.costEvents?.length ? (
                <div>
                  <p className="text-muted mb-1 text-xs uppercase">
                    {t("panels.agentPipeline.costEvents")}
                  </p>
                  <ul className="space-y-1 text-xs">
                    {selectedStep.costEvents.map((event) => (
                      <li key={event.eventId}>
                        <span className="font-mono">{event.eventId}</span>
                        {" · "}
                        <span className="font-medium">{event.costOrigin}</span>
                        {" · "}
                        {event.settlementStatus}
                        {" · "}
                        {event.costUsd != null
                          ? formatCurrency(event.costUsd, "USD", undefined, {
                              maximumFractionDigits: 6,
                            })
                          : t("panels.agentPipeline.costUnknown")}
                        {event.currentOwnerEligible
                          ? ` · ${t("panels.agentPipeline.controlJobAttempt")}: ${event.controlJobAttempt}`
                          : ` · ${t("panels.agentPipeline.eventCostNotAttributed")}`}
                        {event.originEventId ? ` · ${event.originEventId}` : ""}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {selectedStep.prompt ? (
                <div>
                  <p className="text-muted mb-1 text-xs uppercase">
                    {t("panels.agentPipeline.prompt")}
                  </p>
                  <pre className="bg-canvas/60 border-line max-h-44 overflow-auto rounded-lg border p-2 text-[11px] leading-relaxed">
                    {selectedStep.prompt}
                  </pre>
                </div>
              ) : null}
              {selectedStep.response ? (
                <div>
                  <p className="text-muted mb-1 text-xs uppercase">
                    {t("panels.agentPipeline.response")}
                  </p>
                  <pre className="bg-canvas/60 border-line max-h-44 overflow-auto rounded-lg border p-2 text-[11px] leading-relaxed">
                    {selectedStep.response}
                  </pre>
                </div>
              ) : null}
              <details className="bg-canvas/40 border-line rounded-lg border p-2 text-xs">
                <summary className="cursor-pointer font-semibold">
                  {t("panels.agentPipeline.rawDetails")}
                </summary>
                {selectedStep.detailsCostScope === "not_established" ? (
                  <p className="text-muted mt-2">
                    {t("panels.agentPipeline.rawDetailsNotEstablished")}
                  </p>
                ) : null}
                <pre className="mt-2 max-h-40 overflow-auto">
                  {JSON.stringify(selectedStep.details, null, 2)}
                </pre>
              </details>
            </div>
          ) : (
            <p className="text-muted text-sm">
              {t("panels.agentPipeline.selectStep")}
            </p>
          )}
        </section>
      </div>
    </div>
  );
}
