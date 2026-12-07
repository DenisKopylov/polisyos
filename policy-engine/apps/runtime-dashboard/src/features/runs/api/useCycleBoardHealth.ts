import { z } from "zod";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { createRuntimeApiError } from "@/api/http";
import { authAwareRuntimeFetch } from "@/app/auth/authSession";
import { API_BASE_URL } from "@/shared/lib/constants";

const healthEndpoint =
  "/api/v1/exports/governed-projections/cycle-board-health";
const historyVersion = "policyos.runtime.cycle_board_health.v1";
const localRehearsalVersion = "policyos.runtime.cycle_board_health.v2";
const localRehearsalScope = "operator_internal_frozen_rehearsal";
const knownSeedRecallMetric = "search-recall@known-seeds+index-staleness";
const contentHash = z.string().regex(/^sha256:[0-9a-f]{64}$/u);
const metricId = z.enum([
  "envelope-expansion-rate",
  "adapter-semantic-loss",
  "governance-throughput",
  "demand-pull-vs-abstention",
  knownSeedRecallMetric,
]);

const signalFields = {
  metric_id: metricId,
  owner: z.string().min(1),
  window_start: z.string().nullable(),
  window_end: z.string().nullable(),
  source_refs: z.array(z.string().min(1)),
  uncertainty: z.string(),
  reason: z.string().nullable(),
};

const oneOwnerReading = z
  .strictObject({
    reading: z.enum([
      "routed",
      "grounded_result",
      "grounded_abstention",
      "unchanged_blocker",
      "out_of_envelope_abstention",
    ]),
    numerator: z.number().int().nonnegative(),
    denominator: z.number().int().positive(),
  })
  .refine(({ numerator, denominator }) => numerator <= denominator);

const signalSchema = z.union([
  z
    .strictObject({
      ...signalFields,
      status: z.literal("reported"),
      value: z.number(),
      numerator: z.number().int().nonnegative(),
      denominator: z.number().int().positive(),
      source_refs: signalFields.source_refs.min(1),
    })
    .refine(
      ({ metric_id, value, numerator, denominator }) =>
        metric_id !== "demand-pull-vs-abstention" &&
        (metric_id === "envelope-expansion-rate" || numerator <= denominator) &&
        value === numerator / denominator,
    ),
  z.strictObject({
    ...signalFields,
    metric_id: z.literal("demand-pull-vs-abstention"),
    status: z.literal("reported"),
    value: z.null(),
    numerator: z.null(),
    denominator: z.null(),
    source_refs: signalFields.source_refs.min(1),
    owner_readings: z
      .array(oneOwnerReading)
      .length(5)
      .refine(
        (rows) =>
          new Set(rows.map(({ reading }) => reading)).size === rows.length &&
          new Set(rows.map(({ denominator }) => denominator)).size === 1,
      ),
  }),
  z.strictObject({
    ...signalFields,
    status: z.literal("not_established"),
    value: z.null(),
    numerator: z.null(),
    denominator: z.null(),
  }),
]);

const healthProjectionFields = {
  source_dependency_hash: contentHash,
  projection_hash: contentHash,
  replay_address: z.string().startsWith(`${healthEndpoint}?`),
  status: z.literal("not_established"),
  source_verification: z.literal("not_established"),
  current_index_freshness: z.literal("not_established"),
  may_not_use_for: z.tuple([
    z.literal("campaign_qualification"),
    z.literal("source_verification"),
    z.literal("current_index_freshness"),
    z.literal("search_ceiling"),
    z.literal("domain_ceiling"),
    z.literal("causal_interpretation"),
    z.literal("closeout_authority"),
    z.literal("publication_authority"),
  ]),
  campaign: z.null(),
  signals: z
    .array(signalSchema)
    .length(metricId.options.length)
    .refine(
      (signals) =>
        new Set(signals.map(({ metric_id }) => metric_id)).size ===
        signals.length,
    ),
  search_ceiling: z.literal("not_established"),
  causal_interpretation: z.literal("not_established"),
};
const healthProjectionSchema = z.discriminatedUnion("schema_version", [
  z.strictObject({
    ...healthProjectionFields,
    schema_version: z.literal(historyVersion),
    projection_rule_version: z.literal(historyVersion),
    observation_scope: z.literal("operator_global_stored_g1_probe"),
    authoritative_for: z.tuple([z.literal("stored_g1_report_readout")]),
    signals: healthProjectionFields.signals.refine((signals) =>
      signals.every(
        ({ status, metric_id }) =>
          status !== "reported" || metric_id === knownSeedRecallMetric,
      ),
    ),
  }),
  z.strictObject({
    ...healthProjectionFields,
    schema_version: z.literal(localRehearsalVersion),
    projection_rule_version: z.literal(localRehearsalVersion),
    observation_scope: z.literal(localRehearsalScope),
    authoritative_for: z.tuple([z.literal("local_owner_history_readout")]),
  }),
]);

export type CycleBoardHealthProjection = z.infer<typeof healthProjectionSchema>;

async function fetchCycleBoardHealth(signal: AbortSignal) {
  const origin =
    typeof window === "undefined" ? "http://localhost" : window.location.origin;
  const url = new URL(healthEndpoint, new URL(API_BASE_URL || origin, origin));
  const response = await authAwareRuntimeFetch(
    new Request(url, {
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal,
    }),
  );
  const payload: unknown = await response.json().catch(() => undefined);
  if (!response.ok) {
    throw createRuntimeApiError(response, payload, "System health unavailable");
  }
  return healthProjectionSchema.parse(payload);
}

export function useCycleBoardHealth() {
  return useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: ["governed-projection", "cycle-board-health"] as const,
        queryFn: ({ signal }) => fetchCycleBoardHealth(signal),
      },
      { kind: "never_cache_authority" },
    ),
  );
}
