import { useId, useMemo } from "react";

import { formatNumber, formatPercent } from "@/shared/i18n/formatters/number";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import type { Locale } from "@/shared/i18n/locale";
import { cn } from "@/shared/lib/utils";

import { ChartDataTable, describeForestPlot } from "./accessibility";
import {
  buildUncertaintyPatternIds,
  resolveUncertaintyPatternFill,
  UncertaintyPatterns,
} from "./patterns";
import { chartDefaults, chartTheme } from "./theme";
import {
  resolveIdentifiabilityPattern,
  resolveUncertaintyIntervalColor,
  resolveUncertaintyPaletteColor,
  type UncertaintyPalette,
} from "./uncertainty-tokens";
import type { EffectEstimate } from "./types";
import {
  ChartQuantityEvidence,
  chartQuantityScalarPoint,
  type ChartQuantityInput,
} from "./quantityChartSemantics";

type ForestPlotProps = {
  estimates: EffectEstimate[];
  pooled?: EffectEstimate;
  referenceValue?: ChartQuantityInput | null;
  title?: string;
  className?: string;
};

const ROW_HEIGHT = 32;
const LABEL_WIDTH = 160;
const WEIGHT_WIDTH = 48;
const TABLE_NUMBER_FORMAT_OPTIONS: Intl.NumberFormatOptions = {
  maximumFractionDigits: 4,
  minimumFractionDigits: 4,
};
const AXIS_TICK_FORMAT_OPTIONS: Intl.NumberFormatOptions = {
  maximumFractionDigits: 2,
  minimumFractionDigits: 2,
};
const WEIGHT_FORMAT_OPTIONS: Intl.NumberFormatOptions = {
  maximumFractionDigits: 1,
  minimumFractionDigits: 1,
};

export function ForestPlot({
  estimates,
  pooled,
  referenceValue,
  title,
  className,
}: ForestPlotProps) {
  const { locale, t } = useI18n();
  const all = pooled ? [...estimates, pooled] : estimates;
  const plotEstimates = estimates.filter(hasPlottableEstimate);
  const plotPooled =
    pooled && hasPlottableEstimate(pooled) ? pooled : undefined;
  const plotted = plotPooled ? [...plotEstimates, plotPooled] : plotEstimates;
  const allValues = plotted.flatMap((estimate) => [
    estimate.ci.lower,
    estimate.ci.upper,
    estimate.estimate,
  ]);
  const referencePoint = chartQuantityScalarPoint(referenceValue);
  const domainValues =
    referencePoint === null ? allValues : [...allValues, referencePoint];

  const totalRows = plotEstimates.length + (plotPooled ? 2 : 0);
  const padding = { top: 28, bottom: 16 };
  const svgHeight = padding.top + totalRows * ROW_HEIGHT + padding.bottom;
  const plotLeft = LABEL_WIDTH;
  const plotRight = WEIGHT_WIDTH;
  const svgWidth = 600;
  const plotWidth = svgWidth - plotLeft - plotRight;
  const patternSeed = useId();
  const patternIds = useMemo(
    () => buildUncertaintyPatternIds(patternSeed.replace(/:/g, "")),
    [patternSeed],
  );
  const ariaDescription = describeForestPlot(plotEstimates, referencePoint, t);
  const estimateColumn = t("shared.charts.forestPlot.columns.estimate");
  const lowerColumn = t("shared.charts.forestPlot.columns.intervalLower");
  const upperColumn = t("shared.charts.forestPlot.columns.intervalUpper");
  const levelColumn = t("shared.charts.forestPlot.columns.reportedLevel");
  const weightColumn = t("shared.charts.forestPlot.columns.weight");
  const columns = [
    estimateColumn,
    lowerColumn,
    upperColumn,
    levelColumn,
    weightColumn,
  ];
  const resolvedTitle = title?.trim()
    ? title
    : t("shared.charts.forestPlot.caption");
  const tableRows = useMemo(
    () =>
      all.map((estimate) => ({
        label: estimate.label,
        values: {
          [estimateColumn]: formatFiniteNumber(
            estimate.estimate,
            TABLE_NUMBER_FORMAT_OPTIONS,
            locale,
          ),
          [lowerColumn]: formatFiniteNumber(
            estimate.ci.lower,
            TABLE_NUMBER_FORMAT_OPTIONS,
            locale,
          ),
          [upperColumn]: formatFiniteNumber(
            estimate.ci.upper,
            TABLE_NUMBER_FORMAT_OPTIONS,
            locale,
          ),
          [levelColumn]: isReportedIntervalLevel(estimate.ci.level)
            ? formatFinitePercent(
                estimate.ci.level,
                { maximumFractionDigits: 4 },
                locale,
              )
            : "-",
          [weightColumn]: formatFinitePercent(
            estimate.weight,
            WEIGHT_FORMAT_OPTIONS,
            locale,
          ),
        },
      })),
    [
      all,
      estimateColumn,
      lowerColumn,
      upperColumn,
      levelColumn,
      weightColumn,
      locale,
    ],
  );

  if (domainValues.length === 0) {
    return (
      <figure
        className={cn("border-border bg-card rounded-xl border p-4", className)}
      >
        <figcaption className="text-foreground mb-3 text-sm font-semibold">
          {resolvedTitle}
        </figcaption>
        {referenceValue ? (
          <ChartQuantityEvidence value={referenceValue} />
        ) : null}
        <div role="img" aria-label={ariaDescription} />
      </figure>
    );
  }

  const minVal = Math.min(...domainValues);
  const maxVal = Math.max(...domainValues);
  const valRange = maxVal - minVal || 1;
  const valPad = valRange * 0.15;

  function toX(value: number): number {
    return (
      plotLeft +
      plotWidth * ((value - (minVal - valPad)) / (valRange + 2 * valPad))
    );
  }

  const refX = referencePoint === null ? null : toX(referencePoint);
  const maxWeight = Math.max(
    ...plotEstimates.map((estimate) => estimate.weight).filter(isFiniteNumber),
    1,
  );
  const axisTicks = [
    minVal - valPad,
    ...(referencePoint === null ? [] : [referencePoint]),
    maxVal + valPad,
  ];

  return (
    <figure
      className={cn("border-border bg-card rounded-xl border p-4", className)}
    >
      <figcaption className="text-foreground mb-3 text-sm font-semibold">
        {resolvedTitle}
      </figcaption>
      {referenceValue ? (
        <div className="mb-3" data-testid="forest-reference-evidence">
          <ChartQuantityEvidence value={referenceValue} />
        </div>
      ) : null}
      <div className="overflow-x-auto">
        <svg
          width={svgWidth}
          height={svgHeight}
          className="overflow-visible"
          role="img"
          aria-label={ariaDescription}
        >
          <defs>
            {plotted.map((estimate) => {
              const gradientId = `${patternSeed.replace(/:/g, "")}-${estimate.id}-ci`;
              const palette: UncertaintyPalette = estimate.disputed
                ? "disputed"
                : "default";
              const pointColor = resolveUncertaintyPaletteColor(palette);
              return (
                <linearGradient
                  key={gradientId}
                  id={gradientId}
                  x1="0%"
                  x2="100%"
                  y1="0%"
                  y2="0%"
                >
                  <stop offset="0%" stopColor={pointColor} stopOpacity="0" />
                  <stop
                    offset="50%"
                    stopColor={pointColor}
                    stopOpacity="0.28"
                  />
                  <stop offset="100%" stopColor={pointColor} stopOpacity="0" />
                </linearGradient>
              );
            })}
          </defs>
          <UncertaintyPatterns ids={patternIds} />
          {refX === null ? null : (
            <line
              data-testid="forest-reference-line"
              x1={refX}
              y1={padding.top - 8}
              x2={refX}
              y2={svgHeight - padding.bottom}
              stroke={chartTheme.neutral}
              strokeDasharray="4 3"
            />
          )}

          {plotEstimates.map((estimate, index) => {
            const cy = padding.top + index * ROW_HEIGHT + ROW_HEIGHT / 2;
            const pointRadius =
              3 +
              ((isFiniteNumber(estimate.weight) ? estimate.weight : 0) /
                maxWeight) *
                5;
            const palette: UncertaintyPalette = estimate.disputed
              ? "disputed"
              : "default";
            const pointColor = resolveUncertaintyPaletteColor(palette);
            const intervalColor = resolveUncertaintyIntervalColor(palette);
            const gradientId = `${patternSeed.replace(/:/g, "")}-${estimate.id}-ci`;
            const patternKind = resolveIdentifiabilityPattern(
              estimate.identifiability ?? "unknown",
            );
            const ciX = toX(estimate.ci.lower);
            const ciWidth = toX(estimate.ci.upper) - ciX;

            return (
              <g key={estimate.id}>
                <text
                  x={plotLeft - 8}
                  y={cy}
                  textAnchor="end"
                  dominantBaseline="central"
                  fontSize={chartDefaults.tickFontSize}
                  fill={chartTheme.axis}
                >
                  {estimate.label.length > 22
                    ? `${estimate.label.slice(0, 21)}…`
                    : estimate.label}
                </text>
                <rect
                  x={ciX}
                  y={cy - 4}
                  width={ciWidth}
                  height={8}
                  rx={4}
                  fill={`url(#${gradientId})`}
                />
                <rect
                  x={ciX}
                  y={cy - 4}
                  width={ciWidth}
                  height={8}
                  rx={4}
                  fill="none"
                  stroke={intervalColor}
                  strokeWidth={1}
                  opacity={0.6}
                />
                {patternKind !== "none" ? (
                  <rect
                    x={ciX}
                    y={cy - 4}
                    width={ciWidth}
                    height={8}
                    rx={4}
                    fill={resolveUncertaintyPatternFill(
                      patternKind,
                      patternIds,
                    )}
                    fillOpacity={0.7}
                  />
                ) : null}
                <line
                  x1={toX(estimate.ci.lower)}
                  y1={cy - 5}
                  x2={toX(estimate.ci.lower)}
                  y2={cy + 5}
                  stroke={intervalColor}
                  strokeWidth={1.2}
                />
                <line
                  x1={toX(estimate.ci.upper)}
                  y1={cy - 5}
                  x2={toX(estimate.ci.upper)}
                  y2={cy + 5}
                  stroke={intervalColor}
                  strokeWidth={1.2}
                />
                <rect
                  x={toX(estimate.estimate) - pointRadius}
                  y={cy - pointRadius}
                  width={pointRadius * 2}
                  height={pointRadius * 2}
                  fill={pointColor}
                  rx={1.5}
                />
                {isFiniteNumber(estimate.weight) ? (
                  <text
                    x={svgWidth - plotRight + 8}
                    y={cy}
                    dominantBaseline="central"
                    fontSize={chartDefaults.tickFontSize}
                    fill={chartTheme.neutral}
                  >
                    {formatFinitePercent(
                      estimate.weight,
                      WEIGHT_FORMAT_OPTIONS,
                      locale,
                    )}
                  </text>
                ) : null}
              </g>
            );
          })}

          {plotPooled ? (
            <>
              <line
                x1={plotLeft}
                y1={
                  padding.top +
                  plotEstimates.length * ROW_HEIGHT +
                  ROW_HEIGHT * 0.25
                }
                x2={svgWidth - plotRight}
                y2={
                  padding.top +
                  plotEstimates.length * ROW_HEIGHT +
                  ROW_HEIGHT * 0.25
                }
                stroke={chartTheme.grid}
              />
              {(() => {
                const cy =
                  padding.top +
                  (plotEstimates.length + 1) * ROW_HEIGHT +
                  ROW_HEIGHT / 2;
                const diamondHalf = 7;
                const pointColor = resolveUncertaintyPaletteColor(
                  plotPooled.disputed ? "disputed" : "default",
                );
                const px = toX(plotPooled.estimate);
                const lx = toX(plotPooled.ci.lower);
                const rx = toX(plotPooled.ci.upper);
                return (
                  <g>
                    <text
                      x={plotLeft - 8}
                      y={cy}
                      textAnchor="end"
                      dominantBaseline="central"
                      fontSize={chartDefaults.tickFontSize}
                      fontWeight={700}
                      fill={chartTheme.axis}
                    >
                      {plotPooled.label}
                    </text>
                    <polygon
                      points={`${lx},${cy} ${px},${cy - diamondHalf} ${rx},${cy} ${px},${cy + diamondHalf}`}
                      fill={pointColor}
                      opacity={0.85}
                    />
                  </g>
                );
              })()}
            </>
          ) : null}

          <line
            x1={plotLeft}
            y1={svgHeight - padding.bottom}
            x2={svgWidth - plotRight}
            y2={svgHeight - padding.bottom}
            stroke={chartTheme.axis}
          />
          {axisTicks.map((tick) => (
            <text
              key={tick}
              x={toX(tick)}
              y={svgHeight - 2}
              textAnchor="middle"
              fontSize={chartDefaults.tickFontSize}
              fill={chartTheme.axis}
            >
              {formatFiniteNumber(tick, AXIS_TICK_FORMAT_OPTIONS, locale)}
            </text>
          ))}
        </svg>
      </div>
      <ChartDataTable
        caption={resolvedTitle}
        columns={columns}
        rows={tableRows}
      />
    </figure>
  );
}

function hasPlottableEstimate(estimate: EffectEstimate): boolean {
  return (
    isFiniteNumber(estimate.estimate) &&
    isFiniteNumber(estimate.ci.lower) &&
    isFiniteNumber(estimate.ci.upper)
  );
}

function isReportedIntervalLevel(value: unknown): value is number {
  return isFiniteNumber(value) && value > 0 && value < 1;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function formatFiniteNumber(
  value: unknown,
  options: Intl.NumberFormatOptions,
  locale: Locale,
): string {
  return isFiniteNumber(value) ? formatNumber(value, options, locale) : "-";
}

function formatFinitePercent(
  value: unknown,
  options: Intl.NumberFormatOptions,
  locale: Locale,
): string {
  return isFiniteNumber(value) ? formatPercent(value, options, locale) : "-";
}
