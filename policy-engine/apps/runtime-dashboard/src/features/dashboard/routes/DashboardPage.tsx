import type { ReactNode } from "react";
import { useMemo, useState } from "react";
import { useReducedMotion } from "motion/react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { useStore } from "zustand";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import type { AuthorityLocalScope } from "@/app/offline/authorityLocalState";
import { PrefetchLink } from "@/app/routes/PrefetchLink";
import { useSuspenseDataIndexStats } from "@/api/hooks/useDataIndexStats";
import { useSuspenseDataPromotionCandidates } from "@/api/hooks/useDataPromotionCandidates";
import { useLexGraphStats } from "@/api/hooks/useLexGraphStats";
import { useSuspenseHealth } from "@/api/hooks/useHealth";
import {
  getAverageRunDuration,
  selectRunsWithArtifacts,
  groupRunsByStatus,
  useSuspenseRunsSample,
} from "@/features/runs";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { DEFAULT_LEX_OUTPUT_DIR } from "@/shared/lib/constants";
import { readObservedDocsAddedLastRun } from "@/shared/lib/domain/evidence";
import {
  formatDuration,
  formatNumber,
  formatPercent,
} from "@/shared/lib/utils";
import { FeatureAsyncBoundary } from "@/shared/components/FeatureAsyncBoundary";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  MetricsSkeleton,
  PanelSkeleton,
} from "@polisyos/atlas-ui";
import { DataFreshnessBadge, chartTheme } from "@/shared/ui";

import { DashboardToolbar } from "../components/DashboardToolbar";
import { DashboardWidgetGrid } from "../components/DashboardWidgetGrid";
import {
  createDashboardLayoutStore,
  isDefaultDashboardLayout,
  type WidgetId,
} from "../state/useDashboardLayoutStore";

function DashboardMetric({
  label,
  value,
  hint,
  badge,
}: {
  label: string;
  value: string;
  hint: string;
  badge?: ReactNode;
}) {
  return (
    <article className="border-line bg-panel rounded-2xl border p-4">
      <div className="flex items-start justify-between gap-3">
        <span className="text-muted text-xs tracking-wide uppercase">
          {label}
        </span>
        {badge}
      </div>
      <strong className="text-text mt-3 block text-3xl font-semibold">
        {value}
      </strong>
      <p className="text-muted mt-2 text-sm">{hint}</p>
    </article>
  );
}

function DashboardHeroContent() {
  const { t } = useI18n();
  const healthQuery = useSuspenseHealth();
  const runsQuery = useSuspenseRunsSample();
  const lexStatsQuery = useLexGraphStats(DEFAULT_LEX_OUTPUT_DIR);

  const runs = runsQuery.data?.runs ?? [];
  const artifactBearingRunCount = useMemo(
    () => selectRunsWithArtifacts(runs, runs.length).length,
    [runs],
  );
  const avgDurationMs = useMemo(() => getAverageRunDuration(runs), [runs]);
  const durationSampleCount = runs.filter(
    (run) =>
      typeof run.duration_ms === "number" && Number.isFinite(run.duration_ms),
  ).length;
  const runsPage = runsQuery.data?.page;
  const sampleTotal = runsPage?.total;
  const completeSample =
    runsPage != null &&
    runsPage.count === runs.length &&
    runsPage.next_cursor == null &&
    runsPage.total === runsPage.count;
  const partialSample =
    typeof sampleTotal === "number" &&
    Number.isInteger(sampleTotal) &&
    runsPage?.count === runs.length &&
    sampleTotal > runs.length;
  const sampleScope = completeSample
    ? t("pages.dashboard.sampleScopeComplete", {
        count: runs.length,
      })
    : partialSample
      ? t("pages.dashboard.sampleScopePartial", {
          count: runs.length,
          total: sampleTotal,
        })
      : t("pages.dashboard.sampleScopeUnknown", {
          count: runs.length,
        });
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="eyebrow">{t("pages.dashboard.heroEyebrow")}</p>
          <h1>{t("pages.dashboard.title")}</h1>
          <p className="topbar-subtitle">{t("pages.dashboard.heroTitle")}</p>
          <p className="text-muted mt-2 max-w-3xl text-sm">
            {t("pages.dashboard.subtitle")}
          </p>
          <p
            className="text-muted mt-2 max-w-3xl text-sm"
            data-testid="dashboard-sample-scope"
          >
            {sampleScope}
          </p>
        </div>
        <div className="topbar-actions">
          <Badge kind="neutral">
            {t("pages.dashboard.healthStatus", {
              status: healthQuery.data?.status ?? t("common.unknown"),
            })}
          </Badge>
          <DataFreshnessBadge />
          <Badge kind="neutral">
            {lexStatsQuery.data?.db_exists === true
              ? t("pages.dashboard.graphDatabaseReadable")
              : t("pages.dashboard.graphDatabaseNotConfirmed")}
          </Badge>
          <Badge kind="neutral">
            {t("pages.dashboard.graphReadinessUnknown")}
          </Badge>
        </div>
      </div>

      <div className="bg-surface/70 border-line rounded-2xl border p-4">
        <p className="text-muted text-sm">{t("pages.dashboard.heroBody")}</p>
        <div className="mt-4 grid gap-3 md:grid-cols-3">
          <div>
            <span className="text-muted text-xs tracking-wide uppercase">
              {t("pages.dashboard.artifactBearingRuns")}
            </span>
            <strong
              className="mt-2 block text-2xl font-semibold"
              data-testid="dashboard-artifact-bearing-run-count"
            >
              {formatNumber(artifactBearingRunCount)}
            </strong>
          </div>
          <div>
            <span className="text-muted text-xs tracking-wide uppercase">
              {t("pages.dashboard.runsInSample")}
            </span>
            <strong
              className="mt-2 block text-2xl font-semibold"
              data-testid="dashboard-run-sample-count"
            >
              {formatNumber(runs.length)}
            </strong>
          </div>
          <div>
            <span className="text-muted text-xs tracking-wide uppercase">
              {t("pages.dashboard.avgDuration")}
            </span>
            <strong className="mt-2 block text-2xl font-semibold">
              {formatDuration(avgDurationMs)}
            </strong>
            <p className="text-muted mt-1 text-sm">
              {t("pages.dashboard.avgDurationSampleHint", {
                count: durationSampleCount,
              })}
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

function DashboardActionQueueContent() {
  const { t } = useI18n();
  const runsQuery = useSuspenseRunsSample();
  const runs = runsQuery.data?.runs ?? [];
  const decisionQueue = selectRunsWithArtifacts(runs, 4);

  if (decisionQueue.length === 0) {
    return (
      <EmptyState
        title={t("pages.dashboard.queueEmptyTitle")}
        body={t("pages.dashboard.queueEmptyBody")}
        actions={
          <Button to="/compose" variant="ghost">
            {t("pages.dashboard.openComposer")}
          </Button>
        }
      />
    );
  }

  return (
    <div
      className="space-y-3"
      role="group"
      aria-label={t("pages.dashboard.actionQueueTitle")}
    >
      {decisionQueue.map((run) => (
        <PrefetchLink
          key={run.run_id}
          prefetch="intent"
          to={`/runs/${run.run_id}/overview`}
          className="bg-surface/75 hover:border-accent/35 border-line block rounded-2xl border p-4 transition"
        >
          <div className="flex items-start justify-between gap-3">
            <div>
              <p className="font-semibold">{run.run_id}</p>
              <p className="text-muted mt-1 text-sm">
                {t("pages.dashboard.runCardMeta", {
                  duration: formatDuration(run.duration_ms),
                  artifacts: formatNumber(run.root_artifact_count ?? 0),
                })}
              </p>
            </div>
            <Badge kind="neutral">{run.status}</Badge>
          </div>
        </PrefetchLink>
      ))}
    </div>
  );
}

function DashboardMetricsContent() {
  const { t } = useI18n();
  const indexStatsQuery = useSuspenseDataIndexStats();
  const docsAdded = readObservedDocsAddedLastRun(indexStatsQuery.data?.stats);

  return (
    <section className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
      <DashboardMetric
        label={t("pages.dashboard.indexFreshness")}
        value={
          docsAdded === null ? t("common.unknown") : formatNumber(docsAdded)
        }
        hint={t("pages.dashboard.indexFreshnessHint")}
      />
    </section>
  );
}

function DashboardNarrativeContent() {
  const { t } = useI18n();
  const runsQuery = useSuspenseRunsSample();
  const indexStatsQuery = useSuspenseDataIndexStats();
  const promotionCandidatesQuery = useSuspenseDataPromotionCandidates();
  const runs = runsQuery.data?.runs ?? [];
  const artifactBearingRunCount = selectRunsWithArtifacts(
    runs,
    runs.length,
  ).length;
  const docsAdded = readObservedDocsAddedLastRun(indexStatsQuery.data?.stats);
  const docsAddedLabel =
    docsAdded === null ? t("common.unknown") : formatNumber(docsAdded);
  const promotions = promotionCandidatesQuery.data?.candidates?.length ?? 0;

  const items = [
    {
      body: t("pages.dashboard.narrativeQueueBody", {
        count: artifactBearingRunCount,
      }),
      label: t("pages.dashboard.narrativeQueue"),
      value: formatNumber(artifactBearingRunCount),
    },
    {
      body: t("pages.dashboard.narrativeEvidenceBody", {
        docs: docsAddedLabel,
        promotions: formatNumber(promotions),
      }),
      label: t("pages.dashboard.narrativeEvidence"),
      value: `${docsAddedLabel} / ${formatNumber(promotions)}`,
    },
  ];

  return (
    <div className="grid gap-4 lg:grid-cols-2">
      {items.map((item) => (
        <article
          key={item.label}
          className="bg-surface/75 border-line rounded-2xl border p-4"
        >
          <span className="text-muted text-xs tracking-wide uppercase">
            {item.label}
          </span>
          <strong className="mt-2 block text-2xl font-semibold">
            {item.value}
          </strong>
          <p className="text-muted mt-2 text-sm">{item.body}</p>
        </article>
      ))}
    </div>
  );
}

function DashboardStatusChartContent() {
  const { label, locale, t } = useI18n();
  const prefersReducedMotion = useReducedMotion();
  const runsQuery = useSuspenseRunsSample();
  const statusBreakdown = groupRunsByStatus(runsQuery.data?.runs ?? []);

  if (statusBreakdown.length === 0) {
    return (
      <EmptyState
        title={t("pages.dashboard.statusChartEmptyTitle")}
        body={t("pages.dashboard.statusChartEmptyBody")}
      />
    );
  }

  const statusLabel = (value: unknown) => {
    const status = typeof value === "string" ? value : "";
    return label(
      "runStatuses",
      status,
      t(status.trim() ? "common.unknown" : "common.unavailable"),
    );
  };

  return (
    <div className="h-[280px]">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={statusBreakdown}>
          <CartesianGrid stroke={chartTheme.grid} vertical={false} />
          <XAxis
            dataKey="status"
            stroke={chartTheme.axis}
            fontSize={12}
            tickFormatter={statusLabel}
          />
          <YAxis allowDecimals={false} stroke={chartTheme.axis} fontSize={12} />
          <Tooltip
            formatter={(value, _name, item) => {
              const status: unknown = item?.payload?.status;
              const countLabel = t("pages.dashboard.runsTooltipLabel");
              return [
                formatNumber(Number(value), undefined, locale),
                typeof status === "string" && status.trim()
                  ? `${countLabel} (${status})`
                  : countLabel,
              ];
            }}
            labelFormatter={statusLabel}
          />
          <Bar
            dataKey="count"
            fill={chartTheme.primary}
            isAnimationActive={!prefersReducedMotion}
            radius={[10, 10, 0, 0]}
          />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

function DashboardDurationTrendContent() {
  const { t } = useI18n();
  const prefersReducedMotion = useReducedMotion();
  const runsQuery = useSuspenseRunsSample();
  const durationTrend = (runsQuery.data?.runs ?? [])
    .filter(
      (run) =>
        typeof run.duration_ms === "number" && Number.isFinite(run.duration_ms),
    )
    .slice(0, 8)
    .map((run, index) => ({
      name: run.run_id.slice(-4) || `#${index + 1}`,
      durationMs: run.duration_ms ?? 0,
      artifacts: run.root_artifact_count ?? 0,
    }));

  if (durationTrend.length < 2) {
    return (
      <EmptyState
        title={t("pages.dashboard.trendEmptyTitle")}
        body={t("pages.dashboard.trendEmptyBody")}
      />
    );
  }

  return (
    <div className="h-[280px]">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={durationTrend}>
          <CartesianGrid stroke={chartTheme.grid} vertical={false} />
          <XAxis dataKey="name" stroke={chartTheme.axis} fontSize={12} />
          <YAxis
            stroke={chartTheme.axis}
            fontSize={12}
            tickFormatter={(value) => `${Math.round(Number(value) / 1000)}s`}
          />
          <Tooltip
            formatter={(value, name) => [
              name === "durationMs"
                ? formatDuration(Number(value))
                : formatNumber(Number(value)),
              name === "durationMs"
                ? t("pages.dashboard.trendDurationLabel")
                : t("pages.dashboard.trendArtifactsLabel"),
            ]}
          />
          <Line
            type="monotone"
            dataKey="durationMs"
            stroke={chartTheme.alert}
            strokeWidth={3}
            isAnimationActive={!prefersReducedMotion}
            dot={{ r: 4 }}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function DashboardCoverageContent() {
  const { t } = useI18n();
  const indexStatsQuery = useSuspenseDataIndexStats();
  const sourceCoverage = Object.entries(
    indexStatsQuery.data?.stats.source_coverage ?? {},
  )
    .map(([source, count]) => ({ source: source.replace(/_/g, " "), count }))
    .sort((left, right) => right.count - left.count)
    .slice(0, 6);

  if (sourceCoverage.length === 0) {
    return (
      <EmptyState
        title={t("pages.dashboard.coverageEmptyTitle")}
        body={t("pages.dashboard.coverageEmptyBody")}
      />
    );
  }

  return (
    <div className="space-y-3">
      {sourceCoverage.map((item) => (
        <div
          key={item.source}
          className="bg-surface/75 border-line rounded-2xl border p-4"
        >
          <div className="flex items-center justify-between gap-3">
            <strong className="capitalize">{item.source}</strong>
            <span className="text-muted text-sm font-semibold">
              {formatNumber(item.count)}
            </span>
          </div>
        </div>
      ))}
    </div>
  );
}

function DashboardPromotionsContent() {
  const { t } = useI18n();
  const promotionCandidatesQuery = useSuspenseDataPromotionCandidates();
  const promotionCandidates = promotionCandidatesQuery.data?.candidates ?? [];

  if (promotionCandidates.length === 0) {
    return (
      <EmptyState
        title={t("pages.dashboard.promotionsEmptyTitle")}
        body={t("pages.dashboard.promotionsEmptyBody")}
      />
    );
  }

  return (
    <div className="space-y-3">
      {promotionCandidates.slice(0, 4).map((candidate) => (
        <PrefetchLink
          key={candidate.promotion_id}
          prefetch="viewport"
          to={`/evidence?focus=promotion&promotionId=${candidate.promotion_id}`}
          className="bg-surface/75 hover:border-accent/35 border-line block rounded-2xl border p-4 transition"
        >
          <div className="flex items-start justify-between gap-3">
            <div>
              <p className="font-semibold">{candidate.metric_id}</p>
              <p className="text-muted mt-1 text-sm">
                {candidate.connector_id} / {candidate.dataset_id}
              </p>
            </div>
            <Badge kind="warn">{candidate.status ?? t("common.pending")}</Badge>
          </div>
          <p className="text-muted mt-3 text-xs">
            {t("pages.dashboard.promotionMeta", {
              lane: candidate.source_lane,
              confidence: formatPercent(candidate.confidence ?? 0, {
                maximumFractionDigits: 1,
              }),
            })}
          </p>
        </PrefetchLink>
      ))}
    </div>
  );
}

function DashboardContent({ scope }: { scope: AuthorityLocalScope | null }) {
  const { t } = useI18n();
  const [store] = useState(() => createDashboardLayoutStore(scope));
  const { widgets, isEditing } = useStore(store);
  const usesCustomLayout = isEditing || !isDefaultDashboardLayout(widgets);

  const panels: Record<WidgetId, ReactNode> = {
    "action-queue": (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.actionQueueTitle")}</p>
            <h2>{t("pages.dashboard.actionQueueHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.actionQueue"
          title={t("pages.dashboard.queueLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={3} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardActionQueueContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
    "hero-metrics": (
      <FeatureAsyncBoundary
        feature="dashboard.metrics"
        title={t("pages.dashboard.runsLoadError")}
        body={t("common.pageErrorBody")}
        loading={<MetricsSkeleton />}
      >
        <DashboardMetricsContent />
      </FeatureAsyncBoundary>
    ),
    "quick-insights": (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.narrativeTitle")}</p>
            <h2>{t("pages.dashboard.narrativeHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.narrative"
          title={t("pages.dashboard.runsLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={4} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardNarrativeContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
    "status-chart": (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.statusChartTitle")}</p>
            <h2>{t("pages.dashboard.statusChartHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.statusChart"
          title={t("pages.dashboard.runsLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={5} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardStatusChartContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
    "duration-trend": (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.trendTitle")}</p>
            <h2>{t("pages.dashboard.trendHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.durationTrend"
          title={t("pages.dashboard.runsLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={5} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardDurationTrendContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
    "source-coverage": (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.coverageTitle")}</p>
            <h2>{t("pages.dashboard.coverageHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.sourceCoverage"
          title={t("pages.dashboard.coverageLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={4} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardCoverageContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
    promotions: (
      <Card className="space-y-4">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("pages.dashboard.promotionsTitle")}</p>
            <h2>{t("pages.dashboard.promotionsHeading")}</h2>
          </div>
        </div>
        <FeatureAsyncBoundary
          feature="dashboard.promotions"
          title={t("pages.dashboard.promotionsLoadError")}
          body={t("common.pageErrorBody")}
          loading={
            <PanelSkeleton rows={4} className="border-0 bg-transparent p-0" />
          }
        >
          <DashboardPromotionsContent />
        </FeatureAsyncBoundary>
      </Card>
    ),
  };

  return (
    <div className="space-y-5" data-testid="dashboard-page">
      <section
        className={
          usesCustomLayout
            ? undefined
            : "grid gap-5 xl:grid-cols-[minmax(0,1.8fr)_minmax(320px,1fr)]"
        }
      >
        <Card>
          <FeatureAsyncBoundary
            feature="dashboard.hero"
            title={t("pages.dashboard.runsLoadError")}
            body={t("common.pageErrorBody")}
            loading={
              <PanelSkeleton rows={5} className="border-0 bg-transparent p-0" />
            }
          >
            <DashboardHeroContent />
          </FeatureAsyncBoundary>
        </Card>
        {!usesCustomLayout && panels["action-queue"]}
      </section>
      {scope && <DashboardToolbar store={store} />}
      {usesCustomLayout ? (
        <DashboardWidgetGrid panels={panels} store={store} />
      ) : (
        <>
          {panels["hero-metrics"]}
          {panels["quick-insights"]}
          <section className="grid gap-5 xl:grid-cols-2">
            {panels["status-chart"]}
            {panels["duration-trend"]}
          </section>
          <section className="grid gap-5 xl:grid-cols-[minmax(0,1.1fr)_minmax(320px,0.9fr)]">
            {panels["source-coverage"]}
            {panels.promotions}
          </section>
        </>
      )}
    </div>
  );
}

export default function DashboardPage() {
  const authz = useMaybeAuthz();
  const { tenant_id: tenantId, user_id: userId } = authz?.user ?? {};
  const scope =
    authz?.decision.kind === "verified" &&
    authz.decision.isWorkspaceAllowed("commandCenter") &&
    authz.user?.principal_type === "user" &&
    tenantId &&
    userId
      ? { tenantId, userId }
      : null;

  return (
    <DashboardContent
      key={scope ? JSON.stringify([scope.tenantId, scope.userId]) : undefined}
      scope={scope}
    />
  );
}
