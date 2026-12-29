import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Badge } from "@polisyos/atlas-ui";

import type { DeltaQuantity } from "./compare-types";

type CausalDeltaStripProps = {
  deltas: DeltaQuantity[];
  activeMetricId?: string | null;
  onSelectMetric?: (metricId: string) => void;
};

export function CausalDeltaStrip({
  activeMetricId,
  deltas,
  onSelectMetric,
}: CausalDeltaStripProps) {
  const { t } = useI18n();
  return (
    <nav
      className="border-line bg-surface/70 rounded-[var(--radius-panel)] border p-2"
      aria-label={t("pages.runs.policyDiff.rankedDeltasLabel")}
    >
      <p className="text-muted px-2 pb-2 text-center text-[11px] font-semibold uppercase">
        {t("pages.runs.policyDiff.causalDeltas")}{" "}
        <Badge kind="neutral" className="px-2 py-1">
          {deltas.length}
        </Badge>
      </p>
      <ol className="max-h-[65vh] space-y-2 overflow-auto p-1 print:max-h-none print:overflow-visible">
        {deltas.map((delta) => {
          const active = activeMetricId === delta.metric_id;
          return (
            <li key={delta.metric_id}>
              <button
                type="button"
                className={[
                  "border-line focus-visible:ring-ring w-full rounded-lg border px-2 py-2 text-left transition-colors focus-visible:ring-2 focus-visible:outline-none",
                  active ? "bg-accent/15" : "hover:bg-muted/30",
                ].join(" ")}
                onClick={() => onSelectMetric?.(delta.metric_id)}
                aria-current={active ? "true" : undefined}
              >
                <p className="text-xs font-semibold [overflow-wrap:anywhere]">
                  {delta.label}
                </p>
                <p className="text-muted mt-1 text-[11px]">
                  {t(
                    `pages.runs.policyDiff.significance.${delta.significance}`,
                  )}
                </p>
              </button>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
