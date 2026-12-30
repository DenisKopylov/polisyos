import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Link } from "react-router-dom";

import type { DistributionalHistogramPreview as HistogramPreview } from "@/api/validators";
import { buildArtifactHref } from "@/features/artifacts/domain/searchParams";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import type { EvidenceArtifactRef } from "@/shared/lib/domain/evidence";
import { chartTheme } from "@/shared/ui";

import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

const X_AXIS_LABEL_ANGLE_DEGREES = -20;

type DistributionalHistogramPreviewProps = {
  distributionalHistogram: HistogramPreview;
};

export default function DistributionalHistogramPreview({
  distributionalHistogram,
}: DistributionalHistogramPreviewProps) {
  const { locale, t } = useI18n();

  if (distributionalHistogram.measurement_status !== "measured") {
    const statusKey =
      distributionalHistogram.measurement_status === "not_measured"
        ? "notMeasured"
        : "invalidSource";

    return (
      <section
        className="border-line bg-canvas/40 rounded-xl border border-dashed p-4"
        data-testid="distributional-histogram-status"
        data-measurement-status={distributionalHistogram.measurement_status}
      >
        <h3 className="mb-1 text-lg font-semibold">
          {t(`pages.artifacts.distributionalHistogram.${statusKey}`)}
        </h3>
        <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
        <p className="text-muted text-sm">
          {t("pages.artifacts.distributionalHistogram.reason")}:{" "}
          {t(
            `pages.artifacts.distributionalHistogram.reasonCodes.${distributionalHistogram.reason_code}`,
          )}
        </p>
      </section>
    );
  }

  const valueFormatter = new Intl.NumberFormat(locale, {
    maximumFractionDigits: 6,
  });
  const probabilityFormatter = new Intl.NumberFormat(locale, {
    maximumFractionDigits: 2,
    style: "percent",
  });
  const sampleSizeFormatter = new Intl.NumberFormat(locale);
  const chartData = distributionalHistogram.bins.map((bin, index) => ({
    interval: `${valueFormatter.format(bin.lower_edge)}–${valueFormatter.format(bin.upper_edge)}`,
    lowerEdge: String(bin.lower_edge),
    upperEdge: String(bin.upper_edge),
    probability: bin.probability,
    rowKey: `${index}:${bin.lower_edge}:${bin.upper_edge}`,
  }));
  const unitParts = [distributionalHistogram.unit.currency];
  if (distributionalHistogram.unit.nominal_year !== null) {
    unitParts.push(
      t("pages.artifacts.distributionalHistogram.nominalYear", {
        year: distributionalHistogram.unit.nominal_year,
      }),
    );
  }
  if (distributionalHistogram.unit.price_base !== null) {
    unitParts.push(
      t("pages.artifacts.distributionalHistogram.priceBase", {
        value: distributionalHistogram.unit.price_base,
      }),
    );
  }
  const sourceRef: EvidenceArtifactRef =
    distributionalHistogram.source_snapshot_ref;
  const sourceHref = buildArtifactHref(sourceRef.artifact_id, {
    artifactRef: sourceRef,
  });

  return (
    <section
      className="border-line bg-panel space-y-3 rounded-xl border p-4"
      data-testid="distributional-histogram"
      data-measurement-status="measured"
    >
      <div>
        <h3 className="text-lg font-semibold">
          {t("pages.artifacts.distributionalHistogram.title")}
        </h3>
        <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
        <p className="text-muted mt-1 text-xs">
          {t("pages.artifacts.distributionalHistogram.measuredStatus")}
        </p>
        <p className="text-muted mt-1 text-sm">
          {t("pages.artifacts.distributionalHistogram.descriptiveOnly")}
        </p>
      </div>

      <dl className="grid gap-2 text-sm md:grid-cols-2 xl:grid-cols-3">
        <div>
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.role")}
          </dt>
          <dd>
            {t(
              `pages.artifacts.distributionalHistogram.roles.${distributionalHistogram.role}`,
            )}
          </dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.slot")}
          </dt>
          <dd className="font-mono">{distributionalHistogram.slot_id}</dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.unit")}
          </dt>
          <dd>
            {unitParts.join(" · ")} · {distributionalHistogram.unit_id}
          </dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.sampleSize")}
          </dt>
          <dd>
            {sampleSizeFormatter.format(distributionalHistogram.sample_size)}
          </dd>
        </div>
        <div>
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.weightingMode")}
          </dt>
          <dd className="font-mono">
            {distributionalHistogram.weighting_mode}
          </dd>
        </div>
        <div className="xl:col-span-3">
          <dt className="text-muted">
            {t("pages.artifacts.distributionalHistogram.source")}
          </dt>
          <dd className="font-mono text-xs break-all">
            <Link
              to={sourceHref}
              className="text-link underline"
              aria-label={`${sourceRef.kind}: ${sourceRef.artifact_id}`}
            >
              {sourceRef.kind} · {sourceRef.artifact_id}
            </Link>
            <span> · {sourceRef.manifest_profile_sha256}</span>
          </dd>
        </div>
      </dl>

      <p className="text-muted text-xs">
        {t("pages.artifacts.distributionalHistogram.weightingNotice")}
      </p>
      <p className="text-muted text-xs">
        {t("pages.artifacts.distributionalHistogram.pairedNotice")}
      </p>
      <p className="text-muted text-xs">
        {t("pages.artifacts.distributionalHistogram.xAxis", {
          unit: unitParts.join(" · "),
        })}{" "}
        · {t("pages.artifacts.distributionalHistogram.yAxis")}
      </p>

      <div
        className="bg-canvas/20 border-line h-80 rounded-xl border p-2"
        role="img"
        aria-label={t("pages.artifacts.distributionalHistogram.chartLabel", {
          role: t(
            `pages.artifacts.distributionalHistogram.roles.${distributionalHistogram.role}`,
          ),
          unit: unitParts.join(" · "),
        })}
      >
        <ResponsiveContainer width="100%" height="100%">
          <BarChart
            data={chartData}
            margin={{ top: 12, right: 16, left: 8, bottom: 22 }}
          >
            <CartesianGrid strokeDasharray="3 3" stroke={chartTheme.grid} />
            <XAxis
              dataKey="interval"
              interval="preserveStartEnd"
              tick={{ fontSize: 11 }}
              angle={X_AXIS_LABEL_ANGLE_DEGREES}
              textAnchor="end"
            />
            <YAxis
              domain={[0, 1]}
              tick={{ fontSize: 11 }}
              tickFormatter={(value: number) =>
                probabilityFormatter.format(value)
              }
            />
            <Tooltip
              formatter={(value) => probabilityFormatter.format(Number(value))}
            />
            <Bar
              dataKey="probability"
              name={t("pages.artifacts.distributionalHistogram.probability")}
              fill={chartTheme.primary}
              isAnimationActive={false}
            />
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div className="overflow-x-auto">
        <table
          className="w-full text-left text-sm"
          data-testid="histogram-bins"
        >
          <thead>
            <tr className="border-line border-b">
              <th className="p-2">
                {t("pages.artifacts.distributionalHistogram.binRange")}
              </th>
              <th className="p-2">
                {t("pages.artifacts.distributionalHistogram.probability")}
              </th>
            </tr>
          </thead>
          <tbody>
            {chartData.map((bin) => (
              <tr className="border-line border-b" key={bin.rowKey}>
                <td className="p-2 font-mono">
                  {bin.lowerEdge}–{bin.upperEdge}
                </td>
                <td className="p-2 font-mono">
                  {probabilityFormatter.format(bin.probability)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
