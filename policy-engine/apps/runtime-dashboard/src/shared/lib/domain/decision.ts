import type { QuantityUncertainty } from "@polisyos/runtime-api-client";

import {
  asArray,
  asBoolean,
  asNumber,
  asRecord,
  asString,
  toDisplayLabel,
} from "../parsing";
import { coreArtifactRefSchema } from "./evidence";
import {
  type MetricValidationComparisonRow,
  type MetricValidationFamilyAdjustment,
  parseMetricValidationComparisonRows,
  parseMetricValidationFamilyAdjustment,
} from "./metricValidation";
import {
  hasDistributionalTotals,
  metricIntervalFields,
  parseIntervalLevel,
  parseMetricBounds,
  parsePopulationShare,
  parseReportedInterval,
  readDistributionalTotals,
  readVerifiedModeledRowsBreakdown,
  type DistributionalTotals,
  type ModeledRowsDenominator,
  type MetricBound,
  type ReportedInterval,
} from "./simulation";

const METRIC_IDENTIFIABILITY_MEMBERS = {
  assumed: true,
  estimated: true,
  identified: true,
  unknown: true,
} as const satisfies Record<QuantityUncertainty["identifiability"], true>;

export type DecisionMetric = {
  name: string;
  metricId?: string;
  value: number;
  formatted: string;
  unit: string;
  ciLower: number | null;
  ciUpper: number | null;
  ciLevel: number | null;
  reportedInterval?: ReportedInterval;
  pValue?: number | null;
  pAdj?: number | null;
  alpha?: number | null;
  significant?: boolean | null;
  testLabel?: string | null;
  effectSize?: number | null;
  identifiability?: QuantityUncertainty["identifiability"];
  uncertaintyMethod?: QuantityUncertainty["method"];
  assumptionWarnings?: string[];
  conditionalModelSensitivity?: {
    lower: number;
    upper: number;
    scope: "same_selected_observations" | "declared_model_only";
    gateEligible: false;
    rangeSemantics: "member_mean_difference_given_declared_models";
  };
};

export type DecisionDiagnosticBadge = {
  label: string;
  ownerKind: string | null;
};

export type DecisionIssues = {
  blockerCount: number | null;
  warningCount: number | null;
  infoCount: number | null;
  blockedPasses: string[];
};

export type DecisionDistributionalRow = {
  cohortId?: string;
  cohortLabel: string;
  populationShare: number | null;
  memberCount?: number;
  denominator?: ModeledRowsDenominator;
  primaryDelta: number;
  direction: string | null;
  isVulnerable: boolean;
};

export type DecisionDistributionalBreakdown = {
  dimension?: string;
  dimensionLabel: string;
  primaryMetric?: string;
  primaryMetricUnit?: string;
  denominator?: ModeledRowsDenominator;
  rows: DecisionDistributionalRow[];
};

export type DecisionDistributional = DistributionalTotals & {
  giniBefore: number | null;
  giniAfter: number | null;
  giniDelta: number | null;
  breakdowns: DecisionDistributionalBreakdown[];
};

type SelectedCausalArtifact = {
  artifact_id: string;
  kind: string;
  media_type: string;
  manifest_profile_sha256: string;
};

type SelectedCausalMeasurement = {
  representation: SelectedCausalArtifact;
  semanticDefinition: SelectedCausalArtifact;
  unitId: string;
  scaleToUnit: string;
  populationRef: string | null;
  timeSupport: string | null;
  temporalGranularity: string | null;
  nullEffect: number | null;
  nullRejected: boolean | null;
};

type SelectedCausalBasis = {
  report: SelectedCausalArtifact;
  methodResult: SelectedCausalArtifact;
  observation: SelectedCausalArtifact;
  method: string;
  inferenceMethod: string;
  treated: number;
  controls: number;
  prePeriods: number;
  postPeriods: number;
  interval?: ReportedInterval;
  measurement?: SelectedCausalMeasurement;
};

export type DecisionCausalReport = {
  status: string | null;
  statusReason: string | null;
  pointEstimate: number | null;
  diagnosticsAvailable: boolean;
  limitations: string[];
  selectedBasis?: SelectedCausalBasis;
};

export type DecisionReportedInterval = {
  metricId: string;
  interval: ReportedInterval;
};

export type DecisionCardViewModel = {
  runId: string;
  candidateCausalOnly?: true;
  generatedAt: string | null;
  /** Opaque producer verdict; presentation must go through the DS5 swap point. */
  verdict: string | null;
  confidence: string | null;
  policySummary: string;
  interventionCount: number;
  keyMetrics: DecisionMetric[];
  reportedIntervals?: DecisionReportedInterval[];
  metricComparisons: MetricValidationComparisonRow[];
  metricValidationFamilyAdjustment: MetricValidationFamilyAdjustment | null;
  diagnosticsBadges: DecisionDiagnosticBadge[];
  causalReport?: DecisionCausalReport;
  issues: DecisionIssues;
  distributional: DecisionDistributional | null;
  totalDurationMs: number;
  sourceKind: "decision_card" | "decision_packet";
};

export function metricIdentifiability(
  metric: Pick<DecisionMetric, "identifiability">,
): QuantityUncertainty["identifiability"] {
  return metric.identifiability ?? "unknown";
}

function normalizeConfidence(value: string | null): string | null {
  const trimmed = value?.trim();
  return trimmed ? trimmed : null;
}

function buildIssues(value: unknown): {
  diagnostics: DecisionDiagnosticBadge[];
  summary: DecisionIssues;
} {
  const diagnostics = asArray(value)
    .map((issueValue, index) => {
      const ownerLabel = asString(issueValue);
      if (ownerLabel) {
        return {
          label: ownerLabel,
          ownerKind: null,
        } satisfies DecisionDiagnosticBadge;
      }

      const issue = asRecord(issueValue);
      if (!issue) {
        return null;
      }
      const passId = asString(issue.pass_id);
      const message = asString(issue.message);
      const ownerKind = asString(issue.severity);
      if (!passId && !message && !ownerKind) {
        return null;
      }

      return {
        label:
          passId && message
            ? `${passId}: ${message}`
            : (passId ?? message ?? `Owner issue ${index + 1}`),
        ownerKind,
      } satisfies DecisionDiagnosticBadge;
    })
    .filter((item): item is DecisionDiagnosticBadge => item !== null);

  return {
    diagnostics,
    summary: {
      blockerCount: null,
      warningCount: null,
      infoCount: null,
      blockedPasses: [],
    },
  };
}

function metricSignificanceFields(
  value: Record<string, unknown> | null,
): Partial<DecisionMetric> {
  if (!value) {
    return {};
  }
  const warnings = asArray(value.assumption_warnings)
    .map((item) => asString(item))
    .filter((item): item is string => Boolean(item));
  const hasAnyField =
    "p_value" in value ||
    "p_adj" in value ||
    "alpha" in value ||
    typeof value.significant === "boolean" ||
    "test_label" in value ||
    "effect_size" in value ||
    warnings.length > 0;
  if (!hasAnyField) {
    return {};
  }
  const pValue = asNumber(value.p_value);
  const pAdj = asNumber(value.p_adj);
  const alpha = asNumber(value.alpha);
  const significant =
    typeof value.significant === "boolean" ? value.significant : undefined;
  const testLabel = asString(value.test_label) ?? undefined;
  const effectSize = extractEffectSizePoint(value.effect_size);
  const effectSizeEnvelope = asRecord(value.effect_size);
  const identifiability = extractMetricIdentifiability(
    effectSizeEnvelope?.identifiability,
  );
  const uncertaintyMethod = asString(effectSizeEnvelope?.method);
  return {
    ...(pValue !== null ? { pValue } : {}),
    ...(pAdj !== null ? { pAdj } : {}),
    ...(alpha !== null ? { alpha } : {}),
    ...(significant !== undefined ? { significant } : {}),
    ...(testLabel ? { testLabel } : {}),
    ...(effectSize !== null ? { effectSize } : {}),
    ...(identifiability ? { identifiability } : {}),
    ...(uncertaintyMethod ? { uncertaintyMethod } : {}),
    ...(warnings.length > 0 ? { assumptionWarnings: warnings } : {}),
  };
}

function extractMetricIdentifiability(
  value: unknown,
): QuantityUncertainty["identifiability"] | undefined {
  const candidate = asString(value);
  if (candidate && Object.hasOwn(METRIC_IDENTIFIABILITY_MEMBERS, candidate)) {
    return candidate as QuantityUncertainty["identifiability"];
  }
  return undefined;
}

function extractEffectSizePoint(value: unknown): number | null {
  const direct = asNumber(value);
  if (direct !== null) {
    return direct;
  }
  return asNumber(asRecord(value)?.point);
}

function extractMetrics(
  simulationResults: Record<string, unknown> | null,
  bounds: Record<string, MetricBound>,
  significanceByMetric: Record<string, unknown> | null,
): DecisionMetric[] {
  if (!simulationResults) {
    return [];
  }

  const significance = significanceByMetric ?? {};

  const specs: Array<{
    key: string;
    name: string;
    scale: number;
    unit: string;
  }> = [
    { key: "gdp_change", name: "GDP Change", scale: 100, unit: "%" },
    {
      key: "unemployment_change",
      name: "Unemployment Change",
      scale: 100,
      unit: "%",
    },
    {
      key: "inflation_change",
      name: "Inflation Change",
      scale: 100,
      unit: "%",
    },
    { key: "gini_coefficient", name: "Gini Coefficient", scale: 1, unit: "" },
  ];

  const primary: DecisionMetric[] = [];
  for (const spec of specs) {
    const raw = asNumber(simulationResults[spec.key]);
    if (raw === null) {
      continue;
    }
    const value = raw * spec.scale;
    const significanceEntry = asRecord(significance[spec.key]);
    primary.push({
      name: spec.name,
      value,
      formatted: `${value >= 0 ? "+" : ""}${value.toFixed(2)}`,
      unit: spec.unit,
      ...metricIntervalFields(bounds[spec.key], spec.scale),
      ...metricSignificanceFields(significanceEntry),
    });
  }

  if (primary.length > 0) {
    return primary;
  }

  return Object.entries(simulationResults)
    .map(([key, value]) => {
      const numeric = asNumber(value);
      if (numeric === null) {
        return null;
      }
      const significanceEntry = asRecord(significance[key]);
      return {
        name: toDisplayLabel(key),
        value: numeric,
        formatted: `${numeric >= 0 ? "+" : ""}${numeric.toFixed(2)}`,
        unit: "",
        ...metricIntervalFields(bounds[key]),
        ...metricSignificanceFields(significanceEntry),
      };
    })
    .filter((item): item is DecisionMetric => item !== null)
    .slice(0, 8);
}

function intervalSourceIdentity(interval: ReportedInterval): string | null {
  const ref = interval.envelopeRef;
  if (!ref?.manifestProfileSha256) {
    return null;
  }
  return JSON.stringify([
    ref.artifactId,
    ref.manifestProfileSha256,
    interval.source,
    interval.method,
    interval.inferenceMethod ?? null,
    interval.semantics,
    interval.lower,
    interval.upper,
    interval.point,
    interval.level,
  ]);
}

function extractReportedIntervals(
  bounds: Record<string, MetricBound>,
  simulationResults: Record<string, unknown> | null,
): DecisionReportedInterval[] {
  const representedMetrics = new Set<string>();
  const representedSources = new Set<string>();
  for (const [metricId, value] of Object.entries(simulationResults ?? {})) {
    if (asNumber(value) === null) {
      continue;
    }
    representedMetrics.add(metricId);
    const interval = bounds[metricId]?.reportedInterval;
    const source = interval ? intervalSourceIdentity(interval) : null;
    if (source) {
      representedSources.add(source);
    }
  }

  const intervals: DecisionReportedInterval[] = [];
  for (const [metricId, bound] of Object.entries(bounds)) {
    const interval = bound.reportedInterval;
    if (!interval || representedMetrics.has(metricId)) {
      continue;
    }
    const source = intervalSourceIdentity(interval);
    if (source && representedSources.has(source)) {
      continue;
    }
    intervals.push({ metricId, interval });
    if (source) {
      representedSources.add(source);
    }
  }
  return intervals;
}

function extractDistributionalFromCard(
  value: Record<string, unknown>,
): DecisionDistributional | null {
  const totals = readDistributionalTotals(value);
  const selectedDimension = totals.outcomeBasis?.dimension;
  const selectedMetric = totals.outcomeBasis?.metricId;
  const breakdownEntries = asArray(value.breakdowns);
  const breakdowns: DecisionDistributionalBreakdown[] = [];

  for (const entry of breakdownEntries) {
    const tuple = asArray(entry);
    const dimensionLabel = asString(tuple[0]) ?? "Breakdown";
    const rowsRaw = asArray(tuple[1]);
    const dimension = asString(tuple[2]) ?? undefined;
    const [, , , primaryMetricValue] = tuple;
    const primaryMetric = asString(primaryMetricValue) ?? undefined;
    const isBoundSelected =
      selectedDimension !== undefined &&
      selectedMetric !== undefined &&
      dimension === selectedDimension &&
      primaryMetric === selectedMetric;
    const denominatorBasis = isBoundSelected
      ? readVerifiedModeledRowsBreakdown(
          {
            denominator_count: asRecord(rowsRaw[0])?.denominator_count,
            denominator_scope: asRecord(rowsRaw[0])?.denominator_scope,
            population_coverage_status: asRecord(rowsRaw[0])
              ?.population_coverage_status,
          },
          rowsRaw,
        )
      : null;
    const rows: DecisionDistributionalRow[] = [];
    for (const [index, rowValue] of rowsRaw.entries()) {
      const row = asRecord(rowValue);
      if (!row) {
        continue;
      }
      const delta = asNumber(row.primary_delta);
      if (delta === null) {
        continue;
      }
      const isVulnerable = Boolean(row.is_vulnerable);
      rows.push({
        ...(asString(row.cohort_id)
          ? { cohortId: asString(row.cohort_id) ?? undefined }
          : {}),
        cohortLabel: asString(row.cohort_label) ?? "Unknown",
        populationShare: parsePopulationShare(row.population_share),
        ...(denominatorBasis
          ? {
              memberCount: denominatorBasis.memberCounts[index],
              denominator: denominatorBasis.denominator,
            }
          : {}),
        primaryDelta: delta,
        direction: asString(row.direction),
        isVulnerable,
      });
    }
    if (rows.length > 0) {
      const unit = asString(asRecord(rowsRaw[0])?.primary_metric_unit);
      breakdowns.push({
        ...(dimension ? { dimension } : {}),
        dimensionLabel,
        ...(primaryMetric ? { primaryMetric } : {}),
        ...(unit ? { primaryMetricUnit: unit } : {}),
        ...(denominatorBasis
          ? { denominator: denominatorBasis.denominator }
          : {}),
        rows,
      });
    }
  }

  if (breakdowns.length === 0 && !hasDistributionalTotals(value)) {
    return null;
  }

  return {
    giniBefore: asNumber(value.gini_before),
    giniAfter: asNumber(value.gini_after),
    giniDelta: asNumber(value.gini_delta),
    ...totals,
    breakdowns,
  };
}

function extractDistributionalFromPacket(
  value: Record<string, unknown>,
): DecisionDistributional | null {
  const totals = readDistributionalTotals(value);
  const selectedDimension = totals.outcomeBasis?.dimension;
  const selectedMetric = totals.outcomeBasis?.metricId;
  const breakdownsRaw = asArray(value.breakdowns);
  const breakdowns: DecisionDistributionalBreakdown[] = [];

  for (const breakdownValue of breakdownsRaw) {
    const breakdown = asRecord(breakdownValue);
    if (!breakdown) {
      continue;
    }

    const rawCohorts = asArray(breakdown.cohorts);
    const dimension = asString(breakdown.dimension) ?? undefined;
    const primaryMetric = asString(breakdown.primary_metric) ?? undefined;
    const isBoundSelected =
      selectedDimension !== undefined &&
      selectedMetric !== undefined &&
      dimension === selectedDimension &&
      primaryMetric === selectedMetric;
    const denominatorBasis = isBoundSelected
      ? readVerifiedModeledRowsBreakdown(breakdown, rawCohorts)
      : null;
    const rows: DecisionDistributionalRow[] = [];
    for (const [index, cohortValue] of rawCohorts.entries()) {
      const cohort = asRecord(cohortValue);
      if (!cohort) {
        continue;
      }
      const delta = asNumber(cohort.delta);
      if (delta === null) {
        continue;
      }
      const isVulnerable = Boolean(cohort.is_vulnerable);
      rows.push({
        ...(asString(cohort.cohort_id)
          ? { cohortId: asString(cohort.cohort_id) ?? undefined }
          : {}),
        cohortLabel: asString(cohort.cohort_label) ?? "Unknown",
        populationShare: parsePopulationShare(cohort.population_share),
        ...(denominatorBasis
          ? {
              memberCount: denominatorBasis.memberCounts[index],
              denominator: denominatorBasis.denominator,
            }
          : {}),
        primaryDelta: delta,
        direction: asString(cohort.impact_direction),
        isVulnerable,
      });
    }

    if (rows.length > 0) {
      const unit = asString(breakdown.primary_metric_unit);
      breakdowns.push({
        ...(dimension ? { dimension } : {}),
        dimensionLabel: asString(breakdown.dimension_label) ?? "Breakdown",
        ...(primaryMetric ? { primaryMetric } : {}),
        ...(unit ? { primaryMetricUnit: unit } : {}),
        ...(denominatorBasis
          ? { denominator: denominatorBasis.denominator }
          : {}),
        rows,
      });
    }
  }

  if (breakdowns.length === 0 && !hasDistributionalTotals(value)) {
    return null;
  }

  return {
    giniBefore: asNumber(value.overall_gini_before),
    giniAfter: asNumber(value.overall_gini_after),
    giniDelta: asNumber(value.overall_gini_delta),
    ...totals,
    breakdowns,
  };
}

function derivePolicySummary(payload: Record<string, unknown>): {
  summary: string;
  interventionCount: number;
} {
  const explicitSummary = asString(payload.policy_summary);
  if (explicitSummary) {
    return {
      summary: explicitSummary,
      interventionCount: Math.max(
        0,
        Math.round(asNumber(payload.intervention_count) ?? 0),
      ),
    };
  }

  const policyIr = asRecord(payload.policy_ir);
  const policySpec = asRecord(policyIr?.policy_spec);
  const interventions = asArray(policySpec?.interventions);
  if (interventions.length > 0) {
    return {
      summary: `Policy with ${interventions.length} intervention(s)`,
      interventionCount: interventions.length,
    };
  }

  if (policyIr) {
    return {
      summary: "Policy data attached",
      interventionCount: 0,
    };
  }

  return {
    summary: "N/A",
    interventionCount: 0,
  };
}

/** Reads packet review states without treating unknowns as clearance.
 *
 * Expert review is false only when both nested requirements are explicit false
 * and no diagnostic field or required warning contradicts them. A negative
 * display label cannot grant clearance.
 */
export function readPacketReviewSignals(record: Record<string, unknown>): {
  expert: boolean | null;
  human: boolean | null;
} {
  const policyAnswer = asRecord(record.policy_answer);
  const legalVerification = asRecord(record.legal_verification);
  const summary = asRecord(record.diagnostics_summary);
  const nestedExpertSignals = [
    asBoolean(policyAnswer?.needs_expert_review),
    asBoolean(legalVerification?.needs_expert_review),
  ];
  const diagnosticExpertSignal = asBoolean(summary?.requires_expert_review);
  const diagnosticsSummarySupplied = Object.prototype.hasOwnProperty.call(
    record,
    "diagnostics_summary",
  );
  const diagnosticExpertSignalSupplied =
    summary !== null
      ? Object.prototype.hasOwnProperty.call(summary, "requires_expert_review")
      : diagnosticsSummarySupplied && record.diagnostics_summary !== null;
  const warnings = new Set(
    asArray(record.diagnostic_badges).map((item) =>
      asString(asRecord(item)?.label),
    ),
  );
  const expert =
    warnings.has("expert-review:required") ||
    nestedExpertSignals.includes(true) ||
    diagnosticExpertSignal === true
      ? true
      : nestedExpertSignals.every((signal) => signal === false) &&
          (!diagnosticExpertSignalSupplied || diagnosticExpertSignal === false)
        ? false
        : null;
  const humanReviewNeeded = asBoolean(summary?.human_review_needed);

  return {
    expert,
    human:
      expert === true || warnings.has("human-review:required")
        ? true
        : humanReviewNeeded,
  };
}

function deriveDiagnosticBadges(
  record: Record<string, unknown>,
): DecisionDiagnosticBadge[] {
  const explicitBadges = asArray(record.diagnostic_badges)
    .map((value) => {
      const badge = asRecord(value);
      const label = asString(badge?.label);
      if (!label) {
        return null;
      }
      return {
        label,
        ownerKind: asString(badge?.kind),
      } satisfies DecisionDiagnosticBadge;
    })
    .filter((item): item is DecisionDiagnosticBadge => item !== null);
  const summary = asRecord(record.diagnostics_summary);
  const reviewSignals = readPacketReviewSignals(record);
  let badges = explicitBadges;

  if (badges.length === 0 && summary) {
    const legalExecuted = asBoolean(summary.legal_executed);
    const humanReviewNeeded = asBoolean(summary.human_review_needed);
    const uncertaintyAvailable = asBoolean(summary.uncertainty_available);

    badges = [
      {
        label: `transport:${asString(summary.transport_status) ?? "not_available"}`,
        ownerKind: null,
      },
      {
        label:
          legalExecuted === null
            ? "legal:unknown"
            : legalExecuted
              ? "legal:checked"
              : "legal:not_run",
        ownerKind: null,
      },
      {
        label: `replay:${asString(summary.replay_readiness) ?? "not_available"}`,
        ownerKind: null,
      },
      {
        label:
          humanReviewNeeded === null
            ? "human-review:unknown"
            : humanReviewNeeded
              ? "human-review:required"
              : "human-review:not_required",
        ownerKind: humanReviewNeeded === true ? "warn" : null,
      },
      {
        label:
          uncertaintyAvailable === null
            ? "uncertainty:unknown"
            : uncertaintyAvailable
              ? "uncertainty:available"
              : "uncertainty:not_available",
        ownerKind: null,
      },
    ];
  }

  const conflictingLabels = new Set<string>();
  if (reviewSignals.human === true) {
    conflictingLabels.add("human-review:not_required");
    conflictingLabels.add("human-review:unknown");
  }
  if (reviewSignals.expert === true) {
    conflictingLabels.add("expert-review:not_required");
    conflictingLabels.add("expert-review:unknown");
  }

  const projectedBadges = badges.filter(
    (badge) => !conflictingLabels.has(badge.label),
  );
  if (
    reviewSignals.human === true &&
    !projectedBadges.some((badge) => badge.label === "human-review:required")
  ) {
    projectedBadges.push({ label: "human-review:required", ownerKind: "warn" });
  }
  if (
    reviewSignals.expert === true &&
    !projectedBadges.some((badge) => badge.label === "expert-review:required")
  ) {
    projectedBadges.push({
      label: "expert-review:required",
      ownerKind: "warn",
    });
  }

  return projectedBadges;
}

function parseDecisionCardRecord(
  record: Record<string, unknown>,
): DecisionCardViewModel {
  const distributional = asRecord(record.distributional);
  const issuesRecord = asRecord(record.issues);
  const policy = derivePolicySummary(record);

  const blockerCount = asNumber(issuesRecord?.blocker_count);
  const warningCount = asNumber(issuesRecord?.warning_count);
  const infoCount = asNumber(issuesRecord?.info_count);
  const issues: DecisionIssues = {
    blockerCount:
      blockerCount === null ? null : Math.max(0, Math.round(blockerCount)),
    warningCount:
      warningCount === null ? null : Math.max(0, Math.round(warningCount)),
    infoCount: infoCount === null ? null : Math.max(0, Math.round(infoCount)),
    blockedPasses: asArray(issuesRecord?.blocked_passes)
      .map((item) => asString(item))
      .filter((item): item is string => Boolean(item)),
  };

  return {
    runId: asString(record.run_id) ?? "unknown",
    generatedAt: asString(record.generated_at),
    verdict: typeof record.verdict === "string" ? record.verdict : null,
    confidence: normalizeConfidence(asString(record.confidence)),
    policySummary: policy.summary,
    interventionCount: policy.interventionCount,
    keyMetrics: asArray(record.key_metrics)
      .map((value) => {
        const metric = asRecord(value);
        if (!metric) {
          return null;
        }
        const numeric = asNumber(metric.value);
        if (numeric === null) {
          return null;
        }
        const reportedInterval = parseReportedInterval({
          lower: metric.ci_lower,
          upper: metric.ci_upper,
          confidence_level: metric.ci_level,
          interval_semantics: metric.interval_semantics,
          propagation_method: metric.interval_method,
          inference_method: metric.interval_inference_method,
          source: metric.interval_source,
          envelope_ref: metric.interval_envelope_ref,
        });
        const hasIntervalProvenance =
          metric.interval_semantics != null ||
          metric.interval_method != null ||
          metric.interval_inference_method != null ||
          metric.interval_source != null ||
          metric.interval_envelope_ref != null;
        const conditionalModelSensitivity =
          parseConditionalModelSensitivity(metric);
        return {
          name: asString(metric.name) ?? "Metric",
          ...(asString(metric.metric_id)
            ? { metricId: asString(metric.metric_id) ?? undefined }
            : {}),
          value: numeric,
          formatted:
            asString(metric.formatted) ??
            `${numeric >= 0 ? "+" : ""}${numeric.toFixed(2)}`,
          unit: asString(metric.unit) ?? "",
          ciLower: asNumber(metric.ci_lower),
          ciUpper: asNumber(metric.ci_upper),
          ciLevel: parseIntervalLevel(metric.ci_level),
          ...(hasIntervalProvenance && reportedInterval
            ? { reportedInterval }
            : {}),
          ...(conditionalModelSensitivity
            ? { conditionalModelSensitivity }
            : {}),
          ...metricSignificanceFields(metric),
        };
      })
      .filter((item): item is DecisionMetric => item !== null),
    reportedIntervals: [],
    metricComparisons: [],
    metricValidationFamilyAdjustment: null,
    diagnosticsBadges: deriveDiagnosticBadges(record),
    issues,
    distributional: distributional
      ? extractDistributionalFromCard(distributional)
      : null,
    totalDurationMs: Math.max(
      0,
      Math.round(asNumber(record.total_duration_ms) ?? 0),
    ),
    sourceKind: "decision_card",
  };
}

function parseConditionalModelSensitivity(
  metric: Record<string, unknown>,
): DecisionMetric["conditionalModelSensitivity"] | undefined {
  const range = asArray(metric.conditional_model_range);
  const lower = asNumber(range[0]);
  const upper = asNumber(range[1]);
  const scope = metric.conditional_model_scope;
  const metricId = asString(metric.metric_id);
  const conditionalModelMetricId = asString(metric.conditional_model_metric_id);
  const unit = typeof metric.unit === "string" ? metric.unit : "";
  const conditionalModelUnit =
    typeof metric.conditional_model_unit === "string"
      ? metric.conditional_model_unit
      : null;
  if (
    lower === null ||
    upper === null ||
    lower > upper ||
    !Number.isFinite(lower) ||
    !Number.isFinite(upper) ||
    (scope !== "same_selected_observations" &&
      scope !== "declared_model_only") ||
    metricId === null ||
    conditionalModelMetricId !== metricId ||
    conditionalModelUnit !== unit ||
    metric.conditional_model_gate_eligible !== false ||
    metric.conditional_model_range_semantics !==
      "member_mean_difference_given_declared_models"
  ) {
    return undefined;
  }
  return {
    lower,
    upper,
    scope,
    gateEligible: false,
    rangeSemantics: "member_mean_difference_given_declared_models",
  };
}

function parseDecisionPacketRecord(
  record: Record<string, unknown>,
): DecisionCardViewModel {
  const governance = asRecord(record.governance) ?? asRecord(record.feedback);
  const issuePresentation = buildIssues(governance?.issues);
  const policy = derivePolicySummary(record);

  const simulationResults = asRecord(record.simulation_results);
  const uncertaintyBounds = parseMetricBounds(record);
  const significanceByMetric = asRecord(record.metric_significance);

  let duration = 0;
  const runTimeline = asRecord(record.run_timeline);
  const summary = asRecord(runTimeline?.summary);
  const durationMaybe = asNumber(summary?.duration_ms);
  if (durationMaybe !== null) {
    duration = Math.max(0, Math.round(durationMaybe));
  }

  const distributional = extractDistributionalFromPacket(
    asRecord(record.distributional) ?? {},
  );

  return {
    runId: asString(record.run_id) ?? "unknown",
    generatedAt: asString(record.generated_at),
    verdict:
      typeof governance?.verdict === "string" ? governance.verdict : null,
    confidence: null,
    policySummary: policy.summary,
    interventionCount: policy.interventionCount,
    keyMetrics: extractMetrics(
      simulationResults,
      uncertaintyBounds,
      significanceByMetric,
    ),
    reportedIntervals: extractReportedIntervals(
      uncertaintyBounds,
      simulationResults,
    ),
    metricComparisons: parseMetricValidationComparisonRows(
      record.metric_validation_comparisons,
    ),
    metricValidationFamilyAdjustment: parseMetricValidationFamilyAdjustment(
      record.metric_validation_family_adjustment,
    ),
    diagnosticsBadges: [
      ...deriveDiagnosticBadges(record),
      ...issuePresentation.diagnostics,
    ],
    issues: issuePresentation.summary,
    distributional,
    totalDurationMs: duration,
    sourceKind: "decision_packet",
  };
}

export function parseDecisionCardPayload(
  payload: unknown,
): DecisionCardViewModel | null {
  const record = asRecord(payload);
  if (!record) {
    return null;
  }

  // Keep malformed owner labels on the card. Trimming them could grant a grade.
  const hasCardShape =
    "verdict" in record &&
    asString(record.confidence) !== null &&
    "key_metrics" in record &&
    ("policy_summary" in record || "issues" in record);

  const hasPacketShape =
    "simulation_results" in record ||
    "governance" in record ||
    "feedback" in record;
  const causalReport = parseDecisionCausalReport(
    record.causal,
    record.causal_projection_status === "reconciled",
  );
  if (!hasCardShape && !hasPacketShape) {
    if (!causalReport?.selectedBasis) {
      return null;
    }
    return {
      ...parseDecisionPacketRecord(record),
      candidateCausalOnly: true,
      causalReport,
    };
  }

  const model = hasCardShape
    ? parseDecisionCardRecord(record)
    : parseDecisionPacketRecord(record);
  return causalReport ? { ...model, causalReport } : model;
}

function parseDecisionCausalReport(
  value: unknown,
  reconciled: boolean,
): DecisionCausalReport | undefined {
  const report = asRecord(value);
  if (!report) {
    return undefined;
  }

  const diagnostics = asArray(report.diagnostics).map(asRecord);
  const limitations = new Set<string>();
  for (const diagnostic of diagnostics) {
    const limitation = asRecord(diagnostic?.details)?.limitation;
    if (typeof limitation === "string" && limitation.trim()) {
      limitations.add(limitation);
    }
  }
  const estimate = report.point_estimate;
  const selectedBasis = reconciled
    ? parseSelectedCausalBasis(report)
    : undefined;

  return {
    status: typeof report.status === "string" ? asString(report.status) : null,
    statusReason:
      typeof report.status_reason === "string"
        ? asString(report.status_reason)
        : null,
    pointEstimate:
      typeof estimate === "number" && Number.isFinite(estimate)
        ? estimate
        : null,
    diagnosticsAvailable:
      Array.isArray(report.diagnostics) &&
      diagnostics.length > 0 &&
      diagnostics.every((diagnostic) => diagnostic !== null) &&
      (!selectedBasis || diagnostics.some(isEvaluatedPretrend)),
    limitations: [...limitations],
    selectedBasis,
  };
}

function isEvaluatedPretrend(
  diagnostic: Record<string, unknown> | null,
): boolean {
  if (diagnostic?.test_name !== "pre_trend_parallelism") {
    return false;
  }
  const status = asRecord(diagnostic.details)?.status;
  const { statistic, p_value: pValue } = diagnostic;
  return (
    (status === "no_detected_pretrend" || status === "evidence_of_violation") &&
    typeof statistic === "number" &&
    Number.isFinite(statistic) &&
    typeof pValue === "number" &&
    pValue >= 0 &&
    pValue <= 1
  );
}

function readSelectedCausalArtifact(
  value: unknown,
): SelectedCausalArtifact | null {
  const parsed = coreArtifactRefSchema.safeParse(value);
  return parsed.success && parsed.data.manifest_profile_sha256
    ? {
        ...parsed.data,
        manifest_profile_sha256: parsed.data.manifest_profile_sha256,
      }
    : null;
}

function causalCount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : null;
}

function parseSelectedCausalMeasurement(
  value: unknown,
): SelectedCausalMeasurement | undefined {
  const raw = asRecord(value);
  if (!raw) return undefined;
  const representation = readSelectedCausalArtifact(raw.representation_ref);
  const semanticDefinition = readSelectedCausalArtifact(
    raw.semantic_definition_ref,
  );
  const unitId = asString(raw.unit_id);
  const scaleToUnit = asString(raw.scale_to_unit);
  if (
    representation?.kind !== "catalog.variable_representation" ||
    semanticDefinition?.kind !== "catalog.variable_semantic_definition" ||
    !unitId ||
    !scaleToUnit ||
    !/^\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$/.test(scaleToUnit) ||
    !/[1-9]/.test(scaleToUnit.split(/[Ee]/, 1)[0] ?? "")
  ) {
    return undefined;
  }
  const nullEffect =
    typeof raw.null_effect === "number" && Number.isFinite(raw.null_effect)
      ? raw.null_effect
      : null;
  return {
    representation,
    semanticDefinition,
    unitId,
    scaleToUnit,
    populationRef: asString(raw.population_ref),
    timeSupport: asString(raw.time_support),
    temporalGranularity: asString(raw.temporal_granularity),
    nullEffect,
    nullRejected:
      nullEffect !== null && typeof raw.null_rejected === "boolean"
        ? raw.null_rejected
        : null,
  };
}

function parseSelectedCausalBasis(
  payload: Record<string, unknown>,
): SelectedCausalBasis | undefined {
  const report = readSelectedCausalArtifact({
    artifact_id: payload.report_ref,
    kind: "ir.causal_effect_report",
    media_type: "application/json",
    manifest_profile_sha256: payload.report_manifest_profile_sha256,
  });
  const methodResult = readSelectedCausalArtifact(payload.method_result_ref);
  const observation = readSelectedCausalArtifact(
    payload.observational_source_ref,
  );
  const method = asString(payload.method);
  const inferenceMethod = asString(payload.inference_method);
  const treated = causalCount(payload.n_treated);
  const controls = causalCount(payload.n_control);
  const prePeriods = causalCount(payload.pre_periods);
  const postPeriods = causalCount(payload.post_periods);
  if (
    !report ||
    methodResult?.kind !== "scientist.method_result.causal.inference.did" ||
    !observation ||
    method !== "difference_in_differences" ||
    !inferenceMethod ||
    treated === null ||
    controls === null ||
    prePeriods === null ||
    postPeriods === null
  ) {
    return undefined;
  }
  const bounds = asArray(payload.confidence_interval);
  const interval =
    bounds.length === 2 && bounds.every((bound) => typeof bound === "number")
      ? parseReportedInterval({
          lower: bounds[0],
          upper: bounds[1],
          point: payload.point_estimate,
          confidence_level: payload.confidence_level,
          interval_semantics: "confidence_interval",
          inference_method: inferenceMethod,
        })
      : undefined;
  return {
    report,
    methodResult,
    observation,
    method,
    inferenceMethod,
    treated,
    controls,
    prePeriods,
    postPeriods,
    interval,
    measurement:
      payload.measurement_status === "source_declared"
        ? parseSelectedCausalMeasurement(payload.outcome_representation)
        : undefined,
  };
}
