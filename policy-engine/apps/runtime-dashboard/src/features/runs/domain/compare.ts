import { z } from "zod";

import type { RunTimelinePayload, RunErrorsPayload } from "@/api/validators";
import { governanceBlockerStatusMessage } from "./governanceStatusPresentation";
import {
  resolveGovernanceBlockerProjection,
  type GovernanceBlockerProjection,
  type GovernanceIssueView,
} from "@/shared/lib/domain/governance";
import type { RunDetailSummary } from "@/features/runs/routes/useRunDetailSummary";
import type {
  LegacyProvingGroundPayload,
  QuantityValueOutput,
  RunTimelineEvent,
} from "@polisyos/runtime-api-client";

type ComparisonRow = {
  label: string;
  base: string;
  target: string;
  delta: string;
};

export type AuditTrailSource = "governance" | "runtime" | "timeline";

export type AuditTrailEntry = {
  id: string;
  ownerLabel: string | null;
  recordedState: RunTimelineEvent["event"] | null;
  source: AuditTrailSource;
  title: string;
  body: string;
  timestamp: string | null;
};

export type RunReportSnapshot = {
  artifactRefs: RunDetailSummary["artifactRefs"];
  auditTrail: AuditTrailEntry[];
  blockerCount: number | null;
  governanceBlockerProjection?: GovernanceBlockerProjection;
  decisionConfidence: string | null;
  decisionHeadline: string;
  decisionScore: QuantityValueOutput;
  governanceIssues: GovernanceIssueView[];
  impactOwnerLabels?: Array<{
    label: string;
    ownerLabel: string;
  }>;
  impactRows: Array<{
    label: string;
    quantity: QuantityValueOutput;
  }>;
  mainUncertainty: string;
  primaryVerdict: string | null;
  runId: string | null;
  status: string | null;
  strongestEvidence: {
    body: string;
    provenance: string;
    title: string;
  };
  transportStatus: string;
};

export type RunDeckSnapshot = {
  fixture_authority?: LegacyProvingGroundPayload["fixture_authority"];
  close: {
    commentWindow: string;
    downstreamDependencies: string[];
    nextAction: string;
  };
  cover: {
    eyebrow: string;
    subtitle: string;
    title: string;
  };
  evidence: {
    body: string;
    provenance: string;
    quote: string;
    title: string;
  };
  metrics: {
    cards: Array<
      | {
          kind: "quantity";
          label: string;
          quantity: QuantityValueOutput;
        }
      | {
          kind: "text";
          label: string;
          value: string;
        }
    >;
    title: string;
  };
  report: RunReportSnapshot;
  tradeoff: {
    reviewContext?: string[];
    supportingContext?: string[];
    title: string;
    [presentationKey: string]: string | string[] | undefined;
  };
  verdict: {
    blockers: string;
    confidence: string;
    headline: string;
    status: string;
    verdict: string;
  };
};

function humanizeToken(value: string | null | undefined) {
  if (!value) {
    return "Unknown";
  }
  return value
    .replace(/[_-]+/g, " ")
    .trim()
    .replace(/\b\w/g, (match) => match.toUpperCase());
}

function formatPercent(value: number | null | undefined) {
  if (typeof value !== "number" || Number.isNaN(value)) {
    return "Unknown";
  }
  return `${Math.round(value * 100)}%`;
}

function quantityPoint(value: QuantityValueOutput): number | null {
  return typeof value.point === "number" && Number.isFinite(value.point)
    ? value.point
    : null;
}

function pickStrongestEvidence(summary: RunDetailSummary) {
  if (summary.selectedPromotion) {
    return {
      body: `${humanizeToken(summary.selectedPromotion.datasetId)} is queued on ${humanizeToken(summary.selectedPromotion.sourceLane)} with ${formatPercent(summary.selectedPromotion.confidence)} confidence.`,
      provenance: `${summary.selectedPromotion.connectorId} / ${summary.selectedPromotion.promotionId}`,
      title: "Promotion lane signal",
    };
  }

  if (summary.selectedPlan) {
    return {
      body: `${humanizeToken(summary.selectedPlan.datasetId)} maps ${summary.selectedPlan.matchedNeedIds.length} needs through ${humanizeToken(summary.selectedPlan.sourceLane)}.`,
      provenance: `${summary.selectedPlan.connectorId} / ${summary.selectedPlan.planId}`,
      title: "Evidence plan match",
    };
  }

  if (summary.selectedNeed) {
    return {
      body: `${humanizeToken(summary.selectedNeed.metric)} spans ${summary.selectedNeed.timeStart} to ${summary.selectedNeed.timeEnd} at ${humanizeToken(summary.selectedNeed.granularity)} resolution.`,
      provenance: `Need ${summary.selectedNeed.needId}`,
      title: "Run-scoped need",
    };
  }

  return {
    body: "Runtime has not attached a specific promotion, plan, or need to this run yet.",
    provenance: "Run context",
    title: "Evidence pending",
  };
}

function resolvePrimaryVerdict(summary: RunDetailSummary) {
  return summary.decisionView?.verdict ?? null;
}

function resolveDecisionConfidence(summary: RunDetailSummary) {
  return summary.decisionView?.confidence ?? null;
}

function resolveMainUncertainty(
  summary: RunDetailSummary,
  auditTrail: AuditTrailEntry[],
) {
  const primaryIssue = summary.primaryIssue?.message?.trim();
  if (primaryIssue) {
    return primaryIssue;
  }

  const flaggedEntry = auditTrail.find((entry) => entry.source !== "timeline");
  if (flaggedEntry) {
    return `${flaggedEntry.title}: ${flaggedEntry.body}`;
  }

  return "No runtime or governance diagnostic was returned.";
}

function buildDeckMetrics(
  report: RunReportSnapshot,
  blockersLabel: string,
): RunDeckSnapshot["metrics"]["cards"] {
  const [primaryImpact] = report.impactRows;
  const [primaryImpactLabel] = report.impactOwnerLabels ?? [];
  const impactCard = primaryImpact
    ? ({
        kind: "quantity" as const,
        label: "Impact delta",
        quantity: primaryImpact.quantity,
      } satisfies RunDeckSnapshot["metrics"]["cards"][number])
    : ({
        kind: "text" as const,
        label: "Impact delta",
        value: primaryImpactLabel?.ownerLabel || "Unknown",
      } satisfies RunDeckSnapshot["metrics"]["cards"][number]);

  return [
    {
      kind: "quantity" as const,
      label: "Decision score",
      quantity: report.decisionScore,
    },
    {
      kind: "text" as const,
      label: "Blocker state",
      value: blockersLabel,
    },
    impactCard,
    {
      kind: "text" as const,
      label: "Artifact continuity",
      value: String(report.artifactRefs.length),
    },
  ];
}

function buildDownstreamDependencies(summary: RunDetailSummary) {
  const dependencies = [
    ...summary.artifactRefs.slice(0, 2).map((ref) => humanizeToken(ref.kind)),
    summary.selectedPromotion
      ? `${summary.selectedPromotion.status} promotion review`
      : null,
    summary.transportStatus || null,
  ].filter((value): value is string => Boolean(value));

  return dependencies.length > 0
    ? dependencies
    : ["No downstream dependency string was returned for this run."];
}

function stringifyDelta(baseValue: number, targetValue: number) {
  const delta = targetValue - baseValue;
  return `${delta >= 0 ? "+" : ""}${delta}`;
}

export function buildRunComparison(
  baseSummary: RunDetailSummary,
  targetSummary: RunDetailSummary,
): ComparisonRow[] {
  const baseDecisionScore = quantityPoint(baseSummary.decisionScore);
  const targetDecisionScore = quantityPoint(targetSummary.decisionScore);
  return [
    {
      label: "Decision score",
      base: baseDecisionScore?.toFixed(2) ?? "unavailable",
      target: targetDecisionScore?.toFixed(2) ?? "unavailable",
      delta:
        baseDecisionScore === null || targetDecisionScore === null
          ? "unavailable"
          : `${targetDecisionScore >= baseDecisionScore ? "+" : ""}${(
              targetDecisionScore - baseDecisionScore
            ).toFixed(2)}`,
    },
    {
      label: "Governance blockers",
      base:
        baseSummary.blockerCount === null
          ? "Unknown"
          : String(baseSummary.blockerCount),
      target:
        targetSummary.blockerCount === null
          ? "Unknown"
          : String(targetSummary.blockerCount),
      delta:
        baseSummary.blockerCount === null || targetSummary.blockerCount === null
          ? "unavailable"
          : stringifyDelta(
              baseSummary.blockerCount,
              targetSummary.blockerCount,
            ),
    },
    {
      label: "Artifact refs",
      base: String(baseSummary.artifactRefs.length),
      target: String(targetSummary.artifactRefs.length),
      delta: stringifyDelta(
        baseSummary.artifactRefs.length,
        targetSummary.artifactRefs.length,
      ),
    },
    {
      label: "Evidence plans",
      base: String(baseSummary.evidenceContext?.fetchPlans.length ?? 0),
      target: String(targetSummary.evidenceContext?.fetchPlans.length ?? 0),
      delta: stringifyDelta(
        baseSummary.evidenceContext?.fetchPlans.length ?? 0,
        targetSummary.evidenceContext?.fetchPlans.length ?? 0,
      ),
    },
    {
      label: "Promotion candidates",
      base: String(
        baseSummary.evidenceContext?.promotionCandidates.length ?? 0,
      ),
      target: String(
        targetSummary.evidenceContext?.promotionCandidates.length ?? 0,
      ),
      delta: stringifyDelta(
        baseSummary.evidenceContext?.promotionCandidates.length ?? 0,
        targetSummary.evidenceContext?.promotionCandidates.length ?? 0,
      ),
    },
  ];
}

const auditTimestampSchema = z.iso.datetime({ offset: true });

function parseAuditInstant(timestamp: string | null) {
  if (
    timestamp === null ||
    !auditTimestampSchema.safeParse(timestamp).success
  ) {
    return null;
  }

  const milliseconds = Date.parse(timestamp);
  if (!Number.isFinite(milliseconds)) return null;

  // Keep the fraction that Date drops, ignoring trailing zeros on equal instants.
  const subMillisecondDigits = timestamp.match(/\.\d{3}(\d+)/u)?.[1] ?? "";
  return {
    milliseconds,
    subMillisecond: subMillisecondDigits.replace(/0+$/u, ""),
  };
}

export function buildAuditTrail({
  errors,
  governanceIssues,
  timelineEvents,
}: {
  errors: RunErrorsPayload["errors"];
  governanceIssues: GovernanceIssueView[];
  timelineEvents: RunTimelinePayload["timeline"]["events"];
}): AuditTrailEntry[] {
  const governanceEntries = governanceIssues.map((issue, index) => ({
    id: `issue-${issue.code}-${index}`,
    ownerLabel: issue.severity,
    recordedState: null,
    source: "governance" as const,
    title: issue.message,
    body: issue.passId ?? issue.code,
    timestamp: null,
  }));

  const errorEntries = (errors ?? []).map((error, index) => ({
    id: `error-${error.code}-${index}`,
    ownerLabel: error.code,
    recordedState: null,
    source: "runtime" as const,
    title: error.message,
    body: error.node_alias
      ? `${error.source} · ${error.node_alias}`
      : error.source,
    timestamp: error.timestamp ?? null,
  }));

  const timelineEntries = (timelineEvents ?? []).map((event) => ({
    id: `timeline-${event.index}-${event.event}`,
    ownerLabel: null,
    recordedState: event.event,
    source: "timeline" as const,
    title: event.event,
    body: event.phase,
    timestamp: event.timestamp ?? null,
  }));

  return [...errorEntries, ...governanceEntries, ...timelineEntries]
    .map((entry) => ({ entry, instant: parseAuditInstant(entry.timestamp) }))
    .sort(({ instant: left }, { instant: right }) => {
      if (left === null) return right === null ? 0 : 1;
      if (right === null) return -1;

      const byMilliseconds = right.milliseconds - left.milliseconds;
      if (byMilliseconds !== 0) return byMilliseconds;
      if (left.subMillisecond === right.subMillisecond) return 0;
      return left.subMillisecond < right.subMillisecond ? 1 : -1;
    })
    .map(({ entry }) => entry);
}

export function buildRunReportSnapshot(
  summary: RunDetailSummary,
  auditTrail: AuditTrailEntry[],
): RunReportSnapshot {
  const strongestEvidence = pickStrongestEvidence(summary);

  return {
    artifactRefs: summary.artifactRefs.map((ref) => ({ ...ref })),
    auditTrail,
    blockerCount: summary.blockerCount,
    governanceBlockerProjection: summary.governanceBlockerProjection,
    decisionConfidence: resolveDecisionConfidence(summary),
    decisionHeadline: summary.decisionHeadline,
    decisionScore: summary.decisionScore,
    governanceIssues: summary.governanceIssues,
    impactOwnerLabels: (summary.impactRows ?? [])
      .map((row) => ({
        label: row.label,
        ownerLabel: row.display?.trim() || "",
      }))
      .filter((row) => row.ownerLabel.length > 0),
    impactRows: [],
    mainUncertainty: resolveMainUncertainty(summary, auditTrail),
    primaryVerdict: resolvePrimaryVerdict(summary),
    runId: summary.run?.run_id ?? null,
    status: summary.run?.status ?? null,
    strongestEvidence,
    transportStatus: summary.transportStatus,
  };
}

export function buildRunDeckSnapshot(
  summary: RunDetailSummary,
  auditTrail: AuditTrailEntry[],
  t: Parameters<typeof governanceBlockerStatusMessage>[1],
): RunDeckSnapshot {
  // Derive both projections together, so an earlier report cannot be paired with a new run revision.
  const report = buildRunReportSnapshot(summary, auditTrail);
  const evidencePlanCount = summary.evidenceContext?.fetchPlans.length ?? 0;
  const promotionCount =
    summary.evidenceContext?.promotionCandidates.length ?? 0;
  const verdictLabel = report.primaryVerdict?.trim() || "Unknown";
  const confidenceLabel = report.decisionConfidence?.trim() || "Unknown";
  const blockersLabel = governanceBlockerStatusMessage(
    report.governanceBlockerProjection ??
      resolveGovernanceBlockerProjection(null),
    t,
  );

  return {
    close: {
      commentWindow:
        "Stakeholder comment timing is an operator workflow choice; the dashboard does not determine closure.",
      downstreamDependencies: buildDownstreamDependencies(summary),
      nextAction:
        "Review the owner decision and attached evidence; the dashboard does not issue a publication action.",
    },
    cover: {
      eyebrow: "Runtime-integrated deck",
      subtitle: `${humanizeToken(summary.run?.source_kind)} run packet · ${report.status?.trim() || "Unknown"}`,
      title: report.runId
        ? `Atlas decision deck for ${report.runId}`
        : "Atlas decision deck",
    },
    evidence: {
      body: `Evidence bundle includes ${evidencePlanCount} plans, ${promotionCount} promotion candidates, and ${report.artifactRefs.length} linked artifacts.`,
      provenance: report.strongestEvidence.provenance,
      quote: report.strongestEvidence.body,
      title: report.strongestEvidence.title,
    },
    metrics: {
      cards: buildDeckMetrics(report, blockersLabel),
      title: "Rollout impact and operating posture",
    },
    report,
    tradeoff: {
      reviewContext: [
        blockersLabel,
        `Main uncertainty: ${report.mainUncertainty}`,
        `Owner transport label: ${report.transportStatus || "Unknown"}.`,
      ],
      supportingContext: [
        `Owner decision grade: ${verdictLabel}. Owner confidence label: ${confidenceLabel}.`,
        `${evidencePlanCount} evidence plans and ${promotionCount} promotion candidates are already in context.`,
        report.artifactRefs.length > 0
          ? `The run lists ${report.artifactRefs.length} artifact references.`
          : "No artifact references are available for review.",
      ],
      title: "Owner decision evidence and review context",
    },
    verdict: {
      blockers: blockersLabel,
      confidence: confidenceLabel,
      headline: report.decisionHeadline,
      status: report.status?.trim() || "Unknown",
      verdict: verdictLabel,
    },
  };
}
