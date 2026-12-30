import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { RuntimeApiRequestError } from "@/api/http";
import { useDataIndexStats } from "@/api/hooks/useDataIndexStats";
import { useDataPromotionCandidates } from "@/api/hooks/useDataPromotionCandidates";
import { useDiscoverDataSources } from "@/api/hooks/useDiscoverDataSources";
import {
  usePreviewFetchPlan,
  type DataPreviewResponse,
} from "@/api/hooks/usePreviewFetchPlan";
import {
  useResolveDataNeeds,
  type DataResolveRequest,
} from "@/api/hooks/useResolveDataNeeds";
import type { components } from "@/api/types";
import {
  useAuthz,
  usePermission,
  useReviewCollaborationEnabled,
} from "@/app/authz/AuthzProvider";
import {
  ReviewCursorLayer,
  ReviewLockNotice,
  ReviewPresenceSummary,
} from "@/app/realtime/ReviewCollaborationIndicators";
import { buildPromotionReviewId } from "@/app/realtime/reviewIds";
import { useReviewCollaborationSurface } from "@/app/realtime/useReviewCollaborationSurface";
import { useLivePromotionDecision } from "@/features/evidence/hooks/useLivePromotionDecision";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  readNetworkStatusSnapshot,
  useMaybeNetworkStatus,
} from "@/shared/network";
import {
  readObservedDocsAddedLastRun,
  type EvidenceArtifactRef,
  type EvidenceFocus,
  type RunEvidenceContext,
  type RunEvidenceNeed,
  type RunEvidencePlan,
  type RunEvidencePromotion,
} from "@/shared/lib/domain/evidence";
import { jsonValueEquals } from "@/shared/lib/domain/jsonValueEquals";
import {
  normalizeTemporalInstant,
  readExplicitInstant,
} from "@/shared/lib/domain/temporal";
import {
  operationalRequestControl,
  type OperationalRequestControl,
} from "@/shared/lib/domain/nonAuthorityNumeric";
import {
  isBoundedNumericValue,
  useBoundedNumericDraft,
} from "@/shared/lib/hooks/useBoundedNumericDraft";
import { formatBytes, formatNumber, formatPercent } from "@/shared/lib/utils";
import { useAlertDialog } from "@/app/providers/AlertDialogProvider";
import { useToast } from "@/app/providers/ToastProvider";
import {
  Button,
  Card,
  Input,
  Label,
  Select,
  Switch,
  VirtualList,
  VIRTUALIZATION_THRESHOLD,
} from "@polisyos/atlas-ui";
import { ApiErrorAlert, exportCsv, exportJson } from "@/shared/ui";

type RetrievalMode = "fastlane" | "hybrid" | "explorelane";
type CatalogRunProfile = NonNullable<
  components["schemas"]["DataResolveRequest"]["catalog_run_profile"]
>;
type FetchPlan = components["schemas"]["FetchPlan"];
type DataNeed = components["schemas"]["DataNeed"];
type MetricCandidate = components["schemas"]["MetricCandidate"];
type PreviewPlacement =
  | { kind: "context"; runId: string | null }
  | { kind: "resolved" };
type PreviewRequestState =
  | {
      plan: FetchPlan;
      placement: PreviewPlacement;
      status: "pending";
    }
  | {
      data: DataPreviewResponse;
      plan: FetchPlan;
      placement: PreviewPlacement;
      status: "success";
    }
  | {
      error: unknown;
      plan: FetchPlan;
      placement: PreviewPlacement;
      status: "error";
    };

const CATALOG_RUN_PROFILE_LABEL_KEYS = {
  prod_full: "prodFull",
  prod_core_blocking: "prodCoreBlocking",
  rest_backfill: "restBackfill",
  catalog_refresh: "catalogRefresh",
  preflight_core: "preflightCore",
  observations_backfill: "observationsBackfill",
} satisfies Record<CatalogRunProfile, string>;

const NO_DISCOVERY_COST_BUDGET_USD: OperationalRequestControl =
  operationalRequestControl(0);
const QUALITY_MIN_BOUNDS = { min: 0, max: 1 } as const;
const MAX_SOURCES_BOUNDS = { min: 1, max: 50, integer: true } as const;
const MAX_CALLS_PER_SOURCE_BOUNDS = {
  min: 1,
  max: 500,
  integer: true,
} as const;
const MAX_CANDIDATES_BOUNDS = { min: 1, max: 500, integer: true } as const;
const TIME_BUDGET_BOUNDS = { min: 100, max: 120_000, integer: true } as const;

type DataIntelligencePanelProps = {
  mode?: "workspace" | "context";
  runId?: string | null;
  focus?: EvidenceFocus;
  runContext?: RunEvidenceContext | null;
  selectedNeed?: RunEvidenceNeed | null;
  selectedPlan?: RunEvidencePlan | null;
  selectedPromotion?: RunEvidencePromotion | null;
  selectedArtifact?: EvidenceArtifactRef | null;
  degradedMessages?: string[];
  onResetContext?: () => void;
};

function promotionReasonDraftKey(
  mode: "workspace" | "context",
  runId: string | null,
  promotionId: string,
): string {
  return JSON.stringify([mode, runId, promotionId]);
}

function promotionCreatedAtUtc(createdAt: string | null): string | null {
  const explicitInstant = readExplicitInstant(createdAt);
  const sourceTimestamp =
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/i.exec(
      explicitInstant ?? "",
    );
  const instant = sourceTimestamp
    ? normalizeTemporalInstant(explicitInstant)
    : null;
  const fraction = sourceTimestamp?.[1];
  // Date retains milliseconds. Keep any finer precision from the source.
  return instant && fraction && fraction.length > 3
    ? instant.replace(/\.\d{3}Z$/, `${fraction}Z`)
    : instant;
}

function toFetchPlan(plan: RunEvidencePlan): FetchPlan | null {
  const sourceLane = plan.sourceLane;
  if (
    !isBoundedNumericValue(plan.qualityMin, QUALITY_MIN_BOUNDS) ||
    (sourceLane !== "fastlane" &&
      sourceLane !== "explorelane" &&
      sourceLane !== "catalog")
  ) {
    return null;
  }
  return {
    plan_id: plan.planId,
    metric_id: plan.metricId,
    connector_id: plan.connectorId,
    dataset_id: plan.datasetId,
    profile_id: plan.profileId,
    source_lane: sourceLane,
    quality_min: plan.qualityMin,
    filters: plan.filters,
    date_start: plan.dateStart,
    date_end: plan.dateEnd,
    granularity: plan.granularity,
    max_preview_rows: 20,
    persist_payload: false,
    metadata: {},
    fallbacks: [],
  };
}

function focusLabel(
  focus: EvidenceFocus | undefined,
  t: ReturnType<typeof useI18n>["t"],
) {
  if (!focus) {
    return t("pages.evidence.focus.overview");
  }
  return t(`pages.evidence.focus.${focus}`);
}

function EvidenceLayerCard({
  body,
  children,
  eyebrow,
  testId,
  title,
}: {
  body: string;
  children: ReactNode;
  eyebrow: string;
  testId?: string;
  title: string;
}) {
  return (
    <Card className="space-y-4" data-testid={testId}>
      <div className="panel-header">
        <div>
          <p className="eyebrow">{eyebrow}</p>
          <h3>{title}</h3>
          <p className="text-muted mt-2 text-sm">{body}</p>
        </div>
      </div>
      {children}
    </Card>
  );
}

export default function DataIntelligencePanel({
  mode = "workspace",
  runId = null,
  focus = "overview",
  runContext = null,
  selectedNeed = null,
  selectedPlan = null,
  selectedPromotion = null,
  selectedArtifact = null,
  degradedMessages = [],
  onResetContext,
}: DataIntelligencePanelProps) {
  const { t, label, locale } = useI18n();
  const networkStatus = useMaybeNetworkStatus();
  const promotionDecisionOffline =
    networkStatus?.online === false || !readNetworkStatusSnapshot().online;
  const [offlineDecisionNotice, setOfflineDecisionNotice] = useState(false);
  const showOfflineDecisionFeedback =
    promotionDecisionOffline || offlineDecisionNotice;
  const { confirm } = useAlertDialog();
  const { pushToast } = useToast();
  const authz = useAuthz();
  const resolverScope =
    authz.status === "ready" && authz.user
      ? JSON.stringify([
          authz.user.tenant_id,
          authz.user.cell_id,
          authz.user.user_id,
          authz.sessionGeneration,
        ])
      : null;
  const canReviewEvidence = usePermission("evidence.review");
  const canApprovePromotions = usePermission("evidence.promotions.approve");
  const canRejectPromotions = usePermission("evidence.promotions.reject");
  const reviewCollaborationEnabled = useReviewCollaborationEnabled();
  const promotionReviewSurfaceRef = useRef<HTMLDivElement | null>(null);

  const [metric, setMetric] = useState("");
  const metricInput = useRef<HTMLInputElement>(null);
  const [geography, setGeography] = useState("");
  const [timeStart, setTimeStart] = useState("");
  const [timeEnd, setTimeEnd] = useState("");
  const [granularity, setGranularity] = useState("annual");
  const qualityMinField = useBoundedNumericDraft(
    0.6,
    QUALITY_MIN_BOUNDS,
    locale,
  );
  const [modeSelection, setModeSelection] = useState<RetrievalMode>("hybrid");
  const [allowExploreFallback, setAllowExploreFallback] = useState(true);
  const [catalogRunProfile, setCatalogRunProfile] = useState<
    CatalogRunProfile | ""
  >("");

  const maxSourcesPerQueryField = useBoundedNumericDraft(
    5,
    MAX_SOURCES_BOUNDS,
    locale,
  );
  const maxDiscoveryCallsPerSourceField = useBoundedNumericDraft(
    25,
    MAX_CALLS_PER_SOURCE_BOUNDS,
    locale,
  );
  const maxCandidatesTotalField = useBoundedNumericDraft(
    50,
    MAX_CANDIDATES_BOUNDS,
    locale,
  );
  const timeBudgetMsField = useBoundedNumericDraft(
    5000,
    TIME_BUDGET_BOUNDS,
    locale,
  );

  const [previewState, setPreviewState] = useState<PreviewRequestState | null>(
    null,
  );
  const [promotionReasonDrafts, setPromotionReasonDrafts] = useState<
    Record<string, string>
  >({});
  const promotionReasonInputPrefix = useId();
  const allowExploreFallbackLabel = t(
    "panels.dataIntelligence.allowExploreFallback",
  );

  const indexStatsQuery = useDataIndexStats();
  const indexStats = indexStatsQuery.isError
    ? undefined
    : indexStatsQuery.data?.stats;
  function formatIndexStat(
    value: number | undefined,
    format: (value: number) => string = formatNumber,
  ) {
    return typeof value === "number" &&
      Number.isSafeInteger(value) &&
      value >= 0
      ? format(value)
      : t("common.unknown");
  }
  const docsAddedLastRun = readObservedDocsAddedLastRun(indexStats);
  const docsAddedLastRunLabel = t("panels.dataIntelligence.docsAddedLastRun");
  const docsAddedLastRunValue =
    docsAddedLastRun === null
      ? t("common.unknown")
      : formatNumber(docsAddedLastRun);
  const promotionCandidatesQuery = useDataPromotionCandidates();
  const resolveMutation = useResolveDataNeeds();
  const discoverMutation = useDiscoverDataSources();
  const { mutateAsync: requestPreview } = usePreviewFetchPlan();
  const previewRequestGeneration = useRef(0);
  const previewPending = previewState?.status === "pending";
  const contextPreview = useMemo(() => {
    const fetchPlan =
      mode === "context" && selectedPlan ? toFetchPlan(selectedPlan) : null;
    return fetchPlan
      ? { fetchPlan, placement: { kind: "context", runId } as const }
      : null;
  }, [mode, runId, selectedPlan]);
  const lastContextPreview = useRef<typeof contextPreview>(null);
  const { approve, approveError, isDecisionPending, reject, rejectError } =
    useLivePromotionDecision();

  const requestPlanPreview = useCallback(
    (plan: FetchPlan, placement: PreviewPlacement) => {
      if (
        !canReviewEvidence ||
        !isBoundedNumericValue(plan.quality_min, QUALITY_MIN_BOUNDS)
      ) {
        return;
      }

      const generation = ++previewRequestGeneration.current;
      setPreviewState({ plan, placement, status: "pending" });
      void requestPreview({
        fetch_plan: plan,
        allow_fallback: true,
      }).then(
        (data) => {
          if (previewRequestGeneration.current === generation) {
            setPreviewState({ data, plan, placement, status: "success" });
          }
        },
        (error: unknown) => {
          if (previewRequestGeneration.current === generation) {
            setPreviewState({ error, plan, placement, status: "error" });
          }
        },
      );
    },
    [canReviewEvidence, requestPreview],
  );

  useEffect(() => {
    if (!promotionDecisionOffline) {
      setOfflineDecisionNotice(false);
    }
  }, [promotionDecisionOffline]);

  useEffect(() => {
    if (!selectedNeed) {
      return;
    }
    setMetric(selectedNeed.metric);
    setGeography(selectedNeed.geography ?? "");
    setTimeStart(selectedNeed.timeStart ?? "");
    setTimeEnd(selectedNeed.timeEnd ?? "");
    setGranularity(selectedNeed.granularity);
    qualityMinField.reset(selectedNeed.qualityMin);
  }, [qualityMinField.reset, selectedNeed]);

  useEffect(() => {
    if (!selectedPlan) {
      return;
    }
    setMetric(selectedPlan.metricId);
    setGranularity(selectedPlan.granularity ?? "annual");
    setTimeStart(selectedPlan.dateStart ?? "");
    setTimeEnd(selectedPlan.dateEnd ?? "");
    qualityMinField.reset(selectedPlan.qualityMin);
    setModeSelection(
      selectedPlan.sourceLane === "explorelane" ? "explorelane" : "fastlane",
    );
  }, [qualityMinField.reset, selectedPlan]);

  useEffect(() => {
    if (!contextPreview || !canReviewEvidence) {
      lastContextPreview.current = null;
      return;
    }
    if (jsonValueEquals(lastContextPreview.current, contextPreview)) {
      return;
    }
    lastContextPreview.current = contextPreview;
    requestPlanPreview(contextPreview.fetchPlan, contextPreview.placement);
  }, [canReviewEvidence, contextPreview, requestPlanPreview]);

  const canRun = metric.trim().length > 0 && qualityMinField.valid;
  const currentNeed = useMemo<DataNeed | null>(() => {
    if (!canRun) {
      return null;
    }
    return {
      metric: metric.trim(),
      geography: geography.trim() || null,
      time_start: timeStart.trim() || null,
      time_end: timeEnd.trim() || null,
      granularity: granularity.trim() || "annual",
      quality_min: qualityMinField.acceptedValue,
      purpose: mode === "context" ? "run_context" : "data_intelligence_ui",
    };
  }, [
    canRun,
    geography,
    granularity,
    metric,
    mode,
    qualityMinField.acceptedValue,
    timeEnd,
    timeStart,
  ]);

  const canDiscover =
    currentNeed !== null &&
    maxSourcesPerQueryField.valid &&
    maxDiscoveryCallsPerSourceField.valid &&
    maxCandidatesTotalField.valid &&
    timeBudgetMsField.valid;

  const resolveRequest = useMemo<DataResolveRequest | null>(
    () =>
      currentNeed && resolverScope
        ? {
            data_needs: [currentNeed],
            mode: modeSelection,
            allow_explore_fallback: allowExploreFallback,
            ...(catalogRunProfile
              ? { catalog_run_profile: catalogRunProfile }
              : {}),
          }
        : null,
    [
      currentNeed,
      resolverScope,
      modeSelection,
      allowExploreFallback,
      catalogRunProfile,
    ],
  );
  const resolvedPlans = resolveMutation.data?.fetch_plans ?? [];
  const metricOptions = new Map<string, MetricCandidate[]>();
  if (
    mode === "workspace" &&
    canReviewEvidence &&
    resolveRequest !== null &&
    resolveMutation.variables === resolveRequest &&
    resolvedPlans.length === 0
  ) {
    for (const candidate of resolveMutation.data?.candidates ?? []) {
      const sources = metricOptions.get(candidate.metric_id);
      if (sources) sources.push(candidate);
      else metricOptions.set(candidate.metric_id, [candidate]);
    }
  }
  const discoverCandidates = discoverMutation.data?.candidates ?? [];
  const promotionRunContext = mode === "context" ? runContext : null;
  const promotionQueue: RunEvidencePromotion[] = promotionRunContext
    ? promotionRunContext.promotionCandidates
    : (promotionCandidatesQuery.data?.candidates ?? []).map((candidate) => ({
        promotionId: candidate.promotion_id,
        metricId: candidate.metric_id,
        connectorId: candidate.connector_id,
        datasetId: candidate.dataset_id,
        profileId: candidate.profile_id ?? null,
        sourceLane: candidate.source_lane,
        confidence: candidate.confidence ?? 0,
        status: candidate.status ?? "pending",
        createdAt: candidate.created_at ?? null,
        signals: candidate.signals ?? [],
        matchedPlanId: null,
        metadata: candidate.metadata ?? {},
      }));
  const promotionQueueScope = promotionRunContext ? "run_context" : "workspace";
  const promotionQueueRunId = promotionRunContext?.runId ?? null;
  const activePromotionForReview =
    selectedPromotion ??
    (mode === "context" ? (promotionQueue[0] ?? null) : null);
  const promotionCollaboration = useReviewCollaborationSurface({
    enabled:
      reviewCollaborationEnabled &&
      mode === "context" &&
      Boolean(runId) &&
      Boolean(activePromotionForReview?.promotionId),
    reviewId:
      runId && activePromotionForReview
        ? buildPromotionReviewId(runId, activePromotionForReview.promotionId)
        : null,
    runId,
    surfaceRef: promotionReviewSurfaceRef,
  });
  const promotionLockReason =
    promotionCollaboration.lock && !promotionCollaboration.lock.isSelf
      ? t("panels.reviewCollaboration.lockedBy", {
          name: promotionCollaboration.lock.displayName,
        })
      : null;
  const promotionColumns = useMemo(
    () => [
      {
        key: "metric",
        header: "metric",
        exportValue: (row: RunEvidencePromotion) => row.metricId,
      },
      {
        key: "connector",
        header: "connector",
        exportValue: (row: RunEvidencePromotion) => row.connectorId,
      },
      {
        key: "dataset",
        header: "dataset",
        exportValue: (row: RunEvidencePromotion) => row.datasetId,
      },
      {
        key: "status",
        header: "status",
        exportValue: (row: RunEvidencePromotion) => row.status,
      },
      {
        key: "confidence",
        header: "confidence",
        exportValue: (row: RunEvidencePromotion) => row.confidence,
      },
      {
        key: "promotion_id",
        header: "promotion_id",
        exportValue: (row: RunEvidencePromotion) => row.promotionId,
      },
      {
        key: "created_at_utc",
        header: "created_at_utc",
        exportValue: (row: RunEvidencePromotion) =>
          promotionCreatedAtUtc(row.createdAt),
      },
      {
        key: "queue_scope",
        header: "queue_scope",
        exportValue: () => promotionQueueScope,
      },
      {
        key: "run_id",
        header: "run_id",
        exportValue: () => promotionQueueRunId,
      },
    ],
    [promotionQueueRunId, promotionQueueScope],
  );
  const unresolvedGapCount = Math.max(
    0,
    (mode === "context"
      ? (runContext?.dataNeeds.length ?? 0)
      : canRun
        ? 1
        : 0) -
      Math.max(
        resolvedPlans.length,
        selectedPlan ? 1 : 0,
        discoverCandidates.length > 0 ? 1 : 0,
      ),
  );
  const averagePromotionConfidence =
    promotionQueue.length > 0
      ? promotionQueue.reduce(
          (sum, candidate) => sum + candidate.confidence,
          0,
        ) / promotionQueue.length
      : 0;

  function renderSimpleList<
    T extends { candidate_id?: string; promotionId?: string },
  >(items: T[], renderItem: (item: T) => ReactNode, estimateSize = 84) {
    if (items.length < VIRTUALIZATION_THRESHOLD) {
      return <div className="space-y-2">{items.map(renderItem)}</div>;
    }

    return (
      <VirtualList
        className="rounded-2xl"
        estimateSize={estimateSize}
        itemKey={(item, index) =>
          item.candidate_id ?? item.promotionId ?? String(index)
        }
        items={items}
        maxHeight={360}
        renderItem={renderItem}
      />
    );
  }

  function handleResolve() {
    if (!resolveRequest || !canReviewEvidence) {
      return;
    }
    resolveMutation.mutate(resolveRequest);
  }

  function handleDiscover() {
    if (!currentNeed || !canDiscover || !canReviewEvidence) {
      return;
    }
    discoverMutation.mutate({
      data_needs: [currentNeed],
      max_sources_per_query: maxSourcesPerQueryField.acceptedValue,
      max_discovery_calls_per_source:
        maxDiscoveryCallsPerSourceField.acceptedValue,
      max_candidates_total: maxCandidatesTotalField.acceptedValue,
      time_budget_ms: timeBudgetMsField.acceptedValue,
      cost_budget_usd: NO_DISCOVERY_COST_BUDGET_USD,
    });
  }

  function handlePreview(plan: FetchPlan, placement: PreviewPlacement) {
    requestPlanPreview(plan, placement);
  }

  function renderPreview(plan: FetchPlan, placement: PreviewPlacement) {
    if (
      !canReviewEvidence ||
      !previewState ||
      !jsonValueEquals(previewState.placement, placement) ||
      !jsonValueEquals(previewState.plan, plan)
    ) {
      return null;
    }

    const preview =
      previewState.status === "success" ? previewState.data.preview : undefined;
    let content: ReactNode;
    if (previewState.status === "pending") {
      content = <p role="status">{t("common.loading")}</p>;
    } else if (previewState.status === "error") {
      content = <ApiErrorAlert error={previewState.error} />;
    } else if (preview) {
      const failed = preview.status === "error";
      const empty = preview.status === "ok" && preview.row_count === 0;
      content = (
        <>
          {preview.connector_id && preview.dataset_id ? (
            <p className="font-semibold">
              {t(
                failed
                  ? "panels.dataIntelligence.previewAttemptedSource"
                  : "panels.dataIntelligence.previewActualSource",
                {
                  connector: preview.connector_id,
                  dataset: preview.dataset_id,
                },
              )}
            </p>
          ) : null}
          {failed ? (
            <p>{t("panels.dataIntelligence.previewReturnedError")}</p>
          ) : null}
          {empty ? <p>{t("panels.dataIntelligence.previewEmpty")}</p> : null}
          {preview.status === "insufficient_coverage" ? (
            <p>{t("panels.dataIntelligence.previewInsufficientCoverage")}</p>
          ) : null}
          {!failed && !empty ? (
            <p>
              {t("panels.dataIntelligence.previewMeta", {
                status: preview.status,
                rows: formatNumber(preview.row_count),
                completeness: formatPercent(preview.completeness),
                coverage: preview.coverage_ok
                  ? t("common.yes")
                  : t("common.no"),
              })}
            </p>
          ) : null}
        </>
      );
    } else {
      return null;
    }

    return (
      <div
        className="bg-canvas/40 border-line mt-2 rounded border p-2 text-xs"
        data-testid="fetch-plan-preview"
      >
        {content}
      </div>
    );
  }

  async function requestPromotionDecision(
    decision: "approve" | "reject",
    candidate: RunEvidencePromotion,
  ) {
    if (promotionDecisionOffline || !readNetworkStatusSnapshot().online) {
      setOfflineDecisionNotice(true);
      return;
    }

    const submittedReason =
      promotionReasonDrafts[
        promotionReasonDraftKey(mode, runId, candidate.promotionId)
      ]?.trim() || undefined;
    const confirmationDescription = t(
      "panels.dataIntelligence.confirmDecisionDescription",
      {
        connector: candidate.connectorId,
        dataset: candidate.datasetId,
        metric: candidate.metricId,
      },
    );

    const confirmed = await confirm({
      title:
        decision === "approve"
          ? t("panels.dataIntelligence.confirmApproveTitle")
          : t("panels.dataIntelligence.confirmRejectTitle"),
      description: submittedReason
        ? `${confirmationDescription} ${t("panels.dataIntelligence.decisionReason")}: ${submittedReason}`
        : confirmationDescription,
      confirmLabel:
        decision === "approve"
          ? t("panels.dataIntelligence.approve")
          : t("panels.dataIntelligence.reject"),
      cancelLabel: t("common.cancel"),
      tone: decision === "approve" ? "primary" : "danger",
    });

    if (!confirmed) {
      return;
    }
    if (!readNetworkStatusSnapshot().online) {
      setOfflineDecisionNotice(true);
      return;
    }
    setOfflineDecisionNotice(false);

    const mutation = decision === "approve" ? approve : reject;

    mutation({
      promotionId: candidate.promotionId,
      reason: submittedReason,
      ...(runId ? { runId } : {}),
    });
  }

  return (
    <div className="space-y-4">
      <Card className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-muted text-sm font-semibold tracking-wider uppercase">
              {t("panels.dataIntelligence.title")}
            </h3>
            <p className="text-muted mt-2 text-sm">
              {t("panels.dataIntelligence.subtitle")}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <span className="border-accent/20 bg-accent/10 text-accent rounded-full border px-3 py-1 text-xs font-semibold">
              {mode === "context"
                ? t("panels.dataIntelligence.contextMode")
                : t("panels.dataIntelligence.workspaceMode")}
            </span>
            <span className="border-line bg-surface text-muted rounded-full border px-3 py-1 text-xs font-semibold">
              {focusLabel(focus, t)}
            </span>
          </div>
        </div>

        {mode === "context" ? (
          <div className="bg-surface/80 border-line rounded-2xl border p-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="space-y-1 text-sm">
                <p className="font-semibold">
                  {t("panels.dataIntelligence.boundRun", {
                    runId: runId ?? "-",
                  })}
                </p>
                <p className="text-muted">
                  {t("panels.dataIntelligence.focusSummary", {
                    focus: focusLabel(focus, t),
                    needs: formatNumber(runContext?.dataNeeds.length ?? 0),
                    plans: formatNumber(runContext?.fetchPlans.length ?? 0),
                    promotions: formatNumber(
                      runContext?.promotionCandidates.length ?? 0,
                    ),
                  })}
                </p>
              </div>
              {onResetContext ? (
                <Button type="button" onClick={onResetContext} variant="ghost">
                  {t("panels.dataIntelligence.clearRunContext")}
                </Button>
              ) : null}
            </div>

            <div className="mt-3 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
              <div className="compact-metric">
                <p className="text-muted text-xs uppercase">
                  {t("panels.dataIntelligence.dataNeed")}
                </p>
                <p className="mt-1 font-semibold">
                  {selectedNeed?.metric ?? t("common.unavailable")}
                </p>
                {selectedNeed ? (
                  <p className="text-muted mt-1 text-xs">
                    {selectedNeed.geography ?? "-"} ·{" "}
                    {selectedNeed.timeStart ?? "-"} -{" "}
                    {selectedNeed.timeEnd ?? "-"}
                  </p>
                ) : null}
              </div>
              <div className="compact-metric">
                <p className="text-muted text-xs uppercase">
                  {t("panels.dataIntelligence.fetchPlan")}
                </p>
                <p className="mt-1 font-semibold">
                  {selectedPlan
                    ? `${selectedPlan.connectorId} / ${selectedPlan.datasetId}`
                    : t("common.unavailable")}
                </p>
                {selectedPlan ? (
                  <p className="text-muted mt-1 text-xs">
                    {label(
                      "retrievalLane",
                      selectedPlan.sourceLane,
                      selectedPlan.sourceLane,
                    )}
                  </p>
                ) : null}
              </div>
              <div className="compact-metric">
                <p className="text-muted text-xs uppercase">
                  {t("panels.dataIntelligence.promotion")}
                </p>
                <p className="mt-1 font-semibold">
                  {selectedPromotion?.metricId ?? t("common.unavailable")}
                </p>
                {selectedPromotion ? (
                  <p className="text-muted mt-1 text-xs">
                    {formatPercent(selectedPromotion.confidence, {
                      maximumFractionDigits: 1,
                    })}{" "}
                    · {selectedPromotion.status}
                  </p>
                ) : null}
              </div>
              <div className="compact-metric">
                <p className="text-muted text-xs uppercase">
                  {t("panels.dataIntelligence.artifactRef")}
                </p>
                <p className="mt-1 font-semibold">
                  {selectedArtifact?.artifact_id ?? t("common.unavailable")}
                </p>
                {selectedArtifact?.kind ? (
                  <p className="text-muted mt-1 text-xs">
                    {label(
                      "artifactKinds",
                      selectedArtifact.kind,
                      selectedArtifact.kind,
                    )}
                  </p>
                ) : null}
                {selectedArtifact?.manifest_profile_sha256 ? (
                  <p
                    className="text-muted mt-1 font-mono text-[10px]"
                    data-testid="selected-artifact-manifest-profile"
                  >
                    {selectedArtifact.manifest_profile_sha256}
                  </p>
                ) : null}
              </div>
            </div>
            {contextPreview
              ? renderPreview(
                  contextPreview.fetchPlan,
                  contextPreview.placement,
                )
              : null}
          </div>
        ) : null}

        {degradedMessages.length > 0 ? (
          <div className="border-warning/30 bg-warning/5 text-warning rounded-2xl border p-3 text-sm">
            <p className="font-semibold">
              {t("panels.dataIntelligence.degradedTitle")}
            </p>
            <ul className="mt-2 space-y-1">
              {degradedMessages.map((message) => (
                <li key={message}>- {message}</li>
              ))}
            </ul>
          </div>
        ) : null}
      </Card>

      <EvidenceLayerCard
        body={t("pages.evidence.sourceAtlasBody")}
        eyebrow={t("pages.evidence.sourceProfiles")}
        testId="evidence-source-atlas-panel"
        title={t("pages.evidence.sourceAtlasTitle")}
      >
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          <div className="compact-metric">
            <p className="text-muted text-xs uppercase">
              {t("panels.dataIntelligence.indexedSources")}
            </p>
            <p className="mt-1 font-semibold">
              {formatIndexStat(indexStats?.indexed_sources)}
            </p>
          </div>
          <div
            className="compact-metric"
            role="group"
            aria-label={docsAddedLastRunLabel}
          >
            <p className="text-muted text-xs uppercase">
              {docsAddedLastRunLabel}
            </p>
            <p className="mt-1 font-semibold">{docsAddedLastRunValue}</p>
          </div>
          <div className="compact-metric">
            <p className="text-muted text-xs uppercase">{t("common.gaps")}</p>
            <p className="mt-1 font-semibold">
              {formatNumber(unresolvedGapCount)}
            </p>
          </div>
          <div className="compact-metric">
            <p className="text-muted text-xs uppercase">
              {t("common.confidence")}
            </p>
            <p className="mt-1 font-semibold">
              {formatPercent(averagePromotionConfidence, {
                maximumFractionDigits: 1,
              })}
            </p>
          </div>
        </div>

        <div className="grid gap-3 md:grid-cols-3">
          <div>
            <Label
              htmlFor="evidence-metric-input"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.metric")}
            </Label>
            <Input
              id="evidence-metric-input"
              ref={metricInput}
              type="text"
              value={metric}
              onChange={(event) => setMetric(event.target.value)}
              aria-label={t("panels.dataIntelligence.metric")}
              placeholder={t("panels.dataIntelligence.metricPlaceholder")}
              data-testid="evidence-metric-input"
              className="atlas-input--mono"
            />
          </div>
          <div>
            <Label
              htmlFor="evidence-geography-input"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.geography")}
            </Label>
            <Input
              id="evidence-geography-input"
              type="text"
              value={geography}
              onChange={(event) => setGeography(event.target.value)}
              aria-label={t("panels.dataIntelligence.geography")}
              placeholder={t("panels.dataIntelligence.geographyPlaceholder")}
            />
          </div>
          <div>
            <Label
              htmlFor="evidence-granularity-select"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.granularity")}
            </Label>
            <Select
              id="evidence-granularity-select"
              value={granularity}
              onChange={(event) => setGranularity(event.target.value)}
              aria-label={t("panels.dataIntelligence.granularity")}
            >
              <option value="annual">
                {t("panels.dataIntelligence.granularityOptions.annual")}
              </option>
              <option value="quarterly">
                {t("panels.dataIntelligence.granularityOptions.quarterly")}
              </option>
              <option value="monthly">
                {t("panels.dataIntelligence.granularityOptions.monthly")}
              </option>
            </Select>
          </div>
          <div>
            <Label
              htmlFor="evidence-time-start-input"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.timeStart")}
            </Label>
            <Input
              id="evidence-time-start-input"
              type="text"
              value={timeStart}
              onChange={(event) => setTimeStart(event.target.value)}
              aria-label={t("panels.dataIntelligence.timeStart")}
              placeholder="2015"
              className="atlas-input--mono"
            />
          </div>
          <div>
            <Label
              htmlFor="evidence-time-end-input"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.timeEnd")}
            </Label>
            <Input
              id="evidence-time-end-input"
              type="text"
              value={timeEnd}
              onChange={(event) => setTimeEnd(event.target.value)}
              aria-label={t("panels.dataIntelligence.timeEnd")}
              placeholder="2024"
              className="atlas-input--mono"
            />
          </div>
          <div>
            <Label
              htmlFor="evidence-quality-min-input"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.qualityMin")}
            </Label>
            <Input
              id="evidence-quality-min-input"
              type="text"
              inputMode="decimal"
              value={qualityMinField.draft}
              onChange={(event) =>
                qualityMinField.onDraftChange(event.currentTarget.value)
              }
              aria-invalid={!qualityMinField.valid}
              aria-label={t("panels.dataIntelligence.qualityMin")}
            />
          </div>
        </div>

        <div className="grid gap-3 md:grid-cols-4">
          <div>
            <Label
              htmlFor="evidence-retrieval-mode-select"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.retrievalMode")}
            </Label>
            <Select
              id="evidence-retrieval-mode-select"
              value={modeSelection}
              onChange={(event) =>
                setModeSelection(event.target.value as RetrievalMode)
              }
              aria-label={t("panels.dataIntelligence.retrievalMode")}
            >
              <option value="fastlane">
                {t("panels.dataIntelligence.retrievalModeOptions.fastlane")}
              </option>
              <option value="hybrid">
                {t("panels.dataIntelligence.retrievalModeOptions.hybrid")}
              </option>
              <option value="explorelane">
                {t("panels.dataIntelligence.retrievalModeOptions.explorelane")}
              </option>
            </Select>
          </div>
          <div>
            <Label
              htmlFor="evidence-catalog-run-profile-select"
              className="text-muted mb-1 block text-xs"
            >
              {t("panels.dataIntelligence.catalogRunProfile")}
            </Label>
            <Select
              id="evidence-catalog-run-profile-select"
              value={catalogRunProfile}
              onChange={(event) =>
                setCatalogRunProfile(
                  event.target.value as CatalogRunProfile | "",
                )
              }
              aria-label={t("panels.dataIntelligence.catalogRunProfile")}
            >
              <option value="">
                {t("panels.dataIntelligence.catalogRunProfileOptions.unset")}
              </option>
              {Object.entries(CATALOG_RUN_PROFILE_LABEL_KEYS).map(
                ([profile, labelKey]) => (
                  <option key={profile} value={profile}>
                    {t(
                      `panels.dataIntelligence.catalogRunProfileOptions.${labelKey}`,
                    )}
                  </option>
                ),
              )}
            </Select>
            <p className="text-muted mt-1 text-xs">
              {t("panels.dataIntelligence.catalogRunProfileHelp")}
            </p>
          </div>
          <div className="md:col-span-2">
            <div
              className="atlas-toggle-row"
              data-selected={allowExploreFallback ? "true" : "false"}
            >
              <div className="atlas-toggle-row__body">
                <span
                  id="evidence-allow-explore-fallback-label"
                  className="atlas-toggle-row__title"
                >
                  {allowExploreFallbackLabel}
                </span>
              </div>
              <Switch
                checked={allowExploreFallback}
                onCheckedChange={setAllowExploreFallback}
                aria-labelledby="evidence-allow-explore-fallback-label"
              />
            </div>
          </div>
        </div>

        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            disabled={
              !canRun || resolveMutation.isPending || !canReviewEvidence
            }
            title={!canReviewEvidence ? t("common.accessDenied") : undefined}
            onClick={handleResolve}
            data-testid="evidence-resolve"
            variant="primary"
          >
            {resolveMutation.isPending
              ? t("panels.dataIntelligence.resolving")
              : t("panels.dataIntelligence.resolve")}
          </Button>
          <Button
            type="button"
            disabled={
              !canDiscover || discoverMutation.isPending || !canReviewEvidence
            }
            title={!canReviewEvidence ? t("common.accessDenied") : undefined}
            onClick={handleDiscover}
            data-testid="evidence-discover"
            variant="ghost"
          >
            {discoverMutation.isPending
              ? t("panels.dataIntelligence.discovering")
              : t("panels.dataIntelligence.discover")}
          </Button>
          {contextPreview ? (
            <Button
              type="button"
              disabled={!canReviewEvidence || previewPending}
              title={!canReviewEvidence ? t("common.accessDenied") : undefined}
              onClick={() =>
                handlePreview(
                  contextPreview.fetchPlan,
                  contextPreview.placement,
                )
              }
              data-testid="evidence-preview"
              variant="ghost"
            >
              {t("panels.dataIntelligence.preview")}
            </Button>
          ) : null}
        </div>

        {resolveMutation.error ? (
          <ApiErrorAlert
            title={t("panels.dataIntelligence.resolveFailed")}
            error={resolveMutation.error}
          />
        ) : null}
        {discoverMutation.error ? (
          <ApiErrorAlert
            title={t("panels.dataIntelligence.discoverFailed")}
            error={discoverMutation.error}
          />
        ) : null}
        {indexStatsQuery.isLoading ? (
          <p className="text-muted text-sm">
            {t("panels.dataIntelligence.indexLoading")}
          </p>
        ) : null}
        {indexStatsQuery.error ? (
          <ApiErrorAlert error={indexStatsQuery.error} />
        ) : null}
        {indexStats || indexStatsQuery.isError ? (
          <div className="grid gap-2 md:grid-cols-4">
            <div className="bg-surface/40 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted">
                {t("panels.dataIntelligence.indexDocs")}
              </p>
              <p className="text-sm font-semibold">
                {formatIndexStat(indexStats?.index_docs_total)}
              </p>
            </div>
            <div className="bg-surface/40 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted">
                {t("panels.dataIntelligence.indexSize")}
              </p>
              <p className="text-sm font-semibold">
                {formatIndexStat(indexStats?.index_size_bytes, formatBytes)}
              </p>
            </div>
            <div className="bg-surface/40 border-line rounded-lg border p-2 text-xs">
              <p className="text-muted">
                {t("panels.dataIntelligence.indexedSources")}
              </p>
              <p className="text-sm font-semibold">
                {formatIndexStat(indexStats?.indexed_sources)}
              </p>
            </div>
            <div
              className="bg-surface/40 border-line rounded-lg border p-2 text-xs"
              role="group"
              aria-label={docsAddedLastRunLabel}
            >
              <p className="text-muted">{docsAddedLastRunLabel}</p>
              <p className="text-sm font-semibold">{docsAddedLastRunValue}</p>
            </div>
          </div>
        ) : null}
        {discoverMutation.isSuccess && discoverMutation.data ? (
          <p className="text-muted text-xs">
            {t("panels.dataIntelligence.lastDiscoverSummary", {
              docs: formatNumber(discoverMutation.data.docs_fetched_total),
              candidates: formatNumber(
                (discoverMutation.data.candidates ?? []).length,
              ),
            })}
          </p>
        ) : null}

        <div className="space-y-3">
          <h4 className="text-lg font-semibold">
            {t("panels.dataIntelligence.exploreBudget")}
          </h4>
          <div className="grid gap-3 md:grid-cols-4">
            <div>
              <Label
                htmlFor="evidence-max-sources-input"
                className="text-muted mb-1 block text-xs"
              >
                {t("panels.dataIntelligence.maxSourcesPerQuery")}
              </Label>
              <Input
                id="evidence-max-sources-input"
                type="text"
                inputMode="numeric"
                value={maxSourcesPerQueryField.draft}
                onChange={(event) =>
                  maxSourcesPerQueryField.onDraftChange(
                    event.currentTarget.value,
                  )
                }
                aria-invalid={!maxSourcesPerQueryField.valid}
                aria-label={t("panels.dataIntelligence.maxSourcesPerQuery")}
              />
            </div>
            <div>
              <Label
                htmlFor="evidence-max-calls-input"
                className="text-muted mb-1 block text-xs"
              >
                {t("panels.dataIntelligence.maxCallsPerSource")}
              </Label>
              <Input
                id="evidence-max-calls-input"
                type="text"
                inputMode="numeric"
                value={maxDiscoveryCallsPerSourceField.draft}
                onChange={(event) =>
                  maxDiscoveryCallsPerSourceField.onDraftChange(
                    event.currentTarget.value,
                  )
                }
                aria-invalid={!maxDiscoveryCallsPerSourceField.valid}
                aria-label={t("panels.dataIntelligence.maxCallsPerSource")}
              />
            </div>
            <div>
              <Label
                htmlFor="evidence-max-candidates-input"
                className="text-muted mb-1 block text-xs"
              >
                {t("panels.dataIntelligence.maxCandidatesTotal")}
              </Label>
              <Input
                id="evidence-max-candidates-input"
                type="text"
                inputMode="numeric"
                value={maxCandidatesTotalField.draft}
                onChange={(event) =>
                  maxCandidatesTotalField.onDraftChange(
                    event.currentTarget.value,
                  )
                }
                aria-invalid={!maxCandidatesTotalField.valid}
                aria-label={t("panels.dataIntelligence.maxCandidatesTotal")}
              />
            </div>
            <div>
              <Label
                htmlFor="evidence-time-budget-input"
                className="text-muted mb-1 block text-xs"
              >
                {t("panels.dataIntelligence.timeBudgetMs")}
              </Label>
              <Input
                id="evidence-time-budget-input"
                type="text"
                inputMode="numeric"
                value={timeBudgetMsField.draft}
                onChange={(event) =>
                  timeBudgetMsField.onDraftChange(event.currentTarget.value)
                }
                aria-invalid={!timeBudgetMsField.valid}
                aria-label={t("panels.dataIntelligence.timeBudgetMs")}
              />
            </div>
          </div>
        </div>
      </EvidenceLayerCard>

      <EvidenceLayerCard
        body={t("pages.evidence.knowledgeWeaveBody")}
        eyebrow={t("pages.evidence.evidenceGraph")}
        testId="evidence-knowledge-weave-panel"
        title={t("pages.evidence.knowledgeWeaveTitle")}
      >
        {resolveMutation.data ? (
          <div className="space-y-2">
            <p className="text-muted text-xs">
              {t("panels.dataIntelligence.resolvedSummary", {
                plans: formatNumber(resolvedPlans.length),
                candidates: formatNumber(
                  (resolveMutation.data.candidates ?? []).length,
                ),
              })}
            </p>
            {(resolveMutation.data.warnings ?? []).length > 0 ? (
              <ul className="text-warning text-xs">
                {(resolveMutation.data.warnings ?? []).map((warning, index) => (
                  <li key={`${warning}-${index}`}>{warning}</li>
                ))}
              </ul>
            ) : null}
            {metricOptions.size > 0 ? (
              <div className="space-y-2 text-xs">
                <p className="font-semibold">
                  {t("panels.dataIntelligence.resolvedMetricCandidates")}
                </p>
                <ul className="space-y-2">
                  {Array.from(metricOptions, ([metricId, sources]) => (
                    <li
                      key={metricId}
                      className="border-line rounded-lg border p-2"
                    >
                      <p className="font-mono break-all">{metricId}</p>
                      <ul className="text-muted mt-1 space-y-1">
                        {sources.map((candidate) => (
                          <li key={candidate.candidate_id}>
                            {candidate.connector_id} / {candidate.dataset_id}
                            {" · "}
                            {t("panels.dataIntelligence.catalogCandidateMeta", {
                              confidence: formatPercent(candidate.confidence),
                              lane: candidate.source_lane,
                            })}
                          </li>
                        ))}
                      </ul>
                      {metricId !== currentNeed?.metric ? (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="max-w-full whitespace-normal"
                          onClick={() => {
                            setMetric(metricId);
                            resolveMutation.reset();
                            metricInput.current?.focus();
                          }}
                        >
                          {t("panels.dataIntelligence.useMetricCandidate", {
                            metric: metricId,
                          })}
                        </Button>
                      ) : null}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {resolvedPlans.map((plan) => (
              <div
                key={plan.plan_id}
                className="bg-surface/50 border-line rounded-lg border p-2 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-mono">
                    {plan.metric_id} {"->"} {plan.connector_id} /{" "}
                    {plan.dataset_id}
                  </p>
                  <Button
                    type="button"
                    onClick={() => handlePreview(plan, { kind: "resolved" })}
                    disabled={
                      !canReviewEvidence ||
                      previewPending ||
                      !isBoundedNumericValue(
                        plan.quality_min,
                        QUALITY_MIN_BOUNDS,
                      )
                    }
                    size="sm"
                    variant="ghost"
                  >
                    {t("panels.dataIntelligence.preview")}
                  </Button>
                </div>
                <p className="text-muted">
                  {t("panels.dataIntelligence.resolvePlanMeta", {
                    lane: plan.source_lane,
                    quality: formatNumber(plan.quality_min, {
                      maximumFractionDigits: 2,
                    }),
                    fallbacks: formatNumber((plan.fallbacks ?? []).length),
                  })}
                </p>
                {renderPreview(plan, { kind: "resolved" })}
              </div>
            ))}
          </div>
        ) : null}

        {discoverCandidates.length > 0 ? (
          <div className="space-y-2">
            <p className="text-muted text-xs">
              {t("panels.dataIntelligence.discoverCandidates", {
                count: formatNumber(discoverCandidates.length),
              })}
            </p>
            {renderSimpleList(discoverCandidates, (candidate) => (
              <div
                key={candidate.candidate_id}
                className="bg-canvas/40 border-line rounded border p-2 text-xs"
              >
                <p className="font-mono">
                  {candidate.metric_id} {"->"} {candidate.connector_id} /{" "}
                  {candidate.dataset_id}
                </p>
                <p className="text-muted">
                  {t("panels.dataIntelligence.discoverCandidateMeta", {
                    confidence: formatPercent(candidate.confidence),
                  })}
                </p>
              </div>
            ))}
          </div>
        ) : null}
      </EvidenceLayerCard>

      <EvidenceLayerCard
        body={t("pages.evidence.promotionReviewBody")}
        eyebrow={t("pages.evidence.promotionLane")}
        testId="evidence-promotion-lane-panel"
        title={t("pages.evidence.promotionReviewTitle")}
      >
        {showOfflineDecisionFeedback ? (
          <div data-testid="promotion-offline-feedback" role="status">
            <ApiErrorAlert
              error={
                new RuntimeApiRequestError(
                  null,
                  0,
                  t("shared.ui.apiErrorAlert.offline.summary"),
                )
              }
            />
          </div>
        ) : null}
        <div ref={promotionReviewSurfaceRef} className="relative">
          <ReviewCursorLayer cursors={promotionCollaboration.cursors} />
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h4 className="text-lg font-semibold">
              {t("panels.dataIntelligence.promotionQueue")}
            </h4>
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                onClick={() =>
                  exportCsv(
                    "evidence-promotion-queue.csv",
                    promotionQueue,
                    promotionColumns,
                  )
                }
                variant="ghost"
              >
                {t("common.exportCsv")}
              </Button>
              <Button
                type="button"
                onClick={() =>
                  exportJson("evidence-promotion-queue.json", {
                    mode,
                    promotions: promotionQueue,
                    queue_scope: promotionQueueScope,
                    queue_run_id: promotionQueueRunId,
                    runId,
                  })
                }
                variant="ghost"
              >
                {t("common.exportJson")}
              </Button>
            </div>
          </div>
          {reviewCollaborationEnabled &&
          mode === "context" &&
          activePromotionForReview ? (
            <div className="mb-3 space-y-2">
              <ReviewPresenceSummary
                connectionError={promotionCollaboration.connectionError}
                participants={promotionCollaboration.participants}
                status={promotionCollaboration.status}
              />
              <ReviewLockNotice lock={promotionCollaboration.lock} />
              <p className="text-muted text-xs">
                {t("panels.reviewCollaboration.activeTarget", {
                  target: activePromotionForReview.metricId,
                })}
              </p>
            </div>
          ) : null}
          {promotionCandidatesQuery.isLoading && mode !== "context" ? (
            <p className="text-muted text-sm">
              {t("panels.dataIntelligence.promotionLoading")}
            </p>
          ) : null}
          {promotionCandidatesQuery.error && mode !== "context" ? (
            <ApiErrorAlert error={promotionCandidatesQuery.error} />
          ) : null}
          {promotionQueue.length === 0 ? (
            <p className="text-muted text-sm">
              {t("panels.dataIntelligence.noPromotionCandidates")}
            </p>
          ) : null}
          {renderSimpleList(
            promotionQueue,
            (candidate) => (
              <div
                key={candidate.promotionId}
                data-testid={`promotion-row-${candidate.promotionId}`}
                className={[
                  "bg-surface/50 border-line rounded-lg border p-2",
                  candidate.promotionId ===
                  activePromotionForReview?.promotionId
                    ? "border-accent/40 ring-accent/20 ring-1"
                    : "",
                ].join(" ")}
              >
                <p className="font-mono text-xs">
                  {candidate.metricId} {"->"} {candidate.connectorId} /{" "}
                  {candidate.datasetId}
                </p>
                <p className="text-muted text-xs">
                  {t("panels.dataIntelligence.promotionCandidateMeta", {
                    status: candidate.status,
                    confidence: formatPercent(candidate.confidence),
                    createdAt:
                      promotionCreatedAtUtc(candidate.createdAt) ??
                      t("common.unknown"),
                  })}
                </p>
                <div className="mt-2">
                  <Label
                    htmlFor={`${promotionReasonInputPrefix}-reason-${encodeURIComponent(candidate.promotionId)}`}
                    className="text-muted mb-1 block text-xs"
                  >
                    {t("panels.dataIntelligence.decisionReason")}
                  </Label>
                  <Input
                    id={`${promotionReasonInputPrefix}-reason-${encodeURIComponent(candidate.promotionId)}`}
                    type="text"
                    value={
                      promotionReasonDrafts[
                        promotionReasonDraftKey(
                          mode,
                          runId,
                          candidate.promotionId,
                        )
                      ] ?? ""
                    }
                    onChange={(event) => {
                      const reasonDraft = event.currentTarget.value;
                      const key = promotionReasonDraftKey(
                        mode,
                        runId,
                        candidate.promotionId,
                      );
                      setPromotionReasonDrafts((current) => ({
                        ...current,
                        [key]: reasonDraft,
                      }));
                    }}
                    disabled={!canReviewEvidence}
                    placeholder={t(
                      "panels.dataIntelligence.decisionReasonPlaceholder",
                    )}
                  />
                </div>
                <div className="mt-2 flex gap-2">
                  <Button
                    type="button"
                    disabled={
                      isDecisionPending(candidate.promotionId) ||
                      !canApprovePromotions ||
                      (candidate.promotionId ===
                        activePromotionForReview?.promotionId &&
                        promotionCollaboration.isLockedByAnother)
                    }
                    title={
                      !canApprovePromotions
                        ? t("common.accessDenied")
                        : candidate.promotionId ===
                              activePromotionForReview?.promotionId &&
                            promotionLockReason
                          ? promotionLockReason
                          : undefined
                    }
                    data-testid={`promotion-approve-${candidate.promotionId}`}
                    onClick={() =>
                      void requestPromotionDecision("approve", candidate)
                    }
                    className="text-success"
                    variant="ghost"
                  >
                    {t("panels.dataIntelligence.approve")}
                  </Button>
                  <Button
                    type="button"
                    disabled={
                      isDecisionPending(candidate.promotionId) ||
                      !canRejectPromotions ||
                      (candidate.promotionId ===
                        activePromotionForReview?.promotionId &&
                        promotionCollaboration.isLockedByAnother)
                    }
                    title={
                      !canRejectPromotions
                        ? t("common.accessDenied")
                        : candidate.promotionId ===
                              activePromotionForReview?.promotionId &&
                            promotionLockReason
                          ? promotionLockReason
                          : undefined
                    }
                    data-testid={`promotion-reject-${candidate.promotionId}`}
                    onClick={() =>
                      void requestPromotionDecision("reject", candidate)
                    }
                    className="text-danger"
                    variant="ghost"
                  >
                    {t("panels.dataIntelligence.reject")}
                  </Button>
                </div>
              </div>
            ),
            96,
          )}
          {approveError ? (
            <ApiErrorAlert
              title={t("panels.dataIntelligence.approveFailed")}
              error={approveError}
            />
          ) : null}
          {rejectError ? (
            <ApiErrorAlert
              title={t("panels.dataIntelligence.rejectFailed")}
              error={rejectError}
            />
          ) : null}
        </div>
      </EvidenceLayerCard>
    </div>
  );
}
