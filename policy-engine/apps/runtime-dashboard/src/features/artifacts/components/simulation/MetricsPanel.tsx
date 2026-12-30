import { useMemo, useState } from "react";
import {
  Area,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import MetricValidationComparisonTable from "@/features/artifacts/components/MetricValidationComparisonTable";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import type { ProductLocale } from "@/shared/i18n/locale";
import { UncertaintyBand } from "@/shared/charts";
import { Select } from "@polisyos/atlas-ui";
import { chartTheme } from "@/shared/ui";
import {
  getConfidenceBands,
  getReportedInterval,
  type ReportedInterval,
  type SimulationMetric,
  type TimeAxisKind,
  type TimeSeries,
  type TimeSeriesPoint,
} from "@/shared/lib/domain/simulation";
import type {
  MetricValidationComparisonRow,
  MetricValidationFamilyAdjustment,
} from "@/shared/lib/domain/metricValidation";
import { formatNumber, formatPercent } from "@/shared/i18n/formatters/number";

type MetricsPanelProps = {
  metrics: SimulationMetric[];
  metricComparisons: MetricValidationComparisonRow[];
  metricValidationFamilyAdjustment: MetricValidationFamilyAdjustment | null;
  timeSeries: TimeSeries[];
  showUncertainty: boolean;
};

export const reportedIntervalBoundFormat = { maximumFractionDigits: 3 };

// eslint-disable-next-line policyos/quantity-must-be-wrapped -- This is a private render-batch cap, not a policy quantity.
const METRICS_PER_BATCH = 8;

function formatPValue(value: number, locale: ProductLocale): string {
  if (value !== 0 && Math.abs(value) < 0.00005) {
    return formatNumber(value, { maximumSignificantDigits: 4 }, locale);
  }

  return formatNumber(
    value,
    { minimumFractionDigits: 4, maximumFractionDigits: 4 },
    locale,
  );
}

function formatMetricPoint(
  { formatted, value }: SimulationMetric,
  locale: ProductLocale,
): string {
  // Preserve the model's selected decimal precision and explicit positive sign.
  const decimal = /^[+-]?\d+(?:\.(\d+))?$/u.exec(formatted);
  if (!decimal) return formatted;

  const rounded = Number(formatted);
  const presentation = {
    signDisplay: formatted.startsWith("+") ? "always" : "auto",
    useGrouping: false,
  } as const;
  if (rounded === 0 && Number.isFinite(value) && value !== 0) {
    return formatNumber(
      value,
      { ...presentation, maximumSignificantDigits: 4 },
      locale,
    );
  }

  const precision = decimal[1]?.length ?? 0;
  return formatNumber(
    rounded,
    {
      ...presentation,
      minimumFractionDigits: precision,
      maximumFractionDigits: precision,
    },
    locale,
  );
}

function formatAxisTick(
  value: unknown,
  axisKind: TimeAxisKind,
  locale: ProductLocale,
): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "";
  }

  return formatNumber(
    value,
    axisKind === "ordinal_step"
      ? { maximumFractionDigits: 0 }
      : { maximumSignificantDigits: 15 },
    locale,
  );
}

function chartPoint(point: TimeSeriesPoint): TimeSeriesPoint {
  if (point.step !== null) {
    return point;
  }

  return {
    ...point,
    value: null,
    baseline: null,
    policy: null,
    observed: null,
    fitted: null,
    lower1: null,
    upper1: null,
    lower2: null,
    upper2: null,
  };
}

export function ReportedIntervalSummary({
  interval,
  minimumFractionDigits,
  showProvenance = true,
  unit,
}: {
  interval: ReportedInterval;
  minimumFractionDigits?: number;
  showProvenance?: boolean;
  unit?: string;
}) {
  const { locale, t } = useI18n();
  const boundFormat = { ...reportedIntervalBoundFormat, minimumFractionDigits };
  const formatBound = (bound: number) =>
    `${formatNumber(bound, boundFormat, locale)}${unit ? ` ${unit}` : ""}`;
  const level =
    interval.level !== null
      ? formatPercent(interval.level, undefined, locale)
      : interval.semantics !== "deterministic_bounds" &&
          interval.semantics !== "heuristic_range"
        ? t("shared.charts.uncertaintyBand.levelUnknown")
        : null;
  return (
    <p className="text-muted text-xs">
      {[
        t("shared.charts.uncertaintyBand.reportedBounds", {
          type: t(
            `shared.charts.uncertaintyBand.semantics.${interval.semantics ?? "unknown"}`,
          ),
          lower: formatBound(interval.lower),
          upper: formatBound(interval.upper),
        }),
        level,
        showProvenance ? interval.inferenceMethod : null,
        showProvenance &&
        interval.method !== "none" &&
        interval.method !== interval.inferenceMethod
          ? interval.method
          : null,
        showProvenance ? interval.source : null,
      ]
        .filter(Boolean)
        .join(" · ")}
    </p>
  );
}

export default function MetricsPanel({
  metrics,
  metricComparisons,
  metricValidationFamilyAdjustment,
  timeSeries,
  showUncertainty,
}: MetricsPanelProps) {
  const { locale, t } = useI18n();
  const [selectedSeriesId, setSelectedSeriesId] = useState<string>(
    () => timeSeries[0]?.id ?? "",
  );
  const [visibleMetricCount, setVisibleMetricCount] =
    useState(METRICS_PER_BATCH);

  const selectedSeries = useMemo(() => {
    const fallback = timeSeries[0] ?? null;
    if (!selectedSeriesId) {
      return fallback;
    }
    return (
      timeSeries.find((series) => series.id === selectedSeriesId) ?? fallback
    );
  }, [selectedSeriesId, timeSeries]);

  const axisLabel = selectedSeries
    ? t(
        `pages.artifacts.simulation.metricsPanel.axis.${selectedSeries.axisKind === "source_time" ? "sourceTime" : "ordinalStep"}`,
      )
    : "";
  const chartPoints = selectedSeries?.points.map(chartPoint) ?? [];

  const visibleMetricCountForInput = Math.min(
    visibleMetricCount,
    metrics.length,
  );
  const remainingMetricCount = metrics.length - visibleMetricCountForInput;
  const formattedRemainingMetricCount = formatNumber(
    remainingMetricCount,
    { maximumFractionDigits: 0 },
    locale,
  );

  return (
    <div className="space-y-4">
      <section>
        <h3 className="mb-2 text-lg font-semibold">
          {t("pages.artifacts.simulation.metricsPanel.keyMetrics")}
        </h3>
        {metrics.length === 0 ? (
          <p className="text-muted text-sm">
            {metricComparisons.length > 0
              ? "No summary metrics in this artifact; inspect the formal comparison table below."
              : "No numeric metrics in this artifact."}
          </p>
        ) : (
          <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">
            {metrics.slice(0, visibleMetricCountForInput).map((metric) => {
              const label =
                metric.key === "point_estimate"
                  ? t("pages.artifacts.simulation.viewer.pointEstimate")
                  : metric.label;
              const interval = getReportedInterval(metric);
              const bands = getConfidenceBands(interval);
              return (
                <article
                  key={metric.key}
                  className="border-line bg-panel rounded-xl border p-3"
                >
                  <p className="text-muted text-xs uppercase">{label}</p>
                  <p className="text-lg font-semibold">
                    {formatMetricPoint(metric, locale)}
                    {metric.unit ? ` ${metric.unit}` : ""}
                  </p>
                  {interval ? (
                    <ReportedIntervalSummary
                      interval={interval}
                      unit={metric.reportedInterval ? metric.unit : undefined}
                    />
                  ) : null}
                  {metric.testLabel ||
                  metric.pValue != null ||
                  metric.pAdj != null ? (
                    <p className="text-muted text-xs">
                      {metric.testLabel ?? "Stat test"}
                      {metric.pAdj != null
                        ? `, p_adj=${formatPValue(metric.pAdj, locale)}`
                        : metric.pValue != null
                          ? `, p=${formatPValue(metric.pValue, locale)}`
                          : ""}
                      {metric.significant != null
                        ? metric.significant
                          ? ", significant"
                          : ", not significant"
                        : ""}
                    </p>
                  ) : null}
                  {metric.assumptionWarnings &&
                  metric.assumptionWarnings.length > 0 ? (
                    <p className="text-warning text-xs">
                      {metric.assumptionWarnings.join(", ")}
                    </p>
                  ) : null}
                  {bands.length > 0 ? (
                    <UncertaintyBand
                      estimate={interval?.point ?? metric.value}
                      bands={bands}
                      label={t("pages.artifacts.decisionCard.intervalLabel", {
                        metric: label,
                      })}
                      unit={metric.unit ? ` ${metric.unit}` : ""}
                      boundFormat={reportedIntervalBoundFormat}
                      disputed={Boolean(metric.assumptionWarnings?.length)}
                      className="mt-3"
                      height={78}
                    />
                  ) : null}
                </article>
              );
            })}
            {remainingMetricCount > 0 ? (
              <div className="md:col-span-2 xl:col-span-4">
                <button
                  type="button"
                  aria-label={`${t("shared.ui.explainabilityCard.showDetails")} (${formattedRemainingMetricCount})`}
                  className="border-line focus-visible:ring-ring hover:bg-panel mt-2 rounded-lg border px-3 py-2 text-sm font-medium focus-visible:ring-2 focus-visible:outline-none"
                  onClick={() =>
                    setVisibleMetricCount((current) =>
                      Math.min(current + METRICS_PER_BATCH, metrics.length),
                    )
                  }
                >
                  {t("shared.ui.explainabilityCard.showDetails")} (
                  {formattedRemainingMetricCount})
                </button>
              </div>
            ) : null}
          </div>
        )}
      </section>

      <MetricValidationComparisonTable
        comparisons={metricComparisons}
        familyAdjustment={metricValidationFamilyAdjustment}
      />

      <section>
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-lg font-semibold">
            {t("pages.artifacts.simulation.metricsPanel.timeSeries")}
          </h3>
          {timeSeries.length > 0 ? (
            <Select
              value={selectedSeries?.id ?? ""}
              onChange={(event) => setSelectedSeriesId(event.target.value)}
              className="w-auto rounded-lg px-2 py-1"
            >
              {timeSeries.map((series) => (
                <option key={series.id} value={series.id}>
                  {series.label}
                </option>
              ))}
            </Select>
          ) : null}
        </div>

        {selectedSeries ? (
          <div
            role="img"
            aria-label={axisLabel}
            className="border-line bg-panel h-80 rounded-xl border p-2"
          >
            <ResponsiveContainer width="100%" height="100%">
              <LineChart
                data={chartPoints}
                margin={{ top: 12, right: 16, left: 4, bottom: 28 }}
              >
                <CartesianGrid strokeDasharray="3 3" stroke={chartTheme.grid} />
                <XAxis
                  aria-label={axisLabel}
                  dataKey="step"
                  label={{ value: axisLabel, position: "insideBottom", dy: 20 }}
                  tick={{ fontSize: 12 }}
                  tickFormatter={(value: unknown) =>
                    formatAxisTick(value, selectedSeries.axisKind, locale)
                  }
                />
                <YAxis tick={{ fontSize: 12 }} />
                <Tooltip />
                <Legend />

                {selectedSeries.mode === "single" ? (
                  <Line
                    type="monotone"
                    dataKey="value"
                    stroke={chartTheme.secondary}
                    strokeWidth={2}
                    dot={false}
                    connectNulls={false}
                    name={selectedSeries.label}
                  />
                ) : null}

                {selectedSeries.mode === "observed_fitted" ? (
                  <>
                    <Line
                      type="monotone"
                      dataKey="observed"
                      stroke={chartTheme.tertiary}
                      strokeWidth={2}
                      dot={false}
                      connectNulls={false}
                      name="Observed"
                    />
                    <Line
                      type="monotone"
                      dataKey="fitted"
                      stroke={chartTheme.success}
                      strokeWidth={2}
                      dot={false}
                      connectNulls={false}
                      name="Fitted"
                    />
                  </>
                ) : null}

                {selectedSeries.mode === "baseline_policy" ? (
                  <>
                    {showUncertainty && selectedSeries.supportsUncertainty ? (
                      <>
                        <Area
                          type="monotone"
                          dataKey="upper2"
                          stroke="none"
                          fill={chartTheme.secondary}
                          fillOpacity={0.08}
                          name="+2σ"
                        />
                        <Area
                          type="monotone"
                          dataKey="upper1"
                          stroke="none"
                          fill={chartTheme.secondary}
                          fillOpacity={0.15}
                          name="+1σ"
                        />
                        <Area
                          type="monotone"
                          dataKey="lower1"
                          stroke="none"
                          fill={chartTheme.secondary}
                          fillOpacity={0.15}
                          name="-1σ"
                        />
                        <Area
                          type="monotone"
                          dataKey="lower2"
                          stroke="none"
                          fill={chartTheme.secondary}
                          fillOpacity={0.08}
                          name="-2σ"
                        />
                      </>
                    ) : null}
                    <Line
                      type="monotone"
                      dataKey="baseline"
                      stroke={chartTheme.tertiary}
                      strokeWidth={2}
                      dot={false}
                      connectNulls={false}
                      name="Baseline"
                    />
                    <Line
                      type="monotone"
                      dataKey="policy"
                      stroke={chartTheme.success}
                      strokeWidth={2}
                      dot={false}
                      connectNulls={false}
                      name="Policy"
                    />
                  </>
                ) : null}
              </LineChart>
            </ResponsiveContainer>
          </div>
        ) : (
          <p className="text-muted text-sm">
            {t("pages.artifacts.simulation.metricsPanel.noTimeSeries")}
          </p>
        )}
      </section>
    </div>
  );
}
