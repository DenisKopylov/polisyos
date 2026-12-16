import {
  createElement,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentType,
} from "react";
import { useParams } from "react-router-dom";

import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { useRunDetails } from "@/api/hooks/useRunDetails";
import {
  buildArtifactHref,
  resolveArtifactPreviewPayload,
} from "@/features/artifacts";
import { coreRunIdFromDetails } from "@/features/runs/routes/useRunDetailSummary";
import {
  parseRunConditionalTransportCandidateProjection,
  type RunConditionalTransportCandidateProjectionView,
  type RunDetailsView,
} from "@/api/validators";
import {
  RunHteExecutionSummary,
  RunPacketHteSummary,
  type PacketHteReviewScope,
} from "@/features/runs/components/RunHteExecutionSummary";
import { useAuthz } from "@/app/authz/AuthzProvider";
import {
  createAuthorityLocalStateEnvelopeFamily,
  type AuthorityLocalScope,
} from "@/app/offline/authorityLocalState";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { parseDecisionCardPayload } from "@/shared/lib/domain/decision";
import { formatNumber, formatPercent } from "@/shared/lib/utils";
import { exportCsv } from "@/shared/ui/dataExport";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import {
  markUiMilestone,
  measureUiLatency,
} from "@/shared/telemetry/performance";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  Input,
  Label,
  PanelSkeleton,
  Select,
} from "@polisyos/atlas-ui";
import { FeatureAsyncBoundary } from "@/shared/components/FeatureAsyncBoundary";
import {
  CausalGraphSvg,
  IdentificationOverlay,
  TransportOverlay,
  AdjustmentSetHighlight,
  NodeDetailPanel,
  EdgeDetailPanel,
  DirectedPathPreview,
  type CausalNodeData,
  type CausalEdgeData,
  type GraphInteractionState,
  type CausalNodeKind,
  type CausalPath,
  type LayoutAlgorithm,
  type OverlayMode,
  createCausalDraftIdentificationDisplay,
} from "@/features/causal";
import {
  ForestPlot,
  UncertaintyBand,
  DiDVisualization,
  SyntheticControlViz,
  RDDVisualization,
  BSTSVisualization,
  MetaLearnerViz,
} from "@/shared/charts";

// ---------------------------------------------------------------------------
// Stub: extract causal graph data from run artifacts
// In production this would come from a dedicated API endpoint or
// a well-known artifact kind. For now we look for the "causal_graph"
// artifact in the run details and parse its payload.
// ---------------------------------------------------------------------------

export type CausalArtifactPayload = {
  adjustmentSet: string[];
  edges: CausalEdgeData[];
  excludedUnresolvedEdgeCount?: number;
  methodData?: Record<string, unknown>;
  methodology?: string;
  nodes: CausalNodeData[];
  paths: CausalPath[];
};

const CAUSAL_NODE_KINDS: CausalNodeKind[] = [
  "treatment",
  "outcome",
  "confounder",
  "mediator",
  "collider",
  "instrument",
  "selection",
];

function buildPathLabel(
  nodeIds: string[],
  nodeMap: Map<string, CausalNodeData>,
) {
  return nodeIds
    .map((nodeId) => nodeMap.get(nodeId)?.label ?? nodeId)
    .join(" -> ");
}

function deriveDirectedEdgesAndTwoEdgeChains(
  nodes: CausalNodeData[],
  edges: CausalEdgeData[],
): CausalPath[] {
  const nodeMap = new Map(nodes.map((node) => [node.id, node]));
  const outgoing = new Map<string, CausalEdgeData[]>();
  for (const edge of edges) {
    const current = outgoing.get(edge.source) ?? [];
    current.push(edge);
    outgoing.set(edge.source, current);
  }

  const paths: CausalPath[] = edges.map((edge) => ({
    edgeIds: [edge.id],
    id: `edge:${edge.id}`,
    label: buildPathLabel([edge.source, edge.target], nodeMap),
    nodeIds: [edge.source, edge.target],
    type: "directed_edge",
  }));

  const seen = new Set(paths.map((path) => path.id));
  for (const first of edges) {
    for (const second of outgoing.get(first.target) ?? []) {
      if (second.target === first.source) {
        continue;
      }
      const pathId = `chain2:${first.id}:${second.id}`;
      if (seen.has(pathId)) {
        continue;
      }
      paths.push({
        edgeIds: [first.id, second.id],
        id: pathId,
        label: buildPathLabel(
          [first.source, first.target, second.target],
          nodeMap,
        ),
        nodeIds: [first.source, first.target, second.target],
        type: "two_edge_directed_chain",
      });
      seen.add(pathId);
    }
  }

  return paths;
}

function asCandidateCausalGraph(
  graph: CausalArtifactPayload,
): CausalArtifactPayload {
  const edgeIdCounts = new Map<string, number>();
  for (const edge of graph.edges) {
    edgeIdCounts.set(edge.id, (edgeIdCounts.get(edge.id) ?? 0) + 1);
  }
  const nodeIdCounts = new Map<string, number>();
  for (const node of graph.nodes) {
    nodeIdCounts.set(node.id, (nodeIdCounts.get(node.id) ?? 0) + 1);
  }
  const resolvedEdges = graph.edges.filter(
    (edge) =>
      edgeIdCounts.get(edge.id) === 1 &&
      nodeIdCounts.get(edge.source) === 1 &&
      nodeIdCounts.get(edge.target) === 1,
  );
  const nodes = graph.nodes.map(({ description, id, kind, label }) => ({
    description,
    id,
    kind,
    label,
  }));
  const edges = resolvedEdges.map(
    ({ id, source, target }): CausalEdgeData => ({
      id,
      source,
      status: createCausalDraftIdentificationDisplay("unidentified"),
      target,
    }),
  );
  return {
    adjustmentSet: [],
    edges,
    excludedUnresolvedEdgeCount: graph.edges.length - resolvedEdges.length,
    nodes,
    paths: deriveDirectedEdgesAndTwoEdgeChains(nodes, edges),
  };
}

function extractCausalGraph(
  run:
    | {
        artifacts?: Array<{ kind?: string; payload?: unknown }> | null;
      }
    | Record<string, unknown>
    | null
    | undefined,
): CausalArtifactPayload | null {
  const artifacts = Array.isArray(
    (run as { artifacts?: unknown } | null | undefined)?.artifacts,
  )
    ? ((run as { artifacts: Array<{ kind?: string; payload?: unknown }> })
        .artifacts ?? [])
    : [];
  if (artifacts.length === 0) {
    return null;
  }

  const graphArtifact = artifacts.find(
    (a) => a.kind === "causal_graph" || a.kind === "causal_dag",
  );
  if (!graphArtifact?.payload || typeof graphArtifact.payload !== "object") {
    return null;
  }
  const p = graphArtifact.payload as Record<string, unknown>;
  const nodes = Array.isArray(p.nodes) ? (p.nodes as CausalNodeData[]) : [];
  const edges = Array.isArray(p.edges) ? (p.edges as CausalEdgeData[]) : [];
  const adjustmentSet = Array.isArray(p.adjustment_set)
    ? p.adjustment_set.filter(
        (value): value is string => typeof value === "string",
      )
    : nodes.filter((node) => node.inAdjustmentSet).map((node) => node.id);

  return asCandidateCausalGraph({
    adjustmentSet,
    edges,
    methodology: (p.methodology as string) ?? undefined,
    methodData: (p.method_data as Record<string, unknown>) ?? undefined,
    nodes,
    paths: [],
  });
}

function buildFallbackCausalGraph(): CausalArtifactPayload {
  const nodes: CausalNodeData[] = [
    {
      id: "policy",
      kind: "treatment",
      label: "Policy",
    },
    {
      id: "outcome",
      kind: "outcome",
      label: "Outcome",
    },
  ];
  const edges: CausalEdgeData[] = [
    {
      id: "policy-outcome",
      source: "policy",
      status: createCausalDraftIdentificationDisplay("unidentified"),
      target: "outcome",
    },
  ];

  return {
    adjustmentSet: [],
    edges,
    nodes,
    paths: deriveDirectedEdgesAndTwoEdgeChains(nodes, edges),
  };
}

function nextDraftId(label: string, existingIds: Set<string>) {
  const base =
    label
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") || "node";
  let candidate = base;
  let index = 2;
  while (existingIds.has(candidate)) {
    candidate = `${base}-${index}`;
    index += 1;
  }
  return candidate;
}

type StoredCausalNode = Readonly<{
  description?: string;
  id: string;
  kind: CausalNodeKind;
  label: string;
}>;

type StoredCausalEdge = Readonly<{
  id: string;
  source: string;
  target: string;
}>;

type StoredCausalGraph = Readonly<{
  edges: StoredCausalEdge[];
  nodes: StoredCausalNode[];
}>;

type CausalDraftStorage = Readonly<{
  getItem: (key: string) => string | null;
  removeItem: (key: string) => void;
  setItem: (key: string, value: string) => void;
}>;

const CAUSAL_DRAFT_FAMILY = "causal-draft" as const;
const CAUSAL_DRAFT_TTL_MS = 24 * 60 * 60 * 1_000;

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function hasExactKeys(value: Record<string, unknown>, keys: string[]) {
  const actual = Object.keys(value).sort();
  const expected = [...keys].sort();
  return (
    actual.length === expected.length &&
    actual.every((key, index) => key === expected[index])
  );
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function parseStoredCausalNode(value: unknown): StoredCausalNode | null {
  if (!isRecord(value)) {
    return null;
  }
  const hasDescription = Object.hasOwn(value, "description");
  if (
    !hasExactKeys(
      value,
      hasDescription
        ? ["description", "id", "kind", "label"]
        : ["id", "kind", "label"],
    ) ||
    !isNonEmptyString(value.id) ||
    !isNonEmptyString(value.label) ||
    !CAUSAL_NODE_KINDS.includes(value.kind as CausalNodeKind) ||
    (hasDescription && typeof value.description !== "string")
  ) {
    return null;
  }
  return {
    ...(hasDescription ? { description: value.description as string } : {}),
    id: value.id,
    kind: value.kind as CausalNodeKind,
    label: value.label,
  };
}

function parseStoredCausalEdge(value: unknown): StoredCausalEdge | null {
  if (
    !isRecord(value) ||
    !hasExactKeys(value, ["id", "source", "target"]) ||
    !isNonEmptyString(value.id) ||
    !isNonEmptyString(value.source) ||
    !isNonEmptyString(value.target)
  ) {
    return null;
  }
  return { id: value.id, source: value.source, target: value.target };
}

function parseStoredCausalGraph(value: unknown): StoredCausalGraph | null {
  if (
    !isRecord(value) ||
    !hasExactKeys(value, ["edges", "nodes"]) ||
    !Array.isArray(value.nodes) ||
    !Array.isArray(value.edges)
  ) {
    return null;
  }
  const nodes: StoredCausalNode[] = [];
  const nodeIds = new Set<string>();
  for (const candidate of value.nodes) {
    const node = parseStoredCausalNode(candidate);
    if (!node || nodeIds.has(node.id)) {
      return null;
    }
    nodes.push(node);
    nodeIds.add(node.id);
  }
  const edges: StoredCausalEdge[] = [];
  const edgeIds = new Set<string>();
  for (const candidate of value.edges) {
    const edge = parseStoredCausalEdge(candidate);
    if (
      !edge ||
      edgeIds.has(edge.id) ||
      !nodeIds.has(edge.source) ||
      !nodeIds.has(edge.target)
    ) {
      return null;
    }
    edges.push(edge);
    edgeIds.add(edge.id);
  }
  return { edges, nodes };
}

function encodeStoredCausalGraph(
  graph: CausalArtifactPayload,
): StoredCausalGraph | null {
  const projected: StoredCausalGraph = {
    edges: graph.edges.map(({ id, source, target }) => ({
      id,
      source,
      target,
    })),
    nodes: graph.nodes.map(({ description, id, kind, label }) => ({
      ...(description === undefined ? {} : { description }),
      id,
      kind,
      label,
    })),
  };
  return parseStoredCausalGraph(projected);
}

function decodeStoredCausalGraph(value: unknown): CausalArtifactPayload | null {
  const stored = parseStoredCausalGraph(value);
  if (!stored) {
    return null;
  }
  const nodes: CausalNodeData[] = stored.nodes.map((node) => ({ ...node }));
  const edges: CausalEdgeData[] = stored.edges.map((edge) => ({
    ...edge,
    status: createCausalDraftIdentificationDisplay("unidentified"),
  }));
  return {
    adjustmentSet: [],
    edges,
    nodes,
    paths: deriveDirectedEdgesAndTwoEdgeChains(nodes, edges),
  };
}

function browserCausalDraftStorage(): CausalDraftStorage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

export function createCausalDraftPersistence(config?: {
  clock?: () => Date;
  storage?: () => CausalDraftStorage | null;
}) {
  const owner = createAuthorityLocalStateEnvelopeFamily({
    clock: config?.clock ?? (() => new Date()),
    codec: {
      decode: decodeStoredCausalGraph,
      encode: encodeStoredCausalGraph,
    },
    family: CAUSAL_DRAFT_FAMILY,
    ttlMs: CAUSAL_DRAFT_TTL_MS,
    version: 1,
  });
  const storageResolver = config?.storage ?? browserCausalDraftStorage;

  function resolveStorage(): CausalDraftStorage | null {
    try {
      return storageResolver();
    } catch {
      return null;
    }
  }

  function key(scope: AuthorityLocalScope | null | undefined, runId: string) {
    return owner.key({ scope, slot: runId });
  }

  function read(
    scope: AuthorityLocalScope | null | undefined,
    runId: string,
  ): CausalArtifactPayload | null {
    const physicalKey = key(scope, runId);
    if (!physicalKey) {
      return null;
    }
    try {
      const raw = resolveStorage()?.getItem(physicalKey);
      if (!raw) {
        return null;
      }
      return owner.decode({
        envelope: JSON.parse(raw) as unknown,
        fallback: null,
        scope,
        slot: runId,
      });
    } catch {
      return null;
    }
  }

  function write(
    scope: AuthorityLocalScope | null | undefined,
    runId: string,
    graph: CausalArtifactPayload,
  ): boolean {
    const issued = owner.encode({ scope, slot: runId, value: graph });
    if (!issued) {
      return false;
    }
    const storage = resolveStorage();
    if (!storage) {
      return false;
    }
    try {
      storage.setItem(issued.key, JSON.stringify(issued.envelope));
      return true;
    } catch {
      return false;
    }
  }

  function remove(
    scope: AuthorityLocalScope | null | undefined,
    runId: string,
  ): boolean {
    const physicalKey = key(scope, runId);
    if (!physicalKey) {
      return false;
    }
    try {
      const storage = resolveStorage();
      if (!storage) {
        return false;
      }
      storage.removeItem(physicalKey);
      return true;
    } catch {
      return false;
    }
  }

  return Object.freeze({ key, read, remove, write });
}

const causalDraftPersistence = createCausalDraftPersistence();

function readStoredCausalDraft(
  scope: AuthorityLocalScope | null | undefined,
  runId: string,
) {
  return causalDraftPersistence.read(scope, runId);
}

function writeStoredCausalDraft(
  scope: AuthorityLocalScope | null | undefined,
  runId: string,
  graph: CausalArtifactPayload,
) {
  return causalDraftPersistence.write(scope, runId, graph);
}

function removeStoredCausalDraft(
  scope: AuthorityLocalScope | null | undefined,
  runId: string,
) {
  return causalDraftPersistence.remove(scope, runId);
}

// ---------------------------------------------------------------------------
// Method visualization dispatcher
// ---------------------------------------------------------------------------

function MethodVisualization({
  methodology,
  data,
}: {
  methodology?: string;
  data?: Record<string, unknown>;
}) {
  const { t } = useI18n();
  if (!methodology || !data) return null;
  const visualizationData = data as Record<string, unknown>;
  const renderVisualization = (
    Component: ComponentType<Record<string, unknown>>,
  ) => createElement(Component, visualizationData);

  switch (methodology) {
    case "did":
    case "difference_in_differences":
      return renderVisualization(
        DiDVisualization as unknown as ComponentType<Record<string, unknown>>,
      );
    case "synthetic_control":
    case "sc":
      return renderVisualization(
        SyntheticControlViz as unknown as ComponentType<
          Record<string, unknown>
        >,
      );
    case "rdd":
    case "regression_discontinuity":
      return renderVisualization(
        RDDVisualization as unknown as ComponentType<Record<string, unknown>>,
      );
    case "bsts":
    case "bayesian_structural_time_series":
      return renderVisualization(
        BSTSVisualization as unknown as ComponentType<Record<string, unknown>>,
      );
    case "meta_learner":
    case "cate":
      return renderVisualization(
        MetaLearnerViz as unknown as ComponentType<Record<string, unknown>>,
      );
    case "forest_plot":
    case "meta_analysis":
      return renderVisualization(
        ForestPlot as unknown as ComponentType<Record<string, unknown>>,
      );
    default:
      return (
        <Card className="p-4">
          <p className="text-muted text-sm">
            {t("pages.runs.causal.methodUnavailable", { methodology })}
          </p>
        </Card>
      );
  }
}

// ---------------------------------------------------------------------------
// Main tab content
// ---------------------------------------------------------------------------

function ConditionalTransportCandidateSummary({
  projection,
}: {
  projection: RunConditionalTransportCandidateProjectionView | null;
}) {
  const { t } = useI18n();
  if (!projection) {
    return null;
  }

  const dispositionLabel = {
    not_run: t("conditionalTransport.disposition.notRun"),
    completed: t("conditionalTransport.disposition.completed"),
    partial: t("conditionalTransport.disposition.partial"),
    unsupported: t("conditionalTransport.disposition.unsupported"),
    error: t("conditionalTransport.disposition.error"),
  }[projection.candidate_disposition];
  const fields = [
    {
      key: "profile",
      label: t("conditionalTransport.profile"),
      value:
        projection.requested_profile_id +
        " · " +
        projection.requested_profile_revision,
    },
    {
      key: "selection",
      label: t("conditionalTransport.selectionIdentity"),
      value: projection.selection_identity,
    },
    {
      key: "proposals",
      label: t("conditionalTransport.proposalCount"),
      value: formatNumber(projection.proposal_count),
    },
    {
      key: "evaluations",
      label: t("conditionalTransport.memberEvaluationCount"),
      value: formatNumber(projection.member_evaluation_count),
    },
    {
      key: "completed-valid",
      label: t("conditionalTransport.completedValidMemberCount"),
      value: formatNumber(projection.completed_valid_member_count),
    },
    {
      key: "identified-fraction",
      label: t("conditionalTransport.identifiedMemberFraction"),
      value:
        projection.identified_member_fraction === null
          ? t("conditionalTransport.fractionUnavailable")
          : formatPercent(projection.identified_member_fraction, {
              maximumFractionDigits: 1,
            }),
    },
    {
      key: "currentness",
      label: t("conditionalTransport.sourceCurrentness"),
      value: t("conditionalTransport.unknown"),
    },
    {
      key: "reason",
      label: t("conditionalTransport.reasonCode"),
      value: projection.reason_code ?? t("conditionalTransport.noReasonCode"),
    },
  ];

  return (
    <section
      aria-labelledby="conditional-transport-candidate-title"
      className="border-line bg-panel rounded-xl border p-4"
      data-testid="conditional-transport-candidate-summary"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3
            className="text-base font-semibold"
            id="conditional-transport-candidate-title"
          >
            {t("conditionalTransport.title")}
          </h3>
          <p className="text-muted mt-1 text-sm">
            {t("conditionalTransport.candidateOnly")}
          </p>
        </div>
        <Badge kind="warn">{dispositionLabel}</Badge>
      </div>

      <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-2">
        {fields.map((field) => (
          <div className="min-w-0" key={field.key}>
            <dt className="text-muted text-xs font-semibold">{field.label}</dt>
            <dd className="mt-1 break-all">{field.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

type CandidateCausalReportRef = {
  artifact_id: string;
  kind: string;
  media_type: string;
  manifest_profile_sha256: string;
};

function CandidateCausalSourceRefField({
  label,
  reference,
}: {
  label: string;
  reference: CandidateCausalReportRef;
}) {
  return (
    <div className="min-w-0">
      <dt className="text-muted text-xs font-semibold">{label}</dt>
      <dd className="mt-1 break-all">
        <a
          className="underline decoration-dotted underline-offset-2"
          href={buildArtifactHref(reference.artifact_id, {
            artifactRef: reference,
          })}
        >
          <code>
            {reference.artifact_id}@{reference.manifest_profile_sha256}
          </code>
        </a>
      </dd>
    </div>
  );
}

function CandidateCausalReportSummary({
  runId,
  packetRef,
}: {
  runId: string;
  packetRef: CandidateCausalReportRef;
}) {
  const { t } = useI18n();
  const query = useArtifactContent(packetRef, {
    candidateCausalPreview: "only",
    enabled: true,
    maxBytes: 256 * 1024,
  });
  const responseIsCurrent =
    query.isSuccess &&
    query.isFetchedAfterMount &&
    !query.isFetching &&
    !query.isPaused &&
    !query.isPlaceholderData;
  const artifact = responseIsCurrent ? query.data?.artifact : null;
  if (artifact?.kind !== "scientist.decision_packet") {
    return null;
  }

  const decision = parseDecisionCardPayload(
    resolveArtifactPreviewPayload(artifact),
  );
  const causalReport =
    decision?.candidateCausalOnly === true ? decision.causalReport : undefined;
  const basis = causalReport?.selectedBasis;
  if (!causalReport || !basis) {
    return null;
  }

  const interval = basis.interval;
  const measurement = basis.measurement;
  const point = causalReport.pointEstimate;
  const chart =
    point !== null &&
    interval !== undefined &&
    interval.semantics === "confidence_interval" &&
    interval.level !== null &&
    Number.isFinite(interval.lower) &&
    Number.isFinite(interval.upper) &&
    interval.lower <= point &&
    point <= interval.upper
      ? {
          estimate: point,
          bands: [
            {
              lower: interval.lower,
              upper: interval.upper,
              level: interval.level,
            },
          ],
        }
      : null;
  const estimateText =
    point === null
      ? t("pages.artifacts.decisionCard.causalReportEstimateUnavailable")
      : formatNumber(point, {
          maximumFractionDigits: 4,
          minimumFractionDigits: 3,
        });
  const intervalText = interval
    ? `${formatNumber(interval.lower, { maximumFractionDigits: 4 })} – ${formatNumber(interval.upper, { maximumFractionDigits: 4 })}${interval.level === null ? ` (${t("pages.artifacts.decisionCard.levelUnknown")})` : ` (${formatPercent(interval.level, { maximumFractionDigits: 1 })})`}`
    : t("common.unavailable");
  const csvRow = {
    active_temporal_scope_status: "not_established",
    authority_scope: "descriptive_candidate_only",
    confidence_interval_lower: interval?.lower ?? null,
    confidence_interval_level: interval?.level ?? null,
    confidence_interval_semantics: interval?.semantics ?? null,
    confidence_interval_status: interval ? "reported" : "not_reported",
    confidence_interval_upper: interval?.upper ?? null,
    controls: basis.controls,
    inference_method: basis.inferenceMethod,
    limitations: causalReport.limitations.join(" | "),
    method: basis.method,
    outcome_population_ref: measurement?.populationRef ?? "",
    outcome_temporal_granularity: measurement?.temporalGranularity ?? "",
    outcome_time_support: measurement?.timeSupport ?? "",
    outcome_unit: measurement?.unitId ?? "",
    outcome_unit_scale_to_unit: measurement?.scaleToUnit ?? "",
    outcome_unit_status: measurement ? "source_declared" : "not_established",
    outcome_representation_artifact_id:
      measurement?.representation.artifact_id ?? "",
    outcome_representation_kind: measurement?.representation.kind ?? "",
    outcome_representation_media_type:
      measurement?.representation.media_type ?? "",
    outcome_representation_manifest_profile_sha256:
      measurement?.representation.manifest_profile_sha256 ?? "",
    outcome_semantic_definition_artifact_id:
      measurement?.semanticDefinition.artifact_id ?? "",
    outcome_semantic_definition_kind:
      measurement?.semanticDefinition.kind ?? "",
    outcome_semantic_definition_media_type:
      measurement?.semanticDefinition.media_type ?? "",
    outcome_semantic_definition_manifest_profile_sha256:
      measurement?.semanticDefinition.manifest_profile_sha256 ?? "",
    outcome_null_effect: measurement?.nullEffect ?? null,
    outcome_null_rejected: measurement?.nullRejected ?? null,
    point_estimate: point,
    point_estimate_status: point === null ? "not_reported" : "reported",
    post_periods: basis.postPeriods,
    pre_periods: basis.prePeriods,
    report_manifest_profile_sha256: basis.report.manifest_profile_sha256,
    report_status: causalReport.status ?? "",
    report_status_reason: causalReport.statusReason ?? "",
    report_artifact_id: basis.report.artifact_id,
    report_kind: basis.report.kind,
    report_media_type: basis.report.media_type,
    method_result_artifact_id: basis.methodResult.artifact_id,
    method_result_kind: basis.methodResult.kind,
    method_result_media_type: basis.methodResult.media_type,
    method_result_manifest_profile_sha256:
      basis.methodResult.manifest_profile_sha256,
    observational_source_artifact_id: basis.observation.artifact_id,
    observational_source_kind: basis.observation.kind,
    observational_source_media_type: basis.observation.media_type,
    observational_source_manifest_profile_sha256:
      basis.observation.manifest_profile_sha256,
    selected_packet_artifact_id: packetRef.artifact_id,
    selected_packet_kind: packetRef.kind,
    selected_packet_media_type: packetRef.media_type,
    selected_packet_manifest_profile_sha256: packetRef.manifest_profile_sha256,
    source_currentness_status: "not_established",
    treated: basis.treated,
  };
  const csvColumnKeys = [
    "authority_scope",
    "selected_packet_artifact_id",
    "selected_packet_kind",
    "selected_packet_media_type",
    "selected_packet_manifest_profile_sha256",
    "report_artifact_id",
    "report_kind",
    "report_media_type",
    "report_manifest_profile_sha256",
    "report_status",
    "report_status_reason",
    "point_estimate_status",
    "point_estimate",
    "confidence_interval_status",
    "confidence_interval_semantics",
    "confidence_interval_lower",
    "confidence_interval_upper",
    "confidence_interval_level",
    "outcome_unit_status",
    "outcome_unit",
    "outcome_unit_scale_to_unit",
    "outcome_representation_artifact_id",
    "outcome_representation_kind",
    "outcome_representation_media_type",
    "outcome_representation_manifest_profile_sha256",
    "outcome_semantic_definition_artifact_id",
    "outcome_semantic_definition_kind",
    "outcome_semantic_definition_media_type",
    "outcome_semantic_definition_manifest_profile_sha256",
    "outcome_population_ref",
    "outcome_time_support",
    "outcome_temporal_granularity",
    "outcome_null_effect",
    "outcome_null_rejected",
    "method",
    "inference_method",
    "treated",
    "controls",
    "pre_periods",
    "post_periods",
    "method_result_artifact_id",
    "method_result_kind",
    "method_result_media_type",
    "method_result_manifest_profile_sha256",
    "observational_source_artifact_id",
    "observational_source_kind",
    "observational_source_media_type",
    "observational_source_manifest_profile_sha256",
    "source_currentness_status",
    "active_temporal_scope_status",
    "limitations",
  ] as const satisfies ReadonlyArray<keyof typeof csvRow>;
  const csvColumns = csvColumnKeys.map((key) => ({
    key,
    header: key,
    exportValue: (row: typeof csvRow) => row[key],
  }));

  return (
    <section
      aria-labelledby="candidate-causal-report-title"
      className="border-line bg-panel rounded-xl border p-4"
      data-testid="candidate-causal-report-summary"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3
            className="text-base font-semibold"
            id="candidate-causal-report-title"
          >
            {t("pages.runs.causal.candidateReport.title")}
          </h3>
          <p className="text-muted mt-1 text-sm">
            {t("pages.runs.causal.candidateReport.candidateOnly")}
          </p>
        </div>
        <Button
          type="button"
          variant="ghost"
          onClick={() =>
            exportCsv(
              `candidate-causal-report-${runId.replace(/[^a-zA-Z0-9._-]/gu, "_")}.csv`,
              [csvRow],
              [...csvColumns],
            )
          }
        >
          {t("common.exportCsv")}
        </Button>
      </div>

      <p className="text-muted mt-3 text-sm">
        {measurement
          ? t("pages.runs.causal.candidateReport.sourceDeclaredUnit", {
              unit: measurement.unitId,
              scale: measurement.scaleToUnit,
            })
          : t("pages.runs.causal.candidateReport.unitNotEstablished")}
      </p>
      <p className="text-muted mt-1 text-sm">
        {t("pages.runs.causal.candidateReport.timeNotEstablished")}
      </p>
      <p className="text-muted mt-1 text-sm">
        {t("pages.runs.causal.candidateReport.sourceCurrentnessNotEstablished")}
      </p>

      {chart ? (
        <div data-testid="candidate-causal-report-chart" className="mt-4">
          <UncertaintyBand
            estimate={chart.estimate}
            bands={chart.bands}
            label={t("pages.runs.causal.candidateReport.estimate")}
            unit={measurement?.unitId ?? ""}
            height={84}
          />
        </div>
      ) : null}

      <div className="mt-4 overflow-x-auto">
        <table
          className="w-full border-collapse text-left text-sm"
          data-testid="candidate-causal-report-table"
        >
          <thead>
            <tr className="border-line border-b">
              <th className="px-2 py-2" scope="col">
                {t("pages.runs.causal.candidateReport.estimate")}
              </th>
              <th className="px-2 py-2" scope="col">
                {interval?.level === null || !interval
                  ? t("pages.artifacts.decisionCard.reportedIntervals")
                  : t("pages.runs.causal.candidateReport.confidenceInterval", {
                      level: formatPercent(interval.level, {
                        maximumFractionDigits: 1,
                      }),
                    })}
              </th>
              <th className="px-2 py-2" scope="col">
                {t("pages.runs.causal.candidateReport.treated")}
              </th>
              <th className="px-2 py-2" scope="col">
                {t("pages.runs.causal.candidateReport.controls")}
              </th>
              <th className="px-2 py-2" scope="col">
                {t("pages.runs.causal.candidateReport.prePeriods")}
              </th>
              <th className="px-2 py-2" scope="col">
                {t("pages.runs.causal.candidateReport.postPeriods")}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td className="px-2 py-2" data-testid="candidate-point-estimate">
                {estimateText}
              </td>
              <td
                className="px-2 py-2"
                data-testid="candidate-confidence-interval"
              >
                {intervalText}
              </td>
              <td className="px-2 py-2">{formatNumber(basis.treated)}</td>
              <td className="px-2 py-2">{formatNumber(basis.controls)}</td>
              <td className="px-2 py-2">{formatNumber(basis.prePeriods)}</td>
              <td className="px-2 py-2">{formatNumber(basis.postPeriods)}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-2">
        <div className="min-w-0">
          <dt className="text-muted text-xs font-semibold">
            {t("pages.runs.causal.candidateReport.status")}
          </dt>
          <dd className="mt-1 break-all">
            {causalReport.status ?? t("common.unavailable")}
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-muted text-xs font-semibold">
            {t("pages.runs.causal.candidateReport.method")}
          </dt>
          <dd className="mt-1 break-all">
            <code>{basis.method}</code>
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-muted text-xs font-semibold">
            {t("pages.runs.causal.candidateReport.inferenceMethod")}
          </dt>
          <dd className="mt-1 break-all">
            <code>{basis.inferenceMethod}</code>
          </dd>
        </div>
        {causalReport.statusReason ? (
          <div className="min-w-0">
            <dt className="text-muted text-xs font-semibold">
              {t("pages.runs.causal.candidateReport.statusReason")}
            </dt>
            <dd className="mt-1 break-all">{causalReport.statusReason}</dd>
          </div>
        ) : null}
        <CandidateCausalSourceRefField
          label={t("pages.runs.causal.candidateReport.selectedPacket")}
          reference={packetRef}
        />
        <CandidateCausalSourceRefField
          label={t("pages.runs.causal.candidateReport.sourceReport")}
          reference={basis.report}
        />
        <CandidateCausalSourceRefField
          label={t("pages.runs.causal.candidateReport.methodResult")}
          reference={basis.methodResult}
        />
        <CandidateCausalSourceRefField
          label={t("pages.runs.causal.candidateReport.observationalSource")}
          reference={basis.observation}
        />
        {measurement ? (
          <>
            <CandidateCausalSourceRefField
              label={t("pages.runs.causal.candidateReport.representation")}
              reference={measurement.representation}
            />
            <CandidateCausalSourceRefField
              label={t("pages.runs.causal.candidateReport.semanticDefinition")}
              reference={measurement.semanticDefinition}
            />
          </>
        ) : null}
      </dl>

      {causalReport.limitations.length > 0 ? (
        <div className="mt-4">
          <h4 className="text-muted text-xs font-semibold">
            {t("pages.runs.causal.candidateReport.limitations")}
          </h4>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
            {causalReport.limitations.map((limitation) => (
              <li key={limitation}>{limitation}</li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  );
}

const INITIAL_GRAPH_INTERACTION: GraphInteractionState = {
  selectedNodeId: null,
  selectedEdgeId: null,
  hoveredNodeId: null,
  hoveredEdgeId: null,
  focusedNodeId: null,
};

function CausalTabContent({
  runId,
  scope,
  packetReviewScope,
}: {
  runId: string;
  scope: AuthorityLocalScope | null;
  packetReviewScope: PacketHteReviewScope | null;
}) {
  const { t } = useI18n();
  const runDetailsQuery = useRunDetails(runId, { resolveCurrentAlias: true });
  const cachedRun = runDetailsQuery.data?.run;
  const resolvingCurrentAlias =
    typeof cachedRun?.run_id === "string" &&
    cachedRun.run_id !== runId &&
    runDetailsQuery.isFetching;
  const run =
    !runDetailsQuery.isError && !resolvingCurrentAlias
      ? (cachedRun ?? null)
      : null;
  const coreRunId = coreRunIdFromDetails(run);
  const runDetails = run as RunDetailsView | undefined;
  const methodExecutionSelection = runDetails?.method_execution_selection;
  const committedTemporalScope = useMaybeTemporalCursor()?.committedScope;
  const decisionPackets = runDetails?.root_artifacts?.filter(
    ({ kind }) => kind === "scientist.decision_packet",
  );
  const selectedPacket =
    decisionPackets?.length === 1 ? decisionPackets[0] : undefined;
  const packetHte =
    packetReviewScope &&
    runDetailsQuery.isSuccess &&
    !runDetailsQuery.isFetching &&
    !runDetailsQuery.isPaused &&
    !runDetailsQuery.isPlaceholderData &&
    !committedTemporalScope &&
    coreRunId === runId &&
    runDetails?.status === "completed" &&
    runDetails.tenant_id === packetReviewScope.tenantId &&
    runDetails.cell_id === packetReviewScope.cellId &&
    selectedPacket?.media_type === "application/json" &&
    selectedPacket.manifest_profile_sha256 ? (
      <RunPacketHteSummary
        runId={runId}
        scope={packetReviewScope}
        packetRef={{
          ...selectedPacket,
          manifest_profile_sha256: selectedPacket.manifest_profile_sha256,
        }}
      />
    ) : null;
  const packetCausalReport =
    packetReviewScope &&
    runDetailsQuery.isSuccess &&
    !runDetailsQuery.isFetching &&
    !runDetailsQuery.isPaused &&
    !runDetailsQuery.isPlaceholderData &&
    !committedTemporalScope &&
    coreRunId === runId &&
    runDetails?.status === "completed" &&
    runDetails.tenant_id === packetReviewScope.tenantId &&
    runDetails.cell_id === packetReviewScope.cellId &&
    selectedPacket?.media_type === "application/json" &&
    selectedPacket.manifest_profile_sha256 ? (
      <CandidateCausalReportSummary
        runId={runId}
        packetRef={{
          ...selectedPacket,
          manifest_profile_sha256: selectedPacket.manifest_profile_sha256,
        }}
      />
    ) : null;
  const conditionalTransportCandidate =
    parseRunConditionalTransportCandidateProjection(
      runDetails?.conditional_transport_candidate,
    );
  const graph = useMemo(
    () => (coreRunId ? extractCausalGraph(run) : null),
    [coreRunId, run],
  );
  const storedDraft = useMemo(
    () => (graph ? null : readStoredCausalDraft(scope, runId)),
    [graph, runId, scope],
  );
  const sourceGraph = useMemo(
    () => graph ?? storedDraft ?? buildFallbackCausalGraph(),
    [graph, storedDraft],
  );

  const [layout, setLayout] = useState<LayoutAlgorithm>("hierarchical");
  const [overlay, setOverlay] = useState<OverlayMode>("none");
  const [adversarialMode, setAdversarialMode] = useState(false);
  const [draftGraph, setDraftGraph] =
    useState<CausalArtifactPayload>(sourceGraph);
  const [persistenceDirty, setPersistenceDirty] = useState(false);
  const [draftNodeLabel, setDraftNodeLabel] = useState("");
  const [draftNodeKind, setDraftNodeKind] =
    useState<CausalNodeKind>("confounder");
  const [draftEdgeSource, setDraftEdgeSource] = useState("policy");
  const [draftEdgeTarget, setDraftEdgeTarget] = useState("outcome");
  const [graphInteraction, setGraphInteraction] =
    useState<GraphInteractionState>(INITIAL_GRAPH_INTERACTION);
  const [selectedPathId, setSelectedPathId] = useState<string | null>(null);
  const edgeSelectionFocusRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    setDraftGraph(sourceGraph);
    setPersistenceDirty(false);
    setGraphInteraction(INITIAL_GRAPH_INTERACTION);
    edgeSelectionFocusRef.current = null;
    setDraftEdgeSource(sourceGraph.nodes[0]?.id ?? "");
    setDraftEdgeTarget(
      sourceGraph.nodes[1]?.id ?? sourceGraph.nodes[0]?.id ?? "",
    );
  }, [sourceGraph]);

  useEffect(() => {
    if (runDetailsQuery.isLoading || resolvingCurrentAlias) {
      return;
    }
    if (!scope) {
      return;
    }
    if (graph) {
      removeStoredCausalDraft(scope, runId);
      return;
    }
    if (persistenceDirty) {
      writeStoredCausalDraft(scope, runId, draftGraph);
    }
  }, [
    draftGraph,
    graph,
    persistenceDirty,
    resolvingCurrentAlias,
    runDetailsQuery.isLoading,
    runId,
    scope,
  ]);

  useEffect(() => {
    if (!draftGraph) {
      return;
    }
    markUiMilestone("runs.causal.ready", {
      routeId: "runs.detail.causal",
      surface: "causal",
    });
    measureUiLatency({
      context: {
        routeId: "runs.detail.causal",
        surface: "causal",
      },
      endMark: "runs.causal.ready",
      metric: "time_to_causal_ms",
    });
  }, [draftGraph]);

  if (runDetailsQuery.isLoading || resolvingCurrentAlias) {
    return <PanelSkeleton rows={6} />;
  }

  if (!draftGraph || draftGraph.nodes.length === 0) {
    return (
      <div className="space-y-6">
        <RunHteExecutionSummary projection={methodExecutionSelection} />
        {packetHte}
        {packetCausalReport}
        <ConditionalTransportCandidateSummary
          projection={conditionalTransportCandidate}
        />
        <EmptyState title={t("causal.title")} body={t("causal.empty")} />
      </div>
    );
  }

  const selectedNode = graphInteraction.selectedNodeId
    ? (draftGraph.nodes.find(
        (node) => node.id === graphInteraction.selectedNodeId,
      ) ?? null)
    : null;
  const selectedEdge = graphInteraction.selectedEdgeId
    ? (draftGraph.edges.find(
        (edge) => edge.id === graphInteraction.selectedEdgeId,
      ) ?? null)
    : null;
  const selectedPath = selectedPathId
    ? (draftGraph.paths.find((path) => path.id === selectedPathId) ?? null)
    : null;
  const highlightedEdges = adversarialMode
    ? draftGraph.edges
        .filter((edge) => edge.status.label !== "identified")
        .map((edge) => edge.id)
    : (selectedPath?.edgeIds ?? []);

  return (
    <div className="space-y-6">
      <RunHteExecutionSummary projection={methodExecutionSelection} />
      {packetHte}
      {packetCausalReport}
      <ConditionalTransportCandidateSummary
        projection={conditionalTransportCandidate}
      />
      <Card className="space-y-4" data-testid="causal-atlas-editor">
        <div className="panel-header">
          <div>
            <p className="eyebrow">{t("phase32.causal.eyebrow")}</p>
            <h3>{t("phase32.causal.title")}</h3>
            <p className="topbar-subtitle mt-2">{t("phase32.causal.body")}</p>
          </div>
          <Badge kind="warn">{t("phase32.causal.draft")}</Badge>
        </div>

        <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_auto]">
          <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_12rem_auto]">
            <div>
              <Label htmlFor="causal-node-label">
                {t("phase32.causal.nodeLabel")}
              </Label>
              <Input
                id="causal-node-label"
                value={draftNodeLabel}
                onChange={(event) => setDraftNodeLabel(event.target.value)}
                placeholder={t("phase32.causal.nodePlaceholder")}
              />
            </div>
            <div>
              <Label htmlFor="causal-node-kind">
                {t("phase32.causal.nodeKind")}
              </Label>
              <Select
                id="causal-node-kind"
                value={draftNodeKind}
                onChange={(event) =>
                  setDraftNodeKind(event.target.value as CausalNodeKind)
                }
              >
                {CAUSAL_NODE_KINDS.map((kind) => (
                  <option key={kind} value={kind}>
                    {kind}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex items-end">
              <Button
                type="button"
                disabled={!draftNodeLabel.trim()}
                onClick={() => {
                  const existingIds = new Set(
                    draftGraph.nodes.map((node) => node.id),
                  );
                  const id = nextDraftId(draftNodeLabel, existingIds);
                  const nodes: CausalNodeData[] = [
                    ...draftGraph.nodes,
                    {
                      dataAvailable: false,
                      id,
                      kind: draftNodeKind,
                      label: draftNodeLabel.trim(),
                    },
                  ];
                  setDraftGraph({
                    ...draftGraph,
                    nodes,
                    paths: deriveDirectedEdgesAndTwoEdgeChains(
                      nodes,
                      draftGraph.edges,
                    ),
                  });
                  setPersistenceDirty(true);
                  setDraftNodeLabel("");
                }}
                variant="primary"
              >
                {t("phase32.causal.addNode")}
              </Button>
            </div>
          </div>

          <Button
            type="button"
            aria-pressed={adversarialMode}
            onClick={() => setAdversarialMode((value) => !value)}
            variant={adversarialMode ? "danger" : "ghost"}
          >
            {t("phase32.causal.adversarial")}
          </Button>
        </div>

        <div className="grid gap-3 md:grid-cols-[1fr_1fr_auto]">
          <Select
            value={draftEdgeSource}
            onChange={(event) => setDraftEdgeSource(event.target.value)}
            aria-label={t("phase32.causal.edgeSource")}
          >
            {draftGraph.nodes.map((node) => (
              <option key={node.id} value={node.id}>
                {node.label}
              </option>
            ))}
          </Select>
          <Select
            value={draftEdgeTarget}
            onChange={(event) => setDraftEdgeTarget(event.target.value)}
            aria-label={t("phase32.causal.edgeTarget")}
          >
            {draftGraph.nodes.map((node) => (
              <option key={node.id} value={node.id}>
                {node.label}
              </option>
            ))}
          </Select>
          <Button
            type="button"
            disabled={!draftEdgeSource || draftEdgeSource === draftEdgeTarget}
            onClick={() => {
              const edgeId = `${draftEdgeSource}-${draftEdgeTarget}`;
              if (draftGraph.edges.some((edge) => edge.id === edgeId)) {
                return;
              }
              const edges: CausalEdgeData[] = [
                ...draftGraph.edges,
                {
                  id: edgeId,
                  source: draftEdgeSource,
                  status:
                    createCausalDraftIdentificationDisplay("unidentified"),
                  target: draftEdgeTarget,
                },
              ];
              setDraftGraph({
                ...draftGraph,
                edges,
                paths: deriveDirectedEdgesAndTwoEdgeChains(
                  draftGraph.nodes,
                  edges,
                ),
              });
              setPersistenceDirty(true);
            }}
          >
            {t("phase32.causal.addEdge")}
          </Button>
        </div>
      </Card>

      {draftGraph.excludedUnresolvedEdgeCount ? (
        <p
          className="text-muted border-line rounded-lg border p-3 text-sm"
          role="status"
          data-testid="causal-edge-identity-warning"
        >
          {t("common.unavailable")}:{" "}
          {t("causal.compare.edges", {
            count: draftGraph.excludedUnresolvedEdgeCount,
          })}{" "}
          · <code>causal_graph_edge_identity_unresolved</code>
        </p>
      ) : null}

      {/* Main graph canvas */}
      <div className="relative min-h-[400px]">
        <CausalGraphSvg
          nodes={draftGraph.nodes}
          edges={draftGraph.edges}
          adjustmentSet={draftGraph.adjustmentSet}
          highlightedPath={highlightedEdges}
          layoutAlgorithm={layout}
          overlay={overlay}
          interaction={graphInteraction}
          onInteractionChange={setGraphInteraction}
          onLayoutChange={setLayout}
          onOverlayChange={setOverlay}
          onNodeSelect={() => {
            edgeSelectionFocusRef.current = null;
          }}
          onEdgeSelect={(edgeId) => {
            const activeElement = document.activeElement;
            edgeSelectionFocusRef.current =
              edgeId &&
              activeElement instanceof HTMLButtonElement &&
              activeElement.dataset.causalEdgeControl === edgeId
                ? activeElement
                : null;
          }}
          showControls
        />

        {/* Overlays */}
        {overlay === "identification" && (
          <IdentificationOverlay
            edges={draftGraph.edges}
            className="absolute top-4 right-4 z-10 w-64"
          />
        )}
        {overlay === "transport" && (
          <TransportOverlay
            edges={draftGraph.edges}
            className="absolute top-4 right-4 z-10 w-72"
          />
        )}
        {overlay === "adjustment_set" && (
          <AdjustmentSetHighlight
            nodes={draftGraph.nodes}
            adjustmentSet={draftGraph.adjustmentSet}
            className="absolute top-4 right-4 z-10 w-72"
          />
        )}
      </div>

      {/* Detail panels */}
      <div className="grid gap-4 lg:grid-cols-2">
        {selectedNode && (
          <NodeDetailPanel
            node={selectedNode}
            edges={draftGraph.edges}
            onClose={() =>
              setGraphInteraction((previous) => ({
                ...previous,
                selectedNodeId: null,
              }))
            }
          />
        )}
        {selectedEdge && (
          <EdgeDetailPanel
            edge={selectedEdge}
            onClose={() => {
              const returnFocusTarget = edgeSelectionFocusRef.current;
              edgeSelectionFocusRef.current = null;
              setGraphInteraction((previous) => ({
                ...previous,
                selectedEdgeId: null,
              }));
              if (returnFocusTarget?.isConnected) {
                returnFocusTarget.focus();
              }
            }}
          />
        )}
      </div>

      {/* Directed path preview */}
      {draftGraph.paths.length > 0 && (
        <DirectedPathPreview
          nodes={draftGraph.nodes}
          paths={draftGraph.paths}
          selectedPathId={selectedPathId}
          onPathSelect={setSelectedPathId}
          onClose={() => setSelectedPathId(null)}
        />
      )}

      {/* Method-specific visualization */}
      <MethodVisualization
        methodology={draftGraph.methodology}
        data={draftGraph.methodData}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Tab wrapper
// ---------------------------------------------------------------------------

export default function CausalTab() {
  const { t } = useI18n();
  const { runId } = useParams<{ runId: string }>();
  const authz = useAuthz();
  const scope = useMemo<AuthorityLocalScope | null>(
    () =>
      authz.status === "ready" && authz.user?.tenant_id && authz.user.user_id
        ? {
            tenantId: authz.user.tenant_id,
            userId: authz.user.user_id,
          }
        : null,
    [authz.status, authz.user?.tenant_id, authz.user?.user_id],
  );

  if (!runId) return null;
  const packetReviewScope =
    scope && authz.user?.cell_id && authz.can("runs.review")
      ? { ...scope, cellId: authz.user.cell_id }
      : null;

  const persistenceBinding = JSON.stringify(
    scope
      ? ["scoped", scope.tenantId, scope.userId, runId]
      : ["unscoped", runId],
  );

  return (
    <FeatureAsyncBoundary
      body={t("causal.subtitle")}
      feature="runs.causal"
      loading={<PanelSkeleton rows={6} />}
      resetKeys={[runId]}
      title={t("causal.title")}
    >
      <CausalTabContent
        key={persistenceBinding}
        runId={runId}
        scope={scope}
        packetReviewScope={packetReviewScope}
      />
    </FeatureAsyncBoundary>
  );
}
