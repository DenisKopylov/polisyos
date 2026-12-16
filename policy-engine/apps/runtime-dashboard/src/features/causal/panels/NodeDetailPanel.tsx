import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";
import { Card } from "@polisyos/atlas-ui";
import { GradedErrorBar } from "@/shared/charts";

import type { CausalNodeData, CausalEdgeData } from "../types";
import { NODE_COLORS } from "../types";

type NodeDetailPanelProps = {
  node: CausalNodeData;
  edges: CausalEdgeData[];
  onClose: () => void;
  className?: string;
};

export function NodeDetailPanel({
  node,
  edges,
  onClose,
  className,
}: NodeDetailPanelProps) {
  const { t } = useI18n();
  const incoming = edges.filter((e) => e.target === node.id);
  const outgoing = edges.filter((e) => e.source === node.id);
  const availabilityLabel =
    node.dataAvailable === true
      ? t("causal.nodeDetail.dataAvailable")
      : node.dataAvailable === false
        ? t("causal.nodeDetail.dataUnavailable")
        : t("common.unknown");

  return (
    <Card className={cn("w-80 space-y-4 overflow-y-auto", className)}>
      {/* Header */}
      <div className="flex items-start justify-between gap-2">
        <div>
          <h3 className="text-lg font-semibold">{node.label}</h3>
          <span
            className="inline-flex items-center gap-1 rounded-lg px-2 py-0.5 text-xs font-semibold capitalize"
            style={{
              color: NODE_COLORS[node.kind],
              background: `color-mix(in srgb, ${NODE_COLORS[node.kind]} 12%, transparent)`,
            }}
          >
            {node.kind}
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="text-muted text-lg leading-none hover:text-inherit"
          aria-label={t("common.close")}
        >
          {"\u00D7"}
        </button>
      </div>

      {/* Description */}
      {node.description && (
        <p className="text-muted text-sm">{node.description}</p>
      )}

      {/* Effect estimate */}
      {(node.estimate != null || node.ci) && (
        <div className="space-y-2">
          <p className="text-muted text-xs font-semibold uppercase">
            {t("causal.nodeDetail.effectEstimate")}
          </p>
          {node.estimate != null && (
            <p
              className="font-mono text-lg font-bold"
              data-testid="causal-node-effect-estimate"
            >
              {node.estimate >= 0 ? "+" : ""}
              {node.estimate.toFixed(4)}
            </p>
          )}
          {node.ci && (
            <>
              <p className="text-muted text-xs">
                {t("causal.nodeDetail.confidenceInterval", {
                  level: node.ci.level,
                  lower: node.ci.lower.toFixed(4),
                  upper: node.ci.upper.toFixed(4),
                })}
              </p>
              {node.estimate != null && (
                <GradedErrorBar estimate={node.estimate} bands={[node.ci]} />
              )}
            </>
          )}
        </div>
      )}

      {/* Data availability */}
      <div className="flex items-center gap-2 text-sm">
        <span
          className={cn(
            "size-2 rounded-full",
            node.dataAvailable === true
              ? "bg-[var(--chart-success)]"
              : node.dataAvailable === false
                ? "bg-[var(--chart-warning)]"
                : "bg-[var(--color-text-muted)]",
          )}
        />
        <span>{availabilityLabel}</span>
      </div>

      {/* Evidence count */}
      {node.evidenceCount != null && (
        <p className="text-muted text-sm">
          {t("causal.nodeDetail.evidenceSources", {
            count: node.evidenceCount,
          })}
        </p>
      )}

      {/* Connections */}
      <div>
        <p className="text-muted mb-1 text-xs font-semibold uppercase">
          {t("causal.nodeDetail.connections")}
        </p>
        {incoming.length > 0 && (
          <div className="mb-2">
            <p className="text-muted text-xs">
              {t("causal.nodeDetail.incoming", { count: incoming.length })}
            </p>
            <ul className="mt-0.5 space-y-0.5">
              {incoming.map((e) => (
                <li key={e.id} className="flex items-center gap-1.5 text-sm">
                  <span className="text-muted">{"\u2190"}</span>
                  <span className="font-medium">{e.source}</span>
                  <span className="text-muted text-xs capitalize">
                    ({e.status.label})
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}
        {outgoing.length > 0 && (
          <div>
            <p className="text-muted text-xs">
              {t("causal.nodeDetail.outgoing", { count: outgoing.length })}
            </p>
            <ul className="mt-0.5 space-y-0.5">
              {outgoing.map((e) => (
                <li key={e.id} className="flex items-center gap-1.5 text-sm">
                  <span className="text-muted">{"\u2192"}</span>
                  <span className="font-medium">{e.target}</span>
                  <span className="text-muted text-xs capitalize">
                    ({e.status.label})
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {/* Metadata */}
      {node.meta && Object.keys(node.meta).length > 0 && (
        <div>
          <p className="text-muted mb-1 text-xs font-semibold uppercase">
            {t("causal.nodeDetail.metadata")}
          </p>
          <div className="space-y-0.5">
            {Object.entries(node.meta).map(([k, v]) => (
              <div key={k} className="flex justify-between text-sm">
                <span className="text-muted">{k}</span>
                <span className="font-medium">{v}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </Card>
  );
}
