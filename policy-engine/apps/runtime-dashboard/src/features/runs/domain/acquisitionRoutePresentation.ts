import type { StructuralRouteProjection } from "@polisyos/runtime-api-client";

import type {
  AcquisitionBacklogProjectionV2,
  AcquisitionGrowthPayloadV1,
  AcquisitionGrowthPacketV2,
  AcquisitionGrowthPayloadV2,
  AcquisitionRouteProjection,
  LegacyDescriptiveAcquisitionBacklogProjection,
  LegacyDescriptiveAcquisitionGrowthPacket,
  PaidInputAdmissionAcquisitionRouteV12,
} from "@/features/runs/api/acquisitionRouteValidators";

export type AcquisitionGrowthPacket =
  | AcquisitionGrowthPacketV2
  | LegacyDescriptiveAcquisitionGrowthPacket;

export type AcquisitionBacklogRow =
  | AcquisitionBacklogProjectionV2
  | LegacyDescriptiveAcquisitionBacklogProjection;

export type AcquisitionBacklogOrder =
  | "server_rank"
  | "route_demand"
  | "variable_id";

export type VisibleBacklogRow = Readonly<
  | (AcquisitionBacklogProjectionV2 & {
      serverRank: number;
      sourceVersion: "typed_v2";
    })
  | (LegacyDescriptiveAcquisitionBacklogProjection & {
      serverRank: number;
      sourceVersion: "legacy_v1_descriptive_only";
    })
>;

export type VisibleAcquisitionBacklog = Readonly<{
  demandOneCount: number;
  demandTwoCount: number;
  localOrderOverride: boolean;
  order: AcquisitionBacklogOrder;
  rows: readonly VisibleBacklogRow[];
  scoreSpread: "empty" | "not_established" | "single" | "tied" | "varies";
  tiedScoreGroupCount: number;
  scoredCount: number;
  totalCount: number;
  unavailableCount: number;
  voiEstablished: false;
  zeroConfidenceCount: number;
  zeroScoreCount: number;
}>;

export type VisibleConnectorAcquisitionScorecard = Readonly<{
  carrierDisposition: string;
  connectorId: string;
  executionTier: string;
  health: "degraded" | "observed_healthy" | "not_established";
  raw: Readonly<Record<string, unknown>>;
  tierDecayFindings: readonly string[];
}>;

export type VisibleAcquisitionGrowth = Readonly<{
  backlog: VisibleAcquisitionBacklog;
  connector: VisibleConnectorAcquisitionScorecard;
  history:
    | AcquisitionGrowthPayloadV1["n13b_history"]
    | AcquisitionGrowthPayloadV2["n13b_history"];
  kind: "typed_v2" | "legacy_v1_descriptive_only";
  legacyReason: "unmatched_batch_database" | null;
  packet: AcquisitionGrowthPacket;
  structuralRoutes: readonly StructuralRouteProjection[];
  summary:
    | AcquisitionGrowthPayloadV1["summary"]
    | AcquisitionGrowthPayloadV2["summary"];
}>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function recordText(record: Readonly<Record<string, unknown>>, key: string) {
  const value = record[key];
  return typeof value === "string" && value.length > 0
    ? value
    : "not_established";
}

function recordStrings(
  record: Readonly<Record<string, unknown>>,
  key: string,
): readonly string[] {
  const value = record[key];
  return Array.isArray(value) &&
    value.every((member) => typeof member === "string")
    ? value
    : [];
}

export function presentConnectorAcquisitionScorecard(
  carrierLiveness: AcquisitionGrowthPayloadV2["carrier_liveness"],
): VisibleConnectorAcquisitionScorecard {
  const raw = isRecord(carrierLiveness) ? carrierLiveness : {};
  const carrierDisposition = recordText(raw, "carrier_disposition");
  const connectorId = recordText(raw, "connector_id");
  const executionTier = recordText(raw, "execution_tier");
  const tierDecayFindings = recordStrings(raw, "tier_decay_findings");
  const health =
    connectorId === "not_established" || executionTier === "not_established"
      ? "not_established"
      : tierDecayFindings.length > 0 || carrierDisposition !== "carrier_current"
        ? "degraded"
        : "observed_healthy";
  return Object.freeze({
    carrierDisposition,
    connectorId,
    executionTier,
    health,
    raw: Object.freeze({ ...raw }),
    tierDecayFindings: Object.freeze([...tierDecayFindings]),
  });
}

function orderedBacklog(
  rows: readonly VisibleBacklogRow[],
  order: AcquisitionBacklogOrder,
) {
  const copy = [...rows];
  if (order === "route_demand") {
    return copy.sort(
      (left, right) =>
        right.route_demand - left.route_demand ||
        left.variable_id.localeCompare(right.variable_id),
    );
  }
  if (order === "variable_id") {
    return copy.sort((left, right) =>
      left.variable_id.localeCompare(right.variable_id),
    );
  }
  return copy.sort((left, right) => left.serverRank - right.serverRank);
}

export function presentAcquisitionBacklog(
  backlog: readonly AcquisitionBacklogRow[],
  order: AcquisitionBacklogOrder = "server_rank",
): VisibleAcquisitionBacklog {
  const rows: VisibleBacklogRow[] = backlog.map((row) =>
    Object.freeze(
      "source_version" in row
        ? {
            ...row,
            serverRank: row.rank,
            sourceVersion: "legacy_v1_descriptive_only",
          }
        : { ...row, serverRank: row.rank, sourceVersion: "typed_v2" },
    ),
  );
  const scoredRows = rows.filter((row) => row.score_status === "established");
  const zeroConfidenceCount = scoredRows.filter(
    (row) => row.binding_confidence === 0,
  ).length;
  const zeroScoreCount = scoredRows.filter(
    (row) => row.ranking_score === 0,
  ).length;
  const methods = new Set(scoredRows.map((row) => row.ranking_method));
  const scores = new Set(scoredRows.map((row) => row.ranking_score));
  const scoreCounts = new Map<number, number>();
  for (const row of scoredRows) {
    const score = row.ranking_score;
    scoreCounts.set(score, (scoreCounts.get(score) ?? 0) + 1);
  }
  const scoreSpread =
    rows.length === 0
      ? "empty"
      : scoredRows.length !== rows.length || methods.size !== 1
        ? "not_established"
        : scores.size > 1
          ? "varies"
          : scoredRows.length === 1
            ? "single"
            : "tied";
  return Object.freeze({
    demandOneCount: rows.filter((row) => row.route_demand === 1).length,
    demandTwoCount: rows.filter((row) => row.route_demand === 2).length,
    localOrderOverride: order !== "server_rank",
    order,
    rows: Object.freeze(orderedBacklog(rows, order)),
    scoreSpread,
    tiedScoreGroupCount: [...scoreCounts.values()].filter((count) => count > 1)
      .length,
    scoredCount: scoredRows.length,
    totalCount: rows.length,
    unavailableCount: rows.length - scoredRows.length,
    voiEstablished: false,
    zeroConfidenceCount,
    zeroScoreCount,
  });
}

export function presentAcquisitionGrowth(
  packet: AcquisitionGrowthPacket,
  order: AcquisitionBacklogOrder = "server_rank",
): VisibleAcquisitionGrowth {
  const isLegacy =
    packet.payload.schema_version ===
    "policyos.runtime.acquisition_growth_projection.v1";
  return Object.freeze({
    backlog: presentAcquisitionBacklog(packet.payload.backlog, order),
    connector: presentConnectorAcquisitionScorecard(
      packet.payload.carrier_liveness,
    ),
    history: packet.payload.n13b_history,
    kind: isLegacy ? "legacy_v1_descriptive_only" : "typed_v2",
    legacyReason: isLegacy ? "unmatched_batch_database" : null,
    packet,
    structuralRoutes: Object.freeze([...packet.payload.structural_routes]),
    summary: packet.payload.summary,
  });
}

export type VisibleRunAcquisitionRoute = Readonly<{
  acquisitionMode: "costed_actionable" | "paid_input_admission_only";
  actionEligible: boolean;
  authorityBadge: AcquisitionRouteProjection["authority_badge"];
  cost: Readonly<Record<string, unknown>>;
  costEstablished: boolean;
  costMeaning: "current_route_estimate" | "historical_prior_paid_basis";
  priorPaidInputAdmission:
    | PaidInputAdmissionAcquisitionRouteV12["prior_paid_input_admission"]
    | null;
  qualification: Readonly<{
    code: AcquisitionRouteProjection["qualification_reason"];
    epochState: AcquisitionRouteProjection["qualification_status"];
    status: AcquisitionRouteProjection["qualification_predicate"];
  }>;
  route: AcquisitionRouteProjection;
  strategy: string;
  worldGrowth: AcquisitionRouteProjection["world_growth"];
  voiAvailability: "not_established";
}>;

function hasBoundCostBasis(route: AcquisitionRouteProjection) {
  const cost = route.cost_basis;
  if (
    !isRecord(cost) ||
    typeof cost.total_amount !== "number" ||
    cost.total_amount <= 0 ||
    cost.record_content_hash !== route.replay_pins.cost_basis_hash
  ) {
    return false;
  }

  if (route.schema_version === "AcquisitionRouteProjection@1.2") {
    const selectedProfile =
      route.prior_paid_input_admission.owner_declared_profile_ref;
    const costProfile = cost.owner_declared_profile_ref;
    return (
      route.route_status === "paid_input_admission_only" &&
      cost.schema_version === "AcquisitionCostBasisRecord@1.1" &&
      cost.currency === "USD" &&
      isRecord(costProfile) &&
      costProfile.artifact_id === selectedProfile.artifact_id &&
      costProfile.kind === selectedProfile.kind &&
      costProfile.media_type === selectedProfile.media_type &&
      costProfile.manifest_profile_sha256 ===
        selectedProfile.manifest_profile_sha256
    );
  }

  return cost.schema_version === "AcquisitionCostBasisRecord@1.0";
}

function isPaidInputAdmissionRoute(
  route: AcquisitionRouteProjection,
): route is PaidInputAdmissionAcquisitionRouteV12 {
  return (
    route.schema_version === "AcquisitionRouteProjection@1.2" &&
    route.route_status === "paid_input_admission_only"
  );
}

export function presentRunAcquisitionRoute(
  route: AcquisitionRouteProjection,
): VisibleRunAcquisitionRoute {
  const paidInputAdmission = isPaidInputAdmissionRoute(route);
  const costEstablished = hasBoundCostBasis(route);
  const routeStatusAllowsReview = paidInputAdmission
    ? route.route_status === "paid_input_admission_only"
    : route.route_status === "costed_actionable" &&
      (route.schema_version !== "AcquisitionRouteProjection@1.3" ||
        (route.measurement_request_status === "not_applicable" &&
          route.world_growth === "not_established" &&
          costEstablished));

  return Object.freeze({
    acquisitionMode: paidInputAdmission
      ? "paid_input_admission_only"
      : "costed_actionable",
    actionEligible:
      routeStatusAllowsReview &&
      route.authority_capability === "ready" &&
      route.execution_capability === "ready",
    authorityBadge: route.authority_badge,
    cost: Object.freeze({ ...route.cost_basis }),
    costEstablished,
    costMeaning: paidInputAdmission
      ? "historical_prior_paid_basis"
      : "current_route_estimate",
    priorPaidInputAdmission: paidInputAdmission
      ? route.prior_paid_input_admission
      : null,
    qualification: Object.freeze({
      code: route.qualification_reason,
      epochState: route.qualification_status,
      status: route.qualification_predicate,
    }),
    route,
    strategy: route.recommended_strategy,
    worldGrowth:
      route.qualification_status === "pending_epoch_activation"
        ? "not_established"
        : route.world_growth,
    voiAvailability: "not_established",
  });
}
