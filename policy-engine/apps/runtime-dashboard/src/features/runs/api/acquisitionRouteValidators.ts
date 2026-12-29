import { z } from "zod";

import type {
  AcquisitionDecisionRequestResponse,
  AcquisitionExecutionResponse,
  AcquisitionGrowthPayload,
  MeasurementAcquisitionOutcome,
  MeasurementAcquisitionRequestProjection,
  NativeDerivationLeafRouteProjection,
  NativeModelInputTargetProjection,
} from "@polisyos/runtime-api-client";
import { coreArtifactRefSchema } from "@/api/validators";

const acquisitionReplayPinsSchema = z
  .object({
    compiled_content_hash: z.string().min(1),
    compiled_ref: z.string().min(1),
    cost_basis_hash: z.string().min(1),
    design_problem_ref: z.string().min(1),
    source_job_id: z.string().min(1),
    terminal_event_id: z.string().min(1),
  })
  .strict();

const acquisitionRouteBaseSchema = z
  .object({
    authority_capability: z.enum(["ready", "producer_missing"]),
    cell_id: z.string().min(1),
    cost_basis: z.record(z.string(), z.unknown()),
    execution_capability: z.enum(["ready", "producer_missing"]),
    external_nonclosures: z.array(z.string()),
    planner_record_id: z.string().min(1),
    planner_report_hash: z.string().min(1),
    recommended_strategy: z.string().min(1),
    replay_pins: acquisitionReplayPinsSchema,
    route_id: z.string().min(1),
    route_projection_hash: z.string().min(1),
    route_status: z.literal("costed_actionable"),
    run_id: z.string().min(1),
    tenant_id: z.string().min(1),
  })
  .strict();

const selectedPaidInputArtifactRef = (
  kind: string,
  mediaType = "application/json",
) =>
  z
    .object({
      artifact_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
      kind: z.literal(kind),
      media_type: z.literal(mediaType),
      manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    })
    .strict();

const nativePaidInputAdmissionSelectionSchema = z
  .object({
    schema_version: z.literal("NativePaidInputAdmissionSelection@1.0"),
    original_action_job_id: z.string().min(1),
    attempt_ref: selectedPaidInputArtifactRef(
      "runtime_quality.acquisition_world_growth_attempt",
    ),
    executing_phase_ref: selectedPaidInputArtifactRef(
      "runtime_quality.acquisition_route_phase_receipt",
    ),
    terminal_ref: selectedPaidInputArtifactRef(
      "runtime_quality.acquisition_route_loop_receipt",
    ),
    deferral_ref: selectedPaidInputArtifactRef(
      "runtime_quality.acquisition_world_growth_deferral",
    ),
    negative_receipt_ref: selectedPaidInputArtifactRef(
      "epoch.production_receipt",
      "application/vnd.polisyos.epoch-production-receipt+json",
    ),
    prepared_epoch_ref: selectedPaidInputArtifactRef(
      "epoch.prepared",
      "application/vnd.polisyos.epoch+json",
    ),
    owner_declared_profile_ref: selectedPaidInputArtifactRef(
      "runtime.quality.native_derivation_leaf_cost_profile",
    ),
  })
  .strict();

const acquisitionRouteV10BaseSchema = acquisitionRouteBaseSchema.extend({
  schema_version: z.literal("AcquisitionRouteProjection@1.0"),
});

const decimalString = z.string().regex(/^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/u);
const measurementRequestSchema = z
  .object({
    schema_version: z.literal("1.0"),
    authority: z.literal("recommendation_only"),
    report_ref: coreArtifactRefSchema.extend({
      kind: z.literal("scientist.voi_run_report"),
    }),
    supplier_ref: coreArtifactRefSchema.extend({
      kind: z.literal("catalog.acquisition_supplier_declaration"),
    }),
    objective_id: z.string().min(1),
    canonical_variable_id: z.string().min(1),
    canonical_unit: z.string().min(1),
    population: z.string().min(1),
    country_code: z.string().min(1),
    year: z.number().int(),
    request_deadline: z.iso.datetime({ offset: true }),
    options_before: z.array(z.string().min(1)).min(1),
    connector_cost_basis_usd: decimalString,
    connector_cap_usd: decimalString,
    loss_unit: z.string().min(1),
    measurement_cost_ceiling: z.number().nonnegative(),
    estimand: z.string().min(1).optional(),
    denominator: z
      .record(z.string().min(1), z.number().int().positive())
      .optional(),
    horizon_days: z.number().int().positive().optional(),
    required_precision: z.number().positive().optional(),
    measurement_cost_unit: z.string().min(1).optional(),
    gross_value: z.number().nonnegative().optional(),
    net_value: z.number().optional(),
    changes_current_choice: z.boolean().optional(),
    no_response_options: z.array(z.string().min(1)).min(1).optional(),
    no_response_effect: z.literal("continue_with_current_options").optional(),
    unestablished_requirements: z
      .array(
        z.enum([
          "source_freshness",
          "source_version",
          "acquisition_permission",
          "supplier_terms",
          "measurement_method",
          "sample_plan",
          "extraction_quality",
          "privacy_storage_profile",
          "rejected_source_comparison",
          "request_origin_span",
        ]),
      )
      .optional(),
  })
  .strict() satisfies z.ZodType<MeasurementAcquisitionRequestProjection>;

const measurementDecisionSchema = measurementRequestSchema.extend({
  activation_ref: coreArtifactRefSchema.extend({
    kind: z.literal("epoch.activated_overlay_admission_receipt"),
  }),
  reentry_ref: coreArtifactRefSchema.extend({
    kind: z.literal("runtime_quality.acquisition_overlay_reentry_receipt"),
  }),
  previous_data_snapshot_ref: coreArtifactRefSchema.extend({
    kind: z.literal("fabric.data_snapshot"),
  }),
  world_state_ref: coreArtifactRefSchema.extend({
    kind: z.literal("foundry.state_snapshot"),
  }),
  world_model_record_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
  observation_id: z.string().min(1),
  observation_value: decimalString,
  signal: z.string().min(1),
  options_after: z.array(z.string().min(1)).min(1),
  world_limitations: z.array(z.string()),
}) satisfies z.ZodType<MeasurementAcquisitionOutcome>;

const acquisitionRouteV11BaseSchema = acquisitionRouteBaseSchema.extend({
  schema_version: z.literal("AcquisitionRouteProjection@1.1"),
  route_status: z.literal("costed_actionable").nullable().optional(),
  prior_paid_input_admission: z.null().optional(),
  measurement_request: measurementRequestSchema.nullable().optional(),
  measurement_decision: measurementDecisionSchema.nullable().optional(),
  measurement_decision_reason: z
    .enum([
      "awaiting_admitted_observation",
      "awaiting_world_reentry",
      "world_readback_unverified",
    ])
    .nullable()
    .optional(),
});

const acquisitionRouteV13BaseSchema = acquisitionRouteBaseSchema
  .extend({
    schema_version: z.literal("AcquisitionRouteProjection@1.3"),
    route_status: z.literal("costed_actionable").nullable().optional(),
    prior_paid_input_admission: z.null().optional(),
    measurement_request: measurementRequestSchema.nullable().optional(),
    measurement_decision: measurementDecisionSchema.nullable().optional(),
    measurement_decision_reason: z
      .enum([
        "awaiting_admitted_observation",
        "awaiting_world_reentry",
        "world_readback_unverified",
      ])
      .nullable()
      .optional(),
    measurement_request_status: z.enum([
      "not_applicable",
      "candidate",
      "current",
      "stale",
      "blocked",
      "review_required",
    ]),
    measurement_request_reason: z.enum([
      "no_measurement_handoff",
      "current_recommendation",
      "current_world_readback",
      "measurement_deadline_elapsed",
      "measurement_scope_or_supplier_mismatch",
      "measurement_cost_cap_exceeded",
      "measurement_recommendation_not_positive",
      "measurement_evidence_unverified",
    ]),
    measurement_action_readiness: z.enum([
      "not_applicable",
      "review_required",
      "blocked",
    ]),
  })
  .strict();

const acquisitionRouteV12BaseSchema = acquisitionRouteBaseSchema
  .extend({
    schema_version: z.literal("AcquisitionRouteProjection@1.2"),
    route_status: z.literal("paid_input_admission_only"),
    prior_paid_input_admission: nativePaidInputAdmissionSelectionSchema,
  })
  .strict();

// v1.0 preserves the old pending default. The presenter treats it as unknown;
// the old field did not prove a measured zero. v1.1 requires the explicit tri-state.
const acquisitionRouteV10PendingSchema = acquisitionRouteV10BaseSchema.extend({
  admitted_observation_delta: z.literal(0).optional(),
  authority_badge: z.literal("behavioral_fixture_not_production"),
  qualification_predicate: z.literal("not_established"),
  qualification_reason: z.literal("policy_admission_missing"),
  qualification_status: z.literal("pending_epoch_activation"),
  world_growth: z.literal("no_growth"),
});
const acquisitionRouteV10ActiveSchema = acquisitionRouteV10BaseSchema.extend({
  admitted_observation_delta: z.number().int().positive(),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("admitted_delta"),
});
const acquisitionRouteV11PendingSchema = acquisitionRouteV11BaseSchema.extend({
  admitted_observation_delta: z.null(),
  authority_badge: z.literal("behavioral_fixture_not_production"),
  qualification_predicate: z.literal("not_established"),
  qualification_reason: z.literal("policy_admission_missing"),
  qualification_status: z.literal("pending_epoch_activation"),
  world_growth: z.literal("not_established"),
});
const acquisitionRouteV11NoGrowthSchema = acquisitionRouteV11BaseSchema.extend({
  admitted_observation_delta: z.literal(0),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("no_growth"),
});
const acquisitionRouteV11GrowthSchema = acquisitionRouteV11BaseSchema.extend({
  admitted_observation_delta: z.number().int().positive(),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("admitted_delta"),
});

const acquisitionRouteV12PendingSchema = acquisitionRouteV12BaseSchema.extend({
  admitted_observation_delta: z.null(),
  authority_badge: z.literal("behavioral_fixture_not_production"),
  qualification_predicate: z.literal("not_established"),
  qualification_reason: z.literal("policy_admission_missing"),
  qualification_status: z.literal("pending_epoch_activation"),
  world_growth: z.literal("not_established"),
});
const acquisitionRouteV12NoGrowthSchema = acquisitionRouteV12BaseSchema.extend({
  admitted_observation_delta: z.literal(0),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("no_growth"),
});
const acquisitionRouteV12GrowthSchema = acquisitionRouteV12BaseSchema.extend({
  admitted_observation_delta: z.number().int().positive(),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("admitted_delta"),
});

const acquisitionRouteV13PendingSchema = acquisitionRouteV13BaseSchema.extend({
  admitted_observation_delta: z.null(),
  authority_badge: z.literal("behavioral_fixture_not_production"),
  qualification_predicate: z.literal("not_established"),
  qualification_reason: z.literal("policy_admission_missing"),
  qualification_status: z.literal("pending_epoch_activation"),
  world_growth: z.literal("not_established"),
});
const acquisitionRouteV13NoGrowthSchema = acquisitionRouteV13BaseSchema.extend({
  admitted_observation_delta: z.literal(0),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("no_growth"),
});
const acquisitionRouteV13GrowthSchema = acquisitionRouteV13BaseSchema.extend({
  admitted_observation_delta: z.number().int().positive(),
  authority_badge: z.literal("native_owner_verified"),
  qualification_predicate: z.literal("independently_reconciled"),
  qualification_reason: z.literal("native_owner_readback"),
  qualification_status: z.literal("activated"),
  world_growth: z.literal("admitted_delta"),
});

// This nongenerated adapter owns the versioned route wire shape until the
// canonical client is regenerated. Native qualification never supplies the
// independently owned action-authority capability.
export const acquisitionRouteProjectionSchema = z
  .union([
    acquisitionRouteV10PendingSchema,
    acquisitionRouteV10ActiveSchema,
    acquisitionRouteV11PendingSchema,
    acquisitionRouteV11NoGrowthSchema,
    acquisitionRouteV11GrowthSchema,
    acquisitionRouteV12PendingSchema,
    acquisitionRouteV12NoGrowthSchema,
    acquisitionRouteV12GrowthSchema,
    acquisitionRouteV13PendingSchema,
    acquisitionRouteV13NoGrowthSchema,
    acquisitionRouteV13GrowthSchema,
  ])
  .superRefine((route, context) => {
    if (
      route.schema_version === "AcquisitionRouteProjection@1.1" ||
      route.schema_version === "AcquisitionRouteProjection@1.3"
    ) {
      const decision = route.measurement_decision;
      const reason = route.measurement_decision_reason;
      // Reparse the shared fields in request schema order before comparing.
      const decisionRequest = decision
        ? measurementRequestSchema.strip().safeParse(decision)
        : undefined;
      if (
        ((decision || reason) && !route.measurement_request) ||
        (decision &&
          (route.qualification_status !== "activated" ||
            reason ||
            !decisionRequest?.success ||
            JSON.stringify(decisionRequest.data) !==
              JSON.stringify(route.measurement_request)))
      ) {
        context.addIssue({
          code: "custom",
          message: "measurement outcome does not bind to its route and request",
          path: ["measurement_decision"],
        });
      }
      if (route.schema_version === "AcquisitionRouteProjection@1.3") {
        const status = route.measurement_request_status;
        const statusReason = route.measurement_request_reason;
        const readiness = route.measurement_action_readiness;
        const invalid =
          (status === "not_applicable" &&
            (route.measurement_request ||
              decision ||
              statusReason !== "no_measurement_handoff" ||
              readiness !== "not_applicable")) ||
          (status === "candidate" &&
            (!route.measurement_request ||
              decision ||
              statusReason !== "current_recommendation" ||
              readiness !== "review_required")) ||
          (status === "current" &&
            (!route.measurement_request ||
              !decision ||
              statusReason !== "current_world_readback" ||
              readiness !== "not_applicable")) ||
          (status === "stale" &&
            (route.measurement_request ||
              decision ||
              statusReason !== "measurement_deadline_elapsed" ||
              readiness !== "blocked")) ||
          (status === "blocked" &&
            (route.measurement_request ||
              decision ||
              ![
                "measurement_scope_or_supplier_mismatch",
                "measurement_cost_cap_exceeded",
                "measurement_recommendation_not_positive",
              ].includes(statusReason) ||
              readiness !== "blocked")) ||
          (status === "review_required" &&
            (route.measurement_request ||
              decision ||
              statusReason !== "measurement_evidence_unverified" ||
              readiness !== "review_required"));
        if (invalid) {
          context.addIssue({
            code: "custom",
            message: "measurement request status does not match its evidence",
            path: ["measurement_request_status"],
          });
        }
      }
    }
    if (route.schema_version !== "AcquisitionRouteProjection@1.2") return;

    const costBasis = route.cost_basis;
    const selection = route.prior_paid_input_admission;
    const selectedProfile = selection.owner_declared_profile_ref;
    const costProfile = selectedPaidInputArtifactRef(
      "runtime.quality.native_derivation_leaf_cost_profile",
    ).safeParse(costBasis.owner_declared_profile_ref);

    if (
      costBasis.schema_version !== "AcquisitionCostBasisRecord@1.1" ||
      costBasis.currency !== "USD" ||
      typeof costBasis.total_amount !== "number" ||
      costBasis.total_amount <= 0 ||
      costBasis.record_content_hash !== route.replay_pins.cost_basis_hash
    ) {
      context.addIssue({
        code: "custom",
        message:
          "paid-input admission requires its bound historical cost basis",
        path: ["cost_basis"],
      });
    }

    if (
      !costProfile.success ||
      costProfile.data.artifact_id !== selectedProfile.artifact_id ||
      costProfile.data.kind !== selectedProfile.kind ||
      costProfile.data.media_type !== selectedProfile.media_type ||
      costProfile.data.manifest_profile_sha256 !==
        selectedProfile.manifest_profile_sha256
    ) {
      context.addIssue({
        code: "custom",
        message: "paid-input admission profile is not bound to its cost basis",
        path: ["cost_basis", "owner_declared_profile_ref"],
      });
    }
  });

export type AcquisitionRouteProjection = z.infer<
  typeof acquisitionRouteProjectionSchema
>;

export type PendingAcquisitionRouteV11 = Extract<
  AcquisitionRouteProjection,
  {
    schema_version: "AcquisitionRouteProjection@1.1";
    qualification_status: "pending_epoch_activation";
    world_growth: "not_established";
  }
>;

export type NoGrowthAcquisitionRouteV11 = Extract<
  AcquisitionRouteProjection,
  {
    schema_version: "AcquisitionRouteProjection@1.1";
    qualification_status: "activated";
    world_growth: "no_growth";
  }
>;

export type AdmittedDeltaAcquisitionRouteV11 = Extract<
  AcquisitionRouteProjection,
  {
    schema_version: "AcquisitionRouteProjection@1.1";
    qualification_status: "activated";
    world_growth: "admitted_delta";
  }
>;

export type PaidInputAdmissionAcquisitionRouteV12 = Extract<
  AcquisitionRouteProjection,
  {
    schema_version: "AcquisitionRouteProjection@1.2";
    route_status: "paid_input_admission_only";
  }
>;

export type MeasurementAcquisitionRouteV13 = Extract<
  AcquisitionRouteProjection,
  { schema_version: "AcquisitionRouteProjection@1.3" }
>;

const nativeDerivationLeafRouteProjectionSchema = z
  .object({
    cell_id: z.string(),
    derivation_bundle_ref: coreArtifactRefSchema
      .extend({
        kind: z.literal("runtime.quality.n7_derivation_bundle"),
        manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
      })
      .strict(),
    planner_record_id: z.string(),
    reason_codes: z.array(z.string()),
    requirement_gap_id: z.string(),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    route_status: z.literal("inputs_pending"),
    run_id: z.string(),
    schema_version: z.literal("NativeDerivationLeafRouteProjection@1.0"),
    selected_supplier_ref: coreArtifactRefSchema.nullable().optional(),
    source_node_id: z.string(),
    tenant_id: z.string(),
  })
  .strict() satisfies z.ZodType<NativeDerivationLeafRouteProjection>;

const selectedNativeModelInputTargetRef = (kind: string) =>
  coreArtifactRefSchema
    .extend({
      kind: z.literal(kind),
      media_type: z.literal("application/json"),
      manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    })
    .strict();

const nativeModelInputTargetProjectionSchema = z
  .object({
    action_authority: z.literal("not_established"),
    cell_id: z.string(),
    configured_port_source_ref: selectedNativeModelInputTargetRef(
      "runtime.quality.n7_configured_candidate_port_source",
    ),
    model_goal_status: z.literal("inputs_pending"),
    model_input_obligation_ref: selectedNativeModelInputTargetRef(
      "runtime.quality.model_input_obligation",
    ),
    obligation_set_ref: selectedNativeModelInputTargetRef(
      "runtime.quality.model_input_obligation_set",
    ),
    planner_record_id: z.string(),
    planner_report_ref: selectedNativeModelInputTargetRef(
      "runtime.acquisition_planner_report",
    ),
    publication_authority: z.literal(false),
    reason_codes: z
      .array(z.literal("native_derivation_plan_not_selected"))
      .length(1),
    requirement_gap_id: z.string(),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    run_id: z.string(),
    schema_version: z.literal("NativeModelInputTargetProjection@1.0"),
    source_currentness: z.literal("not_established"),
    tenant_id: z.string(),
  })
  .strict() satisfies z.ZodType<NativeModelInputTargetProjection>;

const acquisitionRouteListItemSchema = z.union([
  acquisitionRouteProjectionSchema,
  nativeDerivationLeafRouteProjectionSchema,
  nativeModelInputTargetProjectionSchema,
]);

export type AcquisitionRouteListItem = z.infer<
  typeof acquisitionRouteListItemSchema
>;

/**
 * Identify an ordinary acquisition route projection in a heterogeneous list.
 *
 * This only identifies the ordinary route wire form. It does not establish
 * action readiness, action authority, or publication authority.
 */
export function isAcquisitionOffer(
  item: AcquisitionRouteListItem,
): item is AcquisitionRouteProjection {
  return acquisitionRouteProjectionSchema.safeParse(item).success;
}

export const acquisitionRouteListResponseSchema = z
  .object({
    routes: z.array(acquisitionRouteListItemSchema),
    run_id: z.string().min(1),
  })
  .strict()
  .superRefine((value, context) => {
    const routeIds = new Set<string>();
    const firstRoute = value.routes[0];
    for (const [index, route] of value.routes.entries()) {
      if (route.run_id !== value.run_id) {
        context.addIssue({
          code: "custom",
          message: "acquisition route is cross-bound to another run",
          path: ["routes", index, "run_id"],
        });
      }
      if (routeIds.has(route.route_id)) {
        context.addIssue({
          code: "custom",
          message: "acquisition route list contains a duplicate route id",
          path: ["routes", index, "route_id"],
        });
      } else {
        routeIds.add(route.route_id);
      }
      if (
        firstRoute &&
        (route.tenant_id !== firstRoute.tenant_id ||
          route.cell_id !== firstRoute.cell_id)
      ) {
        context.addIssue({
          code: "custom",
          message: "acquisition route list mixes tenant or cell scope",
          path: ["routes", index],
        });
      }
    }
  });

export type AcquisitionRouteListResponse = z.infer<
  typeof acquisitionRouteListResponseSchema
>;

const acquisitionBacklogProjectionSchema = z
  .object({
    authority_boundary: z.literal("ranking_only_not_voi"),
    binding_confidence: z.number(),
    classification_basis: z.enum([
      "independently_reconciled",
      "not_established",
    ]),
    gap_class: z.enum(["data_gap", "structural_gap", "not_established"]),
    rank: z.number().int().positive(),
    ranking_method: z.string().min(1),
    ranking_score: z.number(),
    route_demand: z.number().nonnegative(),
    variable_id: z.string().min(1),
    voi_owner_fit: z.string().min(1),
    voi_owner_integration: z.string().min(1),
    voi_owner_ref: z.string().min(1),
  })
  .strict();

const acquisitionBacklogProjectionV2Common = {
  authority_boundary: z.literal("ranking_only_not_voi"),
  classification_basis: z.enum(["independently_reconciled", "not_established"]),
  gap_class: z.enum(["data_gap", "structural_gap", "not_established"]),
  rank: z.number().int().positive(),
  ranking_method: z.string().min(1),
  route_demand: z.number().positive(),
  variable_id: z.string().min(1),
  voi_owner_fit: z.string().min(1),
  voi_owner_integration: z.string().min(1),
  voi_owner_ref: z.string().min(1),
};

const acquisitionBacklogProjectionV2Schema = z.union([
  z
    .object({
      ...acquisitionBacklogProjectionV2Common,
      binding_count: z.literal(0),
      gap_kind: z.literal("binding_gap"),
      score_status: z.literal("not_established"),
      score_unavailable_reason: z.literal("no_binding"),
      binding_confidence: z.null(),
      ranking_score: z.null(),
    })
    .strict(),
  z
    .object({
      ...acquisitionBacklogProjectionV2Common,
      binding_count: z.number().int().positive(),
      gap_kind: z.literal("connector_gap"),
      score_status: z.literal("established"),
      score_unavailable_reason: z.null(),
      binding_confidence: z.number().min(0).max(1),
      ranking_score: z.number().nonnegative(),
    })
    .strict()
    .superRefine((value, context) => {
      if (value.ranking_score > value.route_demand) {
        context.addIssue({
          code: "custom",
          message: "acquisition ranking score exceeds route demand",
          path: ["ranking_score"],
        });
      }
    }),
]);

export type AcquisitionBacklogProjectionV2 = z.infer<
  typeof acquisitionBacklogProjectionV2Schema
>;

const structuralRouteProjectionSchema = z
  .object({
    action_eligibility: z.enum(["not_applicable", "blocked"]),
    gap_class: z.enum(["data_gap", "structural_gap", "not_established"]),
    missing_link: z.string().min(1),
    route_class: z.string().min(1),
    route_id: z.string().min(1),
    witness_kind: z.string().min(1),
  })
  .strict()
  .superRefine((value, context) => {
    if (
      value.gap_class === "structural_gap" &&
      value.action_eligibility !== "not_applicable"
    ) {
      context.addIssue({
        code: "custom",
        message: "structural acquisition route must remain not applicable",
        path: ["action_eligibility"],
      });
    }
  });

const epochQualificationDisclosureSchema = z
  .object({
    appointment_state: z.literal("unappointed"),
    appointment_would_establish: z.literal(
      "authority to qualify native semantic production, append its history head and permit overlay activation",
    ),
    appointment_would_not_establish: z.tuple([
      z.literal("gap shape"),
      z.literal("passport validity"),
      z.literal("positive delta"),
      z.literal("re-entry"),
    ]),
    authority_owner_ref: z.null(),
    authority_role: z.literal("semantic epoch policy-admission qualifier"),
    code: z.literal("policy_admission_missing"),
    epoch_state: z.literal("pending_epoch_activation"),
    status: z.literal("not_established"),
  })
  .strict();

const n13bHistoryProjectionSchema = z
  .object({
    admission: z.enum(["not_reached", "not_established"]),
    attempt_count: z.number().int().nonnegative(),
    epoch_qualification: epochQualificationDisclosureSchema,
    execution_phase: z.enum(["executing", "terminal"]),
    overlay_epoch_count: z.number().int().nonnegative(),
    quarantine: z.enum(["none", "raw_terminal"]),
    quarantine_count: z.number().int().nonnegative(),
    raw_response_count: z.number().int().nonnegative(),
    reentry: z.enum(["not_established", "deeper_terminal"]),
    response_admitted_count: z.number().int().nonnegative(),
    terminal_count: z.number().int().nonnegative(),
    world_growth: z.enum(["not_established", "no_growth"]),
  })
  .strict();

export const acquisitionGrowthPayloadSchema: z.ZodType<AcquisitionGrowthPayload> =
  z
    .object({
      backlog: z.array(acquisitionBacklogProjectionSchema),
      carrier_liveness: z.record(z.string(), z.unknown()),
      n13b_history: n13bHistoryProjectionSchema,
      schema_version: z.literal(
        "policyos.runtime.acquisition_growth_projection.v1",
      ),
      structural_routes: z.array(structuralRouteProjectionSchema),
      summary: z
        .object({
          actual_network_call_count: z.number().int().nonnegative(),
          backlog_count: z.number().int().nonnegative(),
          family_scorecard_count: z.number().int().nonnegative(),
          metric_resolution_count: z.number().int().nonnegative(),
          selected_record_count: z.number().int().nonnegative(),
          structural_route_count: z.number().int().nonnegative(),
        })
        .strict(),
    })
    .strict()
    .superRefine((value, context) => {
      if (value.summary.backlog_count !== value.backlog.length) {
        context.addIssue({
          code: "custom",
          message: "acquisition backlog denominator mismatch",
          path: ["summary", "backlog_count"],
        });
      }
      if (
        value.summary.structural_route_count !== value.structural_routes.length
      ) {
        context.addIssue({
          code: "custom",
          message: "structural route denominator mismatch",
          path: ["summary", "structural_route_count"],
        });
      }
    });

export type AcquisitionGrowthPayloadV1 = AcquisitionGrowthPayload;

export const acquisitionGrowthPayloadV2Schema = z
  .object({
    backlog: z.array(acquisitionBacklogProjectionV2Schema),
    carrier_liveness: z.record(z.string(), z.unknown()),
    n13b_history: n13bHistoryProjectionSchema,
    schema_version: z.literal(
      "policyos.runtime.acquisition_growth_projection.v2",
    ),
    structural_routes: z.array(structuralRouteProjectionSchema),
    summary: z
      .object({
        actual_network_call_count: z.number().int().nonnegative(),
        backlog_count: z.number().int().nonnegative(),
        family_scorecard_count: z.number().int().nonnegative(),
        metric_resolution_count: z.number().int().nonnegative(),
        selected_record_count: z.number().int().nonnegative(),
        structural_route_count: z.number().int().nonnegative(),
      })
      .strict(),
  })
  .strict()
  .superRefine((value, context) => {
    if (value.summary.backlog_count !== value.backlog.length) {
      context.addIssue({
        code: "custom",
        message: "acquisition backlog denominator mismatch",
        path: ["summary", "backlog_count"],
      });
    }
    if (
      value.summary.structural_route_count !== value.structural_routes.length
    ) {
      context.addIssue({
        code: "custom",
        message: "acquisition structural route denominator mismatch",
        path: ["summary", "structural_route_count"],
      });
    }
  });

export type AcquisitionGrowthPayloadV2 = z.infer<
  typeof acquisitionGrowthPayloadV2Schema
>;

const projectionOwnerBindingSchema = z
  .object({
    binding_name: z.string(),
    owner_semantic_hash: z.string(),
    relation: z.literal("semantic_projection"),
    relative_path: z.string(),
    resolved_artifact_content_hash: z.string(),
    semantic_hash_rule_version: z.string(),
  })
  .strict();

const projectionSourceValidationSchema = z
  .object({
    bound_artifact_content_hash: z.string(),
    bound_dependency_aggregate_identity: z.string(),
    bound_dependency_count: z.number().int().nonnegative(),
    issue_codes: z.array(z.string()),
    semantic_projection_hash: z.string().nullable().optional(),
    semantic_projection_hash_rule_version: z.string().nullable().optional(),
    status: z.enum(["passed", "failed", "not_run"]),
    validator_id: z.string(),
    validator_version: z.string(),
  })
  .strict();

const acquisitionGrowthPacketShape = {
  absence_reason: z.null().optional(),
  as_of: z.string(),
  authoritative_for: z.array(z.string()),
  availability: z.literal("available"),
  export_replay_contract: z.literal(
    "policyos.runtime.export_replay_binding.v1",
  ),
  freshness: z
    .object({
      basis: z.enum([
        "source_timestamp",
        "filesystem_mtime",
        "request_observation",
      ]),
      observed_at: z.string(),
      source_as_of: z.string().nullable().optional(),
      state: z.literal("observed"),
    })
    .strict(),
  intended_audience: z.enum(["REVIEWER", "EXPERT", "MACHINE"]),
  may_not_use_for: z.array(z.string()),
  packet_schema_version: z.literal(
    "policyos.runtime.governed_projection_packet.v1",
  ),
  projection_hash: z.string(),
  projection_id: z.literal("acquisition-growth"),
  projection_rule_version: z.literal("policyos.runtime.governed_projection.v1"),
  replay_address: z.string(),
  source: z
    .object({
      artifact_content_hash: z.string(),
      declared_content_hash: z.string().nullable().optional(),
      related_artifact_bindings: z.array(projectionOwnerBindingSchema),
      relative_path: z.string(),
      validation: projectionSourceValidationSchema,
    })
    .strict(),
  source_dependency_hash: z.string(),
  source_rule_version: z.string().nullable().optional(),
  source_schema_version: z.string().nullable().optional(),
  stable_address: z.string(),
};

export const acquisitionGrowthInvalidV2BatchPacketSchema = z
  .object({
    absence_reason: z.string().min(1),
    as_of: z.iso.datetime({ offset: true }),
    authoritative_for: z.array(z.string()),
    availability: z.literal("invalid_source"),
    export_replay_contract: z.literal(
      "policyos.runtime.export_replay_binding.v1",
    ),
    freshness: z
      .object({
        basis: z.enum([
          "source_timestamp",
          "filesystem_mtime",
          "request_observation",
        ]),
        observed_at: z.iso.datetime({ offset: true }),
        source_as_of: z.iso.datetime({ offset: true }),
        state: z.literal("invalid_source"),
      })
      .strict(),
    intended_audience: z.enum(["REVIEWER", "EXPERT", "MACHINE"]),
    may_not_use_for: z.array(z.string()),
    packet_schema_version: z.literal(
      "policyos.runtime.governed_projection_packet.v1",
    ),
    payload: z.null(),
    projection_hash: z.null(),
    projection_id: z.literal("acquisition-growth"),
    projection_rule_version: z.literal(
      "policyos.runtime.governed_projection.v1",
    ),
    replay_address: z.null(),
    source: z
      .object({
        artifact_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
        declared_content_hash: z.string().nullable().optional(),
        related_artifact_bindings: z.tuple([]),
        relative_path: z.string().min(1),
        validation: z
          .object({
            bound_artifact_content_hash: z
              .string()
              .regex(/^sha256:[0-9a-f]{64}$/),
            bound_dependency_aggregate_identity: z.string().min(1),
            bound_dependency_count: z.number().int().nonnegative(),
            issue_codes: z.tuple([z.literal("unmatched_batch_database")]),
            semantic_projection_hash: z.string().nullable().optional(),
            semantic_projection_hash_rule_version: z
              .string()
              .nullable()
              .optional(),
            status: z.literal("not_run"),
            validator_id: z.literal(
              "polisyos.runtime.http.services.governed_projection_validation_worker:validate_acquisition_growth",
            ),
            validator_version: z.literal(
              "policyos.runtime.acquisition_growth_projection.v2",
            ),
          })
          .strict(),
      })
      .strict(),
    source_dependency_hash: z.null(),
    source_rule_version: z.string().nullable().optional(),
    source_schema_version: z.string().nullable().optional(),
    stable_address: z.string().min(1),
  })
  .strict()
  .superRefine((packet, context) => {
    if (
      packet.source.validation.bound_artifact_content_hash !==
      packet.source.artifact_content_hash
    ) {
      context.addIssue({
        code: "custom",
        message:
          "legacy v1 fallback source hash is not bound to the v2 refusal",
        path: ["source", "validation", "bound_artifact_content_hash"],
      });
    }
    if (packet.freshness.source_as_of !== packet.as_of) {
      context.addIssue({
        code: "custom",
        message: "legacy v1 fallback time is not bound to the v2 refusal",
        path: ["freshness", "source_as_of"],
      });
    }
  });

export type AcquisitionGrowthInvalidV2BatchPacket = z.infer<
  typeof acquisitionGrowthInvalidV2BatchPacketSchema
>;

export const acquisitionGrowthPacketSchema = z
  .object({
    ...acquisitionGrowthPacketShape,
    payload: acquisitionGrowthPayloadSchema,
  })
  .strict();

export const acquisitionGrowthPacketV2Schema = z
  .object({
    ...acquisitionGrowthPacketShape,
    payload: acquisitionGrowthPayloadV2Schema,
  })
  .strict();

export type AcquisitionGrowthPacketV2 = z.infer<
  typeof acquisitionGrowthPacketV2Schema
>;

export type LegacyDescriptiveAcquisitionBacklogProjection = Omit<
  AcquisitionGrowthPayload["backlog"][number],
  "binding_confidence" | "ranking_score"
> & {
  binding_confidence: null;
  ranking_score: null;
  score_status: "not_established";
  score_unavailable_reason: "legacy_v1_unmatched_batch_database";
  source_version: "legacy_v1_descriptive_only";
};

export type LegacyDescriptiveAcquisitionGrowthPayload = Omit<
  AcquisitionGrowthPayload,
  "backlog"
> & {
  backlog: LegacyDescriptiveAcquisitionBacklogProjection[];
};

export type LegacyDescriptiveAcquisitionGrowthPacket = Omit<
  z.infer<typeof acquisitionGrowthPacketSchema>,
  "payload"
> & {
  payload: LegacyDescriptiveAcquisitionGrowthPayload;
};

/**
 * Removes legacy numeric scores while retaining their exact wire bytes separately.
 */
export function asLegacyDescriptiveAcquisitionGrowthPacket(
  packet: z.infer<typeof acquisitionGrowthPacketSchema>,
): LegacyDescriptiveAcquisitionGrowthPacket {
  return {
    ...packet,
    payload: {
      ...packet.payload,
      backlog: packet.payload.backlog.map((row) => ({
        ...row,
        binding_confidence: null,
        ranking_score: null,
        score_status: "not_established",
        score_unavailable_reason: "legacy_v1_unmatched_batch_database",
        source_version: "legacy_v1_descriptive_only",
      })),
    },
  };
}

export type AcquisitionDecisionRequestResponseCurrent = Omit<
  AcquisitionDecisionRequestResponse,
  "world_growth"
> & { world_growth: "not_established" };
export type AcquisitionExecutionResponseCurrent = Omit<
  AcquisitionExecutionResponse,
  "world_growth"
> & { world_growth: "not_established" };

function normalizeLegacyPreExecutionOutcome(value: unknown): unknown {
  if (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    "world_growth" in value &&
    value.world_growth === "no_growth"
  ) {
    return { ...value, world_growth: "not_established" };
  }
  return value;
}

const acquisitionDecisionRequestResponseCurrentSchema = z
  .object({
    authority_decision_ref: z.string().min(1),
    human_decision_request: z
      .record(z.string(), z.unknown())
      .nullable()
      .optional(),
    outcome: z.enum(["decision_required", "decision_available"]),
    route_id: z.string().min(1),
    run_id: z.string().min(1),
    world_growth: z.literal("not_established"),
  })
  .strict();

const acquisitionExecutionResponseCurrentSchema = z
  .object({
    authority_decision_ref: z.string().min(1),
    job_id: z.string().min(1),
    receipt_phase: z.enum([
      "requested",
      "authorization_refreshed",
      "executing",
      "outcome_selected",
      "candidate_input_reentry_pending",
      "terminal",
    ]),
    route_id: z.string().min(1),
    run_id: z.string().min(1),
    selected_receipt_ref: coreArtifactRefSchema.nullable().optional(),
    status: z.enum(["accepted", "completed"]),
    world_growth: z.literal("not_established"),
  })
  .superRefine((response, context) => {
    if (
      (response.status === "completed") !==
      (response.receipt_phase === "terminal")
    ) {
      context.addIssue({
        code: "custom",
        message: "acquisition execution status and phase must agree",
        path: ["receipt_phase"],
      });
    }
    const selectedReceipt = response.selected_receipt_ref;
    if (
      [
        "authorization_refreshed",
        "executing",
        "outcome_selected",
        "candidate_input_reentry_pending",
      ].includes(response.receipt_phase) &&
      selectedReceipt == null
    ) {
      context.addIssue({
        code: "custom",
        message: "refreshed execution phases require a selected receipt",
        path: ["selected_receipt_ref"],
      });
    }
    if (
      selectedReceipt != null &&
      (selectedReceipt.manifest_profile_sha256 == null ||
        selectedReceipt.kind !==
          (response.receipt_phase === "terminal"
            ? "runtime_quality.acquisition_route_loop_receipt"
            : "runtime_quality.acquisition_candidate_experiment_phase_receipt"))
    ) {
      context.addIssue({
        code: "custom",
        message:
          "selected receipt must be profiled and match the execution phase",
        path: ["selected_receipt_ref"],
      });
    }
  })
  .strict();

export const acquisitionDecisionRequestResponseSchema: z.ZodType<AcquisitionDecisionRequestResponseCurrent> =
  z.preprocess(
    normalizeLegacyPreExecutionOutcome,
    acquisitionDecisionRequestResponseCurrentSchema,
  );

export const acquisitionExecutionResponseSchema: z.ZodType<AcquisitionExecutionResponseCurrent> =
  z.preprocess(
    normalizeLegacyPreExecutionOutcome,
    acquisitionExecutionResponseCurrentSchema,
  );
