import { useI18n } from "@/shared/i18n/LocaleProvider";

import { hasDistribution } from "../compare-math";
import type { DeltaQuantity } from "../compare-types";

type DistributionDeltaProps = {
  deltas: DeltaQuantity[];
};

export function DistributionDelta({ deltas }: DistributionDeltaProps) {
  const { t } = useI18n();
  const rows = deltas.filter(hasDistribution).slice(0, 6);
  const title = t("pages.runs.policyDiff.distributionTitle");
  const unmeasured = t("pages.runs.policyDiff.notAvailable");
  const quantileLabel = t(
    "pages.runs.policyDiff.correspondingQuantileDifferences",
  );
  return (
    <section
      aria-label={title}
      className="panel space-y-3 rounded-[var(--radius-panel)] p-4"
    >
      <div>
        <p className="eyebrow">{title}</p>
        <h3 className="text-lg font-semibold">
          {t("pages.runs.policyDiff.distributionSubtitle")}
        </h3>
      </div>
      {rows.length === 0 ? (
        <p className="text-muted text-sm">{t("common.unavailable")}</p>
      ) : (
        <div className="space-y-3">
          {rows.map((delta) => {
            const {
              ci_overlap: ciOverlap,
              mean_shift: meanShift,
              median_shift: medianShift,
              quantiles,
            } = delta.delta_distribution ?? {};
            const quantileShifts = Object.entries(quantiles ?? {}).filter(
              ([, shift]) => Number.isFinite(shift),
            );
            return (
              <div key={delta.metric_id} className="space-y-1">
                <div className="flex items-center justify-between gap-3 text-sm">
                  <span className="font-medium">{delta.label}</span>
                  <span className="text-muted text-xs">
                    {ciOverlap === true
                      ? t("pages.runs.policyDiff.ciOverlaps")
                      : ciOverlap === false
                        ? t("pages.runs.policyDiff.ciSeparates")
                        : t("pages.runs.policyDiff.ciUnknown")}
                  </span>
                </div>
                <p className="text-muted text-xs">
                  {t("pages.runs.policyDiff.meanShift")}{" "}
                  {Number.isFinite(meanShift) ? meanShift : unmeasured} ·{" "}
                  {t("pages.runs.policyDiff.medianShift")}{" "}
                  {Number.isFinite(medianShift) ? medianShift : unmeasured}
                </p>
                {quantileShifts.length > 0 ? (
                  <div
                    role="group"
                    aria-label={quantileLabel}
                    className="space-y-1 text-xs"
                  >
                    <p className="font-medium">{quantileLabel}</p>
                    <dl className="text-muted flex flex-wrap gap-3">
                      {quantileShifts.map(([quantile, shift]) => (
                        <div key={quantile} className="flex gap-1">
                          <dt>{quantile}</dt>
                          <dd>{shift}</dd>
                        </div>
                      ))}
                    </dl>
                  </div>
                ) : null}
              </div>
            );
          })}
          <p className="text-muted text-xs">
            {t("pages.runs.policyDiff.pairedDifferenceDistributionUnavailable")}
          </p>
        </div>
      )}
    </section>
  );
}
