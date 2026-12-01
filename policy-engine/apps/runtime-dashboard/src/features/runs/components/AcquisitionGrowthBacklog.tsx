import { useMemo, useState } from "react";
import type { ProjectionFreshness } from "@polisyos/runtime-api-client";

import {
  presentAcquisitionBacklog,
  type AcquisitionBacklogRow,
  type AcquisitionBacklogOrder,
} from "@/features/runs/domain/acquisitionRoutePresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Badge, Card } from "@polisyos/atlas-ui";

export function AcquisitionGrowthBacklog({
  backlog,
  freshness,
  legacyFallbackReason = null,
  payloadAsOf,
}: {
  backlog: readonly AcquisitionBacklogRow[];
  freshness?: ProjectionFreshness | null;
  legacyFallbackReason?: "unmatched_batch_database" | null;
  payloadAsOf?: string | null;
}) {
  const { t } = useI18n();
  const [order, setOrder] = useState<AcquisitionBacklogOrder>("server_rank");
  const visible = useMemo(
    () => presentAcquisitionBacklog(backlog, order),
    [backlog, order],
  );
  const displayScore = (score: number) => (score === 0 ? "0.0" : String(score));

  return (
    <Card
      className="space-y-4 p-4"
      data-acquisition-raw={JSON.stringify(backlog)}
      data-local-order-override={String(visible.localOrderOverride)}
      data-ranking-score-spread={visible.scoreSpread}
      data-source-version={
        legacyFallbackReason ? "legacy_v1_descriptive_only" : "typed_v2"
      }
      data-testid="acquisition-growth-backlog"
    >
      <header className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-lg font-semibold">
            {t("pages.cycleBoard.acquisition.backlog.title")}
          </h2>
          <Badge kind="outline">
            {t("pages.cycleBoard.acquisition.backlog.authorityBoundary")}
          </Badge>
        </div>
        <p
          className="text-sm font-semibold"
          data-testid="acquisition-backlog-score-count"
        >
          {t("pages.cycleBoard.acquisition.summary.backlogRows")}:{" "}
          {visible.totalCount}
        </p>
        <p data-testid="acquisition-backlog-score-coverage">
          {t("pages.cycleBoard.acquisition.backlog.scoreCoverage", {
            scored: visible.scoredCount,
            total: visible.totalCount,
            unavailable: visible.unavailableCount,
          })}
        </p>
        {legacyFallbackReason ? (
          <p
            className="border-border bg-muted/40 rounded-md border p-3 text-sm"
            data-testid="acquisition-backlog-legacy-source"
            role="status"
          >
            {t("pages.cycleBoard.acquisition.backlog.legacySourceNotice")}
          </p>
        ) : null}
        {visible.scoredCount > 0 ? (
          <p className="text-sm font-semibold">
            {t("pages.cycleBoard.acquisition.backlog.zeroScoreBasis", {
              confidenceCount: visible.zeroConfidenceCount,
              scoreCount: visible.zeroScoreCount,
              total: visible.scoredCount,
            })}
          </p>
        ) : null}
        {visible.tiedScoreGroupCount > 0 ? (
          <p data-testid="acquisition-backlog-tied-score-groups">
            {t("pages.cycleBoard.acquisition.backlog.tiedScoreGroups", {
              tiedGroupCount: visible.tiedScoreGroupCount,
            })}
          </p>
        ) : null}
        {visible.scoreSpread === "single" || visible.scoreSpread === "tied" ? (
          <p className="text-muted-foreground text-sm">
            {t("pages.cycleBoard.acquisition.backlog.noGradient")}
          </p>
        ) : null}
        {visible.totalCount === 0 ? (
          <p data-testid="acquisition-backlog-empty">
            {t("pages.cycleBoard.acquisition.backlog.emptyQueue")}
          </p>
        ) : null}
        <p className="text-muted-foreground text-sm">
          {t("pages.cycleBoard.acquisition.backlog.demandSplit", {
            demandOne: visible.demandOneCount,
            demandTwo: visible.demandTwoCount,
          })}
        </p>
        <dl className="grid gap-2 text-sm md:grid-cols-3">
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.backlog.voiOwnerFit")}
            </dt>
            <dd className="font-mono">
              {backlog[0]?.voi_owner_fit ?? "not_established"}
            </dd>
          </div>
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.backlog.voiOwnerIntegration")}
            </dt>
            <dd className="font-mono">
              {backlog[0]?.voi_owner_integration ?? "not_established"}
            </dd>
          </div>
          <div>
            <dt className="font-semibold">
              {t("pages.cycleBoard.acquisition.backlog.voiOwnerRef")}
            </dt>
            <dd className="font-mono break-all">
              {backlog[0]?.voi_owner_ref ?? "not_established"}
            </dd>
          </div>
        </dl>
      </header>

      <div data-testid="acquisition-backlog-time-semantics">
        <TimeSemanticsLabel freshness={freshness} payloadAsOf={payloadAsOf} />
      </div>

      <label className="flex flex-wrap items-center gap-2 text-sm font-semibold">
        {t("pages.cycleBoard.acquisition.backlog.orderLabel")}
        <select
          className="border-border bg-background rounded-md border px-2 py-1"
          onChange={(event) =>
            setOrder(event.currentTarget.value as AcquisitionBacklogOrder)
          }
          value={order}
        >
          <option value="server_rank">
            {t("pages.cycleBoard.acquisition.backlog.orderServer")}
          </option>
          <option value="route_demand">
            {t("pages.cycleBoard.acquisition.backlog.orderDemand")}
          </option>
          <option value="variable_id">
            {t("pages.cycleBoard.acquisition.backlog.orderVariable")}
          </option>
        </select>
      </label>
      {visible.localOrderOverride ? (
        <Badge kind="warn">
          {t("pages.cycleBoard.acquisition.backlog.localOverride")}
        </Badge>
      ) : null}

      <ol className="space-y-2">
        {visible.rows.map((row) => (
          <li
            className="border-border grid gap-2 rounded-lg border p-3 text-sm md:grid-cols-5"
            data-acquisition-backlog-row=""
            data-acquisition-raw={JSON.stringify(row)}
            data-variable-id={row.variable_id}
            key={row.variable_id}
          >
            <div>
              <span className="text-muted-foreground block text-xs">
                {t("pages.cycleBoard.acquisition.backlog.serverRank")}
              </span>
              <span>{row.serverRank}</span>
            </div>
            <div className="md:col-span-2">
              <span className="text-muted-foreground block text-xs">
                {t("pages.cycleBoard.acquisition.backlog.variable")}
              </span>
              <span className="font-mono">{row.variable_id}</span>
            </div>
            <div>
              <span className="text-muted-foreground block text-xs">
                {t("pages.cycleBoard.acquisition.backlog.score")}
              </span>
              <span className="block">
                {row.score_status === "established"
                  ? displayScore(row.ranking_score)
                  : t(
                      "pages.cycleBoard.acquisition.backlog.scoreNotEstablished",
                    )}
              </span>
              <span className="text-muted-foreground block text-xs">
                {t("pages.cycleBoard.acquisition.backlog.bindingConfidence")}:{" "}
                {row.score_status === "established"
                  ? displayScore(row.binding_confidence)
                  : t(
                      "pages.cycleBoard.acquisition.backlog.scoreNotEstablished",
                    )}
              </span>
              <Badge
                kind={row.score_status === "established" ? "outline" : "warn"}
              >
                {t(
                  "pages.cycleBoard.acquisition.backlog.scoreStatus." +
                    row.score_status,
                )}
              </Badge>
              {row.score_unavailable_reason === "no_binding" ? (
                <span className="text-muted-foreground block text-xs">
                  {t("pages.cycleBoard.acquisition.backlog.noBinding")}
                </span>
              ) : null}
              {row.score_unavailable_reason ===
              "legacy_v1_unmatched_batch_database" ? (
                <span className="text-muted-foreground block text-xs">
                  {t(
                    "pages.cycleBoard.acquisition.backlog.legacyScoreUnestablished",
                  )}
                </span>
              ) : null}
            </div>
            <div>
              <span className="text-muted-foreground block text-xs">
                {t("pages.cycleBoard.acquisition.backlog.demand")}
              </span>
              <span>{row.route_demand.toFixed(1)}</span>
            </div>
            <div className="md:col-span-5">
              <Badge kind="outline">{row.gap_class}</Badge>
              <span className="ml-2 font-mono text-xs">
                {row.classification_basis}
              </span>
              {row.sourceVersion === "typed_v2" ? (
                <>
                  <span className="ml-2 font-mono text-xs">
                    {t("pages.cycleBoard.acquisition.backlog.bindingCount")}:{" "}
                    {row.binding_count}
                  </span>
                  <Badge className="ml-2" kind="outline">
                    {row.gap_kind}
                  </Badge>
                </>
              ) : null}
            </div>
          </li>
        ))}
      </ol>
    </Card>
  );
}
