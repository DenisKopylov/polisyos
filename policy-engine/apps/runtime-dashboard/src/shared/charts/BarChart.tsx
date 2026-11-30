import { useMemo } from "react";
import {
  Bar,
  BarChart as RechartsBarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { cn } from "@/shared/lib/utils";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/i18n/formatters/number";
import { chartTheme, categoricalPalette, chartDefaults } from "./theme";
import { ChartPatternDefs, ChartDataTable } from "./accessibility";
import type { DataPoint } from "./types";

type BarChartProps = {
  data: DataPoint[];
  title?: string;
  layout?: "vertical" | "horizontal";
  colorByValue?: boolean;
  positiveColor?: string;
  negativeColor?: string;
  height?: number;
  className?: string;
};

export function BarChart({
  data,
  title,
  layout = "vertical",
  colorByValue = false,
  positiveColor = chartTheme.success,
  negativeColor = chartTheme.alert,
  height = 320,
  className,
}: BarChartProps) {
  const { locale, t } = useI18n();
  const chartTitle = title ?? t("shared.charts.common.barChartTitle");
  const valueColumn = t("shared.ui.explainabilityCard.columns.value");
  const chartData = useMemo(
    () => data.filter((item) => Number.isFinite(item.value)),
    [data],
  );
  const maximum = useMemo(
    () =>
      chartData.reduce<DataPoint | null>(
        (current, item) =>
          current === null || item.value > current.value ? item : current,
        null,
      ),
    [chartData],
  );
  const formattedMaximum = maximum
    ? formatNumber(
        maximum.value,
        { minimumFractionDigits: 3, maximumFractionDigits: 3 },
        locale,
      )
    : "";
  const ariaDescription = maximum
    ? t("shared.charts.common.barDescription", {
        title: chartTitle,
        count: chartData.length,
        name: maximum.label,
        value: formattedMaximum,
      })
    : t("shared.charts.common.noDataAvailable");

  const tableRows = useMemo(
    () =>
      data.map((d) => ({
        label: d.label,
        values: {
          [valueColumn]: Number.isFinite(d.value)
            ? formatNumber(
                d.value,
                { minimumFractionDigits: 3, maximumFractionDigits: 3 },
                locale,
              )
            : "",
        },
      })),
    [data, locale, valueColumn],
  );

  const isHorizontal = layout === "horizontal";

  return (
    <figure
      className={cn("border-border bg-card rounded-xl border p-4", className)}
    >
      {title && (
        <figcaption className="text-foreground mb-3 text-sm font-semibold">
          {title}
        </figcaption>
      )}
      <div role="img" aria-label={ariaDescription}>
        <ResponsiveContainer width="100%" height={height}>
          <RechartsBarChart
            data={chartData}
            layout={isHorizontal ? "vertical" : "horizontal"}
            margin={chartDefaults.margin}
          >
            <defs>
              <ChartPatternDefs />
            </defs>
            <CartesianGrid strokeDasharray="3 3" stroke={chartTheme.grid} />
            {isHorizontal ? (
              <>
                <XAxis
                  type="number"
                  tick={{ fontSize: chartDefaults.tickFontSize }}
                  stroke={chartTheme.axis}
                />
                <YAxis
                  type="category"
                  dataKey="label"
                  tick={{ fontSize: chartDefaults.tickFontSize }}
                  stroke={chartTheme.axis}
                  width={120}
                />
              </>
            ) : (
              <>
                <XAxis
                  dataKey="label"
                  tick={{ fontSize: chartDefaults.tickFontSize }}
                  stroke={chartTheme.axis}
                />
                <YAxis
                  tick={{ fontSize: chartDefaults.tickFontSize }}
                  stroke={chartTheme.axis}
                />
              </>
            )}
            <Tooltip
              contentStyle={{
                borderRadius: 12,
                border: `1px solid var(--line)`,
                background: "var(--panel)",
                fontSize: chartDefaults.fontSize,
              }}
            />
            <Bar
              dataKey="value"
              radius={[4, 4, 0, 0]}
              maxBarSize={48}
              name={valueColumn}
            >
              {chartData.map((d, i) => (
                <Cell
                  key={d.label}
                  fill={
                    colorByValue
                      ? d.value >= 0
                        ? positiveColor
                        : negativeColor
                      : categoricalPalette[i % categoricalPalette.length]
                  }
                />
              ))}
            </Bar>
          </RechartsBarChart>
        </ResponsiveContainer>
      </div>
      <ChartDataTable
        caption={chartTitle}
        columns={[valueColumn]}
        rows={tableRows}
      />
    </figure>
  );
}
