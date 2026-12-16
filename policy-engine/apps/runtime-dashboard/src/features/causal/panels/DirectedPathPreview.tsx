import { useMemo, type CSSProperties } from "react";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";
import { Card } from "@polisyos/atlas-ui";

import type { CausalNodeData } from "../types";
import { NODE_COLORS } from "../types";

export type CausalPath = {
  id: string;
  label: string;
  type: "directed_edge" | "two_edge_directed_chain";
  nodeIds: string[];
  edgeIds: string[];
  blocked?: boolean;
};

type DirectedPathPreviewProps = {
  nodes: CausalNodeData[];
  paths: CausalPath[];
  selectedPathId?: string | null;
  onPathSelect?: (pathId: string | null) => void;
  onClose: () => void;
  className?: string;
};

const STRUCTURAL_PATH_COLOR = "var(--chart-primary)";

export function DirectedPathPreview({
  nodes,
  paths,
  selectedPathId,
  onPathSelect,
  onClose,
  className,
}: DirectedPathPreviewProps) {
  const { t } = useI18n();
  const nodeMap = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes]);
  const pathTypeLabels: Record<CausalPath["type"], string> = {
    directed_edge: t("causal.pathAnalysis.directedEdge"),
    two_edge_directed_chain: t("causal.pathAnalysis.twoEdgeDirectedChain"),
  };

  return (
    <Card className={cn("w-80 space-y-4 overflow-y-auto", className)}>
      <div className="flex items-start justify-between gap-2">
        <h3 className="text-lg font-semibold">
          {t("causal.pathAnalysis.title")}
        </h3>
        <button
          type="button"
          onClick={onClose}
          className="text-muted text-lg leading-none hover:text-inherit"
          aria-label={t("common.close")}
        >
          {"\u00D7"}
        </button>
      </div>

      <p className="text-muted text-xs" role="note">
        {t("causal.pathAnalysis.structuralOnly")}
      </p>

      {/* Path list */}
      <div className="space-y-2">
        <p className="text-muted text-xs font-semibold uppercase">
          {t("causal.pathAnalysis.pathCount", { count: paths.length })}
        </p>

        {paths.map((path) => {
          const isSelected = selectedPathId === path.id;

          return (
            <button
              key={path.id}
              type="button"
              className={cn(
                "border-line w-full rounded-xl border p-3 text-start transition-colors",
                isSelected ? "ring-2" : "hover:bg-surface/80",
              )}
              style={
                isSelected
                  ? ({
                      "--tw-ring-color": STRUCTURAL_PATH_COLOR,
                    } as CSSProperties)
                  : undefined
              }
              aria-pressed={isSelected}
              onClick={() => onPathSelect?.(isSelected ? null : path.id)}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span
                    className="inline-block size-2 rounded-full"
                    style={{ background: STRUCTURAL_PATH_COLOR }}
                  />
                  <span className="text-xs font-semibold">
                    {pathTypeLabels[path.type]}
                  </span>
                  {path.blocked && (
                    <span className="text-muted text-xs">
                      {t("causal.pathAnalysis.blocked")}
                    </span>
                  )}
                </div>
              </div>

              {/* Node chain */}
              <div className="mt-1.5 flex flex-wrap items-center gap-1 text-xs">
                {path.nodeIds.map((nid, i) => {
                  const node = nodeMap.get(nid);
                  return (
                    <span key={nid} className="flex items-center gap-1">
                      {i > 0 && <span className="text-muted">{"\u2192"}</span>}
                      <span
                        className="font-medium"
                        style={{
                          color: node ? NODE_COLORS[node.kind] : undefined,
                        }}
                      >
                        {node?.label ?? nid}
                      </span>
                    </span>
                  );
                })}
              </div>
            </button>
          );
        })}
      </div>
    </Card>
  );
}
