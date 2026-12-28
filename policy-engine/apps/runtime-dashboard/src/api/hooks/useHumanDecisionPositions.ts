import { z } from "zod";

import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
import { coreArtifactRefSchema } from "@/api/validators";
import type { components } from "@/api/types";
import { API_BASE_URL } from "@/shared/lib/constants";

export type HumanDecisionPositionSelector = Readonly<{
  case_id: string;
  framing_revision_id: string;
  manifest_profile_sha256: string;
  framing_frame_id: string;
  framing_scope_ref: string;
}>;

const sha256Schema = z.string().regex(/^sha256:[0-9a-f]{64}$/u);

const humanDecisionPositionOptionSchema = z
  .object({
    current_advice_count: z.number().int().nonnegative(),
    current_objection_count: z.number().int().nonnegative(),
    current_recusal_count: z.number().int().nonnegative(),
    current_support_count: z.number().int().nonnegative(),
    operational_authority: z.literal(false),
    option_id: z.string().min(1),
    participant_denominator_status: z.literal("not_established"),
    stale_position_count: z.number().int().nonnegative(),
    status: z.enum(["contested", "not_established"]),
    unknown_id: z.string().min(1),
  })
  .strict();

const humanDecisionPositionProjectionSchema = z
  .object({
    actor_role: z.enum([
      "principal",
      "mandate_owner",
      "legal_approver",
      "budget_owner",
      "data_steward",
      "affected_person_representative",
      "domain_expert",
      "governance_board",
      "policy_design_governance_reviewer",
      "technical_reviewer",
    ]),
    currentness: z.enum(["current", "expired", "revalidation_required"]),
    framing_frame_id: z.string().min(1),
    framing_revision_ref: coreArtifactRefSchema,
    framing_scope_ref: sha256Schema,
    operational_authority: z.literal(false),
    option_id: z.string().min(1).nullable().optional(),
    ordinal: z.number().int().nonnegative(),
    position: z.enum(["support", "advice", "objection", "recusal"]),
    record_ref: z.string().min(1),
    recorded_at: z.iso.datetime({ offset: true }),
    text_withheld: z.literal(true),
    unknown_id: z.string().min(1).nullable().optional(),
    valid_until: z.iso.datetime({ offset: true }),
  })
  .strict();

const humanDecisionPositionSetReadbackSchema = z
  .object({
    artifact_inventory_status: z.enum(["complete", "not_established"]),
    case_id: z.string().min(1),
    cell_id: z.string().min(1).nullable().optional(),
    framing_frame_id: z.string().min(1),
    framing_revision_ref: coreArtifactRefSchema,
    framing_scope_ref: sha256Schema,
    operational_authority: z.literal(false),
    options: z.array(humanDecisionPositionOptionSchema),
    participant_denominator_status: z.literal("not_established"),
    positions: z.array(humanDecisionPositionProjectionSchema),
    run_id: z.string().min(1),
    tenant_id: z.string().min(1),
  })
  .strict();

function runtimeBaseUrl(): string {
  const origin =
    typeof window === "undefined" ? "http://localhost" : window.location.origin;
  return API_BASE_URL ? new URL(API_BASE_URL, origin).toString() : origin;
}

export function parseHumanDecisionPositionSetReadback(
  value: unknown,
  runId: string,
  expectedTenantId: string,
  selector: HumanDecisionPositionSelector,
): components["schemas"]["HumanDecisionPositionSetReadback"] {
  const readback = humanDecisionPositionSetReadbackSchema.parse(value);
  const matchesSelector =
    readback.run_id === runId &&
    readback.tenant_id === expectedTenantId &&
    readback.case_id === selector.case_id &&
    readback.framing_frame_id === selector.framing_frame_id &&
    readback.framing_scope_ref === selector.framing_scope_ref &&
    readback.framing_revision_ref.artifact_id ===
      selector.framing_revision_id &&
    readback.framing_revision_ref.manifest_profile_sha256 ===
      selector.manifest_profile_sha256 &&
    readback.framing_revision_ref.kind ===
      "runtime.quality.problem_framing_revision" &&
    readback.framing_revision_ref.media_type === "application/json";
  const positionsMatchSelector = readback.positions.every(
    (position) =>
      position.framing_frame_id === selector.framing_frame_id &&
      position.framing_scope_ref === selector.framing_scope_ref &&
      position.framing_revision_ref.artifact_id ===
        selector.framing_revision_id &&
      position.framing_revision_ref.manifest_profile_sha256 ===
        selector.manifest_profile_sha256 &&
      position.framing_revision_ref.kind ===
        "runtime.quality.problem_framing_revision" &&
      position.framing_revision_ref.media_type === "application/json",
  );
  if (!matchesSelector || !positionsMatchSelector) {
    throw new TypeError("human_decision_positions_scope_mismatch");
  }

  return readback as components["schemas"]["HumanDecisionPositionSetReadback"];
}

/** Resolve the exact position selector carried by the current checked gate. */
export function humanDecisionPositionSelectorFromGateRequest(
  request:
    | components["schemas"]["HumanDecisionRequestSurface"]
    | null
    | undefined,
  currentCaseId: string | null | undefined,
): HumanDecisionPositionSelector | null {
  if (
    !request ||
    !currentCaseId ||
    currentCaseId.trim() !== currentCaseId ||
    currentCaseId.length > 200 ||
    request.case_id !== currentCaseId
  ) {
    return null;
  }

  const revision = request.framing_revision_ref;
  const framingRevisionId = revision?.artifact_id;
  const manifestProfileSha256 = revision?.manifest_profile_sha256;
  const framingFrameId = request.framing_frame_id;
  const framingScopeRef = request.framing_scope_ref;
  if (
    !framingRevisionId ||
    !sha256Schema.safeParse(framingRevisionId).success ||
    !manifestProfileSha256 ||
    !sha256Schema.safeParse(manifestProfileSha256).success ||
    !framingFrameId ||
    framingFrameId.trim() !== framingFrameId ||
    framingFrameId.length > 120 ||
    !framingScopeRef ||
    !sha256Schema.safeParse(framingScopeRef).success ||
    revision?.kind !== "runtime.quality.problem_framing_revision" ||
    revision.media_type !== "application/json"
  ) {
    return null;
  }

  return {
    case_id: currentCaseId,
    framing_revision_id: framingRevisionId,
    manifest_profile_sha256: manifestProfileSha256,
    framing_frame_id: framingFrameId,
    framing_scope_ref: framingScopeRef,
  };
}

async function fetchHumanDecisionPositions(
  runId: string,
  expectedTenantId: string,
  selector: HumanDecisionPositionSelector,
): Promise<components["schemas"]["HumanDecisionPositionSetReadback"]> {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}/human-decision-positions",
    {
      baseUrl: runtimeBaseUrl(),
      params: {
        path: { run_id: runId },
        query: selector,
      },
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load human decision positions for ${runId}`,
    );
  }

  return parseHumanDecisionPositionSetReadback(
    data,
    runId,
    expectedTenantId,
    selector,
  );
}

/** Read text-redacted positions for one explicit framing scope. */
export function useHumanDecisionPositions(
  runId: string,
  expectedTenantId: string | null | undefined,
  selector: HumanDecisionPositionSelector | null,
) {
  return useGovernedQuery(
    governedQueryOptions(
      {
        enabled: Boolean(expectedTenantId && selector),
        queryFn: () => {
          if (!expectedTenantId || !selector) {
            throw new TypeError("human_decision_positions_scope_missing");
          }
          return fetchHumanDecisionPositions(runId, expectedTenantId, selector);
        },
        queryKey: queryKeys.humanDecisionPositions(runId, selector),
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
}
