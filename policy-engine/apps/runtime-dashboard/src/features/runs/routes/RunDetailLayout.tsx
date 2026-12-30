import { useEffect, useMemo } from "react";
import { Outlet, useLocation, useNavigate, useParams } from "react-router-dom";

import { useAuthzDecision } from "@/app/authz/AuthzProvider";
import { getRunReviewTabPermission } from "@/app/authz/permissions";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useTelemetryReadyMark } from "@/app/providers/TelemetryProvider";
import { PrefetchButton } from "@/app/routes/PrefetchButton";
import { PrefetchNavLink } from "@/app/routes/PrefetchNavLink";
import {
  getRunPanelSurfaceBySelectionSlug,
  isSurfaceSelectionAvailable,
} from "@/app/surfaces/surfaceRegistry";
import { WORKSPACES } from "@/app/workspaces";
import { buildArtifactHref } from "@/features/artifacts";
import {
  RunInspectorProvider,
  useRunInspector,
} from "@/features/runs/context/RunInspectorContext";
import { AmbientTelemetryHud } from "@/features/runs/components/AmbientTelemetryHud";
import {
  EpochStalenessView,
  epochSemanticsFromProjection,
} from "@/features/runs/components/EpochStalenessView";
import { OperatorCraftPanel } from "@/features/runs/components/OperatorCraftPanel";
import { PolicyRevisionEditor } from "@/features/runs/components/PolicyRevisionEditor";
import { PublicSectorReadinessPanel } from "@/features/runs/components/PublicSectorReadinessPanel";
import { PublicationReadinessPanel } from "@/features/runs/components/PublicationReadinessPanel";
import { RunBreadcrumbs } from "@/features/runs/components/RunBreadcrumbs";
import { getVisibleRunInspectorTabs } from "@/features/runs/domain/tabs";
import { MetricCard } from "@/features/runs/components/MetricCard";
import { ScientificDepthPanel } from "@/features/runs/components/ScientificDepthPanel";
import { useEpochStaleness } from "@/features/runs/api/useEpochStaleness";
import { buildPublicDecisionPacket } from "@/features/runs/domain/publicationPacket";
import { metricIdentifiability } from "@/shared/lib/domain/decision";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import {
  getConfidenceBands,
  getReportedInterval,
} from "@/shared/lib/domain/simulation";
import { LEGACY_RUN_DETAIL_TAB_MAP } from "@/features/runs/routes/useRunDetailSummary";
import { buildEvidenceHref } from "@/features/evidence";
import {
  buildRunDeckHref,
  buildRunReportHref,
  parseRunDetailLegacySearchParams,
} from "@/features/runs/domain/searchParams";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { GovernanceBlockerStatus } from "@/features/runs/components/GovernanceBlockerStatus";
import { governanceBlockerStatusMessage } from "@/features/runs/domain/governanceStatusPresentation";
import {
  cn,
  formatDate,
  formatDuration,
  formatNumber,
  formatPercent,
} from "@/shared/lib/utils";
import {
  PageErrorBoundary,
  PanelErrorBoundary,
} from "@/shared/components/ErrorBoundary";
import { Badge, Button, Card, DetailLayout } from "@polisyos/atlas-ui";
import {
  ApiErrorAlert,
  OperatorDiagnosticPanel,
  ProvenanceStrip,
} from "@/shared/ui";
import {
  AuthoredText,
  AuthorshipTimeline,
  useAuthorship,
} from "@/shared/ui/authored-text";
import { Quantity, untracedDecisionQuantity } from "@/shared/ui/quantity";
import {
  EpochSemanticsProvider,
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { DecisionGradeBadge } from "@/shared/ui/compounds/DecisionGradeBadge";
import { presentDecisionGradeLabel } from "@/shared/ui/compounds/decisionGradePresentation";
import { UncertaintyBand } from "@/shared/charts";
import type { ProvenanceItem } from "@/shared/brand/provenance-adapter";
import type { QuantityValueOutput } from "@polisyos/runtime-api-client";

function humanizeScreenToken(value: string) {
  return value
    .replace(/[_-]+/g, " ")
    .trim()
    .replace(/\b\w/g, (match) => match.toUpperCase());
}

function formatScreenPercent(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value)
    ? `${Math.round(value * 100)}%`
    : "Unknown";
}

function runDetailProvenance(
  summary: ReturnType<typeof useRunInspector>,
  t: ReturnType<typeof useI18n>["t"],
): ProvenanceItem[] {
  const items: ProvenanceItem[] = [
    {
      id: "intervention",
      glyph: "intervention",
      label: "Policy run",
    },
  ];
  items.push({
    id: "governance",
    glyph:
      summary.governanceBlockerProjection.state === "blocked"
        ? "blocker"
        : "provenance",
    label: governanceBlockerStatusMessage(
      summary.governanceBlockerProjection,
      t,
    ),
  });
  items.push({
    id: "reproducibility",
    glyph: "reproducibility",
    label: t("pages.runs.reproducibility"),
  });
  return items;
}

function RunBootstrapState({ runId }: { runId: string }) {
  const { t } = useI18n();
  const authzDecision = useAuthzDecision(),
    { flags } = useFeatureFlags();
  const tabs = getVisibleRunInspectorTabs({
    canAccessTab: (tab) => {
      const permission = getRunReviewTabPermission(tab);
      return permission
        ? authzDecision.kind === "verified" && authzDecision.can(permission)
        : true;
    },
    isFeatureEnabled: (featureFlag) => flags[featureFlag],
  });

  return (
    <div
      className="min-w-0 space-y-5"
      data-print-hidden="true"
      data-run-detail-screen-only="true"
      data-testid="run-detail-page"
    >
      <Card
        className="space-y-4"
        data-authored-exempt="true"
        data-authored-exempt-reason="Run bootstrap copy is structural route chrome, not decision-packet prose."
      >
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <p className="text-muted text-xs font-semibold tracking-[0.24em] uppercase">
              {t("pages.runs.title")}
            </p>
            <h2 className="mt-2 text-3xl font-semibold">
              {t("pages.runs.detailTitle", { runId })}
            </h2>
            <p className="text-muted mt-2 max-w-3xl text-sm">
              {t("pages.runs.initializingBody")}
            </p>
          </div>
          <Badge kind="warn">{t("common.pending")}</Badge>
        </div>
        <div className="bg-surface/70 border-line text-muted rounded-2xl border p-4 text-sm">
          {t("pages.runs.initializingHint")}
        </div>
      </Card>
      <nav
        aria-label={t("pages.runs.sectionNav")}
        data-testid="run-tab-nav"
        className="bg-panel/85 border-line shadow-panel rounded-2xl border px-3 py-3 backdrop-blur"
      >
        <div className="flex min-w-0 gap-2 overflow-x-auto">
          {tabs.map((tab) => (
            <span
              key={tab.key}
              className="border-line bg-surface text-muted shrink-0 rounded-full border px-3 py-1.5 text-xs font-semibold tracking-wide whitespace-nowrap uppercase"
            >
              {t(tab.labelKey)}
            </span>
          ))}
        </div>
      </nav>
    </div>
  );
}

function RunInspectorContent() {
  const { t, label, locale } = useI18n();
  const { runId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const authzDecision = useAuthzDecision(),
    { flags } = useFeatureFlags();
  const summary = useRunInspector();
  const selectedPanelSurface = getRunPanelSurfaceBySelectionSlug(
    new URLSearchParams(location.search).get("surface"),
  );
  const selectedPanelHref = selectedPanelSurface?.resolveHref({ runId });
  const selectedPanelPath = selectedPanelHref?.split("?", 1)[0] ?? null;
  const selectedPanelAvailable = selectedPanelSurface
    ? isSurfaceSelectionAvailable(selectedPanelSurface, {
        canAccessPermission: (permission) =>
          authzDecision.kind === "verified" && authzDecision.can(permission),
        isFeatureEnabled: (featureFlag) => flags[featureFlag],
        isWorkspaceAllowed: (workspaceKey) =>
          authzDecision.kind === "verified" &&
          authzDecision.isWorkspaceAllowed(workspaceKey),
        isWorkspaceEnabled: (workspaceKey) => {
          const featureFlag = WORKSPACES[workspaceKey].featureFlag;
          return featureFlag ? flags[featureFlag] : true;
        },
      })
    : false;
  const preflightReadyToRun = summary.pipeline?.preflight?.ready_to_run;
  const preflightDiagnostics = summary.pipeline?.preflight?.diagnostics;
  const temporalCursor = useMaybeTemporalCursor();
  const coreRunId = summary.coreRunId;
  const epochQuery = useEpochStaleness({
    enabled: Boolean(coreRunId),
    runId: coreRunId ?? "",
    temporalScope: temporalCursor?.effectiveScope,
  });
  const epochSemantics = useMemo(
    () =>
      epochQuery.data
        ? epochSemanticsFromProjection(epochQuery.data.projection)
        : epochNonreceipt(),
    [epochQuery.data],
  );
  const signedPacket = useMemo(
    () =>
      buildPublicDecisionPacket({
        decisionScore: summary.decisionScore,
        decisionView: summary.decisionView,
        epochSemantics,
        evidenceContext: summary.evidenceContext,
        governanceIssues: summary.governanceIssues,
        policyDesignCaseProjection: summary.run?.policy_design_case_projection,
        runId: runId ?? "__unresolved_run__",
      }),
    [
      epochSemantics,
      runId,
      summary.decisionScore,
      summary.decisionView,
      summary.evidenceContext,
      summary.governanceIssues,
      summary.run?.policy_design_case_projection,
    ],
  );
  const screenDecision = useMemo(() => {
    const strongestEvidence = summary.selectedPromotion
      ? {
          body: `${humanizeScreenToken(summary.selectedPromotion.datasetId)} is queued on ${humanizeScreenToken(summary.selectedPromotion.sourceLane)} with ${formatScreenPercent(summary.selectedPromotion.confidence)} confidence.`,
          provenance: `${summary.selectedPromotion.connectorId} / ${summary.selectedPromotion.promotionId}`,
          title: "Promotion lane signal",
        }
      : summary.selectedPlan
        ? {
            body: `${humanizeScreenToken(summary.selectedPlan.datasetId)} maps ${summary.selectedPlan.matchedNeedIds.length} needs through ${humanizeScreenToken(summary.selectedPlan.sourceLane)}.`,
            provenance: `${summary.selectedPlan.connectorId} / ${summary.selectedPlan.planId}`,
            title: "Evidence plan match",
          }
        : summary.selectedNeed
          ? {
              body: `${humanizeScreenToken(summary.selectedNeed.metric)} spans ${summary.selectedNeed.timeStart} to ${summary.selectedNeed.timeEnd} at ${humanizeScreenToken(summary.selectedNeed.granularity)} resolution.`,
              provenance: `Need ${summary.selectedNeed.needId}`,
              title: "Run-scoped need",
            }
          : {
              body: "Runtime has not attached a specific promotion, plan, or need to this run yet.",
              provenance: "Run context",
              title: "Evidence pending",
            };
    return {
      blockerCount: summary.blockerCount,
      decisionConfidence: summary.decisionView?.confidence ?? null,
      decisionHeadline: summary.decisionHeadline,
      impactRows: [] as Array<{
        label: string;
        quantity: QuantityValueOutput;
      }>,
      mainUncertainty:
        summary.primaryIssue?.message?.trim() ||
        "No runtime or governance diagnostic was returned.",
      primaryVerdict: summary.decisionView?.verdict ?? null,
      strongestEvidence,
      transportStatus: summary.transportStatus,
    };
  }, [summary]);
  const evaluatorVerdict = summary.pipeline?.evaluator?.verdict;
  const packetGrade = presentDecisionGradeLabel(screenDecision.primaryVerdict);
  const primaryUncertaintyMetric = useMemo(() => {
    const candidates = (summary.decisionView?.keyMetrics ?? []).flatMap(
      (metric) => {
        const interval = getReportedInterval(metric);
        return interval ? [{ metric, interval }] : [];
      },
    );
    const [firstCandidate] = candidates;
    return (
      candidates.find(({ interval }) => interval.semantics !== null) ??
      firstCandidate ??
      null
    );
  }, [summary.decisionView?.keyMetrics]);
  const primaryBands = getConfidenceBands(primaryUncertaintyMetric?.interval);
  const primaryMetric = primaryUncertaintyMetric?.metric;
  const primaryInterval = primaryUncertaintyMetric?.interval;
  const primaryIntervalUnit = primaryMetric?.reportedInterval
    ? primaryMetric.unit
    : "";
  const formatPrimaryBound = (value: number) =>
    formatNumber(value, { maximumFractionDigits: 3 }, locale) +
    (primaryIntervalUnit ? ` ${primaryIntervalUnit}` : "");
  const screenDependencies = useMemo(() => {
    const dependencies = [
      ...summary.artifactRefs
        .slice(0, 2)
        .map((ref) => (ref.kind ? humanizeScreenToken(ref.kind) : null)),
      summary.selectedPromotion
        ? `${summary.selectedPromotion.status} promotion review`
        : null,
      summary.transportStatus || null,
    ].filter((value): value is string => Boolean(value));
    return dependencies.length > 0
      ? dependencies
      : ["No downstream dependency string was returned for this run."];
  }, [
    summary.artifactRefs,
    summary.selectedPromotion,
    summary.transportStatus,
  ]);
  const tabs = getVisibleRunInspectorTabs({
    canAccessTab: (tab) => {
      const permission = getRunReviewTabPermission(tab);
      return permission
        ? authzDecision.kind === "verified" && authzDecision.can(permission)
        : true;
    },
    isFeatureEnabled: (featureFlag) => flags[featureFlag],
  });
  const legacySearch = parseRunDetailLegacySearchParams(location.search);
  const canOpenEvidence =
    authzDecision.kind === "verified" && authzDecision.can("evidence.view");
  const canLaunchRuns =
    authzDecision.kind === "verified" && authzDecision.can("runs.launch");
  const canReviewRuns =
    authzDecision.kind === "verified" && authzDecision.can("runs.review");
  const { highlightMode } = useAuthorship();
  const readingViewHref = useMemo(() => {
    const decisionRef = summary.primaryDecisionArtifactRef;
    if (!decisionRef) {
      return null;
    }
    const pipelineDecisionRef = summary.pipeline?.decision_packet_ref;
    const isDecisionPacket =
      (pipelineDecisionRef !== null &&
        pipelineDecisionRef !== undefined &&
        evidenceArtifactRefKey(pipelineDecisionRef) ===
          evidenceArtifactRefKey(decisionRef)) ||
      summary.decisionArtifact?.kind === "scientist.decision_packet";
    if (!isDecisionPacket) {
      return null;
    }
    return buildArtifactHref(decisionRef.artifact_id, {
      tab: "content",
      view: "reading",
      artifactRef: decisionRef,
    });
  }, [
    summary.decisionArtifact?.kind,
    summary.pipeline?.decision_packet_ref,
    summary.primaryDecisionArtifactRef,
  ]);

  const activeTab =
    tabs.find((tab) => location.pathname.endsWith(`/${tab.key}`))?.key ??
    "overview";

  useTelemetryReadyMark(`runs.detail.page.${activeTab}`, {
    routeId: "runs.detail",
    runId,
    tab: activeTab,
  });

  useEffect(() => {
    if (!runId) {
      return;
    }
    const hashSection = location.hash.replace("#", "");
    const legacyTab = legacySearch.tab;
    const requested = hashSection || legacyTab;
    const mapped = requested ? LEGACY_RUN_DETAIL_TAB_MAP[requested] : null;
    if (mapped && mapped !== activeTab) {
      navigate(`/runs/${runId}/${mapped}`, { replace: true });
    }
  }, [activeTab, legacySearch.tab, location.hash, navigate, runId]);

  useEffect(() => {
    if (!runId || tabs.some((tab) => tab.key === activeTab)) {
      return;
    }

    navigate(`/runs/${runId}/${tabs[0]?.key ?? "overview"}`, {
      replace: true,
    });
  }, [activeTab, navigate, runId, tabs]);

  useEffect(() => {
    const targetTestId = selectedPanelSurface?.selectionTargetTestId;
    if (
      !runId ||
      !selectedPanelAvailable ||
      selectedPanelPath !== location.pathname ||
      !targetTestId ||
      summary.runBootstrapPending ||
      summary.runDetailsQuery.isLoading ||
      summary.runDetailsQuery.isError ||
      !summary.run?.run_id
    ) {
      return;
    }

    const root = document.querySelector<HTMLElement>(
      '[data-testid="run-detail-page"]',
    );
    if (!root) {
      return;
    }

    const findTarget = () => {
      const target = Array.from(
        root.querySelectorAll<HTMLElement>("[data-testid]"),
      ).find((element) => element.dataset.testid === targetTestId);
      return target ?? null;
    };

    const initialNavigation = window.performance.getEntriesByType(
      "navigation",
    )[0] as PerformanceNavigationTiming | undefined;
    const initialScrollBehavior: ScrollBehavior | undefined =
      initialNavigation?.type === "reload" ? "instant" : undefined;
    let cancelled = false;
    let frameId: number | null = null;
    let observer: MutationObserver | null = null;

    const requestFrame = (callback: () => void) =>
      typeof window.requestAnimationFrame === "function"
        ? window.requestAnimationFrame(callback)
        : window.setTimeout(callback, 0);
    const cancelFrame = (id: number) => {
      if (typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(id);
      } else {
        window.clearTimeout(id);
      }
    };
    const scrollToTarget = (behavior?: ScrollBehavior) => {
      const target = findTarget();
      if (!target) {
        return false;
      }

      target.scrollIntoView?.({
        block: "start",
        ...(behavior ? { behavior } : {}),
      });
      return true;
    };
    const scheduleScrollToTarget = (behavior?: ScrollBehavior) => {
      if (frameId !== null) {
        cancelFrame(frameId);
      }
      frameId = requestFrame(() => {
        frameId = requestFrame(() => {
          frameId = null;
          if (cancelled) {
            return;
          }
          if (scrollToTarget(behavior)) {
            observer?.disconnect();
          }
        });
      });
    };
    const onPageShow = () => scheduleScrollToTarget("instant");

    window.addEventListener("pageshow", onPageShow);
    if (!findTarget()) {
      observer = new MutationObserver(() => {
        if (findTarget()) {
          observer?.disconnect();
          scheduleScrollToTarget(initialScrollBehavior);
        }
      });
      observer.observe(root, { childList: true, subtree: true });
    }
    scheduleScrollToTarget(initialScrollBehavior);

    return () => {
      cancelled = true;
      window.removeEventListener("pageshow", onPageShow);
      observer?.disconnect();
      if (frameId !== null) {
        cancelFrame(frameId);
      }
    };
  }, [
    location.key,
    location.pathname,
    location.search,
    runId,
    selectedPanelAvailable,
    selectedPanelPath,
    selectedPanelSurface,
    summary.run?.run_id,
    summary.runBootstrapPending,
    summary.runDetailsQuery.isError,
    summary.runDetailsQuery.isLoading,
  ]);

  if (!runId) {
    return <Card>{t("pages.runs.requiredRunId")}</Card>;
  }
  if (summary.runBootstrapPending) {
    return <RunBootstrapState runId={runId} />;
  }
  if (summary.runDetailsQuery.isError) {
    return (
      <div
        className="min-w-0 space-y-5"
        data-print-hidden="true"
        data-run-detail-screen-only="true"
        data-testid="run-detail-page"
      >
        <ApiErrorAlert
          title={t("pages.runs.loadRunDetailsError")}
          error={summary.runDetailsQuery.error}
        />
      </div>
    );
  }
  if (!summary.run) {
    return <Card>{t("pages.runs.unavailableRun")}</Card>;
  }

  const run = summary.run;
  const pipelineState = summary.pipeline?.iteration_lifecycle?.state ?? null;
  const runStartedAt = readExplicitInstant(run.started_at);
  const strongestEvidenceHref = buildEvidenceHref({
    artifactId: summary.primaryDecisionArtifactRef?.artifact_id,
    artifactRefKey: summary.primaryDecisionArtifactRef
      ? evidenceArtifactRefKey(summary.primaryDecisionArtifactRef)
      : undefined,
    focus: summary.primaryDecisionArtifactRef ? "artifact" : "overview",
    runId,
  });
  const evaluatorScoreQuantity = untracedDecisionQuantity({
    point: summary.pipeline?.evaluator?.scores?.total_score,
    metricId: "evaluator_total_score",
    label: t("pages.runs.score", {
      score: formatNumber(summary.pipeline?.evaluator?.scores?.total_score, {
        maximumFractionDigits: 3,
      }),
    }),
  });
  const blockerCountQuantity = untracedDecisionQuantity({
    point: summary.blockerCount,
    metricId: "governance_blocker_count",
    label: governanceBlockerStatusMessage(
      summary.governanceBlockerProjection,
      t,
    ),
    unit: { code: "{blocker}", system: "ucum", display: "blockers" },
  });
  const screenDecisionBlockerQuantity = untracedDecisionQuantity({
    point: screenDecision.blockerCount,
    metricId: "decision_packet_blocker_count",
    label: t("pages.runs.blockerStateLabel"),
    unit: { code: "{blocker}", system: "ucum", display: "blockers" },
  });

  return (
    <EpochSemanticsProvider value={epochSemantics}>
      <div
        className="min-w-0 space-y-5"
        data-print-hidden="true"
        data-run-detail-screen-only="true"
        data-testid="run-detail-page"
      >
        <DetailLayout
          sidebar={
            <>
              <section
                data-testid="run-detail-summary"
                className="border-line bg-panel rounded-[28px] border p-5"
                aria-label={t("pages.runs.detailTitle", { runId })}
                data-authored-exempt="true"
                data-authored-exempt-reason="Run summary rail labels are structural inspector chrome, not authored prose."
              >
                <RunBreadcrumbs runId={runId} />
                <p className="eyebrow mt-4">
                  {t("pages.runs.decisionArtifact")}
                </p>
                <h2>{summary.decisionHeadline}</h2>
                <div className="score-ring" style={summary.decisionScoreStyle}>
                  <Quantity
                    value={summary.decisionScore}
                    precision={2}
                    variant="hero"
                  />
                </div>
                <div className="space-y-3">
                  <div className="bg-surface/80 border-line rounded-2xl border p-3">
                    <span className="text-muted text-xs tracking-wide uppercase">
                      {t("pages.runs.evaluator")}
                    </span>
                    <strong className="mt-2 block">
                      <span
                        data-testid="run-evaluator-grade"
                        data-owner-verdict-diagnostic={
                          evaluatorVerdict ?? undefined
                        }
                      >
                        {evaluatorVerdict?.trim()
                          ? evaluatorVerdict
                          : t("common.unknown")}
                      </span>
                    </strong>
                  </div>
                  <div className="bg-surface/80 border-line rounded-2xl border p-3">
                    <span className="text-muted text-xs tracking-wide uppercase">
                      {t("pages.runs.governance")}
                    </span>
                    <strong className="mt-2 block">
                      <Quantity value={blockerCountQuantity} variant="dense" />
                    </strong>
                    <GovernanceBlockerStatus
                      className="mt-2"
                      projection={summary.governanceBlockerProjection}
                    />
                  </div>
                  <details className="bg-surface/80 border-line rounded-2xl border p-3">
                    <summary className="text-muted cursor-pointer list-none text-xs tracking-wide uppercase">
                      {t("pages.runs.diagnostics")}
                    </summary>
                    <div className="mt-3 space-y-3">
                      <div>
                        <span className="text-muted text-xs tracking-wide uppercase">
                          {t("pages.runs.evidence")}
                        </span>
                        <strong className="mt-2 block">
                          {t("pages.runs.evidenceSummary", {
                            plans: formatNumber(
                              summary.evidenceContext?.fetchPlans.length ?? 0,
                            ),
                            promotions: formatNumber(
                              summary.evidenceContext?.promotionCandidates
                                .length ?? 0,
                            ),
                          })}
                        </strong>
                      </div>
                      <div>
                        <span className="text-muted text-xs tracking-wide uppercase">
                          {t("pages.runs.transport")}
                        </span>
                        <strong className="mt-2 block">
                          {summary.transportStatus}
                        </strong>
                      </div>
                    </div>
                  </details>
                </div>
              </section>
              <AmbientTelemetryHud
                activeTab={activeTab}
                packet={signedPacket}
                runId={runId}
                summary={summary}
              />
            </>
          }
          content={
            <div className="space-y-5">
              <Card
                className="space-y-4"
                data-authored-exempt="true"
                data-authored-exempt-reason="Run detail header and metrics are structural inspector chrome, not authored prose."
              >
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div>
                    <ProvenanceStrip
                      title={t("pages.runs.title")}
                      items={runDetailProvenance(summary, t)}
                      density="compact"
                    />
                    <h3>{t("pages.runs.detailTitle", { runId })}</h3>
                    <p className="topbar-subtitle">
                      {t("pages.runs.subtitle")}
                    </p>
                  </div>
                  <div className="topbar-actions">
                    <Badge kind="neutral">{run.status}</Badge>
                    <Badge kind="neutral">
                      {label(
                        "runSourceKinds",
                        run.source_kind,
                        run.source_kind,
                      )}
                    </Badge>
                    {pipelineState ? (
                      <Badge kind="neutral">
                        {label("workflowStates", pipelineState, pipelineState)}
                      </Badge>
                    ) : null}
                    {canOpenEvidence ? (
                      <PrefetchButton
                        to={buildEvidenceHref({ focus: "overview", runId })}
                        prefetch="intent"
                        variant="ghost"
                      >
                        {t("pages.runs.openEvidence")}
                      </PrefetchButton>
                    ) : (
                      <Button
                        type="button"
                        disabled
                        title={t("common.accessDenied")}
                        variant="ghost"
                      >
                        {t("pages.runs.openEvidence")}
                      </Button>
                    )}
                    {canReviewRuns ? (
                      <PrefetchButton
                        to={buildRunReportHref(runId)}
                        prefetch="intent"
                        variant="ghost"
                      >
                        {t("pages.runs.auditReport")}
                      </PrefetchButton>
                    ) : (
                      <Button
                        type="button"
                        disabled
                        title={t("common.accessDenied")}
                        variant="ghost"
                      >
                        {t("pages.runs.auditReport")}
                      </Button>
                    )}
                    <PrefetchButton
                      to={buildRunDeckHref(runId)}
                      prefetch="intent"
                      variant="ghost"
                    >
                      {t("pages.runs.openDeck")}
                    </PrefetchButton>
                    {readingViewHref ? (
                      <PrefetchButton
                        to={readingViewHref}
                        data-testid="run-reading-view-link"
                        prefetch="intent"
                        variant="ghost"
                      >
                        {t("common.readingView")}
                      </PrefetchButton>
                    ) : null}
                    {canOpenEvidence &&
                    run.decision_validity_status === "superseded" &&
                    run.decision_superseded_by_ref ? (
                      <PrefetchButton
                        to={buildArtifactHref(
                          run.decision_superseded_by_ref.artifact_id,
                          {
                            artifactRef: run.decision_superseded_by_ref,
                            tab: "content",
                            view: "reading",
                          },
                        )}
                        data-testid="run-decision-successor-link"
                        prefetch="intent"
                        variant="ghost"
                      >
                        {t("pages.runs.openDecisionSuccessor")}
                      </PrefetchButton>
                    ) : null}
                    {summary.pipeline?.preflight?.ready_to_run === false ? (
                      canLaunchRuns ? (
                        <PrefetchButton
                          to={`/compose?fromRun=${runId}`}
                          data-testid="run-replan-link"
                          prefetch="intent"
                          variant="primary"
                        >
                          {t("pages.runs.replan")}
                        </PrefetchButton>
                      ) : (
                        <Button
                          type="button"
                          data-testid="run-replan-link"
                          disabled
                          title={t("common.accessDenied")}
                          variant="primary"
                        >
                          {t("pages.runs.replan")}
                        </Button>
                      )
                    ) : summary.primaryDecisionArtifactRef ? (
                      <PrefetchButton
                        to={buildArtifactHref(
                          summary.primaryDecisionArtifactRef.artifact_id,
                          {
                            artifactRef: summary.primaryDecisionArtifactRef,
                          },
                        )}
                        prefetch="intent"
                        variant="primary"
                      >
                        {t("common.openArtifact")}
                      </PrefetchButton>
                    ) : null}
                  </div>
                </div>

                {epochQuery.data ? (
                  <EpochStalenessView
                    projection={epochQuery.data.projection}
                    rawBytes={epochQuery.data.rawBytes}
                  />
                ) : (
                  <section
                    aria-label={t("epochChrome.admission")}
                    className="rounded-lg border border-[var(--line)] p-3"
                    data-testid="epoch-staleness-nonreceipt"
                  >
                    <TimeSemanticsLabel epochSemantics={epochSemantics} />
                    <p className="text-muted mt-2 text-sm">
                      {epochQuery.isError
                        ? t("epochChrome.admissionUnavailable")
                        : t("epochChrome.admissionPending")}
                    </p>
                  </section>
                )}

                <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
                  <MetricCard
                    label={t("pages.runs.started")}
                    value={
                      runStartedAt ? (
                        <time
                          data-testid="run-started-at"
                          dateTime={runStartedAt}
                        >
                          {formatDate(runStartedAt, locale, {
                            day: "numeric",
                            hour: "numeric",
                            minute: "2-digit",
                            month: "short",
                            timeZone: "UTC",
                            timeZoneName: "short",
                            year: "numeric",
                          })}
                        </time>
                      ) : (
                        <span data-testid="run-started-at-unknown">
                          {t("common.unknown")}
                        </span>
                      )
                    }
                    meta={`${t("pages.runs.duration")}: ${formatDuration(run.duration_ms)}`}
                  />
                  <MetricCard
                    label={t("pages.runs.preflight")}
                    value={
                      <span data-testid="run-preflight-status">
                        {preflightReadyToRun === true
                          ? t("common.ready")
                          : preflightReadyToRun === false
                            ? t("common.blocked")
                            : t("common.unknown")}
                      </span>
                    }
                    meta={
                      <span
                        data-testid="run-preflight-diagnostic-count"
                        data-count={preflightDiagnostics?.length ?? "unknown"}
                      >
                        {preflightDiagnostics
                          ? t("pages.runs.diagnosticsCount", {
                              count: formatNumber(preflightDiagnostics.length),
                            })
                          : t("common.unknown")}
                      </span>
                    }
                  />
                  <MetricCard
                    label={t("pages.runs.evaluator")}
                    value={
                      <span
                        data-owner-verdict-diagnostic={
                          evaluatorVerdict ?? undefined
                        }
                      >
                        {evaluatorVerdict?.trim()
                          ? evaluatorVerdict
                          : t("common.unknown")}
                      </span>
                    }
                    meta={
                      <span data-testid="run-evaluator-score-quantity">
                        <Quantity
                          value={evaluatorScoreQuantity}
                          precision={3}
                          variant="dense"
                        />
                      </span>
                    }
                  />
                  <MetricCard
                    label={t("pages.runs.governance")}
                    value={<Quantity value={blockerCountQuantity} />}
                    meta={summary.transportStatus}
                  />
                  <MetricCard
                    label={t("pages.runs.rootArtifacts")}
                    value={formatNumber(run.root_artifacts?.length ?? 0)}
                    meta={t("pages.runs.artifactSummary", {
                      count: formatNumber(summary.artifactRefs.length),
                    })}
                  />
                </div>
              </Card>

              <div
                className={cn(
                  "gap-4",
                  highlightMode === "prominent" &&
                    "xl:grid xl:grid-cols-[minmax(0,1fr)_20rem] xl:items-start",
                )}
              >
                <Card
                  className="space-y-4"
                  data-testid="run-decision-packet"
                  data-authored-exempt="true"
                  data-authored-exempt-reason="Decision-packet surface headings and metric labels are structural chrome; narrative bodies are explicitly authored."
                >
                  <div className="panel-header">
                    <div>
                      <p className="eyebrow">
                        {t("pages.runs.decisionPacketTitle")}
                      </p>
                      <h3>{t("pages.runs.decisionPacketHeading")}</h3>
                    </div>
                    <Badge kind="neutral">
                      {screenDecision.transportStatus}
                    </Badge>
                  </div>

                  <div className="grid gap-3 md:grid-cols-3">
                    <MetricCard
                      label={t("pages.runs.verdictLabel")}
                      value={
                        <span data-testid="run-packet-grade">
                          <DecisionGradeBadge
                            kind="neutral"
                            presentation={packetGrade}
                          />
                        </span>
                      }
                      meta={screenDecision.decisionHeadline}
                    />
                    <MetricCard
                      label={t("pages.runs.confidenceLabel")}
                      value={
                        screenDecision.decisionConfidence ?? t("common.unknown")
                      }
                      meta={t("pages.runs.report.decisionScore")}
                    />
                    <MetricCard
                      label={t("pages.runs.blockerStateLabel")}
                      value={<Quantity value={screenDecisionBlockerQuantity} />}
                      meta={t("pages.runs.governance")}
                    />
                  </div>

                  <div className="grid gap-3 xl:grid-cols-[minmax(0,1.1fr)_minmax(0,0.95fr)_minmax(0,0.95fr)]">
                    <section
                      className="bg-surface/80 border-line rounded-2xl border p-4"
                      data-authored-exempt="true"
                      data-authored-exempt-reason="Impact delta labels are metric chrome; empty state prose is explicitly authored."
                    >
                      <p className="eyebrow">
                        {t("pages.runs.impactDeltasTitle")}
                      </p>
                      <div className="mt-4 space-y-3">
                        {screenDecision.impactRows.length > 0 ? (
                          screenDecision.impactRows.slice(0, 4).map((row) => (
                            <div
                              key={row.label}
                              className="flex items-center justify-between gap-3"
                            >
                              <span className="text-sm font-semibold">
                                {row.label}
                              </span>
                              <span
                                className="text-muted font-mono text-sm"
                                data-quantity-metric-id={row.quantity.metric_id}
                              >
                                <Quantity
                                  value={row.quantity}
                                  variant="dense"
                                />
                              </span>
                            </div>
                          ))
                        ) : (
                          <AuthoredText
                            author="human"
                            className="text-muted text-sm"
                          >
                            {t("pages.runs.impactDeltasEmpty")}
                          </AuthoredText>
                        )}
                      </div>
                    </section>

                    <section
                      className="bg-surface/80 border-line rounded-2xl border p-4"
                      data-authored-exempt="true"
                      data-authored-exempt-reason="Evidence card heading is structural chrome; evidence body is explicitly authored."
                    >
                      <p className="eyebrow">
                        {t("pages.runs.strongestEvidenceTitle")}
                      </p>
                      <strong className="mt-4 block text-base">
                        {screenDecision.strongestEvidence.title}
                      </strong>
                      <AuthoredText
                        author="citation"
                        className="mt-3 text-sm leading-6 text-[var(--ink)]"
                        sourceHref={strongestEvidenceHref}
                        sourceRef={screenDecision.strongestEvidence.provenance}
                      >
                        {screenDecision.strongestEvidence.body}
                      </AuthoredText>
                    </section>

                    <section
                      className="bg-surface/80 border-line rounded-2xl border p-4"
                      data-authored-exempt="true"
                      data-authored-exempt-reason="Uncertainty chart labels are structural chart chrome; uncertainty prose is explicitly authored."
                    >
                      <p className="eyebrow">
                        {t("pages.runs.uncertaintyTitle")}
                      </p>
                      <AuthoredText
                        author="formalizer"
                        className="mt-4 text-sm leading-6 font-semibold"
                      >
                        {screenDecision.mainUncertainty}
                      </AuthoredText>
                      {primaryInterval && primaryMetric ? (
                        <div
                          className="border-line bg-background/55 mt-4 space-y-3 rounded-2xl border p-3"
                          data-testid="run-detail-uncertainty-visual"
                        >
                          <div>
                            <p className="text-sm font-semibold">
                              {primaryMetric.name}
                            </p>
                            <p className="text-muted mt-1 text-xs leading-5">
                              {[
                                t(
                                  "shared.charts.uncertaintyBand.reportedBounds",
                                  {
                                    type: t(
                                      `shared.charts.uncertaintyBand.semantics.${primaryInterval.semantics ?? "unknown"}`,
                                    ),
                                    lower: formatPrimaryBound(
                                      primaryInterval.lower,
                                    ),
                                    upper: formatPrimaryBound(
                                      primaryInterval.upper,
                                    ),
                                  },
                                ),
                                primaryInterval.level !== null
                                  ? formatPercent(
                                      primaryInterval.level,
                                      undefined,
                                      locale,
                                    )
                                  : primaryInterval.semantics !==
                                        "deterministic_bounds" &&
                                      primaryInterval.semantics !==
                                        "heuristic_range"
                                    ? t(
                                        "shared.charts.uncertaintyBand.levelUnknown",
                                      )
                                    : null,
                                primaryInterval.inferenceMethod,
                                primaryInterval.method !== "none" &&
                                primaryInterval.method !==
                                  primaryInterval.inferenceMethod
                                  ? primaryInterval.method
                                  : null,
                                primaryInterval.source,
                              ]
                                .filter(Boolean)
                                .join(" · ")}
                            </p>
                          </div>
                          {primaryBands.length > 0 ? (
                            <UncertaintyBand
                              estimate={
                                primaryInterval.point ?? primaryMetric.value
                              }
                              bands={primaryBands}
                              label={primaryMetric.name}
                              unit={primaryIntervalUnit}
                              disputed={Boolean(
                                primaryMetric.assumptionWarnings?.length,
                              )}
                              identifiability={metricIdentifiability(
                                primaryMetric,
                              )}
                              className="w-full"
                            />
                          ) : null}
                        </div>
                      ) : null}
                    </section>
                  </div>

                  <section
                    className="bg-surface/80 border-line rounded-2xl border p-4"
                    data-authored-exempt="true"
                    data-authored-exempt-reason="Downstream dependency helper text is structural deck chrome, not authored prose."
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div>
                        <p className="eyebrow">
                          {t("pages.runs.downstreamDependenciesTitle")}
                        </p>
                        <p className="text-muted mt-2 text-sm">
                          {t("pages.runs.deck.dependencies")}
                        </p>
                      </div>
                      <div className="flex flex-wrap gap-2">
                        {screenDependencies.map((item) => (
                          <Badge key={item} kind="neutral">
                            {item}
                          </Badge>
                        ))}
                      </div>
                    </div>
                  </section>

                  {coreRunId ? (
                    <ScientificDepthPanel runId={coreRunId} />
                  ) : null}
                  {run.operator_diagnostic ? (
                    <OperatorDiagnosticPanel
                      diagnostic={run.operator_diagnostic}
                    />
                  ) : null}
                  {coreRunId ? (
                    <PublicSectorReadinessPanel runId={coreRunId} />
                  ) : null}
                  <PublicationReadinessPanel packet={signedPacket} />
                  <OperatorCraftPanel
                    canReview={canReviewRuns}
                    packet={signedPacket}
                    runId={runId}
                  />
                </Card>
                <AuthorshipTimeline />
              </div>

              <nav
                aria-label={t("pages.runs.sectionNav")}
                data-testid="run-tab-nav"
                className="bg-panel/85 border-line shadow-panel rounded-2xl border px-3 py-3 backdrop-blur"
              >
                <div className="flex min-w-0 gap-2 overflow-x-auto">
                  {tabs.map((tab) => (
                    <PrefetchNavLink
                      key={tab.key}
                      to={tab.key}
                      data-testid={`run-tab-link-${tab.key}`}
                      prefetch="intent"
                      className={({ isActive }) =>
                        cn(
                          "shrink-0 rounded-full border px-3 py-1.5 text-xs font-semibold tracking-wide whitespace-nowrap uppercase",
                          isActive
                            ? "border-accent/30 bg-accent/10 text-accent"
                            : "border-line bg-surface text-muted",
                        )
                      }
                    >
                      {t(tab.labelKey)}
                    </PrefetchNavLink>
                  ))}
                </div>
              </nav>

              {run.root_artifacts?.some(
                (artifact) =>
                  artifact.kind === "scientist.current_policy_comparison",
              ) ||
              new URLSearchParams(location.search).has("policyRevision") ? (
                <PolicyRevisionEditor runId={runId} />
              ) : null}
              {/* A reissued run keeps its route. Mount a new tab tree so errors
                  and transient panel state cannot cross Core attempts. */}
              <PageErrorBoundary
                key={coreRunId}
                resetKey={location.pathname}
                title={t("pages.runs.tabErrorTitle")}
                body={t("pages.runs.tabErrorBody")}
              >
                <PanelErrorBoundary
                  resetKey={location.pathname}
                  title={t("pages.runs.tabErrorTitle")}
                  body={t("pages.runs.tabErrorBody")}
                >
                  <Outlet />
                </PanelErrorBoundary>
              </PageErrorBoundary>
            </div>
          }
        />
      </div>
    </EpochSemanticsProvider>
  );
}

export default function RunDetailLayout() {
  const { runId } = useParams();
  const { t } = useI18n();

  if (!runId) {
    return <Card>{t("pages.runs.requiredRunId")}</Card>;
  }

  return (
    <RunInspectorProvider runId={runId}>
      <RunInspectorContent />
    </RunInspectorProvider>
  );
}
