import {
  asArray,
  asNumber,
  asRecord,
  asString,
  toDisplayLabel,
} from "../parsing";
import {
  type MetricValidationComparisonRow,
  type MetricValidationFamilyAdjustment,
  parseMetricValidationComparisonRows,
  parseMetricValidationFamilyAdjustment,
} from "./metricValidation";

export const intervalSemanticsLabels = {
  confidence_interval: "Confidence interval",
  credible_interval: "Credible interval",
  deterministic_bounds: "Deterministic bounds",
  heuristic_range: "Heuristic range",
  unknown: "Reported interval",
} as const;

export type IntervalSemantics = Exclude<
  keyof typeof intervalSemanticsLabels,
  "unknown"
>;

type SelectedArtifactRef = {
  artifactId: string;
  manifestProfileSha256: string | null;
};

export type ReportedInterval = {
  lower: number;
  upper: number;
  point: number | null;
  level: number | null;
  semantics: IntervalSemantics | null;
  method: string | null;
  inferenceMethod?: string;
  source: string | null;
  envelopeRef: SelectedArtifactRef | null;
};

type MetricInterval = {
  ciLower: number | null;
  ciUpper: number | null;
  ciLevel: number | null;
  reportedInterval?: ReportedInterval;
};

export type SimulationMetric = {
  key: string;
  label: string;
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
  assumptionWarnings?: string[];
};

export type TimeAxisKind = "source_time" | "ordinal_step";

type ParsedTimeAxis =
  | { kind: "ordinal_step" }
  | { kind: "source_time"; coordinates: Array<number | null> };

export type TimeSeriesPoint = {
  step: number | null;
  value?: number | null;
  baseline?: number | null;
  policy?: number | null;
  observed?: number | null;
  fitted?: number | null;
  lower1?: number | null;
  upper1?: number | null;
  lower2?: number | null;
  upper2?: number | null;
};

export type TimeSeries = {
  id: string;
  label: string;
  mode: "single" | "baseline_policy" | "observed_fitted";
  axisKind: TimeAxisKind;
  points: TimeSeriesPoint[];
  supportsUncertainty: boolean;
};

export type DistributionalCohort = {
  cohortId: string;
  cohortLabel: string;
  populationShare: number | null;
  memberCount?: number;
  denominator?: ModeledRowsDenominator;
  delta: number;
  impactDirection: string | null;
  isVulnerable: boolean;
};

export type ModeledRowsDenominator = {
  count: number;
  scope: "selected_modeled_agent_rows";
  populationCoverageStatus: "not_established";
};

export type DistributionalBreakdown = {
  dimensionLabel: string;
  primaryMetric: string;
  denominator?: ModeledRowsDenominator;
  giniBefore: number | null;
  giniAfter: number | null;
  giniDelta: number | null;
  cohorts: DistributionalCohort[];
};

export type DistributionalTotals = {
  winnersCount: number | null;
  losersCount: number | null;
  neutralCount?: number | null;
  winnersShare: number | null;
  losersShare: number | null;
  neutralShare?: number | null;
  vulnerableLosersCount: number | null;
  outcomeBasis?: {
    dimension: string;
    metricId: string;
    reportArtifactId: string;
    reportManifestProfileSha256: string;
    sourceSimulationRef?: string;
    winnersCohortIds: string[];
    losersCohortIds: string[];
    neutralCohortIds: string[];
    denominator?: ModeledRowsDenominator;
  };
  modeledRowsDenominator?: ModeledRowsDenominator;
  reportRef?: string;
  reportSelectorRef?: SelectedArtifactRef;
  sourceSimulationRef?: string;
  methodology?: string;
};

export type DistributionalModel = DistributionalTotals & {
  overallGiniBefore: number | null;
  overallGiniAfter: number | null;
  overallGiniDelta: number | null;
  breakdowns: DistributionalBreakdown[];
};

export type CalibrationFitRow = {
  target: string;
  mse: number | null;
  rmse: number | null;
  mae: number | null;
  r2: number | null;
  n: number | null;
};

export type CalibrationParam = {
  name: string;
  value: number;
  ciLower: number | null;
  ciUpper: number | null;
};

export type CalibrationSeries = {
  target: string;
  axisKind: TimeAxisKind;
  points: Array<{
    step: number | null;
    observed: number | null;
    fitted: number | null;
  }>;
};

export type CalibrationModel = {
  totalLoss: number | null;
  lossHistory: Array<number | null>;
  gradNormHistory: Array<number | null>;
  fitRows: CalibrationFitRow[];
  params: CalibrationParam[];
  series: CalibrationSeries[];
  uncertaintyMethod: string | null;
  uncertaintyParams: string[];
};

export type UncertaintyEnvelopeModel = {
  pointEstimate: number | null;
  ciLower: number | null;
  ciUpper: number | null;
  ciLevel: number | null;
  source: string | null;
  propagationMethod: string | null;
  intervalSemantics: string | null;
  reportedInterval?: ReportedInterval;
};

export type MetricBound = {
  lower: number | null;
  upper: number | null;
  point: number | null;
  ciLevel: number | null;
  reportedInterval?: ReportedInterval;
};

export type MetricSignificance = {
  pValue: number | null;
  pAdj: number | null;
  alpha: number | null;
  significant: boolean | null;
  testLabel: string | null;
  effectSize: number | null;
  assumptionWarnings: string[];
};

export type SimulationViewModel = {
  sourceKind: string;
  metrics: SimulationMetric[];
  metricComparisons: MetricValidationComparisonRow[];
  metricValidationFamilyAdjustment: MetricValidationFamilyAdjustment | null;
  timeSeries: TimeSeries[];
  distributional: DistributionalModel | null;
  calibration: CalibrationModel | null;
  envelope: UncertaintyEnvelopeModel | null;
  boundsByMetric: Record<string, MetricBound>;
  notes: string[];
};

const KEY_TO_LABEL: Record<
  string,
  { label: string; unit: string; scale: number }
> = {
  gdp_change: { label: "GDP Change", unit: "%", scale: 100 },
  unemployment_change: { label: "Unemployment Change", unit: "%", scale: 100 },
  inflation_change: { label: "Inflation Change", unit: "%", scale: 100 },
  gini_coefficient: { label: "Gini Coefficient", unit: "", scale: 1 },
  applied_nodes: { label: "Applied Nodes", unit: "", scale: 1 },
  step_latency_ms: { label: "Step Latency", unit: "ms", scale: 1 },
  avg_income: { label: "Average Income", unit: "", scale: 1 },
  gov_balance: { label: "Government Balance", unit: "", scale: 1 },
  n_agents: { label: "Agents", unit: "", scale: 1 },
};

function toAlignedNumberArray(value: unknown): Array<number | null> {
  return Array.from(asArray(value), (item) => asNumber(item));
}

function readTimeAxis(record: Record<string, unknown>): ParsedTimeAxis {
  const time = record.time;
  if (time === null || time === undefined) {
    return { kind: "ordinal_step" };
  }

  return {
    kind: "source_time",
    coordinates: Array.isArray(time)
      ? Array.from(time, (coordinate) =>
          typeof coordinate === "number" && Number.isFinite(coordinate)
            ? coordinate
            : null,
        )
      : [],
  };
}

function timeStepAt(axis: ParsedTimeAxis, index: number): number | null {
  return axis.kind === "source_time"
    ? (axis.coordinates[index] ?? null)
    : index;
}

function readArtifactSelector(value: unknown): SelectedArtifactRef | null {
  const ref = asRecord(value);
  const artifactId = asString(ref?.artifact_id);
  return artifactId
    ? {
        artifactId,
        manifestProfileSha256: asString(ref?.manifest_profile_sha256),
      }
    : null;
}

function parseIntervalSemantics(value: unknown): IntervalSemantics | null {
  if (
    typeof value === "string" &&
    value !== "unknown" &&
    Object.hasOwn(intervalSemanticsLabels, value)
  ) {
    return value as IntervalSemantics;
  }
  return null;
}

export function parseIntervalLevel(value: unknown): number | null {
  const level = asNumber(value);
  return level !== null && level > 0 && level < 1 ? level : null;
}

export function parseReportedInterval(
  record: Record<string, unknown>,
): ReportedInterval | undefined {
  const lower = asNumber(record.lower);
  const upper = asNumber(record.upper);
  if (lower === null || upper === null || lower > upper) {
    return undefined;
  }

  const semantics = parseIntervalSemantics(record.interval_semantics);
  const level = parseIntervalLevel(record.confidence_level);
  if (
    record.confidence_level != null &&
    (level === null ||
      semantics === "deterministic_bounds" ||
      semantics === "heuristic_range")
  ) {
    return undefined;
  }
  const inferenceMethod = asString(record.inference_method);
  return {
    lower,
    upper,
    point: asNumber(record.point),
    level,
    semantics,
    method: asString(record.propagation_method),
    ...(inferenceMethod ? { inferenceMethod } : {}),
    source: asString(record.source),
    envelopeRef: readArtifactSelector(record.envelope_ref),
  };
}

export function metricIntervalFields(
  bound: MetricBound | null | undefined,
  displayScale = 1,
): MetricInterval {
  const reported = bound?.reportedInterval;
  const interval =
    reported && displayScale !== 1
      ? {
          ...reported,
          lower: reported.lower * displayScale,
          upper: reported.upper * displayScale,
          point: reported.point === null ? null : reported.point * displayScale,
        }
      : reported;
  return {
    ciLower: interval?.lower ?? bound?.lower ?? null,
    ciUpper: interval?.upper ?? bound?.upper ?? null,
    ciLevel: bound?.ciLevel ?? null,
    ...(interval ? { reportedInterval: interval } : {}),
  };
}

export function getReportedInterval(
  value: MetricInterval,
): ReportedInterval | undefined {
  return (
    value.reportedInterval ??
    parseReportedInterval({
      lower: value.ciLower,
      upper: value.ciUpper,
      confidence_level: value.ciLevel,
    })
  );
}

export function getConfidenceBands(interval: ReportedInterval | undefined) {
  return interval?.semantics === "confidence_interval" &&
    interval.level !== null
    ? [{ lower: interval.lower, upper: interval.upper, level: interval.level }]
    : [];
}

function parseCount(value: unknown): number | null {
  const number = asNumber(value);
  return number !== null && Number.isSafeInteger(number) && number >= 0
    ? number
    : null;
}

function readStrictCount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : null;
}

export function parsePopulationShare(value: unknown): number | null {
  const share = asNumber(value);
  return share !== null && share >= 0 && share <= 1 ? share : null;
}

function readStrictPopulationShare(value: unknown): number | null {
  return typeof value === "number" &&
    Number.isFinite(value) &&
    value >= 0 &&
    value <= 1
    ? value
    : null;
}

const modeledRowsDenominatorKey =
  "policyos.distributional.modeled_cohort_denominator.v1";
const canonicalSha256RefPattern = /^sha256:[0-9a-f]{64}$/;
const cohortDimensions = new Set([
  "income_quintile",
  "income_decile",
  "geography",
  "age_group",
  "gender",
  "ethnicity",
  "education",
  "employment_status",
  "custom",
]);

export function readModeledRowsDenominator(
  value: unknown,
): ModeledRowsDenominator | null {
  const record = asRecord(value);
  const count = parseCount(record?.denominator_count ?? record?.count);
  if (
    count === null ||
    count < 1 ||
    asString(record?.denominator_scope ?? record?.scope) !==
      "selected_modeled_agent_rows" ||
    asString(
      record?.population_coverage_status ?? record?.populationCoverageStatus,
    ) !== "not_established"
  ) {
    return null;
  }
  return {
    count,
    scope: "selected_modeled_agent_rows",
    populationCoverageStatus: "not_established",
  };
}

function readCohortDenominatorBasis(
  cohort: Record<string, unknown>,
): { memberCount: number; denominator: ModeledRowsDenominator } | null {
  const metadata = asRecord(cohort.metadata);
  const namespacedBasis = asRecord(metadata?.[modeledRowsDenominatorKey]);
  if (namespacedBasis && namespacedBasis.schema_version !== "1.0") {
    return null;
  }
  const basis = namespacedBasis ?? cohort;
  const memberCount = parseCount(basis.member_count ?? cohort.member_count);
  const denominator = readModeledRowsDenominator(basis);
  return memberCount !== null && denominator
    ? { memberCount, denominator }
    : null;
}

function sharesAgreeWithCounts(
  share: number | null,
  count: number,
  denominator: number,
): boolean {
  return share !== null && Math.abs(share - count / denominator) <= 1e-12;
}

export function readVerifiedModeledRowsBreakdown(
  breakdown: Record<string, unknown>,
  rawCohorts: unknown[],
): { denominator: ModeledRowsDenominator; memberCounts: number[] } | null {
  const declared = readModeledRowsDenominator(breakdown);
  const rawRows = rawCohorts.map((value) => asRecord(value));
  const rowBases = rawRows.map((cohort) => {
    return cohort ? readCohortDenominatorBasis(cohort) : null;
  });
  if (!declared && rowBases.every((basis) => basis === null)) {
    return null;
  }
  if (rowBases.length === 0 || rawRows.some((row) => row === null)) {
    return null;
  }
  const complete: Array<{
    memberCount: number;
    denominator: ModeledRowsDenominator;
  }> = [];
  for (let index = 0; index < rawRows.length; index += 1) {
    const row = rawRows[index];
    const rowBasis = rowBases[index];
    if (!row) {
      return null;
    }
    if (rowBasis) {
      complete.push(rowBasis);
      continue;
    }
    const hasPartialBasis =
      Object.hasOwn(row, "denominator_count") ||
      Object.hasOwn(row, "denominator_scope") ||
      Object.hasOwn(row, "population_coverage_status") ||
      Object.hasOwn(asRecord(row.metadata) ?? {}, modeledRowsDenominatorKey);
    const memberCount = parseCount(row.member_count);
    if (!declared || hasPartialBasis || memberCount === null) {
      return null;
    }
    complete.push({ memberCount, denominator: declared });
  }
  const denominator = declared ?? complete[0]?.denominator ?? null;
  if (!denominator) {
    return null;
  }
  const memberCounts: number[] = [];
  for (let index = 0; index < complete.length; index += 1) {
    const basis = complete[index];
    const cohort = asRecord(rawCohorts[index]);
    if (
      !basis ||
      !cohort ||
      basis.denominator.count !== denominator.count ||
      basis.denominator.scope !== denominator.scope ||
      basis.denominator.populationCoverageStatus !==
        denominator.populationCoverageStatus ||
      !sharesAgreeWithCounts(
        parsePopulationShare(cohort.population_share),
        basis.memberCount,
        denominator.count,
      )
    ) {
      return null;
    }
    memberCounts.push(basis.memberCount);
  }
  if (
    memberCounts.reduce((total, count) => total + BigInt(count), 0n) !==
    BigInt(denominator.count)
  ) {
    return null;
  }
  return { denominator, memberCounts };
}

function readCohortIds(value: unknown): string[] | null {
  const values = asArray(value);
  if (
    values.length === 0 ||
    values.some((item) => typeof item !== "string" || item.length === 0) ||
    new Set(values).size !== values.length
  ) {
    return values.length === 0 && Array.isArray(value) ? [] : null;
  }
  return values as string[];
}

function readSelectedRows(
  record: Record<string, unknown>,
  dimension: string,
  metricId: string,
): {
  breakdown: Record<string, unknown>;
  cohorts: unknown[];
  groupIds: string[];
  memberCounts: number[];
  denominator: ModeledRowsDenominator;
} | null {
  const rawBreakdowns = asArray(record.breakdowns);
  const candidates = rawBreakdowns.flatMap((value) => {
    const breakdown = asRecord(value);
    if (breakdown) {
      return breakdown.dimension === dimension
        ? [{ breakdown, cohorts: asArray(breakdown.cohorts) }]
        : [];
    }
    const tuple = asArray(value);
    const [, rawRows, tupleDimension, tupleMetric] = tuple;
    const firstCohort = asRecord(asArray(rawRows)[0]);
    return tupleDimension === dimension
      ? [
          {
            breakdown: {
              primary_metric: tupleMetric,
              denominator_count: firstCohort?.denominator_count,
              denominator_scope: firstCohort?.denominator_scope,
              population_coverage_status:
                firstCohort?.population_coverage_status,
            },
            cohorts: asArray(rawRows),
          },
        ]
      : [];
  });
  if (candidates.length !== 1) {
    return null;
  }
  const selected = candidates[0];
  if (
    !selected ||
    selected.breakdown.primary_metric !== metricId ||
    typeof selected.breakdown.denominator_count !== "number" ||
    !Number.isSafeInteger(selected.breakdown.denominator_count) ||
    selected.breakdown.denominator_count < 1
  ) {
    return null;
  }
  const selectedCohorts = selected.cohorts.map((value) => asRecord(value));
  if (
    selectedCohorts.some(
      (cohort) =>
        !cohort ||
        readStrictCount(cohort.member_count) === null ||
        readStrictPopulationShare(cohort.population_share) === null ||
        (() => {
          const basis = asRecord(
            asRecord(cohort.metadata)?.[modeledRowsDenominatorKey],
          );
          return (
            basis !== null &&
            (basis.schema_version !== "1.0" ||
              basis.member_count !== cohort.member_count ||
              basis.denominator_count !==
                selected.breakdown.denominator_count ||
              basis.denominator_scope !==
                selected.breakdown.denominator_scope ||
              basis.population_coverage_status !==
                selected.breakdown.population_coverage_status)
          );
        })(),
    )
  ) {
    return null;
  }
  const basis = readVerifiedModeledRowsBreakdown(
    selected.breakdown,
    selected.cohorts,
  );
  const groupIds = selected.cohorts.map((value) =>
    asString(asRecord(value)?.cohort_id),
  );
  if (
    !basis ||
    groupIds.some((value) => value === null) ||
    new Set(groupIds).size !== groupIds.length
  ) {
    return null;
  }
  return {
    ...selected,
    groupIds: groupIds as string[],
    memberCounts: basis.memberCounts,
    denominator: basis.denominator,
  };
}

function readConsistentOutcomeDenominator(
  record: Record<string, unknown>,
  outcomeBasis: Record<string, unknown> | null,
): ModeledRowsDenominator | null {
  const dimension = outcomeBasis?.dimension;
  const metricId = outcomeBasis?.metric_id;
  const reportRef = record.report_ref;
  const rawSelector = asRecord(record.report_selector_ref);
  const sourceSimulationRef = record.source_simulation_ref;
  const basisSourceSimulationRef = outcomeBasis?.source_simulation_ref;
  const sourceRefsMatch =
    (sourceSimulationRef == null && basisSourceSimulationRef == null) ||
    (typeof sourceSimulationRef === "string" &&
      canonicalSha256RefPattern.test(sourceSimulationRef) &&
      basisSourceSimulationRef === sourceSimulationRef);
  if (
    outcomeBasis?.kind !== "modeled_cohort_partition" ||
    typeof dimension !== "string" ||
    !cohortDimensions.has(dimension) ||
    typeof metricId !== "string" ||
    !metricId ||
    typeof reportRef !== "string" ||
    !canonicalSha256RefPattern.test(reportRef) ||
    outcomeBasis.report_artifact_id !== reportRef ||
    !rawSelector ||
    Object.keys(rawSelector).sort().join(",") !==
      "artifact_id,kind,manifest_profile_sha256,media_type" ||
    rawSelector.artifact_id !== reportRef ||
    rawSelector.kind !== "ir.distributional_report" ||
    rawSelector.media_type !== "application/json" ||
    typeof rawSelector.manifest_profile_sha256 !== "string" ||
    !canonicalSha256RefPattern.test(rawSelector.manifest_profile_sha256) ||
    outcomeBasis.report_manifest_profile_sha256 !==
      rawSelector.manifest_profile_sha256 ||
    !sourceRefsMatch ||
    typeof outcomeBasis.denominator_count !== "string" ||
    !/^(0|[1-9][0-9]*)$/.test(outcomeBasis.denominator_count)
  ) {
    return null;
  }
  const selector = readArtifactSelector(record.report_selector_ref);
  if (
    !selector ||
    selector.artifactId !== reportRef ||
    selector.manifestProfileSha256 !== rawSelector.manifest_profile_sha256
  ) {
    return null;
  }
  const denominator = readModeledRowsDenominator(outcomeBasis);
  const selected = readSelectedRows(record, dimension, metricId);
  const winnersCohortIds = readCohortIds(outcomeBasis.winners_cohort_ids);
  const losersCohortIds = readCohortIds(outcomeBasis.losers_cohort_ids);
  const neutralCohortIds = readCohortIds(outcomeBasis.neutral_cohort_ids);
  if (
    !denominator ||
    String(denominator.count) !== outcomeBasis.denominator_count ||
    !selected ||
    selected.denominator.count !== denominator.count ||
    !winnersCohortIds ||
    !losersCohortIds ||
    !neutralCohortIds
  ) {
    return null;
  }
  const allBucketIds = [
    ...winnersCohortIds,
    ...losersCohortIds,
    ...neutralCohortIds,
  ];
  if (
    new Set(allBucketIds).size !== allBucketIds.length ||
    allBucketIds.length !== selected.groupIds.length ||
    selected.groupIds.some((cohortId) => !allBucketIds.includes(cohortId))
  ) {
    return null;
  }
  const memberCountByGroup = new Map(
    selected.groupIds.map((cohortId, index) => [
      cohortId,
      selected.memberCounts[index] ?? -1,
    ]),
  );
  const bucketCount = (groupIds: string[]) => groupIds.length;
  const bucketMemberCount = (groupIds: string[]) =>
    groupIds.reduce(
      (total, cohortId) => total + (memberCountByGroup.get(cohortId) ?? 0),
      0,
    );
  const vulnerableFlags = selected.cohorts.map(
    (cohort) => asRecord(cohort)?.is_vulnerable,
  );
  if (vulnerableFlags.some((value) => typeof value !== "boolean")) {
    return null;
  }
  const expectedVulnerableLosers = losersCohortIds.filter((cohortId) => {
    const index = selected.groupIds.indexOf(cohortId);
    return vulnerableFlags[index] === true;
  }).length;
  const winnersCount = readStrictCount(record.winners_count);
  const losersCount = readStrictCount(record.losers_count);
  const neutralCount = readStrictCount(record.neutral_count);
  const vulnerableLosersCount = readStrictCount(record.vulnerable_losers_count);
  const winnersShare = readStrictPopulationShare(record.winners_share);
  const losersShare = readStrictPopulationShare(record.losers_share);
  const neutralShare = readStrictPopulationShare(record.neutral_share);
  if (
    winnersCount === null ||
    losersCount === null ||
    neutralCount === null ||
    vulnerableLosersCount !== expectedVulnerableLosers ||
    winnersCount !== bucketCount(winnersCohortIds) ||
    losersCount !== bucketCount(losersCohortIds) ||
    neutralCount !== bucketCount(neutralCohortIds) ||
    winnersCount + losersCount + neutralCount !== selected.groupIds.length ||
    !sharesAgreeWithCounts(
      winnersShare,
      bucketMemberCount(winnersCohortIds),
      denominator.count,
    ) ||
    !sharesAgreeWithCounts(
      losersShare,
      bucketMemberCount(losersCohortIds),
      denominator.count,
    ) ||
    !sharesAgreeWithCounts(
      neutralShare,
      bucketMemberCount(neutralCohortIds),
      denominator.count,
    )
  ) {
    return null;
  }
  return denominator;
}

export function hasDistributionalTotals(record: Record<string, unknown>) {
  return (
    "winners_count" in record ||
    "losers_count" in record ||
    "winners_share" in record ||
    "losers_share" in record
  );
}

export function readDistributionalTotals(
  record: Record<string, unknown>,
): DistributionalTotals {
  const basis = asRecord(record.outcome_basis);
  const dimension = asString(basis?.dimension);
  const metricId = asString(basis?.metric_id);
  const modeledRowsDenominator = readConsistentOutcomeDenominator(
    record,
    basis,
  );
  const reportRef = asString(record.report_ref);
  const reportSelectorRef = readArtifactSelector(record.report_selector_ref);
  const sourceSimulationRef = asString(record.source_simulation_ref);
  const methodology = asString(record.methodology);
  return {
    winnersCount: parseCount(record.winners_count),
    losersCount: parseCount(record.losers_count),
    ...(Object.hasOwn(record, "neutral_count")
      ? { neutralCount: parseCount(record.neutral_count) }
      : {}),
    winnersShare: parsePopulationShare(record.winners_share),
    losersShare: parsePopulationShare(record.losers_share),
    ...(Object.hasOwn(record, "neutral_share")
      ? { neutralShare: parsePopulationShare(record.neutral_share) }
      : {}),
    vulnerableLosersCount: parseCount(record.vulnerable_losers_count),
    ...(modeledRowsDenominator &&
    basis?.kind === "modeled_cohort_partition" &&
    dimension &&
    metricId
      ? {
          outcomeBasis: {
            dimension,
            metricId,
            reportArtifactId: asString(basis.report_artifact_id) ?? "",
            reportManifestProfileSha256:
              asString(basis.report_manifest_profile_sha256) ?? "",
            ...(asString(basis.source_simulation_ref)
              ? {
                  sourceSimulationRef:
                    asString(basis.source_simulation_ref) ?? undefined,
                }
              : {}),
            winnersCohortIds: readCohortIds(basis.winners_cohort_ids) ?? [],
            losersCohortIds: readCohortIds(basis.losers_cohort_ids) ?? [],
            neutralCohortIds: readCohortIds(basis.neutral_cohort_ids) ?? [],
            denominator: modeledRowsDenominator,
          },
        }
      : {}),
    ...(modeledRowsDenominator ? { modeledRowsDenominator } : {}),
    ...(reportRef ? { reportRef } : {}),
    ...(reportSelectorRef ? { reportSelectorRef } : {}),
    ...(sourceSimulationRef ? { sourceSimulationRef } : {}),
    ...(methodology ? { methodology } : {}),
  };
}

function formatMetric(
  key: string,
  value: number,
  bounds: MetricBound | null,
  significance: MetricSignificance | null,
): SimulationMetric {
  const spec = KEY_TO_LABEL[key] ?? {
    label: toDisplayLabel(key),
    unit: "",
    scale: 1,
  };
  const scaled = value * spec.scale;
  const maxFraction = Math.abs(scaled) >= 100 ? 1 : 2;

  const significanceFields = significance
    ? {
        pValue: significance.pValue,
        pAdj: significance.pAdj,
        alpha: significance.alpha,
        significant: significance.significant,
        testLabel: significance.testLabel,
        effectSize: significance.effectSize,
        assumptionWarnings: significance.assumptionWarnings,
      }
    : {};

  return {
    key,
    label: spec.label,
    value: scaled,
    formatted: `${scaled >= 0 ? "+" : ""}${scaled.toFixed(maxFraction)}`,
    unit: spec.unit,
    ...metricIntervalFields(bounds, spec.scale),
    ...significanceFields,
  };
}

export function parseMetricBounds(
  payload: Record<string, unknown>,
): Record<string, MetricBound> {
  const record = asRecord(payload.uncertainty_bounds) ?? {};
  const out: Record<string, MetricBound> = Object.create(null);

  for (const [key, value] of Object.entries(record)) {
    const numeric = asNumber(value);
    if (numeric === null) {
      continue;
    }

    const match = key.match(
      /^(?<metricId>.*)_(?<suffix>lower|upper|point|ci_level)$/,
    );
    if (!match?.groups) {
      continue;
    }

    const { metricId, suffix } = match.groups;
    if (!metricId || !suffix) {
      continue;
    }
    const current = out[metricId] ?? {
      lower: null,
      upper: null,
      point: null,
      ciLevel: null,
    };

    if (suffix === "lower") {
      current.lower = numeric;
    }
    if (suffix === "upper") {
      current.upper = numeric;
    }
    if (suffix === "point") {
      current.point = numeric;
    }
    if (suffix === "ci_level") {
      current.ciLevel = parseIntervalLevel(numeric);
    }

    out[metricId] = current;
  }

  const reported = asRecord(asRecord(payload.uncertainty)?.intervals_by_metric);
  for (const [metricId, value] of Object.entries(reported ?? {})) {
    const source = asRecord(value);
    const interval = source ? parseReportedInterval(source) : undefined;
    if (interval?.semantics != null) {
      out[metricId] = {
        lower: interval.lower,
        upper: interval.upper,
        point: interval.point,
        ciLevel: interval.level,
        reportedInterval: interval,
      };
    }
  }
  return out;
}

function collectNumericMetrics(
  record: Record<string, unknown>,
): Array<{ key: string; value: number }> {
  return Object.entries(record)
    .map(([key, value]) => ({ key, value: asNumber(value) }))
    .filter(
      (item): item is { key: string; value: number } => item.value !== null,
    );
}

function parseMetricSignificance(
  record: Record<string, unknown> | null,
): Record<string, MetricSignificance> {
  if (!record) {
    return {};
  }

  const out: Record<string, MetricSignificance> = {};
  for (const [metricId, value] of Object.entries(record)) {
    const entry = asRecord(value);
    if (!entry) {
      continue;
    }
    out[metricId] = {
      pValue: asNumber(entry.p_value),
      pAdj: asNumber(entry.p_adj),
      alpha: asNumber(entry.alpha),
      significant:
        typeof entry.significant === "boolean" ? entry.significant : null,
      testLabel: asString(entry.test_label),
      effectSize: extractEffectSizePoint(entry.effect_size),
      assumptionWarnings: asArray(entry.assumption_warnings)
        .map((item) => asString(item))
        .filter((item): item is string => Boolean(item)),
    };
  }
  return out;
}

function extractEffectSizePoint(value: unknown): number | null {
  const direct = asNumber(value);
  if (direct !== null) {
    return direct;
  }
  return asNumber(asRecord(value)?.point);
}

function parseMetrics(
  payload: Record<string, unknown>,
  artifactKind: string,
  boundsByMetric: Record<string, MetricBound>,
  significanceByMetric: Record<string, MetricSignificance>,
): SimulationMetric[] {
  const candidates: Array<{ key: string; value: number }> = [];

  const metricsValues = asRecord(payload.values);
  if (artifactKind === "foundry.metrics" && metricsValues) {
    candidates.push(...collectNumericMetrics(metricsValues));
  }

  const simulationResults = asRecord(payload.simulation_results);
  if (simulationResults) {
    candidates.push(...collectNumericMetrics(simulationResults));
  }

  if (artifactKind === "scientist.simulation_results") {
    candidates.push(...collectNumericMetrics(payload));
  }

  if (artifactKind === "foundry.calibration_report") {
    const totalLoss = asNumber(payload.total_loss);
    if (totalLoss !== null) {
      candidates.push({ key: "total_loss", value: totalLoss });
    }
  }

  if (candidates.length === 0) {
    const fallback = collectNumericMetrics(payload).filter(
      (entry) => !entry.key.endsWith("_id") && entry.key !== "schema_version",
    );
    candidates.push(...fallback);
  }

  const deduped = new Map<string, number>();
  for (const candidate of candidates) {
    deduped.set(candidate.key, candidate.value);
  }

  const metrics = Array.from(deduped.entries()).map(([key, value]) =>
    formatMetric(
      key,
      value,
      boundsByMetric[key] ?? null,
      significanceByMetric[key] ?? null,
    ),
  );

  return metrics.sort(
    (left, right) => Math.abs(right.value) - Math.abs(left.value),
  );
}

function seriesFromSingleArray(
  id: string,
  label: string,
  values: Array<number | null>,
): TimeSeries {
  return {
    id,
    label,
    mode: "single",
    axisKind: "ordinal_step",
    supportsUncertainty: false,
    points: values.map((value, index) => ({
      step: index,
      value,
    })),
  };
}

function seriesFromComparison(
  id: string,
  label: string,
  observed: Array<number | null>,
  fitted: Array<number | null>,
  axis: ParsedTimeAxis,
): TimeSeries {
  const count = Math.max(
    observed.length,
    fitted.length,
    axis.kind === "source_time" ? axis.coordinates.length : 0,
  );
  const points: TimeSeriesPoint[] = [];
  for (let index = 0; index < count; index += 1) {
    points.push({
      step: timeStepAt(axis, index),
      observed: observed[index] ?? null,
      fitted: fitted[index] ?? null,
    });
  }

  return {
    id,
    label,
    mode: "observed_fitted",
    axisKind: axis.kind,
    supportsUncertainty: false,
    points,
  };
}

function seriesFromBaselinePolicy(
  id: string,
  label: string,
  baseline: Array<number | null>,
  policy: Array<number | null>,
  lower1: Array<number | null>,
  upper1: Array<number | null>,
  lower2: Array<number | null>,
  upper2: Array<number | null>,
  axis: ParsedTimeAxis,
): TimeSeries {
  const count = Math.max(
    baseline.length,
    policy.length,
    lower1.length,
    upper1.length,
    lower2.length,
    upper2.length,
    axis.kind === "source_time" ? axis.coordinates.length : 0,
  );
  const points: TimeSeriesPoint[] = [];

  for (let index = 0; index < count; index += 1) {
    points.push({
      step: timeStepAt(axis, index),
      baseline: baseline[index] ?? null,
      policy: policy[index] ?? null,
      lower1: lower1[index] ?? null,
      upper1: upper1[index] ?? null,
      lower2: lower2[index] ?? null,
      upper2: upper2[index] ?? null,
    });
  }

  return {
    id,
    label,
    mode: "baseline_policy",
    axisKind: axis.kind,
    supportsUncertainty: [lower1, upper1, lower2, upper2].some((bounds) =>
      bounds.some((bound) => bound !== null),
    ),
    points,
  };
}

function parseTimeSeries(payload: Record<string, unknown>): TimeSeries[] {
  const series: TimeSeries[] = [];

  const lossHistory = toAlignedNumberArray(payload.loss_history);
  if (lossHistory.length > 1) {
    series.push(
      seriesFromSingleArray("loss_history", "Loss History", lossHistory),
    );
  }

  const gradNormHistory = toAlignedNumberArray(payload.grad_norm_history);
  if (gradNormHistory.length > 1) {
    series.push(
      seriesFromSingleArray(
        "grad_norm_history",
        "Gradient Norm",
        gradNormHistory,
      ),
    );
  }

  const timeSeriesRecord = asRecord(payload.time_series);
  if (timeSeriesRecord) {
    for (const [id, value] of Object.entries(timeSeriesRecord)) {
      const seriesRecord = asRecord(value);
      if (!seriesRecord) {
        continue;
      }
      const baseline = toAlignedNumberArray(seriesRecord.baseline);
      const policy = toAlignedNumberArray(seriesRecord.policy);
      const lower1 = toAlignedNumberArray(seriesRecord.lower_1sigma);
      const upper1 = toAlignedNumberArray(seriesRecord.upper_1sigma);
      const lower2 = toAlignedNumberArray(seriesRecord.lower_2sigma);
      const upper2 = toAlignedNumberArray(seriesRecord.upper_2sigma);
      if (baseline.length > 0 || policy.length > 0) {
        series.push(
          seriesFromBaselinePolicy(
            id,
            toDisplayLabel(id),
            baseline,
            policy,
            lower1,
            upper1,
            lower2,
            upper2,
            readTimeAxis(seriesRecord),
          ),
        );
      }
    }
  }

  const seriesComparison = asRecord(payload.series_comparison);
  if (seriesComparison) {
    for (const [id, value] of Object.entries(seriesComparison)) {
      const comparison = asRecord(value);
      if (!comparison) {
        continue;
      }
      const observed = toAlignedNumberArray(comparison.real);
      const fitted = toAlignedNumberArray(comparison.model);
      if (observed.length === 0 && fitted.length === 0) {
        continue;
      }
      const axis = readTimeAxis(comparison);
      series.push(
        seriesFromComparison(id, toDisplayLabel(id), observed, fitted, axis),
      );
    }
  }

  for (const [key, value] of Object.entries(payload)) {
    if (!key.endsWith("_history")) {
      continue;
    }
    const alreadyIncluded = series.some((item) => item.id === key);
    if (alreadyIncluded) {
      continue;
    }
    const values = toAlignedNumberArray(value);
    if (values.length > 1) {
      series.push(seriesFromSingleArray(key, toDisplayLabel(key), values));
    }
  }

  return series;
}

function parseDistributionalObject(
  record: Record<string, unknown>,
): DistributionalModel | null {
  const breakdownValues = asArray(record.breakdowns);
  const breakdowns: DistributionalBreakdown[] = [];

  for (const item of breakdownValues) {
    const breakdown = asRecord(item);
    if (!breakdown) {
      continue;
    }

    const rawCohorts = asArray(breakdown.cohorts);
    const cohorts: DistributionalCohort[] = [];
    const primaryMetric = asString(breakdown.primary_metric) ?? "delta";
    for (const cohortValue of rawCohorts) {
      const cohort = asRecord(cohortValue);
      if (!cohort) {
        continue;
      }

      let delta = asNumber(cohort.delta);
      if (delta === null) {
        const metricDeltas = asRecord(cohort.metric_deltas);
        delta = asNumber(metricDeltas?.[primaryMetric]);
      }
      if (delta === null) {
        continue;
      }

      cohorts.push({
        cohortId: asString(cohort.cohort_id) ?? "unknown",
        cohortLabel: asString(cohort.cohort_label) ?? "Unknown",
        populationShare: parsePopulationShare(cohort.population_share),
        delta,
        impactDirection: asString(cohort.impact_direction),
        isVulnerable: Boolean(cohort.is_vulnerable),
      });
    }

    if (cohorts.length === 0) {
      continue;
    }

    breakdowns.push({
      dimensionLabel:
        asString(breakdown.dimension_label) ??
        toDisplayLabel(asString(breakdown.dimension) ?? "dimension"),
      primaryMetric,
      giniBefore: asNumber(breakdown.gini_before),
      giniAfter: asNumber(breakdown.gini_after),
      giniDelta: asNumber(breakdown.gini_delta),
      cohorts,
    });
  }

  const totals = readDistributionalTotals(record);
  if (breakdowns.length === 0 && !hasDistributionalTotals(record)) {
    return null;
  }

  return {
    overallGiniBefore: asNumber(record.overall_gini_before),
    overallGiniAfter: asNumber(record.overall_gini_after),
    overallGiniDelta: asNumber(record.overall_gini_delta),
    ...totals,
    breakdowns,
  };
}

function parseDistributional(
  payload: Record<string, unknown>,
  artifactKind: string,
): DistributionalModel | null {
  if (artifactKind === "ir.distributional_report") {
    return parseDistributionalObject(payload);
  }

  const distributionalSection = asRecord(payload.distributional);
  if (distributionalSection) {
    return parseDistributionalObject(distributionalSection);
  }

  return null;
}

function parseCalibration(
  payload: Record<string, unknown>,
  artifactKind: string,
): CalibrationModel | null {
  if (artifactKind !== "foundry.calibration_report") {
    return null;
  }

  const perTarget = asRecord(asRecord(payload.fit_quality)?.per_target);
  const fitRows: CalibrationFitRow[] = [];
  if (perTarget) {
    for (const [target, value] of Object.entries(perTarget)) {
      const metrics = asRecord(value);
      if (!metrics) {
        continue;
      }
      fitRows.push({
        target,
        mse: asNumber(metrics.mse),
        rmse: asNumber(metrics.rmse),
        mae: asNumber(metrics.mae),
        r2: asNumber(metrics.r2),
        n: asNumber(metrics.n),
      });
    }
  }

  const params: CalibrationParam[] = [];
  const calibratedParams = asRecord(payload.calibrated_params);
  const uncertaintyEnvelopes = asRecord(payload.uncertainty_envelopes);
  if (calibratedParams) {
    for (const [name, value] of Object.entries(calibratedParams)) {
      const numeric = asNumber(value);
      if (numeric === null) {
        continue;
      }
      const envelope = asRecord(uncertaintyEnvelopes?.[name]);
      const interval = asArray(envelope?.confidence_interval);
      params.push({
        name,
        value: numeric,
        ciLower: asNumber(interval[0]),
        ciUpper: asNumber(interval[1]),
      });
    }
  }

  const series: CalibrationSeries[] = [];
  const seriesComparison = asRecord(payload.series_comparison);
  if (seriesComparison) {
    for (const [target, value] of Object.entries(seriesComparison)) {
      const comparison = asRecord(value);
      if (!comparison) {
        continue;
      }
      const observed = toAlignedNumberArray(comparison.real);
      const fitted = toAlignedNumberArray(comparison.model);
      if (observed.length === 0 && fitted.length === 0) {
        continue;
      }
      const axis = readTimeAxis(comparison);
      const count = Math.max(
        observed.length,
        fitted.length,
        axis.kind === "source_time" ? axis.coordinates.length : 0,
      );
      series.push({
        target,
        axisKind: axis.kind,
        points: Array.from({ length: count }, (_, index) => ({
          step: timeStepAt(axis, index),
          observed: observed[index] ?? null,
          fitted: fitted[index] ?? null,
        })),
      });
    }
  }

  const uncertainty = asRecord(payload.uncertainties);

  return {
    totalLoss: asNumber(payload.total_loss),
    lossHistory: toAlignedNumberArray(payload.loss_history),
    gradNormHistory: toAlignedNumberArray(payload.grad_norm_history),
    fitRows,
    params,
    series,
    uncertaintyMethod: asString(uncertainty?.method),
    uncertaintyParams: asArray(uncertainty?.params)
      .map((item) => asString(item))
      .filter((item): item is string => Boolean(item)),
  };
}

function parseEnvelope(
  payload: Record<string, unknown>,
  artifactKind: string,
): UncertaintyEnvelopeModel | null {
  if (artifactKind !== "ir.uncertainty_envelope") {
    return null;
  }

  const interval = asArray(payload.confidence_interval);
  const reportedInterval = parseReportedInterval({
    lower: interval[0],
    upper: interval[1],
    point: payload.point_estimate,
    confidence_level: payload.confidence_level,
    interval_semantics: payload.interval_semantics,
    propagation_method: payload.propagation_method,
    inference_method: asRecord(payload.metadata)?.inference_method,
    source: payload.source,
  });

  return {
    pointEstimate: asNumber(payload.point_estimate),
    ciLower: asNumber(interval[0]),
    ciUpper: asNumber(interval[1]),
    ciLevel: parseIntervalLevel(payload.confidence_level),
    source: asString(payload.source),
    propagationMethod: asString(payload.propagation_method),
    intervalSemantics: asString(payload.interval_semantics),
    ...(reportedInterval ? { reportedInterval } : {}),
  };
}

function detectSourceKind(
  artifactKind: string,
  payload: Record<string, unknown>,
): string {
  if (artifactKind === "scientist.decision_packet") {
    return "decision_packet";
  }
  if (artifactKind === "foundry.metrics") {
    return "metrics";
  }
  if (artifactKind === "foundry.calibration_report") {
    return "calibration_report";
  }
  if (artifactKind === "ir.distributional_report") {
    return "distributional_report";
  }
  if (artifactKind === "ir.uncertainty_envelope") {
    return "uncertainty_envelope";
  }
  if (artifactKind === "scientist.metric_validation_report") {
    return "metric_validation_report";
  }
  if (asRecord(payload.simulation_results)) {
    return "simulation_bundle";
  }
  return artifactKind;
}

export function normalizeSimulationPayload(
  artifactKind: string,
  preview: unknown,
): SimulationViewModel | null {
  const payload = asRecord(preview);
  if (!payload) {
    return null;
  }

  const boundsByMetric = parseMetricBounds(payload);
  const significanceByMetric = parseMetricSignificance(
    asRecord(payload.metric_significance),
  );
  const metricComparisons = parseMetricValidationComparisonRows(
    payload.metric_validation_comparisons ?? payload.comparisons,
  );
  const metricValidationFamilyAdjustment =
    parseMetricValidationFamilyAdjustment(
      payload.metric_validation_family_adjustment ?? payload.family_adjustment,
    );
  const metrics = parseMetrics(
    payload,
    artifactKind,
    boundsByMetric,
    significanceByMetric,
  );
  const timeSeries = parseTimeSeries(payload);
  const distributional = parseDistributional(payload, artifactKind);
  const calibration = parseCalibration(payload, artifactKind);
  const envelope = parseEnvelope(payload, artifactKind);

  const notes: string[] = [];
  if (artifactKind === "foundry.simulation_result") {
    notes.push(
      "SimulationResult mostly stores refs; inspect linked artifacts for full metrics and charts.",
    );
  }
  if (artifactKind === "scientist.metric_validation_report") {
    notes.push(
      "Formal metric validation focuses on pairwise comparisons and multiplicity-adjusted significance.",
    );
  }
  if (metrics.length === 0 && metricComparisons.length === 0) {
    notes.push("No numeric metrics were detected in this payload.");
  }
  if (timeSeries.length === 0) {
    notes.push("No time series arrays were detected.");
  }

  return {
    sourceKind: detectSourceKind(artifactKind, payload),
    metrics,
    metricComparisons,
    metricValidationFamilyAdjustment,
    timeSeries,
    distributional,
    calibration,
    envelope,
    boundsByMetric,
    notes,
  };
}
