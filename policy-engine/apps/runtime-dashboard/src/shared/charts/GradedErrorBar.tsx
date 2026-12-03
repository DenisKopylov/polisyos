import { useId, useMemo } from "react";

import { cn } from "@/shared/lib/utils";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/i18n/formatters/number";

import {
  buildUncertaintyPatternIds,
  resolveUncertaintyPatternFill,
  UncertaintyPatterns,
} from "./patterns";
import { chartDefaults, chartTheme } from "./theme";
import {
  resolveIdentifiabilityPattern,
  resolveUncertaintyBandOpacity,
  resolveUncertaintyIntervalColor,
  resolveUncertaintyPaletteColor,
  type UncertaintyPalette,
} from "./uncertainty-tokens";
import type { IdentifiabilityState } from "./types";

type CIBand = { lower: number; upper: number; level: number };

type GradedErrorBarProps = {
  estimate: number;
  bands: CIBand[];
  label?: string;
  unit?: string;
  boundFormat?: Intl.NumberFormatOptions;
  height?: number;
  disputed?: boolean;
  identifiability?: IdentifiabilityState;
  className?: string;
};

const BAR_HEIGHT = 16;
const PADDING = { left: 8, right: 8 };
const DEFAULT_BOUND_FORMAT: Intl.NumberFormatOptions = {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
};

export function GradedErrorBar({
  estimate,
  bands,
  label,
  unit = "",
  boundFormat = DEFAULT_BOUND_FORMAT,
  height = 80,
  disputed = false,
  identifiability = "unknown",
  className,
}: GradedErrorBarProps) {
  const { locale, t } = useI18n();
  const normalizedUnit = unit.trim();
  const unitSuffix = normalizedUnit ? ` ${normalizedUnit}` : "";
  const sorted = useMemo(
    () => [...bands].sort((left, right) => right.level - left.level),
    [bands],
  );
  const palette: UncertaintyPalette = disputed ? "disputed" : "default";
  const pointColor = resolveUncertaintyPaletteColor(palette);
  const intervalColor = resolveUncertaintyIntervalColor(palette);
  const patternKind = resolveIdentifiabilityPattern(identifiability);
  const patternSeed = useId();
  const patternIds = useMemo(
    () => buildUncertaintyPatternIds(patternSeed.replace(/:/g, "")),
    [patternSeed],
  );

  const allValues = [
    estimate,
    ...sorted.flatMap((band) => [band.lower, band.upper]),
  ];
  const minVal = Math.min(...allValues);
  const maxVal = Math.max(...allValues);
  const range = maxVal - minVal || 1;
  const pad = range * 0.15;

  const svgWidth = 320;
  const plotW = svgWidth - PADDING.left - PADDING.right;

  function toX(value: number): number {
    return (
      PADDING.left + plotW * ((value - (minVal - pad)) / (range + 2 * pad))
    );
  }

  const centerY = height / 2;
  const formattedEstimate = formatNumber(
    estimate,
    { minimumFractionDigits: 3, maximumFractionDigits: 3 },
    locale,
  );
  const formatBound = (bound: number) =>
    formatNumber(bound, boundFormat, locale);
  const primaryBand = sorted[0];
  const title = label ?? t("shared.charts.uncertaintyBand.label");
  const titleWithUnit = normalizedUnit ? `${title} (${normalizedUnit})` : title;
  const ariaDescription = primaryBand
    ? t("shared.charts.uncertaintyBand.scalarDescription", {
        label: titleWithUnit,
        value: formattedEstimate,
        type: t("shared.charts.uncertaintyBand.semantics.confidence_interval"),
        level: formatNumber(
          primaryBand.level * 100,
          { maximumFractionDigits: 1 },
          locale,
        ),
        lower: formatBound(primaryBand.lower),
        upper: formatBound(primaryBand.upper),
        unit: "",
      })
    : label
      ? `${label}: ${formattedEstimate}${unitSuffix}`
      : `${formattedEstimate}${unitSuffix}`;

  return (
    <div
      className={cn("inline-block max-w-full", className)}
      role="img"
      aria-label={ariaDescription}
    >
      {label ? (
        <p className="text-foreground mb-1 text-sm font-semibold">{label}</p>
      ) : null}
      <svg width="100%" height={height} viewBox={`0 0 ${svgWidth} ${height}`}>
        <UncertaintyPatterns ids={patternIds} />
        <line
          x1={PADDING.left}
          y1={centerY}
          x2={svgWidth - PADDING.right}
          y2={centerY}
          stroke={chartTheme.neutral}
          strokeWidth={1}
          opacity={0.45}
        />

        {sorted.map((band) => {
          const bandHeight = BAR_HEIGHT * (1 + (band.level - 0.5));
          const x = toX(band.lower);
          const width = toX(band.upper) - x;
          const y = centerY - bandHeight / 2;

          return (
            <g key={band.level}>
              <rect
                x={x}
                y={y}
                width={width}
                height={bandHeight}
                rx={bandHeight / 2}
                fill={intervalColor}
                fillOpacity={resolveUncertaintyBandOpacity(band.level)}
              />
              {patternKind !== "none" ? (
                <rect
                  x={x}
                  y={y}
                  width={width}
                  height={bandHeight}
                  rx={bandHeight / 2}
                  fill={resolveUncertaintyPatternFill(patternKind, patternIds)}
                  fillOpacity={0.7}
                />
              ) : null}
            </g>
          );
        })}

        <circle
          cx={toX(estimate)}
          cy={centerY}
          r={5}
          fill={pointColor}
          stroke="var(--paper)"
          strokeWidth={2}
        />

        <text
          x={toX(estimate)}
          y={centerY - BAR_HEIGHT - 6}
          textAnchor="middle"
          fontSize={chartDefaults.labelFontSize}
          fontWeight={700}
          fill={pointColor}
        >
          {formattedEstimate}
        </text>
      </svg>
      {normalizedUnit ? (
        <p className="text-muted-foreground m-0 text-xs break-words">
          {normalizedUnit}
        </p>
      ) : null}
      {sorted.length ? (
        <dl className="text-muted-foreground m-0 flex flex-wrap gap-x-4 gap-y-1 text-xs">
          {sorted.map((band) => (
            <div
              key={band.level}
              className="flex flex-wrap items-baseline gap-x-2"
            >
              <dt className="font-semibold">
                {t("shared.charts.common.confidenceIntervalShort", {
                  confidence: formatNumber(
                    band.level * 100,
                    { maximumFractionDigits: 1 },
                    locale,
                  ),
                })}
              </dt>
              <dd className="m-0 flex flex-wrap gap-x-1 font-mono">
                <span>{formatBound(band.lower)}</span>
                <span aria-hidden="true">–</span>
                <span>{formatBound(band.upper)}</span>
              </dd>
            </div>
          ))}
        </dl>
      ) : null}
    </div>
  );
}
