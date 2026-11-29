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

export type TimeSeriesPoint = {
  step: number;
  value?: number;
  baseline?: number;
  policy?: number;
  observed?: number;
  fitted?: number;
  lower1?: number;
  upper1?: number;
  lower2?: number;
  upper2?: number;
};

export type TimeSeries = {
  id: string;
  label: string;
  mode: "single" | "baseline_policy" | "observed_fitted";
  points: TimeSeriesPoint[];
  supportsUncertainty: boolean;
};

export type DistributionalCohort = {
  cohortId: string;
  cohortLabel: string;
  populationShare: number | null;
  delta: number;
  impactDirection: string | null;
  isVulnerable: boolean;
};

export type DistributionalBreakdown = {
  dimensionLabel: string;
  primaryMetric: string;
  giniBefore: number | null;
  giniAfter: number | null;
  giniDelta: number | null;
  cohorts: DistributionalCohort[];
};

export type DistributionalTotals = {
  winnersCount: number | null;
  losersCount: number | null;
  winnersShare: number | null;
  losersShare: number | null;
  vulnerableLosersCount: number | null;
  outcomeBasis?: { dimension: string; metricId: string };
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
  points: Array<{
    step: number;
    observed: number | null;
    fitted: number | null;
  }>;
};

export type CalibrationModel = {
  totalLoss: number | null;
  lossHistory: number[];
  gradNormHistory: number[];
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

function toNumberArray(value: unknown): number[] {
  return asArray(value)
    .map((item) => asNumber(item))
    .filter((item): item is number => item !== null);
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
  return number !== null && Number.isInteger(number) && number >= 0
    ? number
    : null;
}

export function parsePopulationShare(value: unknown): number | null {
  const share = asNumber(value);
  return share !== null && share >= 0 && share <= 1 ? share : null;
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
  const reportRef = asString(record.report_ref);
  const reportSelectorRef = readArtifactSelector(record.report_selector_ref);
  const sourceSimulationRef = asString(record.source_simulation_ref);
  const methodology = asString(record.methodology);
  return {
    winnersCount: parseCount(record.winners_count),
    losersCount: parseCount(record.losers_count),
    winnersShare: parsePopulationShare(record.winners_share),
    losersShare: parsePopulationShare(record.losers_share),
    vulnerableLosersCount: parseCount(record.vulnerable_losers_count),
    ...(basis?.kind === "modeled_cohort_partition" && dimension && metricId
      ? { outcomeBasis: { dimension, metricId } }
      : {}),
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
  values: number[],
): TimeSeries {
  return {
    id,
    label,
    mode: "single",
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
  observed: number[],
  fitted: number[],
  time: number[],
): TimeSeries {
  const count = Math.max(observed.length, fitted.length);
  const points: TimeSeriesPoint[] = [];
  for (let index = 0; index < count; index += 1) {
    points.push({
      step: time[index] ?? index,
      observed: observed[index],
      fitted: fitted[index],
    });
  }

  return {
    id,
    label,
    mode: "observed_fitted",
    supportsUncertainty: false,
    points,
  };
}

function seriesFromBaselinePolicy(
  id: string,
  label: string,
  baseline: number[],
  policy: number[],
  lower1: number[],
  upper1: number[],
  lower2: number[],
  upper2: number[],
): TimeSeries {
  const count = Math.max(baseline.length, policy.length);
  const points: TimeSeriesPoint[] = [];

  for (let index = 0; index < count; index += 1) {
    points.push({
      step: index,
      baseline: baseline[index],
      policy: policy[index],
      lower1: lower1[index],
      upper1: upper1[index],
      lower2: lower2[index],
      upper2: upper2[index],
    });
  }

  return {
    id,
    label,
    mode: "baseline_policy",
    supportsUncertainty:
      lower1.length > 0 ||
      upper1.length > 0 ||
      lower2.length > 0 ||
      upper2.length > 0,
    points,
  };
}

function parseTimeSeries(payload: Record<string, unknown>): TimeSeries[] {
  const series: TimeSeries[] = [];

  const lossHistory = toNumberArray(payload.loss_history);
  if (lossHistory.length > 1) {
    series.push(
      seriesFromSingleArray("loss_history", "Loss History", lossHistory),
    );
  }

  const gradNormHistory = toNumberArray(payload.grad_norm_history);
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
      const baseline = toNumberArray(seriesRecord.baseline);
      const policy = toNumberArray(seriesRecord.policy);
      if (baseline.length > 0 || policy.length > 0) {
        series.push(
          seriesFromBaselinePolicy(
            id,
            toDisplayLabel(id),
            baseline,
            policy,
            toNumberArray(seriesRecord.lower_1sigma),
            toNumberArray(seriesRecord.upper_1sigma),
            toNumberArray(seriesRecord.lower_2sigma),
            toNumberArray(seriesRecord.upper_2sigma),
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
      const observed = toNumberArray(comparison.real);
      const fitted = toNumberArray(comparison.model);
      if (observed.length === 0 && fitted.length === 0) {
        continue;
      }
      const time = toNumberArray(comparison.time);
      series.push(
        seriesFromComparison(id, toDisplayLabel(id), observed, fitted, time),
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
    const values = toNumberArray(value);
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

    const cohorts: DistributionalCohort[] = [];
    const primaryMetric = asString(breakdown.primary_metric) ?? "delta";
    for (const cohortValue of asArray(breakdown.cohorts)) {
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
      const observed = toNumberArray(comparison.real);
      const fitted = toNumberArray(comparison.model);
      if (observed.length === 0 && fitted.length === 0) {
        continue;
      }
      const time = toNumberArray(comparison.time);
      const count = Math.max(observed.length, fitted.length);
      series.push({
        target,
        points: Array.from({ length: count }, (_, index) => ({
          step: time[index] ?? index,
          observed: observed[index] ?? null,
          fitted: fitted[index] ?? null,
        })),
      });
    }
  }

  const uncertainty = asRecord(payload.uncertainties);

  return {
    totalLoss: asNumber(payload.total_loss),
    lossHistory: toNumberArray(payload.loss_history),
    gradNormHistory: toNumberArray(payload.grad_norm_history),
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
