import { z } from "zod";

import type {
  DecisionValidityStatus,
  QuantityUncertainty,
  QuantityValueOutput,
  RunTerminality,
} from "@polisyos/runtime-api-client";

import {
  HumanDecisionAllowedDecisionStructure,
  HumanDecisionPA2ReplaySelectorStructure,
  artifactManifestMigrationHistorySchema,
  humanDecisionGateStructure,
  humanDecisionReplaySelectorStructure,
} from "./humanDecision.generated";
import type { components } from "./types";
import {
  coreArtifactRefSchema,
  sameCoreArtifactRefView,
} from "@/shared/lib/domain/evidence";
import {
  decisionGradeSchema,
  simulationGradeRequiresCalibration,
} from "@/shared/lib/domain/decisionGrade";
import { compareExplicitInstants } from "@/shared/lib/domain/temporal";
import { parseRunExecutionHteProjection } from "@/shared/lib/domain/runExecutionHte";
import {
  isGeneratedProjectionAuthority,
  normalizeApiProjectionFailClosed,
  normalizeOperatorProjectionLabelFailClosed,
  type GeneratedProjectionAuthority,
} from "@/shared/lib/domain/projectionFailClosed";

export { coreArtifactRefSchema };

const apiMetaSchema = z.object({
  request_id: z.string(),
  generated_at: z.string(),
  source_kinds: z.array(z.literal("core_run")).default([]),
});

const cursorPageSchema = z.object({
  limit: z.number(),
  cursor: z.string().nullable().optional(),
  next_cursor: z.string().nullable().optional(),
  count: z.number(),
  total: z.number().nullable().optional(),
});

const temporalRefSchema = z.object({
  valid_at: z.string().nullable().optional(),
  tx_at: z.string().nullable().optional(),
  branch: z.string().nullable().optional(),
  snapshot_id: z.string().nullable().optional(),
  scenario_id: z.string().nullable().optional(),
});

const temporalScopeSchema = temporalRefSchema.nullable().optional();

const decisionValidityStatusMembers = {
  active: true,
  requires_human_review: true,
  reissued: true,
  review_required: true,
  revoked: true,
  stale: true,
  superseded: true,
  warning: true,
  withdrawn: true,
} as const satisfies Record<DecisionValidityStatus, true>;

const decisionValidityStatusSchema = z
  .string()
  .refine(
    (value): value is DecisionValidityStatus =>
      Object.hasOwn(decisionValidityStatusMembers, value),
    "unknown generated decision validity status",
  );

const runTerminalityMembers = {
  non_terminal: true,
  not_established: true,
  terminal: true,
} as const satisfies Record<RunTerminality, true>;

const runTerminalitySchema = z
  .string()
  .refine(
    (value): value is RunTerminality =>
      Object.hasOwn(runTerminalityMembers, value),
    "unknown generated run terminality",
  );

const temporalRangeSchema = z.object({
  earliest: z.string().nullable().optional(),
  latest: z.string().nullable().optional(),
});

const temporalEventPointSchema = z.object({
  id: z.string(),
  timestamp: z.string(),
  kind: z.enum([
    "run_start",
    "run_finish",
    "trace_event",
    "policy_change",
    "late_evidence",
    "correction",
    "snapshot",
    "now",
  ]),
  label: z.string(),
  valid_at: z.string().nullable().optional(),
  tx_at: z.string().nullable().optional(),
  observed: z.boolean().optional(),
});

const temporalSurfaceCapabilitySchema = z.object({
  surface: z.string(),
  supported: z.boolean(),
  resolution: z.string(),
  reason_code: z.string().nullable().optional(),
  valid_range: temporalRangeSchema.nullable().optional(),
  tx_range: temporalRangeSchema.nullable().optional(),
  nearest_event_points: z.array(temporalEventPointSchema).optional(),
  gaps: z
    .array(
      z.object({
        start: z.string().nullable().optional(),
        end: z.string().nullable().optional(),
        reason_code: z.string(),
        label: z.string().nullable().optional(),
      }),
    )
    .optional(),
});

const temporalCapabilitiesViewSchema = z.object({
  run_id: z.string().nullable().optional(),
  default_scope: temporalScopeSchema,
  valid_range: temporalRangeSchema,
  tx_range: temporalRangeSchema,
  resolution: z.string(),
  surfaces: z.array(temporalSurfaceCapabilitySchema).optional(),
  event_points: z.array(temporalEventPointSchema).optional(),
});

type DataViewRequestProfileStatus =
  components["schemas"]["RunEvidenceContextView"]["data_view_request_profile_status"];

const dataViewRequestProfileStatusMembers = {
  caller_selected_profile: true,
  worker_default_limited: true,
  not_requested: true,
  not_established: true,
} as const satisfies Record<DataViewRequestProfileStatus, true>;

const dataViewRequestProfileStatusSchema = z
  .string()
  .refine(
    (value): value is DataViewRequestProfileStatus =>
      Object.hasOwn(dataViewRequestProfileStatusMembers, value),
    "unknown generated data-view request profile status",
  )
  .default("not_established");

const artifactRefSchema = z.object({
  artifact_id: z.string(),
  kind: z.string().optional(),
  media_type: z.string().optional(),
  manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
});

const controlPreAdmissionAttemptStatusSchema = z.enum([
  "started",
  "settled",
  "admitted",
  "refused",
  "cancelled",
  "failed",
]);
const controlPreAdmissionProfileSchema = z.enum([
  "dev",
  "research",
  "governed",
  "production",
]);
const controlPreAdmissionObservationSchema = z.enum([
  "not_applicable",
  "no_call",
  "complete",
  "unavailable",
]);
const controlPreAdmissionNoCallReasonSchema = z.enum([
  "producer_run_binding_not_established",
  "provider_preflight_not_started",
]);
const controlPreAdmissionEventSchema = z
  .object({
    event_id: z.string().min(1),
    event_type: controlPreAdmissionAttemptStatusSchema,
    failure_code: z
      .string()
      .regex(/^[A-Za-z0-9._-]{1,96}$/)
      .nullable()
      .default(null),
    job_id: z.string().nullable().default(null),
    observed_at: z.iso.datetime({ offset: true }),
    producer_event_ids: z.array(z.string()).default([]),
    // A missing call state is malformed input, not a no-call observation.
    producer_event_observation: controlPreAdmissionObservationSchema,
    producer_no_call_reason: controlPreAdmissionNoCallReasonSchema
      .nullable()
      .default(null),
    sequence: z.number().int().positive(),
  })
  .strict()
  .superRefine((event, context) => {
    const reason = event.producer_no_call_reason;
    if (
      (event.producer_event_observation === "no_call") !== (reason !== null) ||
      (reason !== null && event.failure_code !== reason)
    ) {
      context.addIssue({
        code: "custom",
        path: ["producer_no_call_reason"],
        message: "control_pre_admission_event_call_state_mismatch",
      });
    }
  });
const controlPreAdmissionOwnerBindingSchema = z
  .object({
    actor_subject_sha256: z.string().regex(/^[a-f0-9]{64}$/),
    body_sha256: z.string().regex(/^[a-f0-9]{64}$/),
    cell_id: z.string().min(1),
    effective_execution_profile: controlPreAdmissionProfileSchema,
    intent_id: z.string().regex(/^[a-f0-9]{32}$/),
    purpose: z.literal("control.nl_pre_admission.v1"),
    request_content_sha256: z.string().regex(/^sha256:[a-f0-9]{64}$/),
    run_id: z.string().min(1),
    scope_id: z.literal("control.runs.nl"),
    scope_kind: z.literal("route"),
    tenant_id: z.string().min(1),
  })
  .strict();
export const controlPreAdmissionAttemptResponseSchema = z
  .object({
    attempt_id: z.string().regex(/^[a-f0-9]{32}$/),
    created_at: z.iso.datetime({ offset: true }),
    effective_execution_profile: controlPreAdmissionProfileSchema,
    failure_code: z
      .string()
      .regex(/^[A-Za-z0-9._-]{1,96}$/)
      .nullable()
      .default(null),
    history: z.array(controlPreAdmissionEventSchema).min(1),
    intent_sha256: z.string().regex(/^[a-f0-9]{64}$/),
    job_id: z.string().min(1).nullable().default(null),
    meta: apiMetaSchema,
    owner_binding: controlPreAdmissionOwnerBindingSchema,
    producer_event_ids: z.array(z.string()).default([]),
    producer_event_observation: controlPreAdmissionObservationSchema,
    producer_no_call_reason: controlPreAdmissionNoCallReasonSchema
      .nullable()
      .default(null),
    run_id: z.string().min(1),
    status: controlPreAdmissionAttemptStatusSchema,
    updated_at: z.iso.datetime({ offset: true }),
  })
  .strict()
  .superRefine((attempt, context) => {
    const reason = attempt.producer_no_call_reason;
    const lastEvent = attempt.history.at(-1);
    if (
      (attempt.producer_event_observation === "no_call") !==
        (reason !== null) ||
      (reason !== null && attempt.failure_code !== reason) ||
      lastEvent == null ||
      lastEvent.producer_no_call_reason !== reason
    ) {
      context.addIssue({
        code: "custom",
        path: ["producer_no_call_reason"],
        message: "control_pre_admission_attempt_call_state_mismatch",
      });
    }
  });
export type ControlPreAdmissionAttemptResponse = z.output<
  typeof controlPreAdmissionAttemptResponseSchema
>;
export type RunArtifactRef = components["schemas"]["ArtifactRef-Output"];

const operatorProjectionStateLabelSchema = z
  .object({
    authority: z.enum(["runtime_authority", "projection_only"]),
    label: z.string(),
    state: z.enum([
      "draft",
      "projection_only",
      "redacted",
      "stale",
      "contested",
      "projected",
      "blocked",
      "readiness_closed",
      "approved",
      "rejected",
      "published_blocked",
      "publishable",
    ]),
  })
  .transform(normalizeOperatorProjectionLabelFailClosed);

const policyDesignCaseProjectionSchema = z
  .custom<GeneratedProjectionAuthority>(isGeneratedProjectionAuthority, {
    message: "Policy Design Case projection lacks generated authority fields",
  })
  .transform(normalizeApiProjectionFailClosed);

const operatorDiagnosticSchema = z.object({
  authoritative_runtime_state: z.string(),
  projection_source: z.string(),
  owner: z.string(),
  phase: z.string(),
  first_blocking_cause: z.string(),
  upstream_missing_input: z.string().nullable().optional(),
  downstream_impact: z.string(),
  authority_refs: z.record(z.string(), z.string()).optional(),
  blocker_overridable: z.boolean().default(false),
  evidence_refs: z.array(z.string()).optional(),
  next_diagnostic_command: z.string(),
  projection_labels: z.array(operatorProjectionStateLabelSchema).optional(),
});

const runN5InteractionSampleSchema = z
  .object({
    seed: z.number().int(),
    value: z.number(),
  })
  .strict();

const runN5InteractionSamplingSummarySchema = z
  .object({
    status: z.enum(["estimated", "standard_error_not_estimated"]),
    replicate_count: z.number().int().positive(),
    seeds: z.array(z.number().int()).min(1),
    samples: z.array(runN5InteractionSampleSchema).min(1),
    mean: z.number(),
    standard_error: z.number().nullable(),
  })
  .strict()
  .superRefine((summary, context) => {
    const values = summary.samples.map((sample) => sample.value);
    const expectedMean =
      values.reduce((sum, value) => sum + value, 0) / values.length;
    const expectedStatus =
      values.length === 1 ? "standard_error_not_estimated" : "estimated";
    if (
      summary.replicate_count !== summary.seeds.length ||
      summary.replicate_count !== summary.samples.length ||
      new Set(summary.seeds).size !== summary.seeds.length ||
      summary.samples.some(
        (sample, index) => sample.seed !== summary.seeds[index],
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["seeds"],
        message: "run_n5_interaction_seed_denominator_mismatch",
      });
    }
    if (summary.status !== expectedStatus) {
      context.addIssue({
        code: "custom",
        path: ["status"],
        message: "run_n5_interaction_sampling_status_mismatch",
      });
    }
    if (Math.abs(summary.mean - expectedMean) > 1e-12) {
      context.addIssue({
        code: "custom",
        path: ["mean"],
        message: "run_n5_interaction_mean_recomputation_mismatch",
      });
    }
    if (values.length === 1) {
      if (summary.standard_error !== null) {
        context.addIssue({
          code: "custom",
          path: ["standard_error"],
          message: "run_n5_interaction_single_draw_se_must_be_unestimated",
        });
      }
    } else {
      const sampleVariance =
        values.reduce((sum, value) => sum + (value - expectedMean) ** 2, 0) /
        (values.length - 1);
      const expectedSe = Math.sqrt(sampleVariance / values.length);
      if (
        summary.standard_error === null ||
        Math.abs(summary.standard_error - expectedSe) > 1e-12
      ) {
        context.addIssue({
          code: "custom",
          path: ["standard_error"],
          message: "run_n5_interaction_se_recomputation_mismatch",
        });
      }
    }
  });

const runN5InteractionTermSchema = z
  .object({
    atom_ids: z.tuple([z.string().min(1), z.string().min(1)]),
    outcome: z.string().min(1),
    by_step: z.record(z.string(), z.number()),
    replication_sampling_by_step: z
      .record(z.string(), runN5InteractionSamplingSummarySchema)
      .default({}),
  })
  .strict()
  .superRefine((term, context) => {
    for (const [step, summary] of Object.entries(
      term.replication_sampling_by_step,
    )) {
      if (
        !(step in term.by_step) ||
        Math.abs(term.by_step[step] - summary.mean) > 1e-12
      ) {
        context.addIssue({
          code: "custom",
          path: ["replication_sampling_by_step", step],
          message: "run_n5_interaction_sample_mean_mismatch",
        });
      }
    }
  });

const runN5InteractionEvidenceSchema = z
  .object({
    schema_version: z.enum([
      "policyos.runtime.joint_simulation_horizon.v1",
      "policyos.runtime.joint_simulation_horizon.v2",
      "policyos.runtime.joint_simulation_horizon.v3",
      "policyos.runtime.joint_simulation_horizon.v4",
      "policyos.runtime.joint_simulation_horizon.v5",
    ]),
    numeric_interaction: z.enum([
      "none",
      "additive",
      "non_additive",
      "unsupported",
    ]),
    numeric_interaction_basis: z.enum([
      "finite_checked_model_point_estimate_only",
      "not_established",
    ]),
    interaction_sampling_status: z.enum([
      "estimated",
      "standard_error_not_estimated",
      "not_established",
    ]),
    interaction_terms: z.array(runN5InteractionTermSchema).default([]),
    higher_order_residuals: z.record(
      z.string(),
      z.record(z.string(), z.number()),
    ),
    higher_order_residual_sampling: z.record(
      z.string(),
      z.record(z.string(), runN5InteractionSamplingSummarySchema),
    ),
    checked_interaction_orders: z.array(z.number().int()).default([]),
    authority_purpose: z.literal("candidate_checked_model_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((evidence, context) => {
    const current =
      evidence.schema_version ===
        "policyos.runtime.joint_simulation_horizon.v4" ||
      evidence.schema_version ===
        "policyos.runtime.joint_simulation_horizon.v5";
    if (!current) {
      if (
        evidence.numeric_interaction !== "unsupported" ||
        evidence.numeric_interaction_basis !== "not_established" ||
        evidence.interaction_sampling_status !== "not_established" ||
        Object.keys(evidence.higher_order_residual_sampling).length > 0 ||
        evidence.interaction_terms.some(
          (term) => Object.keys(term.replication_sampling_by_step).length > 0,
        )
      ) {
        context.addIssue({
          code: "custom",
          message: "run_n5_legacy_interaction_uncertainty_laundered",
        });
      }
      return;
    }
    const estimated = evidence.interaction_sampling_status === "estimated";
    if (
      estimated !==
      (evidence.numeric_interaction_basis ===
        "finite_checked_model_point_estimate_only")
    ) {
      context.addIssue({
        code: "custom",
        path: ["numeric_interaction_basis"],
        message: "run_n5_interaction_basis_status_mismatch",
      });
    }
    if (!estimated && evidence.numeric_interaction !== "unsupported") {
      context.addIssue({
        code: "custom",
        path: ["numeric_interaction"],
        message: "run_n5_unestimated_interaction_classification_not_limited",
      });
    }
    if (evidence.interaction_sampling_status !== "not_established") {
      for (const term of evidence.interaction_terms) {
        if (
          Object.keys(term.by_step).length !==
          Object.keys(term.replication_sampling_by_step).length
        ) {
          context.addIssue({
            code: "custom",
            path: ["interaction_terms"],
            message: "run_n5_interaction_summary_step_missing",
          });
        }
      }
      for (const [outcome, byStep] of Object.entries(
        evidence.higher_order_residuals,
      )) {
        if (
          Object.keys(byStep).length !==
          Object.keys(evidence.higher_order_residual_sampling[outcome] ?? {})
            .length
        ) {
          context.addIssue({
            code: "custom",
            path: ["higher_order_residual_sampling", outcome],
            message: "run_n5_residual_summary_step_missing",
          });
        }
      }
    }
  });

type RunN5InteractionEvidence = z.infer<typeof runN5InteractionEvidenceSchema>;

type RunN5ParentInteractionScope = {
  atom_ids: string[];
  selected_outcomes: string[];
  executed_steps?: number[];
  replication_seeds?: number[];
};

function validateRunN5InteractionScope(
  evidence: RunN5InteractionEvidence | null | undefined,
  parent: RunN5ParentInteractionScope,
  context: z.RefinementCtx,
): void {
  if (
    evidence == null ||
    (evidence.schema_version !==
      "policyos.runtime.joint_simulation_horizon.v4" &&
      evidence.schema_version !==
        "policyos.runtime.joint_simulation_horizon.v5")
  ) {
    return;
  }
  const addIssue = (message: string, path: (string | number)[] = []) => {
    context.addIssue({
      code: "custom",
      path: ["n5_interaction_evidence", ...path],
      message: `run_n5_interaction_scope_${message}`,
    });
  };
  const atoms = parent.atom_ids;
  const outcomes = parent.selected_outcomes;
  const steps = parent.executed_steps;
  const seeds = parent.replication_seeds;
  if (
    atoms.length === 0 ||
    outcomes.length === 0 ||
    steps == null ||
    steps.length === 0 ||
    seeds == null ||
    seeds.length === 0 ||
    new Set(atoms).size !== atoms.length ||
    new Set(outcomes).size !== outcomes.length ||
    new Set(steps).size !== steps.length ||
    new Set(seeds).size !== seeds.length ||
    [...atoms, ...outcomes].some((value) => value.length === 0)
  ) {
    addIssue("parent_context_missing_or_invalid");
    return;
  }

  const pairKey = (ids: string[]): string | null => {
    if (ids.length !== 2 || ids[0] === ids[1]) return null;
    return JSON.stringify([...ids].sort(compareUnicodeCodePoints));
  };
  const expectedPairs = new Set<string>();
  for (let left = 0; left < atoms.length; left += 1) {
    for (let right = left + 1; right < atoms.length; right += 1) {
      const key = pairKey([atoms[left] ?? "", atoms[right] ?? ""]);
      if (key != null) expectedPairs.add(key);
    }
  }
  const expectedPairOutcomes = new Set<string>();
  for (const pair of expectedPairs) {
    for (const outcome of outcomes) {
      expectedPairOutcomes.add(JSON.stringify([pair, outcome]));
    }
  }
  const expectedStepKeys = new Set(steps.map(String));
  const sameSet = (left: Iterable<string>, right: Set<string>) => {
    const values = [...left];
    return (
      values.length === right.size && values.every((value) => right.has(value))
    );
  };
  const isSubset = (left: Iterable<string>, right: Set<string>) =>
    [...left].every((value) => right.has(value));
  const samplingEstablished =
    evidence.interaction_sampling_status !== "not_established";
  const actualPairOutcomes = new Set<string>();
  for (const [termIndex, term] of evidence.interaction_terms.entries()) {
    const pair = pairKey(term.atom_ids);
    const identity = pair == null ? null : JSON.stringify([pair, term.outcome]);
    if (
      pair == null ||
      !expectedPairs.has(pair) ||
      !outcomes.includes(term.outcome) ||
      identity == null ||
      actualPairOutcomes.has(identity)
    ) {
      addIssue("foreign_or_duplicate_pair", ["interaction_terms", termIndex]);
      continue;
    }
    actualPairOutcomes.add(identity);
    const meanSteps = Object.keys(term.by_step);
    const summarySteps = Object.keys(term.replication_sampling_by_step);
    if (!sameSet(meanSteps, expectedStepKeys)) {
      addIssue("pair_step_basis_incomplete", ["interaction_terms", termIndex]);
    }
    if (
      !isSubset(summarySteps, expectedStepKeys) ||
      !isSubset(summarySteps, new Set(meanSteps))
    ) {
      addIssue("foreign_pair_step", ["interaction_terms", termIndex]);
    }
    for (const [step, summary] of Object.entries(
      term.replication_sampling_by_step,
    )) {
      if (
        summary.seeds.length !== seeds.length ||
        summary.seeds.some((seed, index) => seed !== seeds[index])
      ) {
        addIssue("seed_basis_mismatch", [
          "interaction_terms",
          termIndex,
          "replication_sampling_by_step",
          step,
        ]);
      }
    }
    if (
      (samplingEstablished && !sameSet(summarySteps, expectedStepKeys)) ||
      (summarySteps.length > 0 && !sameSet(summarySteps, expectedStepKeys))
    ) {
      addIssue("pair_step_basis_incomplete", ["interaction_terms", termIndex]);
    }
  }
  if (!sameSet(actualPairOutcomes, expectedPairOutcomes)) {
    addIssue("pair_set_incomplete");
  }

  const expectedResidualOutcomes = new Set(atoms.length >= 3 ? outcomes : []);
  const residualOutcomes = Object.keys(evidence.higher_order_residuals);
  const residualSamplingOutcomes = Object.keys(
    evidence.higher_order_residual_sampling,
  );
  if (
    !isSubset(residualOutcomes, expectedResidualOutcomes) ||
    !isSubset(residualSamplingOutcomes, expectedResidualOutcomes) ||
    !isSubset(residualSamplingOutcomes, new Set(residualOutcomes))
  ) {
    addIssue("foreign_residual_outcome");
  }
  for (const outcome of residualOutcomes) {
    const meanSteps = Object.keys(
      evidence.higher_order_residuals[outcome] ?? {},
    );
    const summaries = evidence.higher_order_residual_sampling[outcome] ?? {};
    const summarySteps = Object.keys(summaries);
    if (!sameSet(meanSteps, expectedStepKeys)) {
      addIssue("residual_step_basis_incomplete", [
        "higher_order_residuals",
        outcome,
      ]);
    }
    if (
      !isSubset(summarySteps, expectedStepKeys) ||
      !isSubset(summarySteps, new Set(meanSteps))
    ) {
      addIssue("foreign_residual_step", [
        "higher_order_residual_sampling",
        outcome,
      ]);
    }
    for (const [step, summary] of Object.entries(summaries)) {
      if (
        summary.seeds.length !== seeds.length ||
        summary.seeds.some((seed, index) => seed !== seeds[index])
      ) {
        addIssue("residual_seed_basis_mismatch", [
          "higher_order_residual_sampling",
          outcome,
          step,
        ]);
      }
    }
    if (
      (samplingEstablished && !sameSet(summarySteps, expectedStepKeys)) ||
      (summarySteps.length > 0 && !sameSet(summarySteps, expectedStepKeys))
    ) {
      addIssue("residual_step_basis_incomplete", [
        "higher_order_residual_sampling",
        outcome,
      ]);
    }
  }
  if (!sameSet(new Set(residualOutcomes), expectedResidualOutcomes)) {
    addIssue("residual_basis_incomplete");
  }

  const expectedOrders =
    atoms.length === 3 ? [1, 2, 3] : atoms.length >= 2 ? [1, 2] : [1];
  const checked = evidence.checked_interaction_orders;
  const sortedUnique = [...new Set(checked)].sort(
    (left, right) => left - right,
  );
  if (
    sortedUnique.length !== checked.length ||
    checked.some((order, index) => order !== sortedUnique[index]) ||
    checked.some((order) => !expectedOrders.includes(order)) ||
    checked.length !== expectedOrders.length ||
    checked.some((order, index) => order !== expectedOrders[index])
  ) {
    addIssue("checked_orders_mismatch");
  }
}

const runCandidateSimulationN8ChildSourceBindingSchema = z
  .object({
    child_node_ref: z.string().min(1),
    child_design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    n4_source_ref: coreArtifactRefSchema,
    context_job_ref: coreArtifactRefSchema,
    n5_input_ref: coreArtifactRefSchema,
    n5_result_ref: coreArtifactRefSchema,
    profile_config_ref: z.string().min(1),
    profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    source_intervention_id: z.string().min(1),
    source_atom_id: z.string().regex(/^atom_[a-f0-9]{16}$/),
    source_atom_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    source_problem_frame_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    parent_atom_id: z.string().regex(/^atom_[a-f0-9]{16}$/),
    parent_atom_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  })
  .strict()
  .superRefine((binding, context) => {
    const expected: Array<[z.infer<typeof coreArtifactRefSchema>, string[]]> = [
      [
        binding.n4_source_ref,
        [
          "runtime.generation_source_handoff",
          "runtime.quality.n4_candidate_scenario_source",
        ],
      ],
      [
        binding.context_job_ref,
        ["runtime.quality.cycle_substrate_context_job"],
      ],
      [binding.n5_input_ref, ["runtime.quality.candidate_simulation_n5_input"]],
      [binding.n5_result_ref, ["polisyos.runtime.joint_simulation_result"]],
    ];
    for (const [ref, kinds] of expected) {
      if (
        !kinds.includes(ref.kind ?? "") ||
        ref.media_type !== "application/json"
      ) {
        context.addIssue({
          code: "custom",
          message: "run_n8_joint_child_source_ref_invalid",
        });
      }
    }
  });

const runCandidateSimulationN5ObservationSchema = z
  .object({
    node_ref: z.string().min(1),
    design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    design_problem_basis_ref: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    cycle_index: z.number().int().nonnegative().nullable().optional(),
    candidate_id: z.string().min(1).nullable().optional(),
    atom_ids: z.array(z.string()).default([]),
    selected_outcomes: z.array(z.string()).default([]),
    executed_steps: z.array(z.number().int()).default([]),
    replication_seeds: z.array(z.number().int()).default([]),
    status: z.enum([
      "joint_simulated",
      "simulation_pending_n5",
      "simulation_blocked",
    ]),
    simulation_ref: z.string().nullable().optional(),
    simulation_result_ref: coreArtifactRefSchema.nullable().optional(),
    n5_execution_ref: coreArtifactRefSchema.nullable().optional(),
    result_body_status: z
      .enum(["not_applicable", "resolved", "not_established"])
      .nullable()
      .optional(),
    result_body_limitation_code: z
      .enum([
        "candidate_n5_result_body_request_binding_not_established",
        "candidate_n5_result_body_selected_manifest_view_not_established",
        "candidate_n5_result_body_execution_not_successful",
        "candidate_n5_result_body_content_refused",
      ])
      .nullable()
      .optional(),
    result_body: z
      .lazy(() => runCandidateSimulationN5ResultBodySchema)
      .nullable()
      .optional(),
    n4_source_ref: coreArtifactRefSchema.nullable().optional(),
    context_job_ref: coreArtifactRefSchema.nullable().optional(),
    n5_input_ref: coreArtifactRefSchema.nullable().optional(),
    profile_config_ref: z.string().min(1).nullable().optional(),
    profile_selection_ref: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    lineage_status: z
      .enum(["resolved", "not_established"])
      .nullable()
      .optional(),
    lineage_limitation_code: z.string().min(1).nullable().optional(),
    currentness_status: z.literal("not_established").nullable().optional(),
    world_model_record_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    k_world_ref_before: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    k_world_ref_after: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    authority_blockers: z.array(z.string()).default([]),
    n5_interaction_evidence: runN5InteractionEvidenceSchema
      .nullable()
      .optional(),
    n8_numeric_interaction: z
      .enum(["none", "additive", "non_additive", "unsupported"])
      .nullable()
      .optional(),
    n8_numeric_interaction_basis: z
      .enum(["finite_checked_model_point_estimate_only", "not_established"])
      .nullable()
      .optional(),
    n8_interaction_sampling_status: z
      .enum(["estimated", "standard_error_not_estimated", "not_established"])
      .nullable()
      .optional(),
    n8_status: z
      .enum([
        "value_ready",
        "value_conditional",
        "value_blocked",
        "value_pending_n8",
      ])
      .nullable()
      .optional(),
    n8_authority_blockers: z.array(z.string()).default([]),
    n8_candidate_value_ref: z.string().nullable().optional(),
    n8_candidate_decision_grade: z.literal("low").nullable().optional(),
    n8_joint_request_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    n8_joint_world_model_record_ref: z.string().min(1).nullable().optional(),
    n8_joint_outcome_units: z.record(z.string(), z.string()).optional(),
    n8_joint_parent_atom_ids: z
      .array(z.string().regex(/^atom_[a-f0-9]{16}$/))
      .default([]),
    n8_joint_parent_atom_content_hashes: z
      .array(z.string().regex(/^sha256:[0-9a-f]{64}$/))
      .default([]),
    n8_parent_child_refs: z.array(z.string().min(1)).default([]),
    n8_parent_child_source_bindings: z
      .array(runCandidateSimulationN8ChildSourceBindingSchema)
      .default([]),
    n8_joint_scope_status: z
      .enum(["resolved", "not_established"])
      .nullable()
      .optional(),
    n8_joint_scope_limitation_code: z.string().min(1).nullable().optional(),
    n8_joint_value_limitation_code: z
      .literal("joint_interaction_rule_not_established")
      .nullable()
      .optional(),
    n8_candidate_joint_selection_status: z
      .enum(["resolved", "not_established"])
      .nullable()
      .optional(),
    n8_candidate_joint_selection_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    n8_candidate_parent_atom_ids: z
      .array(z.string().regex(/^atom_[a-f0-9]{16}$/))
      .default([]),
    n8_candidate_parent_atom_content_hashes: z
      .array(z.string().regex(/^sha256:[0-9a-f]{64}$/))
      .default([]),
    n8_candidate_derived_atom_ids: z
      .array(z.string().regex(/^atom_[a-f0-9]{16}$/))
      .default([]),
    n8_candidate_derived_atom_content_hashes: z
      .array(z.string().regex(/^sha256:[0-9a-f]{64}$/))
      .default([]),
    n8_selected_member_relationship: z
      .literal("joint_components")
      .nullable()
      .optional(),
    n8_authored_joint_relation_ref: coreArtifactRefSchema.nullable().optional(),
    n8_authored_joint_request_payload_ref: coreArtifactRefSchema
      .nullable()
      .optional(),
    n8_authored_joint_intent_digest: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    n8_candidate_parent_intervention_ids: z
      .array(z.string().min(1))
      .default([]),
    n8_candidate_parent_child_refs: z.array(z.string().min(1)).default([]),
    n8_candidate_joint_selection_limitation_code: z
      .literal("parent_joint_candidate_source_selection_not_established")
      .nullable()
      .optional(),
    n8_candidate_member_basis: z
      .enum([
        "hypothetical_all_unique_n4_source_members",
        "authored_materialized_n4_source_members",
        "not_established",
      ])
      .nullable()
      .optional(),
    n8_source_candidate_relationship: z
      .enum(["alternatives", "not_established"])
      .nullable()
      .optional(),
    n8_policy_composition_status: z
      .enum(["not_established", "authored_candidate"])
      .nullable()
      .optional(),
    n8_policy_composition_limitation_code: z
      .enum([
        "n4_source_candidates_are_alternatives_not_authored_compound_design",
        "legacy_selection_receipt_has_no_composition_basis",
        "parent_joint_candidate_source_selection_not_established",
        "authored_candidate_coupling_not_established",
      ])
      .nullable()
      .optional(),
    n8_child_to_parent_refinement_status: z
      .literal("not_established")
      .nullable()
      .optional(),
    n8_child_to_parent_refinement_limitation_code: z
      .enum([
        "child_to_parent_refinement_rule_not_established",
        "legacy_selection_receipt_has_no_refinement_basis",
        "parent_joint_candidate_source_selection_not_established",
      ])
      .nullable()
      .optional(),
  })
  .strict()
  .superRefine((observation, context) => {
    const execution = observation.n5_execution_ref;
    if (
      execution != null &&
      (execution.kind !== "runtime.quality.candidate_simulation_execution" ||
        execution.media_type !== "application/json" ||
        execution.manifest_profile_sha256 == null)
    ) {
      context.addIssue({
        code: "custom",
        message: "run_n5_candidate_execution_ref_invalid",
      });
    }
    const body = observation.result_body;
    const bodyStatus = observation.result_body_status;
    const limitation = observation.result_body_limitation_code;
    if (observation.simulation_result_ref == null) {
      if (
        body != null ||
        (bodyStatus != null && bodyStatus !== "not_applicable") ||
        limitation != null
      ) {
        context.addIssue({
          code: "custom",
          message: "run_n5_candidate_result_body_without_result_ref",
        });
      }
    } else if (body == null) {
      if (
        bodyStatus === "resolved" ||
        bodyStatus === "not_applicable" ||
        (bodyStatus === "not_established" && limitation == null) ||
        (bodyStatus == null && limitation != null)
      ) {
        context.addIssue({
          code: "custom",
          message: "run_n5_candidate_result_body_status_invalid",
        });
      }
    } else if (
      observation.status !== "joint_simulated" ||
      bodyStatus !== "resolved" ||
      limitation != null ||
      execution == null ||
      !sameCoreArtifactRefView(
        body.artifact_ref,
        observation.simulation_result_ref,
      ) ||
      body.world_model_record_content_hash !==
        observation.world_model_record_content_hash ||
      JSON.stringify(body.atom_ids) !== JSON.stringify(observation.atom_ids) ||
      JSON.stringify(body.selected_outcomes) !==
        JSON.stringify(observation.selected_outcomes)
    ) {
      context.addIssue({
        code: "custom",
        message: "run_n5_candidate_result_body_parent_binding_invalid",
      });
    }
    if (
      body != null &&
      (![
        "runtime.generation_source_handoff",
        "runtime.quality.n4_candidate_scenario_source",
      ].includes(observation.n4_source_ref?.kind ?? "") ||
        observation.n4_source_ref?.media_type !== "application/json" ||
        observation.n4_source_ref.manifest_profile_sha256 == null ||
        observation.context_job_ref?.kind !==
          "runtime.quality.cycle_substrate_context_job" ||
        observation.context_job_ref.media_type !== "application/json" ||
        observation.n5_input_ref?.kind !==
          "runtime.quality.candidate_simulation_n5_input" ||
        observation.n5_input_ref.media_type !== "application/json" ||
        observation.n5_input_ref.manifest_profile_sha256 == null ||
        observation.profile_config_ref == null ||
        observation.profile_selection_ref == null ||
        observation.lineage_status == null ||
        (observation.lineage_status === "resolved" &&
          observation.lineage_limitation_code != null) ||
        (observation.lineage_status === "not_established" &&
          observation.lineage_limitation_code == null))
    ) {
      context.addIssue({
        code: "custom",
        message: "run_n5_candidate_result_body_lineage_invalid",
      });
    }
    validateRunN5InteractionScope(
      observation.n5_interaction_evidence,
      observation,
      context,
    );
    const candidateSelectionStatus =
      observation.n8_candidate_joint_selection_status;
    const candidateSelectionHash =
      observation.n8_candidate_joint_selection_content_hash;
    const candidateAtomIds = observation.n8_candidate_parent_atom_ids ?? [];
    const candidateAtomHashes =
      observation.n8_candidate_parent_atom_content_hashes ?? [];
    const candidateInterventionIds =
      observation.n8_candidate_parent_intervention_ids ?? [];
    const candidateChildRefs = observation.n8_candidate_parent_child_refs ?? [];
    const candidateSelectionLimitation =
      observation.n8_candidate_joint_selection_limitation_code;
    const candidateMemberBasis = observation.n8_candidate_member_basis;
    const sourceCandidateRelationship =
      observation.n8_source_candidate_relationship;
    const compositionStatus = observation.n8_policy_composition_status;
    const compositionLimitation =
      observation.n8_policy_composition_limitation_code;
    const refinementStatus = observation.n8_child_to_parent_refinement_status;
    const refinementLimitation =
      observation.n8_child_to_parent_refinement_limitation_code;
    const derivedIds = observation.n8_candidate_derived_atom_ids;
    const derivedHashes = observation.n8_candidate_derived_atom_content_hashes;
    const authored =
      candidateMemberBasis === "authored_materialized_n4_source_members";
    const derivedFieldsPresent =
      derivedIds.length > 0 || derivedHashes.length > 0;
    const materialized =
      authored ||
      (candidateMemberBasis === "hypothetical_all_unique_n4_source_members" &&
        derivedFieldsPresent);
    const authoredFieldsPresent =
      observation.n8_selected_member_relationship != null ||
      observation.n8_authored_joint_relation_ref != null ||
      observation.n8_authored_joint_request_payload_ref != null ||
      observation.n8_authored_joint_intent_digest != null;
    if (authoredFieldsPresent && !authored) {
      context.addIssue({
        code: "custom",
        message: "run_n8_authored_joint_basis_missing",
      });
    }
    if (derivedFieldsPresent && !materialized) {
      context.addIssue({
        code: "custom",
        message: "run_n8_materialized_joint_basis_missing",
      });
    }
    const candidateSelectionFieldsPresent =
      candidateSelectionHash != null ||
      candidateAtomIds.length > 0 ||
      candidateAtomHashes.length > 0 ||
      candidateInterventionIds.length > 0 ||
      candidateChildRefs.length > 0 ||
      candidateSelectionLimitation != null ||
      candidateMemberBasis != null ||
      sourceCandidateRelationship != null ||
      compositionStatus != null ||
      compositionLimitation != null ||
      refinementStatus != null ||
      refinementLimitation != null ||
      authoredFieldsPresent ||
      derivedFieldsPresent;
    if (candidateSelectionStatus == null) {
      if (candidateSelectionFieldsPresent) {
        context.addIssue({
          code: "custom",
          path: ["n8_candidate_joint_selection_status"],
          message: "run_n8_candidate_joint_selection_status_missing",
        });
      }
    } else if (candidateSelectionStatus === "not_established") {
      if (
        candidateSelectionLimitation == null ||
        candidateSelectionHash != null ||
        candidateAtomIds.length > 0 ||
        candidateAtomHashes.length > 0 ||
        candidateInterventionIds.length > 0 ||
        candidateChildRefs.length > 0 ||
        candidateMemberBasis !== "not_established" ||
        sourceCandidateRelationship !== "not_established" ||
        compositionStatus !== "not_established" ||
        compositionLimitation !==
          "parent_joint_candidate_source_selection_not_established" ||
        refinementStatus !== "not_established" ||
        refinementLimitation !==
          "parent_joint_candidate_source_selection_not_established"
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_candidate_joint_selection_limitation_code"],
          message: "run_n8_candidate_joint_selection_limitation_missing",
        });
      }
    } else {
      const unique = (values: string[]) =>
        new Set(values).size === values.length;
      const validHypotheticalBasis =
        candidateMemberBasis === "hypothetical_all_unique_n4_source_members" &&
        sourceCandidateRelationship === "alternatives" &&
        compositionLimitation ===
          "n4_source_candidates_are_alternatives_not_authored_compound_design" &&
        refinementLimitation ===
          "child_to_parent_refinement_rule_not_established";
      const validLegacyBasis =
        candidateMemberBasis === "not_established" &&
        sourceCandidateRelationship === "not_established" &&
        compositionLimitation ===
          "legacy_selection_receipt_has_no_composition_basis" &&
        refinementLimitation ===
          "legacy_selection_receipt_has_no_refinement_basis";
      const validDerivedBinding =
        observation.atom_ids.length >= 2 &&
        derivedIds.length === observation.atom_ids.length &&
        unique(derivedIds) &&
        derivedHashes.length === observation.atom_ids.length &&
        unique(derivedHashes) &&
        derivedIds.every(
          (id, index) => id === `atom_${derivedHashes[index]?.slice(7, 23)}`,
        ) &&
        derivedHashes.every(
          (hash, index) => hash !== candidateAtomHashes[index],
        );
      if (materialized && !validDerivedBinding) {
        context.addIssue({
          code: "custom",
          message: authored
            ? "run_n8_authored_joint_binding_incomplete"
            : "run_n8_materialized_joint_binding_incomplete",
        });
      }
      const validAuthoredBasis =
        authored &&
        sourceCandidateRelationship === "alternatives" &&
        observation.n8_selected_member_relationship === "joint_components" &&
        compositionStatus === "authored_candidate" &&
        compositionLimitation ===
          "authored_candidate_coupling_not_established" &&
        refinementLimitation ===
          "child_to_parent_refinement_rule_not_established" &&
        validDerivedBinding &&
        observation.n8_authored_joint_intent_digest != null &&
        [
          [
            observation.n8_authored_joint_relation_ref,
            "runtime.quality.recursive_authored_joint_relation",
          ],
          [
            observation.n8_authored_joint_request_payload_ref,
            "runtime.control_job_payload.natural_language_run",
          ],
        ].every(([value, kind]) => {
          const ref = value as
            | z.infer<typeof coreArtifactRefSchema>
            | null
            | undefined;
          return (
            ref != null &&
            ref.kind === kind &&
            ref.media_type === "application/json" &&
            ref.manifest_profile_sha256 != null
          );
        });
      if (
        candidateSelectionHash == null ||
        candidateSelectionLimitation != null ||
        candidateAtomIds.length === 0 ||
        candidateAtomIds.length !== observation.atom_ids.length ||
        !unique(candidateAtomIds) ||
        candidateAtomHashes.length !== observation.atom_ids.length ||
        !unique(candidateAtomHashes) ||
        candidateInterventionIds.length !== observation.atom_ids.length ||
        candidateInterventionIds.some(
          (value, index) => value !== observation.atom_ids[index],
        ) ||
        candidateChildRefs.length !== observation.atom_ids.length ||
        !unique(candidateChildRefs) ||
        observation.n8_joint_scope_status !== "not_established" ||
        !["value_pending_n8", "value_conditional"].includes(
          observation.n8_status ?? "",
        ) ||
        compositionStatus !==
          (authored ? "authored_candidate" : "not_established") ||
        refinementStatus !== "not_established" ||
        !(validHypotheticalBasis || validLegacyBasis || validAuthoredBasis)
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_candidate_parent_atom_content_hashes"],
          message: "run_n8_candidate_joint_selection_binding_incomplete",
        });
      }
    }
    if (authored && candidateSelectionStatus !== "resolved") {
      context.addIssue({
        code: "custom",
        message: "run_n8_authored_joint_binding_incomplete",
      });
    }
    if (materialized && candidateSelectionStatus !== "resolved") {
      context.addIssue({
        code: "custom",
        message: "run_n8_materialized_joint_binding_incomplete",
      });
    }
    const fields = [
      observation.n8_numeric_interaction,
      observation.n8_numeric_interaction_basis,
      observation.n8_interaction_sampling_status,
    ];
    if (fields.some((value) => value != null)) {
      if (
        observation.n5_interaction_evidence == null ||
        fields.some((value) => value == null) ||
        observation.n8_numeric_interaction !==
          observation.n5_interaction_evidence.numeric_interaction ||
        observation.n8_numeric_interaction_basis !==
          observation.n5_interaction_evidence.numeric_interaction_basis ||
        observation.n8_interaction_sampling_status !==
          observation.n5_interaction_evidence.interaction_sampling_status
      ) {
        context.addIssue({
          code: "custom",
          path: ["n5_interaction_evidence"],
          message: "run_n5_n8_interaction_qualification_missing_or_mismatched",
        });
      }
    }
    if (observation.n8_status === "value_conditional") {
      if (
        observation.n5_interaction_evidence == null ||
        observation.n8_numeric_interaction == null ||
        observation.n8_numeric_interaction_basis == null ||
        observation.n8_interaction_sampling_status == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["n5_interaction_evidence"],
          message: "run_n5_n8_conditional_interaction_missing",
        });
      }
      if (
        observation.n8_numeric_interaction === "unsupported" &&
        !(observation.n8_authority_blockers ?? []).includes(
          "interaction_numeric_classification_unsupported",
        )
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_authority_blockers"],
          message: "run_n5_n8_unsupported_interaction_not_limited",
        });
      }
      if (
        observation.n8_interaction_sampling_status != null &&
        observation.n8_interaction_sampling_status !== "estimated" &&
        ![
          "interaction_sampling_not_established",
          "standard_error_not_estimated",
          "legacy_interaction_not_established",
        ].some((code) =>
          (observation.n8_authority_blockers ?? []).includes(code),
        )
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_authority_blockers"],
          message: "run_n5_n8_unestimated_interaction_not_limited",
        });
      }
    }
    const jointScope = observation.n8_joint_scope_status;
    const candidateValuePresent =
      observation.n8_candidate_value_ref != null ||
      observation.n8_candidate_decision_grade != null;
    const requiredCandidateBlockers = [
      "n5_execution_request_provenance_not_established",
      authored
        ? "authored_candidate_coupling_not_established"
        : "n4_source_candidates_are_alternatives_not_authored_compound_design",
      "child_to_parent_refinement_rule_not_established",
    ];
    if (
      candidateValuePresent &&
      (observation.n8_status !== "value_conditional" ||
        observation.simulation_result_ref == null ||
        observation.n8_candidate_value_ref !==
          observation.simulation_result_ref.artifact_id ||
        jointScope !== "not_established" ||
        requiredCandidateBlockers.some(
          (blocker) => !observation.n8_authority_blockers.includes(blocker),
        ))
    ) {
      context.addIssue({
        code: "custom",
        path: ["n8_candidate_value_ref"],
        message: "run_n8_joint_candidate_conditional_binding_invalid",
      });
    }
    if (
      observation.n8_status === "value_conditional" &&
      jointScope != null &&
      (observation.n8_candidate_value_ref == null ||
        observation.n8_candidate_decision_grade == null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["n8_candidate_value_ref"],
        message: "run_n8_joint_candidate_conditional_value_missing",
      });
    }
    if (jointScope == null) {
      const jointFieldsPresent =
        observation.n8_joint_request_content_hash != null ||
        observation.n8_joint_world_model_record_ref != null ||
        Object.keys(observation.n8_joint_outcome_units ?? {}).length > 0 ||
        (observation.n8_joint_parent_atom_ids ?? []).length > 0 ||
        (observation.n8_joint_parent_atom_content_hashes ?? []).length > 0 ||
        (observation.n8_parent_child_refs ?? []).length > 0 ||
        (observation.n8_parent_child_source_bindings ?? []).length > 0 ||
        observation.n8_joint_scope_limitation_code != null ||
        observation.n8_joint_value_limitation_code != null;
      if (jointFieldsPresent) {
        context.addIssue({
          code: "custom",
          path: ["n8_joint_scope_status"],
          message: "run_n8_joint_scope_status_missing",
        });
      }
      return;
    }

    const scopeBlockers = observation.n8_authority_blockers ?? [];
    const parentAtomIds = observation.n8_joint_parent_atom_ids ?? [];
    const parentAtomHashes =
      observation.n8_joint_parent_atom_content_hashes ?? [];
    const childRefs = observation.n8_parent_child_refs ?? [];
    const childBindings = observation.n8_parent_child_source_bindings ?? [];
    const outcomeUnits = observation.n8_joint_outcome_units ?? {};
    if (
      observation.n8_status !== "value_pending_n8" &&
      observation.n8_status !== "value_conditional"
    ) {
      context.addIssue({
        code: "custom",
        path: ["n8_status"],
        message: "run_n8_joint_scope_must_remain_candidate_only",
      });
    }
    if (jointScope === "not_established") {
      const limitation = observation.n8_joint_scope_limitation_code;
      if (
        limitation == null ||
        observation.n8_joint_value_limitation_code != null ||
        !scopeBlockers.includes(limitation) ||
        Object.keys(outcomeUnits).length > 0 ||
        parentAtomIds.length > 0 ||
        parentAtomHashes.length > 0 ||
        childRefs.length > 0 ||
        childBindings.length > 0
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_joint_scope_limitation_code"],
          message: "run_n8_joint_scope_limitation_missing",
        });
      }
      return;
    }

    const evidence = observation.n5_interaction_evidence;
    const n8Fields = [
      observation.n8_numeric_interaction,
      observation.n8_numeric_interaction_basis,
      observation.n8_interaction_sampling_status,
    ];
    const expectedUnitOutcomes = new Set(observation.selected_outcomes);
    const parentAtomIdSet = new Set(parentAtomIds);
    const parentAtomHashSet = new Set(parentAtomHashes);
    const sourceAtomIds = new Set(
      childBindings.map((row) => row.source_atom_id),
    );
    const sourceAtomHashes = new Set(
      childBindings.map((row) => row.source_atom_content_hash),
    );
    const bindingParentIds = new Set(
      childBindings.map((row) => row.parent_atom_id),
    );
    const bindingParentHashes = new Set(
      childBindings.map((row) => row.parent_atom_content_hash),
    );
    const sourceInterventionIds = new Set(
      childBindings.map((row) => row.source_intervention_id),
    );
    const unique = (values: string[]) => new Set(values).size === values.length;
    const sameSet = (left: Set<string>, right: string[]) =>
      left.size === right.length && right.every((value) => left.has(value));
    const selectedAtoms = observation.atom_ids;
    const completeParentBasis =
      observation.n8_joint_scope_limitation_code == null &&
      observation.n8_joint_value_limitation_code ===
        "joint_interaction_rule_not_established" &&
      scopeBlockers.includes("joint_interaction_rule_not_established") &&
      observation.n8_joint_request_content_hash != null &&
      observation.n8_joint_world_model_record_ref != null &&
      observation.world_model_record_content_hash != null &&
      expectedUnitOutcomes.size > 0 &&
      Object.keys(outcomeUnits).length === expectedUnitOutcomes.size &&
      Object.keys(outcomeUnits).every((outcome) =>
        expectedUnitOutcomes.has(outcome),
      ) &&
      Object.values(outcomeUnits).every((unit) => unit.trim().length > 0) &&
      selectedAtoms.length > 0 &&
      parentAtomIds.length === selectedAtoms.length &&
      parentAtomHashes.length === selectedAtoms.length &&
      unique(parentAtomIds) &&
      unique(parentAtomHashes) &&
      childRefs.length === selectedAtoms.length &&
      unique(childRefs) &&
      childBindings.length === selectedAtoms.length &&
      childBindings.every(
        (binding, index) => binding.child_node_ref === childRefs[index],
      ) &&
      sameSet(bindingParentIds, parentAtomIds) &&
      sameSet(sourceAtomIds, parentAtomIds) &&
      sameSet(bindingParentHashes, parentAtomHashes) &&
      sameSet(sourceAtomHashes, parentAtomHashes) &&
      sameSet(sourceInterventionIds, selectedAtoms) &&
      childBindings.every(
        (binding) =>
          binding.source_problem_frame_ref === observation.design_problem_ref,
      ) &&
      (evidence?.schema_version ===
        "policyos.runtime.joint_simulation_horizon.v4" ||
        evidence?.schema_version ===
          "policyos.runtime.joint_simulation_horizon.v5") &&
      evidence.interaction_sampling_status !== "not_established" &&
      observation.status === "joint_simulated" &&
      (observation.executed_steps ?? []).length > 0 &&
      (observation.replication_seeds ?? []).length > 0 &&
      n8Fields.every((value) => value != null) &&
      observation.n8_numeric_interaction === evidence.numeric_interaction &&
      observation.n8_numeric_interaction_basis ===
        evidence.numeric_interaction_basis &&
      observation.n8_interaction_sampling_status ===
        evidence.interaction_sampling_status;
    if (!completeParentBasis) {
      context.addIssue({
        code: "custom",
        path: ["n8_parent_child_source_bindings"],
        message: "run_n8_joint_scope_binding_incomplete",
      });
    }
  });

const runRecursiveCycleBranchFailureSchema = z
  .object({
    failed_branch_ref: z.string().min(1),
    origin_node_ref: z.string().min(1),
    stage: z.string().min(1),
    exception_type: z.string().min(1),
    error_code: z.string().min(1).nullable().optional(),
    error_message: z.string(),
  })
  .strict();

const runRecursiveCycleCheckpointSchema = z
  .object({
    schema_version: z.enum([
      "policyos.runtime.recursive_cycle_checkpoint.v1",
      "policyos.runtime.recursive_cycle_checkpoint.v2",
      "policyos.runtime.recursive_cycle_checkpoint.v3",
    ]),
    status: z.literal("partial").default("partial"),
    publication_authority: z.literal(false).default(false),
    budget_stop_node_ref: z.string().min(1).nullable().optional(),
    pending_frontier: z.array(z.string()).default([]),
    completed_design_refs: z.array(z.string()).default([]),
    root_n9_status: z.literal("not_run").default("not_run"),
    leaf_terminal_kinds: z.record(z.string(), z.string()).default({}),
    failed_branches: z.array(runRecursiveCycleBranchFailureSchema).default([]),
    capacity_stop_parent_node_ref: z.string().min(1).nullable().optional(),
    capacity_pending_child_node_ref: z.string().min(1).nullable().optional(),
    capacity_pending_child_index: z
      .number()
      .int()
      .positive()
      .nullable()
      .optional(),
    capacity_source_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    capacity_limitation_code: z
      .literal("physical_need_not_established")
      .nullable()
      .optional(),
  })
  .strict();

const runGenericCycleSimulationCheckpointSchema =
  runRecursiveCycleCheckpointSchema.superRefine((checkpoint, context) => {
    const v1Shape =
      checkpoint.schema_version ===
        "policyos.runtime.recursive_cycle_checkpoint.v1" &&
      typeof checkpoint.budget_stop_node_ref === "string" &&
      checkpoint.failed_branches.length === 0;
    const v2Shape =
      checkpoint.schema_version ===
        "policyos.runtime.recursive_cycle_checkpoint.v2" &&
      checkpoint.budget_stop_node_ref == null &&
      checkpoint.failed_branches.length > 0;
    const capacityFields = [
      checkpoint.capacity_stop_parent_node_ref,
      checkpoint.capacity_pending_child_node_ref,
      checkpoint.capacity_pending_child_index,
      checkpoint.capacity_source_content_hash,
      checkpoint.capacity_limitation_code,
    ];
    const v3Shape =
      checkpoint.schema_version ===
        "policyos.runtime.recursive_cycle_checkpoint.v3" &&
      checkpoint.budget_stop_node_ref == null &&
      checkpoint.failed_branches.length === 0 &&
      capacityFields.every((field) => field != null) &&
      checkpoint.pending_frontier.includes(
        checkpoint.capacity_pending_child_node_ref ?? "",
      );
    const legacyHasCapacity = capacityFields.some((field) => field != null);
    if (
      (!v1Shape && !v2Shape && !v3Shape) ||
      (checkpoint.schema_version !==
        "policyos.runtime.recursive_cycle_checkpoint.v3" &&
        legacyHasCapacity)
    ) {
      context.addIssue({
        code: "custom",
        message: "generic_cycle_checkpoint_version_shape_invalid",
      });
    }
  });

export const runCandidateSimulationCurrentOccurrenceSchema = z
  .object({
    candidate_id: z.string().min(1),
    cycle_index: z.number().int().nonnegative(),
    content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    source_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    front: z.enum(["decision", "research", "quarantine", "portfolio"]),
    certified_by_n9: z.boolean(),
    candidate_basis_cycle_index: z
      .number()
      .int()
      .nonnegative()
      .nullable()
      .optional(),
    candidate_basis_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    candidate_basis_status: z
      .enum(["prior_basis_not_revalidated", "recorded_on_selected_basis"])
      .nullable()
      .optional(),
    candidate_basis_limitation_code: z
      .literal("candidate_source_basis_prior_occurrence_not_revalidated")
      .nullable()
      .optional(),
    historical_front: z
      .enum(["decision", "research", "quarantine", "portfolio"])
      .nullable()
      .optional(),
    historical_certified_by_n9: z.boolean().nullable().optional(),
    historical_value_status: z
      .enum([
        "value_pending_n8",
        "value_ready",
        "value_conditional",
        "value_blocked",
      ])
      .nullable()
      .optional(),
    historical_value_decision_grade: z
      .enum(["blocked", "low", "medium", "high"])
      .nullable()
      .optional(),
    historical_value_ref: z.string().nullable().optional(),
    historical_value_blockers: z.array(z.string()).optional(),
    value_status: z
      .enum([
        "value_pending_n8",
        "value_ready",
        "value_conditional",
        "value_blocked",
      ])
      .nullable()
      .optional(),
    value_decision_grade: z
      .enum(["blocked", "low", "medium", "high"])
      .nullable()
      .optional(),
    value_ref: z.string().nullable().optional(),
    value_blockers: z.array(z.string()).optional(),
  })
  .strict()
  .superRefine((row, context) => {
    const limitation =
      "candidate_source_basis_prior_occurrence_not_revalidated";
    const hasBasis =
      [
        row.candidate_basis_cycle_index,
        row.candidate_basis_content_hash,
        row.candidate_basis_status,
        row.candidate_basis_limitation_code,
        row.historical_front,
        row.historical_certified_by_n9,
        row.historical_value_status,
        row.historical_value_decision_grade,
        row.historical_value_ref,
        row.value_status,
        row.value_decision_grade,
        row.value_ref,
      ].some((value) => value != null) ||
      (row.historical_value_blockers?.length ?? 0) > 0 ||
      (row.value_blockers?.length ?? 0) > 0;
    if (!hasBasis) return;
    if (
      row.candidate_basis_cycle_index == null ||
      row.candidate_basis_content_hash == null ||
      row.candidate_basis_status == null ||
      row.historical_front == null ||
      row.historical_certified_by_n9 == null ||
      row.historical_value_status == null ||
      row.value_status == null
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_occurrence_basis_projection_incomplete",
      });
      return;
    }
    let invalid =
      row.certified_by_n9 ||
      row.front === "decision" ||
      row.value_status === "value_ready";
    if (row.cycle_index < row.candidate_basis_cycle_index) {
      invalid ||=
        row.candidate_basis_status !== "prior_basis_not_revalidated" ||
        row.candidate_basis_limitation_code !== limitation ||
        row.front !==
          (row.historical_front === "quarantine" ? "quarantine" : "research") ||
        row.value_status !== "value_pending_n8" ||
        row.value_ref != null ||
        row.value_decision_grade != null ||
        !row.value_blockers?.includes(limitation);
    } else {
      invalid ||=
        row.candidate_basis_status !== "recorded_on_selected_basis" ||
        row.candidate_basis_limitation_code != null ||
        row.front !== row.historical_front ||
        row.certified_by_n9 !== row.historical_certified_by_n9 ||
        row.value_status !== row.historical_value_status ||
        (row.value_ref ?? null) !== (row.historical_value_ref ?? null) ||
        (row.value_decision_grade ?? null) !==
          (row.historical_value_decision_grade ?? null) ||
        JSON.stringify(row.value_blockers ?? []) !==
          JSON.stringify(row.historical_value_blockers ?? []);
    }
    if (invalid)
      context.addIssue({
        code: "custom",
        message: "run_candidate_occurrence_basis_projection_invalid",
      });
  });

export type RunCandidateSimulationCurrentOccurrenceView = z.infer<
  typeof runCandidateSimulationCurrentOccurrenceSchema
>;

const runCandidateSimulationContinuationFrontsSchema = z
  .object({
    decision_candidate_ids: z.array(z.string().min(1)),
    research_candidate_ids: z.array(z.string().min(1)),
    quarantine_candidate_ids: z.array(z.string().min(1)),
    portfolio_candidate_ids: z.array(z.string().min(1)),
  })
  .strict();

export const runCandidateSourceCurrentProjectionSchema = z
  .object({
    status: z.enum(["resolved", "not_established"]),
    generation_run_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    basis_cycle_index: z.number().int().nonnegative().nullable().optional(),
    basis_transition_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    occurrences: z
      .array(runCandidateSimulationCurrentOccurrenceSchema)
      .default([]),
    fronts: runCandidateSimulationContinuationFrontsSchema
      .nullable()
      .optional(),
    certified_candidate_ids: z.array(z.string()).default([]),
    issues: z.array(z.string().min(1)).default([]),
    authority_purpose: z
      .literal("candidate_observation_only")
      .default("candidate_observation_only"),
    currentness_status: z.literal("not_established").default("not_established"),
    publication_authority: z.literal(false).default(false),
  })
  .strict()
  .superRefine((view, context) => {
    if (view.status === "not_established") {
      if (
        view.generation_run_content_hash != null ||
        view.basis_cycle_index != null ||
        view.basis_transition_content_hash != null ||
        view.occurrences.length > 0 ||
        view.fronts != null ||
        view.certified_candidate_ids.length > 0 ||
        view.issues.length === 0
      ) {
        context.addIssue({
          code: "custom",
          message: "run_candidate_current_unavailable_binding_invalid",
        });
      }
      return;
    }
    if (
      view.generation_run_content_hash == null ||
      view.basis_cycle_index == null ||
      view.basis_transition_content_hash == null ||
      view.fronts == null ||
      view.certified_candidate_ids.length > 0 ||
      view.issues.length > 0 ||
      view.fronts.decision_candidate_ids.length > 0
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_current_projection_basis_missing",
      });
      return;
    }
    const ids = view.occurrences.map((row) => row.candidate_id);
    const frontIds = [
      ...view.fronts.decision_candidate_ids,
      ...view.fronts.research_candidate_ids,
      ...view.fronts.quarantine_candidate_ids,
      ...view.fronts.portfolio_candidate_ids,
    ];
    if (
      new Set(ids).size !== ids.length ||
      new Set(frontIds).size !== frontIds.length ||
      ids.length !== frontIds.length ||
      ids.some((id) => !frontIds.includes(id)) ||
      view.occurrences.some(
        (row) =>
          row.candidate_basis_cycle_index !== view.basis_cycle_index ||
          row.candidate_basis_content_hash !==
            view.basis_transition_content_hash ||
          row.candidate_basis_status == null ||
          row.certified_by_n9 ||
          !view.fronts?.[`${row.front}_candidate_ids`].includes(
            row.candidate_id,
          ),
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_current_projection_occurrence_binding_invalid",
      });
    }
  });

export type RunCandidateSourceCurrentProjectionView = z.infer<
  typeof runCandidateSourceCurrentProjectionSchema
>;

const candidateRevisionRefFields = {
  evaluation_decision_ref: coreArtifactRefSchema,
  previous_input_ref: coreArtifactRefSchema,
  selected_input_ref: coreArtifactRefSchema,
  previous_declaration_ref: coreArtifactRefSchema,
  selected_declaration_ref: coreArtifactRefSchema,
  previous_ncm_ref: coreArtifactRefSchema,
  selected_ncm_ref: coreArtifactRefSchema,
  previous_basis_ref: coreArtifactRefSchema,
  selected_basis_ref: coreArtifactRefSchema,
};

function refineCandidateRevisionRefs(
  revision: {
    [K in keyof typeof candidateRevisionRefFields]: z.infer<
      typeof coreArtifactRefSchema
    >;
  },
  context: z.RefinementCtx,
): void {
  const families = [
    [
      ["evaluation_decision_ref"],
      "runtime_quality.acquisition_evaluation_decision",
    ],
    [
      ["previous_input_ref", "selected_input_ref"],
      "runtime.quality.candidate_simulation_n5_input",
    ],
    [
      ["previous_declaration_ref", "selected_declaration_ref"],
      "runtime.quality.candidate_simulation_model_declaration",
    ],
    [["previous_ncm_ref", "selected_ncm_ref"], "ir.ncm_spec"],
    [
      ["previous_basis_ref", "selected_basis_ref"],
      "runtime_quality.acquisition_evaluation_basis",
    ],
  ] as const;
  for (const [names, kind] of families) {
    const refs = names.map((name) => revision[name]);
    if (
      refs.some(
        (ref) =>
          ref.kind !== kind ||
          ref.media_type !== "application/json" ||
          ref.manifest_profile_sha256 == null,
      ) ||
      (refs.length === 2 && sameCoreArtifactRefView(refs[0], refs[1]))
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_model_revision_projection_refs_invalid",
      });
    }
  }
}

const runCandidateSimulationModelRevisionSchema = z
  .object({
    ...candidateRevisionRefFields,
    changed_field: z.literal("outcome_per_target_unit"),
    predicate_provenance: z.literal("recomputed"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine(refineCandidateRevisionRefs);

const runCandidateSimulationAcquiredOutcomeRevisionSchema = z
  .object({
    ...candidateRevisionRefFields,
    admitted_source_ref: coreArtifactRefSchema,
    outcome_world_slot: z.string().min(1),
    changed_field: z.literal("outcome_baseline"),
    predicate_provenance: z.literal("recomputed"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((revision, context) => {
    refineCandidateRevisionRefs(revision, context);
    if (revision.admitted_source_ref.manifest_profile_sha256 == null) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquired_outcome_source_profile_missing",
      });
    }
  });

const runCandidateSimulationFirstAcquiredEvaluationSchema = z
  .object({
    evaluation_decision_ref: coreArtifactRefSchema,
    selected_basis_ref: coreArtifactRefSchema,
    admitted_source_ref: coreArtifactRefSchema,
    selected_input_ref: coreArtifactRefSchema,
    selected_result_ref: coreArtifactRefSchema,
    comparison_status: z.literal("not_established"),
    comparison_reason_code: z.literal(
      "acquisition_prior_frontier_basis_not_established",
    ),
    selected_basis_provenance: z.literal("recomputed"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((evaluation, context) => {
    const expectedRefs: Array<[z.infer<typeof coreArtifactRefSchema>, string]> =
      [
        [
          evaluation.evaluation_decision_ref,
          "runtime_quality.acquisition_evaluation_decision",
        ],
        [
          evaluation.selected_basis_ref,
          "runtime_quality.acquisition_evaluation_basis",
        ],
        [
          evaluation.selected_input_ref,
          "runtime.quality.candidate_simulation_n5_input",
        ],
        [
          evaluation.selected_result_ref,
          "polisyos.runtime.joint_simulation_result",
        ],
      ];
    if (
      expectedRefs.some(
        ([ref, kind]) =>
          ref.kind !== kind ||
          ref.media_type !== "application/json" ||
          ref.manifest_profile_sha256 == null,
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_first_acquired_evaluation_ref_invalid",
      });
    }
    if (evaluation.admitted_source_ref.manifest_profile_sha256 == null) {
      context.addIssue({
        code: "custom",
        message: "candidate_first_acquired_source_profile_missing",
      });
    }
  });

export const runCandidateSimulationAcquisitionContinuationProjectionSchema = z
  .object({
    source_generation_run_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/),
    continued_generation_run_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/),
    source_cycle_index: z.number().int().nonnegative(),
    continued_cycle_index: z.number().int().nonnegative(),
    previous_n4_source_ref: coreArtifactRefSchema.nullable(),
    previous_n5_input_ref: coreArtifactRefSchema.nullable(),
    selected_n4_source_ref: coreArtifactRefSchema,
    selected_n5_input_ref: coreArtifactRefSchema,
    previous_profile_selection_ref: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    previous_profile_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    selected_profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    selected_profile_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    selected_target_world_slot: z.string().min(1),
    previous_selected_target_baseline_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    selected_target_baseline_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    model_revision: runCandidateSimulationModelRevisionSchema
      .nullable()
      .optional(),
    acquired_outcome_revision:
      runCandidateSimulationAcquiredOutcomeRevisionSchema.nullable().optional(),
    first_acquired_evaluation:
      runCandidateSimulationFirstAcquiredEvaluationSchema.nullable().optional(),
    selected_simulation_status: z
      .enum(["joint_simulated", "simulation_pending_n5", "simulation_blocked"])
      .nullable()
      .optional(),
    selected_simulation_authority_blockers: z.array(z.string()).default([]),
    source_currentness_status: z.enum(["current", "stale", "not_established"]),
    source_currentness_reason: z.string().min(1),
    continuation_currentness_status: z.enum([
      "current",
      "stale",
      "not_established",
    ]),
    continuation_currentness_reason: z.string().min(1),
    n9_status: z.enum([
      "promotion_pending_n9",
      "certified_current_valid",
      "not_promoted",
    ]),
    n9_reason: z.string().min(1),
    n9_certified_candidate_ids: z.array(z.string().min(1)),
    current_candidate_occurrences: z.array(
      runCandidateSimulationCurrentOccurrenceSchema,
    ),
    current_fronts: runCandidateSimulationContinuationFrontsSchema,
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((projection, context) => {
    const revisions = [
      projection.model_revision,
      projection.acquired_outcome_revision,
    ].filter((value) => value != null);
    const firstAcquired = projection.first_acquired_evaluation;
    const occurrences = new Set(
      projection.current_candidate_occurrences.map((row) => row.candidate_id),
    );
    const fronts = [
      ...projection.current_fronts.decision_candidate_ids,
      ...projection.current_fronts.research_candidate_ids,
      ...projection.current_fronts.quarantine_candidate_ids,
      ...projection.current_fronts.portfolio_candidate_ids,
    ];
    if (
      new Set(fronts).size !== fronts.length ||
      occurrences.size !== projection.current_candidate_occurrences.length ||
      fronts.length !== occurrences.size ||
      fronts.some((candidateId) => !occurrences.has(candidateId)) ||
      projection.n9_certified_candidate_ids.some(
        (candidateId) => !occurrences.has(candidateId),
      ) ||
      projection.continued_cycle_index !== projection.source_cycle_index + 1 ||
      projection.selected_n4_source_ref.kind !==
        "runtime.quality.n4_candidate_scenario_source" ||
      projection.selected_n5_input_ref.kind !==
        "runtime.quality.candidate_simulation_n5_input" ||
      (projection.previous_n4_source_ref === null) !==
        (projection.previous_n5_input_ref === null) ||
      (projection.previous_profile_selection_ref === null) !==
        (projection.previous_profile_content_hash === null) ||
      (projection.previous_n4_source_ref !== null &&
        projection.previous_n4_source_ref.kind !==
          "runtime.quality.n4_candidate_scenario_source") ||
      (projection.previous_n5_input_ref !== null &&
        projection.previous_n5_input_ref.kind !==
          "runtime.quality.candidate_simulation_n5_input") ||
      (projection.previous_selected_target_baseline_hash !== null &&
        projection.selected_target_baseline_hash !== null &&
        projection.previous_selected_target_baseline_hash ===
          projection.selected_target_baseline_hash &&
        revisions.length === 0 &&
        firstAcquired == null) ||
      revisions.length > 1 ||
      revisions.some(
        (revision) =>
          !sameCoreArtifactRefView(
            revision.previous_input_ref,
            projection.previous_n5_input_ref,
          ) ||
          !sameCoreArtifactRefView(
            revision.selected_input_ref,
            projection.selected_n5_input_ref,
          ) ||
          projection.previous_selected_target_baseline_hash == null ||
          projection.selected_target_baseline_hash == null ||
          projection.previous_selected_target_baseline_hash !==
            projection.selected_target_baseline_hash,
      ) ||
      (firstAcquired != null &&
        (revisions.length > 0 ||
          projection.previous_n5_input_ref == null ||
          projection.previous_selected_target_baseline_hash == null ||
          projection.previous_selected_target_baseline_hash !==
            projection.selected_target_baseline_hash ||
          projection.selected_simulation_status !== "joint_simulated" ||
          !sameCoreArtifactRefView(
            firstAcquired.selected_input_ref,
            projection.selected_n5_input_ref,
          ))) ||
      projection.current_candidate_occurrences.some(
        (row) =>
          row.certified_by_n9 !==
            projection.n9_certified_candidate_ids.includes(row.candidate_id) ||
          !{
            decision: projection.current_fronts.decision_candidate_ids,
            research: projection.current_fronts.research_candidate_ids,
            quarantine: projection.current_fronts.quarantine_candidate_ids,
            portfolio: projection.current_fronts.portfolio_candidate_ids,
          }[row.front].includes(row.candidate_id),
      ) ||
      (projection.n9_status !== "certified_current_valid" &&
        projection.n9_certified_candidate_ids.length > 0) ||
      (projection.continuation_currentness_status !== "current" &&
        projection.n9_status === "certified_current_valid")
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_simulation_continuation_projection_invalid",
      });
    }
  });

const runCandidateSimulationRetainedEvaluationSchema = z
  .object({
    candidate_id: z.string().min(1),
    candidate_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    world_model_record_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    evaluation_job_id: z.string().min(1),
    evaluation_run_id: z.string().min(1),
    generation_run_id: z.string().min(1),
    cycle_index: z.number().int().nonnegative(),
    n4_source_ref: coreArtifactRefSchema,
    context_job_ref: coreArtifactRefSchema,
    n5_input_ref: coreArtifactRefSchema,
    n5_execution_ref: coreArtifactRefSchema,
    n5_result_ref: coreArtifactRefSchema,
    basis_ref: coreArtifactRefSchema,
  })
  .strict()
  .superRefine((evaluation, context) => {
    const expectedKinds = {
      n4_source_ref: "runtime.quality.n4_candidate_scenario_source",
      context_job_ref: "runtime.quality.cycle_substrate_context_job",
      n5_input_ref: "runtime.quality.candidate_simulation_n5_input",
      n5_execution_ref: "runtime.quality.candidate_simulation_execution",
      n5_result_ref: "polisyos.runtime.joint_simulation_result",
      basis_ref: "runtime_quality.acquisition_evaluation_basis",
    } as const;
    for (const [field, kind] of Object.entries(expectedKinds)) {
      const ref = evaluation[field as keyof typeof expectedKinds];
      if (
        ref.kind !== kind ||
        ref.media_type !== "application/json" ||
        ref.manifest_profile_sha256 == null
      ) {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "candidate_acquisition_retained_evaluation_ref_invalid",
        });
      }
    }
  });

const runCandidateSimulationCheapConsequencesSchema = z
  .object({
    source_cycle_index: z.number().int().nonnegative(),
    candidate_id: z.string().min(1),
    candidate_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    grounding_status: z.enum([
      "current_valid",
      "grounded_shadow",
      "grounding_gap",
      "grounding_failed",
      "grounding_unavailable",
    ]),
    grounding_current_valid: z.boolean(),
    value_status: z.enum([
      "value_pending_n8",
      "value_ready",
      "value_conditional",
      "value_blocked",
    ]),
    value_decision_grade: z
      .enum(["blocked", "low", "medium", "high"])
      .nullable()
      .optional(),
    value_authority_blockers: z.array(z.string()).default([]),
    value_ref: z.string().nullable().optional(),
    voi_next_action: z.enum(["advance", "stop", "escalate", "blocked"]),
    voi_reason: z.string().min(1),
    terminal_kind: z.lazy(() => runN6CycleSearchTerminalKindSchema),
    refinement_decision: z.enum([
      "refine",
      "acquire",
      "reframe",
      "decompose",
      "human_decision",
      "abstain",
      "block_candidate",
      "stop",
    ]),
    search_iteration_status: z.enum([
      "blocked",
      "blocked_no_retry",
      "governance_required",
      "acquisition_required",
      "abstained",
      "stopped",
      "refined_shadow",
    ]),
    current_planner_report_ref: coreArtifactRefSchema.nullable().optional(),
    scope: z
      .literal("current_cheap_consequences_at_recorded_action")
      .default("current_cheap_consequences_at_recorded_action"),
    numerical_provenance: z.literal("retained_prior").default("retained_prior"),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.voi_next_action === "stop") {
      const decision = n6TerminalStopProjections[row.terminal_kind];
      if (
        decision === "not_stop" ||
        row.refinement_decision !== decision ||
        row.search_iteration_status !==
          (decision === "abstain" ? "abstained" : "stopped")
      ) {
        context.addIssue({
          code: "custom",
          message: "run_candidate_cheap_stop_projection_mismatch",
        });
      }
    } else if (
      row.refinement_decision === "stop" ||
      row.refinement_decision === "abstain" ||
      row.search_iteration_status === "stopped" ||
      row.search_iteration_status === "abstained"
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_cheap_stop_action_mismatch",
      });
    }
    const ref = row.current_planner_report_ref;
    if (
      ref != null &&
      (ref.kind !== "runtime.acquisition_planner_report" ||
        ref.media_type !== "application/json")
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_cheap_planner_ref_invalid",
      });
    }
  });

export const runCandidateSimulationAcquisitionHistoryEntryV4Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_candidate_simulation_acquisition_history.v4",
    ),
    route_receipt_ref: coreArtifactRefSchema,
    reentry_receipt_ref: coreArtifactRefSchema,
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    terminal_outcome: z.literal("candidate_reentry_completed"),
    candidate_action_ref: coreArtifactRefSchema,
    candidate_source_ref: coreArtifactRefSchema,
    data_snapshot_ref: coreArtifactRefSchema,
    world_model_ref: coreArtifactRefSchema,
    context_job_ref: coreArtifactRefSchema,
    model_declaration_ref: coreArtifactRefSchema,
    ncm_ref: coreArtifactRefSchema,
    n4_source_ref: coreArtifactRefSchema.nullable(),
    n5_input_ref: coreArtifactRefSchema.nullable(),
    n5_execution_ref: coreArtifactRefSchema.nullable(),
    n5_result_ref: coreArtifactRefSchema.nullable(),
    simulation_status: z.enum([
      "joint_simulated",
      "simulation_pending_n5",
      "simulation_blocked",
    ]),
    simulation_authority_blockers: z.array(z.string()),
    source_cycle_index: z.number().int().nonnegative(),
    continued_cycle_index: z.number().int().nonnegative(),
    source_generation_run_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/),
    continued_generation_run_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/),
    basis_transition_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    limitations: z.array(z.string()).min(1),
    observed_admission: z.literal(false),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((row, context) => {
    const refs = [
      [row.route_receipt_ref, "runtime_quality.acquisition_route_loop_receipt"],
      [
        row.reentry_receipt_ref,
        "runtime_quality.candidate_source_reentry_receipt",
      ],
      [
        row.candidate_action_ref,
        "runtime_quality.acquisition_candidate_action_receipt",
      ],
      [
        row.candidate_source_ref,
        "runtime.quality.candidate_acquisition_source",
      ],
      [row.data_snapshot_ref, "fabric.data_snapshot"],
      [row.world_model_ref, "runtime.quality.world_model_record"],
      [row.context_job_ref, "runtime.quality.cycle_substrate_context_job"],
      [
        row.model_declaration_ref,
        "runtime.quality.candidate_simulation_model_declaration",
      ],
      [row.ncm_ref, "ir.ncm_spec"],
      [row.n4_source_ref, "runtime.quality.n4_candidate_scenario_source"],
      [row.n5_input_ref, "runtime.quality.candidate_simulation_n5_input"],
      [row.n5_execution_ref, "runtime.quality.candidate_simulation_execution"],
      [row.n5_result_ref, "polisyos.runtime.joint_simulation_result"],
    ] as const;
    if (
      row.continued_cycle_index <= row.source_cycle_index ||
      refs.some(
        ([ref, kind]) =>
          ref != null &&
          (ref.kind !== kind ||
            ref.media_type !== "application/json" ||
            ref.manifest_profile_sha256 == null),
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_v4_binding_invalid",
      });
    }
  });

export const runCandidateSimulationAcquisitionHistoryEntryV5Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_candidate_simulation_acquisition_history.v5",
    ),
    route_receipt_ref: coreArtifactRefSchema,
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    terminal_outcome: z.enum([
      "candidate_reentry_completed",
      "candidate_evaluation_retained",
    ]),
    candidate_action_ref: coreArtifactRefSchema,
    candidate_source_ref: coreArtifactRefSchema,
    evaluation_decision_ref: coreArtifactRefSchema,
    current_basis_ref: coreArtifactRefSchema,
    selected_basis_ref: coreArtifactRefSchema,
    selected_evaluation_witness_ref: coreArtifactRefSchema,
    comparison_result: z.enum(["equivalent", "different", "not_established"]),
    predicate_provenance: z.enum(["recomputed", "not_established"]),
    comparison_reason_codes: z.array(z.string()),
    selected_basis_role: z.enum(["evaluated", "blocked"]),
    current_basis_provenance: z.enum(["recomputed", "not_established"]),
    selected_basis_provenance: z.enum(["recomputed", "not_established"]),
    current_basis_limitations: z.array(z.string()).min(1),
    selected_basis_limitations: z.array(z.string()).min(1),
    frontier_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    frontier_revision: z.number().int().positive(),
    frontier_selection: z.enum(["selected", "superseded"]),
    selected_evaluation:
      runCandidateSimulationRetainedEvaluationSchema.nullable(),
    selected_n5_observation:
      runCandidateSimulationN5ObservationSchema.nullable(),
    reentry: runCandidateSimulationAcquisitionHistoryEntryV4Schema.nullable(),
    current_continuation_ref: coreArtifactRefSchema.nullable(),
    current_cheap_consequences:
      runCandidateSimulationCheapConsequencesSchema.nullable(),
    evaluation_provenance: z.enum([
      "new_execution",
      "retained_prior",
      "not_established",
    ]),
    observed_admission: z.literal(false),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((row, context) => {
    const refs = [
      [row.route_receipt_ref, "runtime_quality.acquisition_route_loop_receipt"],
      [
        row.candidate_action_ref,
        "runtime_quality.acquisition_candidate_action_receipt",
      ],
      [
        row.candidate_source_ref,
        "runtime.quality.candidate_acquisition_source",
      ],
      [
        row.evaluation_decision_ref,
        "runtime_quality.acquisition_evaluation_decision",
      ],
      [row.current_basis_ref, "runtime_quality.acquisition_evaluation_basis"],
      [row.selected_basis_ref, "runtime_quality.acquisition_evaluation_basis"],
      [
        row.current_continuation_ref,
        "runtime_quality.candidate_acquisition_retained_continuation",
      ],
      [
        row.selected_evaluation_witness_ref,
        row.selected_evaluation
          ? "runtime.quality.candidate_simulation_execution"
          : "runtime_quality.candidate_source_reentry_receipt",
      ],
    ] as const;
    const selected = row.selected_evaluation;
    const observation = row.selected_n5_observation;
    const cheap = row.current_cheap_consequences;
    let invalid =
      refs.some(
        ([ref, kind]) =>
          ref != null &&
          (ref.kind !== kind ||
            ref.media_type !== "application/json" ||
            ref.manifest_profile_sha256 == null),
      ) ||
      (row.comparison_result === "not_established") !==
        (row.predicate_provenance === "not_established") ||
      (row.predicate_provenance === "recomputed") ===
        row.comparison_reason_codes.length > 0 ||
      (selected == null) !== (row.selected_basis_role === "blocked") ||
      (row.selected_basis_role === "blocked" &&
        row.selected_basis_provenance !== "not_established");
    if (selected == null) {
      invalid ||=
        observation != null || row.evaluation_provenance !== "not_established";
    } else {
      invalid ||=
        !sameCoreArtifactRefView(selected.basis_ref, row.selected_basis_ref) ||
        !sameCoreArtifactRefView(
          selected.n5_execution_ref,
          row.selected_evaluation_witness_ref,
        );
      if (observation != null) {
        invalid ||=
          observation.status !== "joint_simulated" ||
          observation.result_body_status !== "resolved" ||
          observation.result_body == null ||
          observation.candidate_id !== selected.candidate_id ||
          observation.cycle_index !== selected.cycle_index ||
          !sameCoreArtifactRefView(
            observation.n4_source_ref,
            selected.n4_source_ref,
          ) ||
          !sameCoreArtifactRefView(
            observation.context_job_ref,
            selected.context_job_ref,
          ) ||
          !sameCoreArtifactRefView(
            observation.n5_input_ref,
            selected.n5_input_ref,
          ) ||
          !sameCoreArtifactRefView(
            observation.n5_execution_ref,
            selected.n5_execution_ref,
          ) ||
          !sameCoreArtifactRefView(
            observation.simulation_result_ref,
            selected.n5_result_ref,
          );
      }
      if (cheap != null)
        invalid ||=
          cheap.source_cycle_index !== selected.cycle_index ||
          cheap.candidate_id !== selected.candidate_id ||
          cheap.candidate_content_hash !== selected.candidate_content_hash;
    }
    if (row.terminal_outcome === "candidate_evaluation_retained") {
      invalid ||=
        row.reentry != null ||
        row.current_continuation_ref == null ||
        cheap == null ||
        selected == null ||
        row.evaluation_provenance !== "retained_prior" ||
        row.comparison_result !== "equivalent" ||
        row.predicate_provenance !== "recomputed";
    } else {
      invalid ||=
        row.reentry == null ||
        row.comparison_result === "equivalent" ||
        row.current_continuation_ref != null ||
        cheap != null ||
        row.evaluation_provenance !==
          (selected ? "new_execution" : "not_established") ||
        (row.reentry != null &&
          (!sameCoreArtifactRefView(
            row.reentry.route_receipt_ref,
            row.route_receipt_ref,
          ) ||
            !sameCoreArtifactRefView(
              row.reentry.candidate_action_ref,
              row.candidate_action_ref,
            ) ||
            !sameCoreArtifactRefView(
              row.reentry.candidate_source_ref,
              row.candidate_source_ref,
            ) ||
            row.reentry.route_id !== row.route_id ||
            row.reentry.action_generation !== row.action_generation ||
            (row.reentry.simulation_status === "joint_simulated") !==
              (selected != null) ||
            (selected == null &&
              !sameCoreArtifactRefView(
                row.reentry.reentry_receipt_ref,
                row.selected_evaluation_witness_ref,
              )) ||
            (selected != null &&
              (!sameCoreArtifactRefView(
                row.reentry.n4_source_ref,
                selected.n4_source_ref,
              ) ||
                !sameCoreArtifactRefView(
                  row.reentry.context_job_ref,
                  selected.context_job_ref,
                ) ||
                !sameCoreArtifactRefView(
                  row.reentry.n5_input_ref,
                  selected.n5_input_ref,
                ) ||
                !sameCoreArtifactRefView(
                  row.reentry.n5_execution_ref,
                  selected.n5_execution_ref,
                ) ||
                !sameCoreArtifactRefView(
                  row.reentry.n5_result_ref,
                  selected.n5_result_ref,
                )))));
    }
    if (invalid)
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_v5_binding_invalid",
      });
  });

export const runCandidateSimulationAcquisitionHistoryEntryV3Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_candidate_simulation_acquisition_history.v3",
    ),
    route_receipt_ref: coreArtifactRefSchema,
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    terminal_outcome: z.literal("source_admitted_evaluation_retained"),
    admitted_source_ref: coreArtifactRefSchema,
    growth_receipt_ref: coreArtifactRefSchema,
    evaluation_decision_ref: coreArtifactRefSchema,
    current_continuation_ref: coreArtifactRefSchema,
    retained_evaluation: runCandidateSimulationRetainedEvaluationSchema,
    selected_n5_observation: runCandidateSimulationN5ObservationSchema
      .nullable()
      .optional(),
    evaluation_provenance: z
      .literal("retained_prior")
      .default("retained_prior"),
    current_cheap_consequences: runCandidateSimulationCheapConsequencesSchema
      .nullable()
      .optional(),
    source_admission_status: z.literal("admitted").default("admitted"),
    evaluation_disposition: z
      .literal("retained_prior")
      .default("retained_prior"),
    reentry_receipt_ref: z.null().optional(),
    old_candidate_id: z.null().optional(),
    new_candidate_id: z.null().optional(),
    new_candidate_source_ref: z.null().optional(),
    origin_source_ref: z.null().optional(),
    expected_origin_source_ref: z.null().optional(),
    reentry_receipt_schema_version: z.null().optional(),
    continuation_join_status: z.null().optional(),
    origin_source_binding_status: z.null().optional(),
    continuation: z.null().optional(),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((entry, context) => {
    const expectedKinds = {
      route_receipt_ref: "runtime_quality.acquisition_route_loop_receipt",
      growth_receipt_ref: "runtime_quality.acquisition_world_growth_receipt",
      evaluation_decision_ref:
        "runtime_quality.acquisition_evaluation_decision",
      current_continuation_ref:
        "runtime_quality.acquisition_retained_continuation",
    } as const;
    for (const [field, kind] of Object.entries(expectedKinds)) {
      const ref = entry[field as keyof typeof expectedKinds];
      if (
        ref.kind !== kind ||
        ref.media_type !== "application/json" ||
        ref.manifest_profile_sha256 == null
      ) {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "candidate_acquisition_retention_ref_invalid",
        });
      }
    }
    if (entry.admitted_source_ref.manifest_profile_sha256 == null) {
      context.addIssue({
        code: "custom",
        path: ["admitted_source_ref"],
        message: "candidate_acquisition_admitted_source_profile_missing",
      });
    }
    const observation = entry.selected_n5_observation;
    const selected = entry.retained_evaluation;
    const cheap = entry.current_cheap_consequences;
    if (
      cheap != null &&
      (cheap.source_cycle_index !== selected.cycle_index ||
        cheap.candidate_id !== selected.candidate_id ||
        cheap.candidate_content_hash !== selected.candidate_content_hash)
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_retained_current_cheap_subject_mismatch",
      });
    }
    if (
      observation != null &&
      (observation.status !== "joint_simulated" ||
        observation.result_body_status !== "resolved" ||
        observation.result_body == null ||
        observation.candidate_id !== selected.candidate_id ||
        observation.cycle_index !== selected.cycle_index ||
        !sameCoreArtifactRefView(
          observation.n4_source_ref,
          selected.n4_source_ref,
        ) ||
        !sameCoreArtifactRefView(
          observation.context_job_ref,
          selected.context_job_ref,
        ) ||
        !sameCoreArtifactRefView(
          observation.n5_input_ref,
          selected.n5_input_ref,
        ) ||
        !sameCoreArtifactRefView(
          observation.n5_execution_ref,
          selected.n5_execution_ref,
        ) ||
        !sameCoreArtifactRefView(
          observation.simulation_result_ref,
          selected.n5_result_ref,
        ))
    ) {
      context.addIssue({
        code: "custom",
        message:
          "candidate_acquisition_retained_n5_observation_binding_invalid",
      });
    }
  });

export const runCandidateSimulationAcquisitionHistoryEntrySchema = z
  .object({
    route_receipt_ref: coreArtifactRefSchema,
    reentry_receipt_ref: coreArtifactRefSchema.nullable().optional(),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    terminal_outcome: z.enum(["reentry_completed", "quarantined_no_growth"]),
    old_candidate_id: z.string().min(1).nullable().optional(),
    new_candidate_id: z.string().min(1).nullable().optional(),
    new_candidate_source_ref: coreArtifactRefSchema.nullable().optional(),
    origin_source_ref: coreArtifactRefSchema.nullable().optional(),
    expected_origin_source_ref: coreArtifactRefSchema.nullable().optional(),
    schema_version: z
      .literal(
        "policyos.runtime.run_candidate_simulation_acquisition_history.v2",
      )
      .nullable()
      .optional(),
    reentry_receipt_schema_version: z
      .enum([
        "policyos.runtime.acquisition_overlay_reentry.v1",
        "policyos.runtime.acquisition_overlay_reentry.v2",
        "policyos.runtime.acquisition_overlay_reentry.v3",
      ])
      .nullable()
      .optional(),
    continuation_join_status: z
      .enum([
        "not_applicable",
        "legacy_occurrence_unbound",
        "v3_occurrence_joined",
      ])
      .nullable()
      .optional(),
    origin_source_binding_status: z
      .enum(["not_supplied", "observed_only", "verified_same_candidate_root"])
      .nullable()
      .optional(),
    continuation: runCandidateSimulationAcquisitionContinuationProjectionSchema
      .nullable()
      .optional(),
    selected_n5_observation: runCandidateSimulationN5ObservationSchema
      .nullable()
      .optional(),
    evaluation_provenance: z.literal("new_execution").nullable().optional(),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((entry, context) => {
    const hasRef = (
      ref: z.infer<typeof coreArtifactRefSchema> | null | undefined,
      kind: string,
    ) =>
      ref != null && ref.kind === kind && ref.media_type === "application/json";
    if (
      !hasRef(
        entry.route_receipt_ref,
        "runtime_quality.acquisition_route_loop_receipt",
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["route_receipt_ref"],
        message: "candidate_acquisition_route_receipt_invalid",
      });
    }
    if (
      entry.terminal_outcome === "reentry_completed" &&
      (!hasRef(
        entry.reentry_receipt_ref,
        "runtime_quality.acquisition_overlay_reentry_receipt",
      ) ||
        entry.old_candidate_id == null ||
        entry.new_candidate_id == null ||
        !hasRef(
          entry.new_candidate_source_ref,
          "runtime.quality.n4_candidate_scenario_source",
        ) ||
        (entry.origin_source_ref != null &&
          !hasRef(
            entry.origin_source_ref,
            "runtime.quality.n4_candidate_scenario_source",
          )) ||
        (entry.expected_origin_source_ref != null &&
          !hasRef(
            entry.expected_origin_source_ref,
            "runtime.quality.n4_candidate_scenario_source",
          )))
    ) {
      context.addIssue({
        code: "custom",
        path: ["reentry_receipt_ref"],
        message: "candidate_acquisition_reentry_receipt_invalid",
      });
    }
    const sameCandidate =
      entry.old_candidate_id != null &&
      entry.old_candidate_id === entry.new_candidate_id;
    const metadataPresent = [
      entry.schema_version,
      entry.reentry_receipt_schema_version,
      entry.continuation_join_status,
      entry.origin_source_binding_status,
    ].some((value) => value != null);
    if (
      metadataPresent &&
      (entry.schema_version !==
        "policyos.runtime.run_candidate_simulation_acquisition_history.v2" ||
        entry.continuation_join_status == null ||
        entry.origin_source_binding_status == null)
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_lineage_metadata_incomplete",
      });
    }
    if (!metadataPresent && entry.expected_origin_source_ref != null) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_expected_origin_without_metadata",
      });
    }
    if (
      entry.origin_source_ref != null &&
      !hasRef(
        entry.origin_source_ref,
        "runtime.quality.n4_candidate_scenario_source",
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["origin_source_ref"],
        message: "candidate_acquisition_origin_source_invalid",
      });
    }
    if (
      entry.expected_origin_source_ref != null &&
      !hasRef(
        entry.expected_origin_source_ref,
        "runtime.quality.n4_candidate_scenario_source",
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["expected_origin_source_ref"],
        message: "candidate_acquisition_expected_origin_source_invalid",
      });
    }
    if (!sameCandidate && entry.expected_origin_source_ref != null) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_expected_origin_without_same_candidate",
      });
    }
    if (
      entry.terminal_outcome === "quarantined_no_growth" &&
      (entry.reentry_receipt_ref != null ||
        entry.old_candidate_id != null ||
        entry.new_candidate_id != null ||
        entry.new_candidate_source_ref != null ||
        entry.expected_origin_source_ref != null ||
        entry.continuation != null ||
        entry.selected_n5_observation != null ||
        entry.evaluation_provenance != null)
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_quarantine_has_continuation",
      });
    }
    if (entry.terminal_outcome === "quarantined_no_growth") {
      const expectedOriginStatus =
        entry.origin_source_ref != null ? "observed_only" : "not_supplied";
      if (
        (metadataPresent &&
          (entry.reentry_receipt_schema_version != null ||
            entry.continuation_join_status !== "not_applicable" ||
            entry.origin_source_binding_status !== expectedOriginStatus)) ||
        (!metadataPresent &&
          (entry.continuation_join_status != null ||
            entry.origin_source_binding_status != null))
      ) {
        context.addIssue({
          code: "custom",
          message: "candidate_acquisition_quarantine_lineage_status_invalid",
        });
      }
    } else if (metadataPresent) {
      const expectedJoinStatus =
        entry.reentry_receipt_schema_version ===
        "policyos.runtime.acquisition_overlay_reentry.v3"
          ? "v3_occurrence_joined"
          : "legacy_occurrence_unbound";
      const expectedOriginStatus = sameCandidate
        ? "verified_same_candidate_root"
        : entry.origin_source_ref != null
          ? "observed_only"
          : "not_supplied";
      if (
        entry.reentry_receipt_schema_version == null ||
        entry.continuation_join_status !== expectedJoinStatus ||
        entry.origin_source_binding_status !== expectedOriginStatus ||
        (entry.reentry_receipt_schema_version ===
          "policyos.runtime.acquisition_overlay_reentry.v3") !==
          (entry.continuation != null)
      ) {
        context.addIssue({
          code: "custom",
          message: "candidate_acquisition_receipt_join_status_invalid",
        });
      }
    }
    if (
      entry.terminal_outcome === "reentry_completed" &&
      metadataPresent &&
      sameCandidate &&
      !sameCoreArtifactRefView(
        entry.origin_source_ref,
        entry.expected_origin_source_ref,
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_same_candidate_origin_binding_invalid",
      });
    }
    const projection = entry.continuation;
    if (
      projection != null &&
      !sameCoreArtifactRefView(
        entry.new_candidate_source_ref,
        projection.selected_n4_source_ref,
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_continuation_source_binding_invalid",
      });
    }
    if (
      projection != null &&
      (entry.new_candidate_id == null ||
        !projection.current_candidate_occurrences.some(
          (row) =>
            row.candidate_id === entry.new_candidate_id &&
            row.cycle_index === projection.continued_cycle_index,
        ))
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_acquisition_continuation_candidate_missing",
      });
    }
    if (
      projection != null &&
      entry.old_candidate_id === entry.new_candidate_id
    ) {
      if (
        entry.old_candidate_id == null ||
        projection.previous_n4_source_ref == null ||
        projection.previous_n5_input_ref == null ||
        projection.previous_profile_selection_ref == null ||
        projection.previous_profile_content_hash == null ||
        projection.previous_profile_selection_ref !==
          projection.selected_profile_selection_ref ||
        projection.previous_selected_target_baseline_hash == null ||
        projection.selected_target_baseline_hash == null ||
        (projection.previous_selected_target_baseline_hash ===
          projection.selected_target_baseline_hash &&
          projection.model_revision == null &&
          projection.acquired_outcome_revision == null &&
          projection.first_acquired_evaluation == null) ||
        sameCoreArtifactRefView(
          projection.previous_n4_source_ref,
          projection.selected_n4_source_ref,
        ) ||
        sameCoreArtifactRefView(
          projection.previous_n5_input_ref,
          projection.selected_n5_input_ref,
        )
      ) {
        context.addIssue({
          code: "custom",
          message:
            "candidate_acquisition_same_candidate_continuation_binding_invalid",
        });
      }
    }
    const observation = entry.selected_n5_observation;
    if (
      observation != null &&
      (entry.evaluation_provenance !== "new_execution" ||
        projection == null ||
        observation.status !== "joint_simulated" ||
        (projection.selected_simulation_status != null &&
          projection.selected_simulation_status !== "joint_simulated") ||
        observation.result_body_status !== "resolved" ||
        observation.result_body == null ||
        observation.candidate_id !== entry.new_candidate_id ||
        observation.cycle_index !== projection.continued_cycle_index ||
        !sameCoreArtifactRefView(
          observation.n4_source_ref,
          projection.selected_n4_source_ref,
        ) ||
        !sameCoreArtifactRefView(
          observation.n5_input_ref,
          projection.selected_n5_input_ref,
        ) ||
        observation.profile_selection_ref !==
          projection.selected_profile_selection_ref)
    ) {
      context.addIssue({
        code: "custom",
        message:
          "candidate_acquisition_selected_n5_observation_binding_invalid",
      });
    }
    if (observation == null && entry.evaluation_provenance != null) {
      context.addIssue({
        code: "custom",
        message:
          "candidate_acquisition_evaluation_provenance_without_observation",
      });
    }
    const firstAcquired = projection?.first_acquired_evaluation;
    if (
      firstAcquired != null &&
      (!sameCandidate ||
        observation == null ||
        observation.simulation_result_ref == null ||
        !sameCoreArtifactRefView(
          observation.simulation_result_ref,
          firstAcquired.selected_result_ref,
        ))
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_first_acquired_evaluation_result_binding_invalid",
      });
    }
    const revision =
      projection?.model_revision ?? projection?.acquired_outcome_revision;
    if (
      observation != null &&
      revision != null &&
      !sameCoreArtifactRefView(
        observation.result_body?.model_declaration_ref,
        revision.selected_declaration_ref,
      )
    ) {
      context.addIssue({
        code: "custom",
        message:
          "candidate_acquisition_revision_numerical_model_binding_invalid",
      });
    }
  });

const runCandidateSimulationChildProfileBindingSchema = z
  .object({
    cell_id: z.string().min(1),
    context_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    context_job_ref: coreArtifactRefSchema,
    currentness_status: z.literal("not_established"),
    design_problem_ref: z.string().min(1),
    historical_binding_status: z.enum(["resolved", "not_established"]),
    job_id: z.string().min(1),
    limitation_code: z.string().min(1).nullable().optional(),
    model_declaration_ref: coreArtifactRefSchema.nullable().optional(),
    ncm_ref: coreArtifactRefSchema.nullable().optional(),
    node_ref: z.string().min(1),
    profile_config_ref: z.string().min(1),
    profile_id: z.string().min(1),
    profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    root_n4_source_ref: coreArtifactRefSchema,
    run_id: z.string().min(1),
    tenant_id: z.string().min(1),
  })
  .strict();

const runCandidateEvaluationAttemptProjectionSchema = z
  .object({
    node_ref: z.string().min(1),
    candidate_id: z.string().min(1),
    candidate_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    cycle_index: z.number().int().nonnegative(),
    problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    attempt_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    failure_stage: z.enum(["n5", "n8"]),
    failure_scope: z.literal("candidate_local").default("candidate_local"),
    simulation_status: z.enum([
      "joint_simulated",
      "simulation_pending_n5",
      "simulation_blocked",
    ]),
    simulation_authority_blockers: z.array(z.string()).default([]),
    simulation_ref: z.string().nullable().optional(),
    n4_source_ref: coreArtifactRefSchema.nullable().optional(),
    context_job_ref: coreArtifactRefSchema.nullable().optional(),
    n5_input_ref: coreArtifactRefSchema.nullable().optional(),
    n5_execution_ref: coreArtifactRefSchema.nullable().optional(),
    simulation_result_ref: coreArtifactRefSchema.nullable().optional(),
    profile_selection_ref: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    value_status: z.enum([
      "value_pending_n8",
      "value_ready",
      "value_conditional",
      "value_blocked",
    ]),
    value_decision_grade: z
      .enum(["blocked", "low", "medium", "high"])
      .nullable()
      .optional(),
    value_ref: z.string().nullable().optional(),
    value_authority_blockers: z.array(z.string()).default([]),
    candidate_value_method_ref: coreArtifactRefSchema.nullable().optional(),
    candidate_value_method_local_refusal: z
      .literal("method_estimand_binding_mismatch")
      .nullable()
      .optional(),
    selected_method_fqn: z.string().nullable().optional(),
    scope: z
      .literal("recorded_candidate_attempt")
      .default("recorded_candidate_attempt"),
    numerical_result_verification: z
      .literal("not_established")
      .default("not_established"),
    publication_authority: z.literal(false).default(false),
  })
  .strict()
  .superRefine((attempt, context) => {
    const methodRef = attempt.candidate_value_method_ref;
    const methodRefBound =
      methodRef != null &&
      methodRef.kind === "runtime.candidate_value_method" &&
      methodRef.media_type === "application/json" &&
      methodRef.manifest_profile_sha256 != null;
    const selectedMethodFqnPresent =
      typeof attempt.selected_method_fqn === "string" &&
      attempt.selected_method_fqn.trim().length > 0;
    const localN8Conditional =
      attempt.failure_stage === "n8" &&
      attempt.simulation_status === "joint_simulated" &&
      attempt.value_status === "value_conditional" &&
      methodRefBound &&
      attempt.candidate_value_method_local_refusal ===
        "method_estimand_binding_mismatch" &&
      selectedMethodFqnPresent;
    if (
      methodRef != null &&
      (attempt.value_status !== "value_conditional" || !methodRefBound)
    ) {
      context.addIssue({
        code: "custom",
        path: ["candidate_value_method_ref"],
        message: "run_candidate_attempt_value_method_ref_invalid",
      });
    }
    if (
      attempt.candidate_value_method_local_refusal != null &&
      !localN8Conditional
    ) {
      context.addIssue({
        code: "custom",
        path: ["candidate_value_method_local_refusal"],
        message: "run_candidate_attempt_value_method_local_refusal_invalid",
      });
    }
    if (attempt.value_status === "value_conditional" && !localN8Conditional) {
      context.addIssue({
        code: "custom",
        path: ["value_status"],
        message: "run_candidate_attempt_conditional_value_not_local",
      });
    }
    if (
      (attempt.failure_stage === "n5" &&
        attempt.simulation_status !== "simulation_blocked") ||
      (attempt.failure_stage === "n8" &&
        (attempt.simulation_status !== "joint_simulated" ||
          (attempt.value_status !== "value_blocked" && !localN8Conditional)))
    ) {
      context.addIssue({
        code: "custom",
        message: "run_candidate_attempt_failure_stage_mismatch",
      });
    }
    for (const [ref, kinds] of [
      [
        attempt.n4_source_ref,
        [
          "runtime.quality.n4_candidate_scenario_source",
          "runtime.generation_source_handoff",
        ],
      ],
      [
        attempt.context_job_ref,
        ["runtime.quality.cycle_substrate_context_job"],
      ],
      [
        attempt.n5_input_ref,
        [
          "runtime.quality.candidate_simulation_n5_input",
          "runtime.quality.generic_cycle_simulation_n5_input",
        ],
      ],
      [
        attempt.n5_execution_ref,
        [
          "runtime.quality.candidate_simulation_execution",
          "runtime.quality.generic_cycle_simulation_n5_execution",
        ],
      ],
      [
        attempt.simulation_result_ref,
        ["polisyos.runtime.joint_simulation_result"],
      ],
    ] as const) {
      if (
        ref != null &&
        (!(kinds as readonly string[]).includes(ref.kind) ||
          ref.media_type !== "application/json")
      ) {
        context.addIssue({
          code: "custom",
          message: "run_candidate_attempt_recorded_ref_invalid",
        });
      }
    }
  });

const runCandidateEvaluationAttemptFields = {
  candidate_evaluation_attempts: z
    .array(runCandidateEvaluationAttemptProjectionSchema)
    .optional(),
  candidate_evaluation_attempts_limitation_code: z
    .literal("candidate_attempt_context_history_not_established")
    .nullable()
    .optional(),
};

const candidateBlockedAcquisitionHistoryRefSchema = <Kind extends string>(
  kind: Kind,
) =>
  coreArtifactRefSchema.extend({
    kind: z.literal(kind),
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  });

export const runCandidateBlockedAcquisitionHistoryEntryV1Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_candidate_blocked_acquisition_history.v1",
    ),
    source_job_id: z.string().min(1),
    action_job_id: z.string().min(1),
    candidate_id: z.string().min(1),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    route_receipt_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_route_loop_receipt",
    ),
    reentry_receipt_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_overlay_reentry_receipt",
    ),
    evaluation_decision_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_evaluation_decision",
    ),
    selected_basis_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_evaluation_basis",
    ),
    previous_n4_source_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime.quality.n4_candidate_scenario_source",
    ),
    new_candidate_source_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime.quality.n4_candidate_scenario_source",
    ),
    origin_source_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime.quality.n4_candidate_scenario_source",
    ),
    expected_origin_source_ref: candidateBlockedAcquisitionHistoryRefSchema(
      "runtime.quality.n4_candidate_scenario_source",
    ),
    source_cycle_index: z.number().int().nonnegative(),
    continued_cycle_index: z.number().int().positive(),
    terminal_outcome: z.literal("reentry_completed"),
    simulation_status: z.literal("simulation_blocked"),
    scheduler_action: z.literal("defer"),
    blocker_code: z.literal("budget_exhausted_for_next_level"),
    numerical_result_status: z.literal("not_established"),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.continued_cycle_index !== row.source_cycle_index + 1) {
      context.addIssue({
        code: "custom",
        path: ["continued_cycle_index"],
        message: "candidate_blocked_history_cycle_order_invalid",
      });
    }
    if (
      sameCoreArtifactRefView(
        row.previous_n4_source_ref,
        row.new_candidate_source_ref,
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["new_candidate_source_ref"],
        message: "candidate_blocked_history_source_not_replaced",
      });
    }
    if (
      !sameCoreArtifactRefView(
        row.origin_source_ref,
        row.expected_origin_source_ref,
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["expected_origin_source_ref"],
        message: "candidate_blocked_history_origin_binding_invalid",
      });
    }
  });

const runCandidateSimulationProjectionSchema = z
  .object({
    candidate_source_current_projection:
      runCandidateSourceCurrentProjectionSchema.nullable().optional(),
    ...runCandidateEvaluationAttemptFields,
    schema_version: z
      .literal("policyos.runtime.run_candidate_simulation_projection.v1")
      .default("policyos.runtime.run_candidate_simulation_projection.v1"),
    run_id: z.string().min(1),
    artifact_status: z.enum(["resolved", "not_established"]),
    authority_purpose: z
      .literal("candidate_observation_only")
      .default("candidate_observation_only"),
    publication_authority: z.literal(false).default(false),
    source_ref: coreArtifactRefSchema.nullable().optional(),
    source_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    limitation_code: z
      .enum([
        "compiled_cycle_artifact_ambiguous",
        "compiled_cycle_artifact_ref_invalid",
        "compiled_cycle_artifact_integrity_not_established",
        "compiled_cycle_artifact_content_invalid",
        "n5_observation_not_emitted",
        "n5_result_reference_not_established",
        "n5_interaction_scope_not_established",
      ])
      .nullable()
      .optional(),
    n4_child_profile_bindings: z
      .array(runCandidateSimulationChildProfileBindingSchema)
      .default([]),
    n4_child_profile_limitation_code: z.string().nullable().optional(),
    n4_child_profile_status: z
      .enum(["not_attempted", "resolved", "not_established"])
      .nullable()
      .optional(),
    n4_recursive_source_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    n4_recursive_source_context_job_ref: coreArtifactRefSchema
      .nullable()
      .optional(),
    n4_recursive_source_currentness_status: z
      .literal("not_established")
      .default("not_established"),
    n4_recursive_source_limitation_code: z.string().nullable().optional(),
    n4_recursive_source_profile_config_ref: z.string().nullable().optional(),
    n4_recursive_source_profile_selection_ref: z.string().nullable().optional(),
    n4_recursive_source_ref: coreArtifactRefSchema.nullable().optional(),
    n4_recursive_source_result_status: z
      .enum(["generated", "generation_unavailable", "preflight_rejected"])
      .nullable()
      .optional(),
    n4_recursive_source_status: z
      .enum(["resolved", "not_established"])
      .nullable()
      .optional(),
    n5_observations: z
      .array(runCandidateSimulationN5ObservationSchema)
      .default([]),
    recursive_cycle_checkpoint: runGenericCycleSimulationCheckpointSchema
      .nullable()
      .optional(),
    acquisition_history: z
      .array(
        z.union([
          runCandidateBlockedAcquisitionHistoryEntryV1Schema,
          runCandidateSimulationAcquisitionHistoryEntryV5Schema,
          runCandidateSimulationAcquisitionHistoryEntryV4Schema,
          runCandidateSimulationAcquisitionHistoryEntryV3Schema,
          runCandidateSimulationAcquisitionHistoryEntrySchema,
          z.lazy(() => runNativeGenericAcquisitionHistoryEntryV1Schema),
          z.lazy(() => runNativeGenericBlockedAcquisitionHistoryEntryV1Schema),
        ]),
      )
      .default([]),
    acquisition_history_limitation_code: z
      .enum([
        "acquisition_n4_source_not_established",
        "acquisition_action_history_not_observed",
        "acquisition_action_history_incomplete",
        "acquisition_action_history_integrity_not_established",
        "acquisition_reentry_source_not_established",
        "acquisition_action_history_terminal_projection_unavailable",
      ])
      .nullable()
      .optional(),
  })
  .strict()
  .superRefine((projection, context) => {
    if (
      projection.acquisition_history.length > 0 &&
      projection.acquisition_history_limitation_code != null &&
      projection.acquisition_history_limitation_code !==
        "acquisition_action_history_terminal_projection_unavailable"
    ) {
      context.addIssue({
        code: "custom",
        path: ["acquisition_history_limitation_code"],
        message: "candidate_acquisition_history_limitation_with_rows_invalid",
      });
    }
    if (
      projection.artifact_status !== "resolved" &&
      (projection.candidate_evaluation_attempts?.length ?? 0) > 0
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_attempt_source_not_resolved",
      });
    }
    if (
      projection.candidate_source_current_projection != null &&
      projection.artifact_status !== "resolved"
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_current_projection_source_not_resolved",
      });
    }
    if (
      projection.artifact_status !== "resolved" &&
      (projection.acquisition_history.length > 0 ||
        projection.acquisition_history_limitation_code != null)
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_projection_refusal_not_fail_closed",
      });
    }
    // Preserve the legacy default discriminator only for the real compiled source.
    if (
      projection.artifact_status === "resolved" &&
      (projection.source_ref?.kind !==
        "runtime.compiled_recursive_generation_cycle" ||
        projection.source_content_hash == null ||
        [
          "compiled_cycle_artifact_ambiguous",
          "compiled_cycle_artifact_ref_invalid",
          "compiled_cycle_artifact_integrity_not_established",
          "compiled_cycle_artifact_content_invalid",
        ].includes(projection.limitation_code ?? ""))
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_projection_resolved_source_missing",
      });
    }
  });

const runGenericCycleSimulationArtifactRefSchema = coreArtifactRefSchema;

const runN5NumericalResultBodyBaseSchema = z
  .object({
    artifact_ref: runGenericCycleSimulationArtifactRefSchema,
    artifact_schema_name: z.literal(
      "policyos.runtime.n5.joint_simulation_result",
    ),
    artifact_schema_version: z.enum([
      "1.0.0",
      "2.0.0",
      "3.0.0",
      "4.0.0",
      "5.0.0",
    ]),
    result_schema_version: z.enum([
      "policyos.runtime.joint_simulation_horizon.v1",
      "policyos.runtime.joint_simulation_horizon.v2",
      "policyos.runtime.joint_simulation_horizon.v3",
      "policyos.runtime.joint_simulation_horizon.v4",
      "policyos.runtime.joint_simulation_horizon.v5",
    ]),
    selected_manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    world_model_record_ref: z.string().min(1),
    world_model_record_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    atom_ids: z.array(z.string().min(1)).min(1),
    selected_outcomes: z.array(z.string().min(1)).min(1),
    horizon: z
      .object({
        start: z.number().int().nonnegative(),
        end: z.number().int().nonnegative(),
        step: z.number().int().positive(),
        valid_time_role: z.string().min(1),
        transaction_time_role: z.string().min(1),
        scenario_branch_policy: z.string().min(1),
      })
      .strict(),
    trajectories: z
      .array(
        z
          .object({
            run_level: z.enum(["individual", "pairwise", "joint"]),
            atom_ids: z.array(z.string().min(1)).min(1),
            points: z
              .array(
                z
                  .object({
                    step: z.number().int().nonnegative(),
                    outcomes: z.record(z.string().min(1), z.number()),
                    effects: z.record(z.string().min(1), z.number()),
                  })
                  .strict(),
              )
              .min(1),
          })
          .strict(),
      )
      .min(1),
    uncertainty_kind: z.literal("K_sim"),
    candidate_status: z.literal("candidate_unverified"),
    currentness_status: z.literal("not_established"),
    publication_authority: z.literal(false),
  })
  .strict();

function validateN5NumericalResultBody(
  body: z.output<typeof runN5NumericalResultBodyBaseSchema>,
  context: z.RefinementCtx,
) {
  const resultSchemaByArtifactVersion = {
    "1.0.0": "policyos.runtime.joint_simulation_horizon.v1",
    "2.0.0": "policyos.runtime.joint_simulation_horizon.v2",
    "3.0.0": "policyos.runtime.joint_simulation_horizon.v3",
    "4.0.0": "policyos.runtime.joint_simulation_horizon.v4",
    "5.0.0": "policyos.runtime.joint_simulation_horizon.v5",
  } as const;
  if (
    body.artifact_ref.kind !== "polisyos.runtime.joint_simulation_result" ||
    body.artifact_ref.media_type !== "application/json" ||
    body.artifact_ref.manifest_profile_sha256 !==
      body.selected_manifest_profile_sha256 ||
    resultSchemaByArtifactVersion[body.artifact_schema_version] !==
      body.result_schema_version ||
    new Set(body.atom_ids).size !== body.atom_ids.length ||
    new Set(body.selected_outcomes).size !== body.selected_outcomes.length
  ) {
    context.addIssue({
      code: "custom",
      message: "generic_n5_result_body_manifest_binding_invalid",
    });
  }
  if (
    body.horizon.end < body.horizon.start ||
    (body.horizon.end - body.horizon.start) % body.horizon.step !== 0
  ) {
    context.addIssue({
      code: "custom",
      path: ["horizon"],
      message: "generic_n5_result_body_horizon_grid_invalid",
    });
  }
  const seenScopes = new Set<string>();
  for (const trajectory of body.trajectories) {
    const atomScope = new Set(trajectory.atom_ids);
    const scopeKey =
      trajectory.run_level + ":" + [...atomScope].sort().join("|");
    if (
      atomScope.size !== trajectory.atom_ids.length ||
      [...atomScope].some((atomId) => !body.atom_ids.includes(atomId)) ||
      seenScopes.has(scopeKey) ||
      (trajectory.run_level === "individual" && atomScope.size !== 1) ||
      (trajectory.run_level === "pairwise" && atomScope.size !== 2) ||
      (trajectory.run_level === "joint" &&
        JSON.stringify(trajectory.atom_ids) !== JSON.stringify(body.atom_ids))
    ) {
      context.addIssue({
        code: "custom",
        path: ["trajectories"],
        message: "generic_n5_result_body_scope_invalid",
      });
    }
    seenScopes.add(scopeKey);
    const pointSteps = trajectory.points.map((point) => point.step);
    if (
      new Set(pointSteps).size !== pointSteps.length ||
      pointSteps.some(
        (step, index) => index > 0 && pointSteps[index - 1]! >= step,
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["trajectories"],
        message: "generic_n5_result_body_step_order_invalid",
      });
    }
    for (const point of trajectory.points) {
      if (
        point.step < body.horizon.start ||
        point.step > body.horizon.end ||
        (point.step - body.horizon.start) % body.horizon.step !== 0 ||
        body.selected_outcomes.some(
          (outcome) =>
            !Object.hasOwn(point.outcomes, outcome) ||
            !Object.hasOwn(point.effects, outcome),
        )
      ) {
        context.addIssue({
          code: "custom",
          path: ["trajectories"],
          message: "generic_n5_result_body_selected_basis_incomplete",
        });
      }
    }
  }
}

const runGenericCycleSimulationN5ResultBodySchema =
  runN5NumericalResultBodyBaseSchema
    .extend({
      schema_version: z.literal(
        "policyos.runtime.run_generic_cycle_simulation_n5_result_body.v1",
      ),
      authority_purpose: z.literal("cycle_input_candidate_only"),
      outcome_units: z
        .record(z.string().min(1), z.string().min(1))
        .nullable()
        .optional(),
      outcome_units_status: z
        .enum(["resolved", "not_established"])
        .nullable()
        .optional(),
      outcome_unit_registry_ref: coreArtifactRefSchema.nullable().optional(),
      outcome_units_limitation_code: z.string().min(1).nullable().optional(),
    })
    .superRefine((body, context) => {
      validateN5NumericalResultBody(body, context);
      if (body.outcome_units_status == null) {
        if (
          body.outcome_units != null ||
          body.outcome_unit_registry_ref != null ||
          body.outcome_units_limitation_code != null
        ) {
          context.addIssue({
            code: "custom",
            message: "generic_n5_outcome_unit_status_missing",
          });
        }
        return;
      }
      if (body.outcome_units_status === "resolved") {
        const ref = body.outcome_unit_registry_ref;
        const units = body.outcome_units;
        if (
          units == null ||
          Object.keys(units).length !== body.selected_outcomes.length ||
          body.selected_outcomes.some((outcome) => !units[outcome]?.trim()) ||
          Object.keys(units).some(
            (outcome) =>
              !outcome.trim() || !body.selected_outcomes.includes(outcome),
          ) ||
          ref?.kind !== "core.registry_bundle" ||
          ref.media_type !== "application/json" ||
          ref.manifest_profile_sha256 == null ||
          body.outcome_units_limitation_code != null
        ) {
          context.addIssue({
            code: "custom",
            message: "generic_n5_outcome_units_selected_binding_invalid",
          });
        }
        return;
      }
      if (
        body.outcome_units != null ||
        body.outcome_unit_registry_ref != null ||
        !body.outcome_units_limitation_code?.trim()
      ) {
        context.addIssue({
          code: "custom",
          message: "generic_n5_outcome_units_limitation_invalid",
        });
      }
    });

const nativeGenericAcquisitionHistoryRefSchema = <Kind extends string>(
  kind: Kind,
) =>
  coreArtifactRefSchema.extend({
    kind: z.literal(kind),
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  });

export const runNativeGenericAcquisitionHistoryEntryV1Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_native_generic_acquisition_history.v1",
    ),
    source_job_id: z.string().min(1),
    action_job_id: z.string().min(1),
    candidate_id: z.string().min(1),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    route_receipt_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_route_loop_receipt",
    ),
    reentry_receipt_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_overlay_reentry_receipt",
    ),
    source_compiled_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.compiled_recursive_generation_cycle",
    ),
    pending_action_phase_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_route_phase_receipt",
    ),
    native_world_checkpoint_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_candidate_world_checkpoint",
    ),
    native_input_collection_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.native_derivation_input_checkpoint",
    ),
    original_generic_input_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.quality.generic_cycle_simulation_n5_input",
    ),
    original_profile_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.quality.generic_cycle_simulation_profile",
    ),
    context_job_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.quality.cycle_substrate_context_job",
    ),
    n4_source_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.generation_source_handoff",
    ),
    n5_input_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.quality.generic_cycle_simulation_n5_input",
    ),
    n5_execution_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.quality.generic_cycle_simulation_n5_execution",
    ),
    n5_result_ref: nativeGenericAcquisitionHistoryRefSchema(
      "polisyos.runtime.joint_simulation_result",
    ),
    prepared_checkpoint_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.native_source_reentry_checkpoint",
    ),
    n5_completed_checkpoint_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.native_source_reentry_checkpoint",
    ),
    cycle_completed_checkpoint_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.native_source_reentry_checkpoint",
    ),
    source_cycle_index: z.number().int().nonnegative(),
    continued_cycle_index: z.number().int().nonnegative(),
    original_profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    current_profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    world_model_record_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    terminal_outcome: z.literal("reentry_completed"),
    n5_input_schema_version: z.literal(
      "policyos.runtime.generic_cycle_simulation_n5_input.v2",
    ),
    request_profile_schema_version: z.enum([
      "policyos.runtime.generic_cycle_n5_request_profile.v4",
      "policyos.runtime.generic_cycle_n5_request_profile.v5",
    ]),
    n5_execution_schema_version: z.literal(
      "policyos.runtime.generic_cycle_simulation_n5_execution.v3",
    ),
    n5_owner_join_status: z.literal("resolved"),
    simulation_status: z.literal("joint_simulated"),
    simulation_authority_blockers: z.array(z.string().min(1)),
    simulation_result_body: runGenericCycleSimulationN5ResultBodySchema,
    limitations: z.array(z.string().min(1)).min(2),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.continued_cycle_index <= row.source_cycle_index) {
      context.addIssue({
        code: "custom",
        path: ["continued_cycle_index"],
        message: "native_generic_history_cycle_order_invalid",
      });
    }
    if (
      !sameCoreArtifactRefView(
        row.simulation_result_body.artifact_ref,
        row.n5_result_ref,
      ) ||
      row.simulation_result_body.world_model_record_content_hash !==
        row.world_model_record_content_hash
    ) {
      context.addIssue({
        code: "custom",
        path: ["simulation_result_body"],
        message: "native_generic_history_result_body_binding_invalid",
      });
    }
    const requiredLimitations = [
      "simulation_only_k_sim_not_world_evidence",
      "historical_native_reentry_not_current_permission",
    ];
    if (
      new Set(row.limitations).size !== row.limitations.length ||
      requiredLimitations.some(
        (limitation) => !row.limitations.includes(limitation),
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["limitations"],
        message: "native_generic_history_limitations_incomplete",
      });
    }
  });

export type RunNativeGenericAcquisitionHistoryEntryV1View = z.output<
  typeof runNativeGenericAcquisitionHistoryEntryV1Schema
>;

export const runNativeGenericBlockedAcquisitionHistoryEntryV1Schema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_native_generic_blocked_acquisition_history.v1",
    ),
    source_job_id: z.string().min(1),
    action_job_id: z.string().min(1),
    candidate_id: z.string().min(1),
    route_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    action_generation: z.number().int().positive(),
    route_receipt_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_route_loop_receipt",
    ),
    reentry_receipt_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_overlay_reentry_receipt",
    ),
    source_compiled_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime.compiled_recursive_generation_cycle",
    ),
    pending_action_phase_ref: nativeGenericAcquisitionHistoryRefSchema(
      "runtime_quality.acquisition_route_phase_receipt",
    ),
    source_cycle_index: z.number().int().nonnegative(),
    continued_cycle_index: z.number().int().positive(),
    terminal_outcome: z.literal("reentry_completed"),
    terminal_kind: z.literal("acquisition_required"),
    simulation_status: z.literal("simulation_blocked"),
    scheduler_action: z.literal("defer"),
    blocker_code: z.literal("budget_exhausted_for_next_level"),
    numerical_result_status: z.literal("not_established"),
    currentness_status: z.literal("not_established"),
    authority_purpose: z.literal("candidate_observation_only"),
    publication_authority: z.literal(false),
  })
  .strict()
  .refine((row) => row.continued_cycle_index === row.source_cycle_index + 1, {
    path: ["continued_cycle_index"],
    message: "native_generic_history_cycle_order_invalid",
  });

const runModelInputUseActionSelectorSchema = z
  .object({
    action_job_id: z.string().min(1),
    job_state: z.enum([
      "pending",
      "running",
      "completed",
      "failed",
      "cancelled",
    ]),
  })
  .strict();

const runModelInputInventoryPageSchema = cursorPageSchema
  .extend({
    limit: z.number().int().min(1).max(128),
    cursor: z.string().min(1).nullable().optional(),
    next_cursor: z.string().min(1).nullable().optional(),
    count: z.number().int().nonnegative(),
    total: z.number().int().nonnegative(),
  })
  .strict();

function validateRunModelInputInventoryWindow(
  page: z.output<typeof runModelInputInventoryPageSchema> | undefined,
  displayedCount: number,
  inventoryTruncated: boolean,
  context: z.RefinementCtx,
) {
  if (page === undefined) return;
  if (
    !inventoryTruncated ||
    page.count === 0 ||
    page.count > page.limit ||
    page.count >= page.total ||
    displayedCount > page.count ||
    (page.cursor == null && page.next_cursor == null) ||
    (page.next_cursor != null && page.count !== page.limit)
  ) {
    context.addIssue({
      code: "custom",
      path: ["page"],
      message: "run_model_input_inventory_page_mismatch",
    });
  }
}

export const runModelInputUseActionsSchema = z
  .object({
    run_id: z.string().min(1),
    source_job_id: z.string().min(1),
    scope: z.literal("discovery_only"),
    actions: z.array(runModelInputUseActionSelectorSchema).max(128),
    page: runModelInputInventoryPageSchema.optional(),
    inventory_status: z.enum(["complete", "limited"]),
    inventory_truncated: z.boolean(),
    limitation_codes: z.array(
      z.enum(["action_inventory_truncated", "action_binding_not_established"]),
    ),
  })
  .strict()
  .superRefine((inventory, context) => {
    const ids = inventory.actions.map((action) => action.action_job_id);
    if (new Set(ids).size !== ids.length) {
      context.addIssue({
        code: "custom",
        path: ["actions"],
        message: "run_model_input_use_action_ids_not_unique",
      });
    }
    if (ids.some((id, index) => index > 0 && ids[index - 1]! >= id)) {
      context.addIssue({
        code: "custom",
        path: ["actions"],
        message: "run_model_input_use_actions_not_deterministically_ordered",
      });
    }
    if (
      (inventory.inventory_truncated &&
        (!inventory.limitation_codes.includes("action_inventory_truncated") ||
          inventory.inventory_status !== "limited")) ||
      (inventory.limitation_codes.includes("action_inventory_truncated") &&
        !inventory.inventory_truncated) ||
      (inventory.inventory_status === "limited" &&
        inventory.limitation_codes.length === 0) ||
      (inventory.inventory_status === "complete" &&
        (inventory.actions.length === 0 ||
          inventory.inventory_truncated ||
          inventory.limitation_codes.length > 0))
    ) {
      context.addIssue({
        code: "custom",
        path: ["inventory_status"],
        message: "run_model_input_use_action_inventory_status_mismatch",
      });
    }
    validateRunModelInputInventoryWindow(
      inventory.page,
      inventory.actions.length,
      inventory.inventory_truncated,
      context,
    );
  });

export type RunModelInputUseActionsProjection = z.output<
  typeof runModelInputUseActionsSchema
>;

function runModelInputObservationArtifactRefSchema(kind: string) {
  return artifactRefSchema
    .extend({
      artifact_id: z.string().min(1),
      kind: z.literal(kind),
      media_type: z.literal("application/json"),
      manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    })
    .strict();
}

const runModelInputObservationReconciliationRefSchema =
  runModelInputObservationArtifactRefSchema(
    "runtime_quality.generic_model_input_initial_reconciliation",
  );
const runModelInputObservationTextListSchema = z
  .array(z.string().min(1))
  .min(1)
  .max(32);

export const runModelInputInitialObservationSchema = z
  .object({
    subject_kind: z.literal("initial_observation"),
    observation_origin: z
      .enum(["ordinary_completion", "historical_reconciliation"])
      .default("ordinary_completion"),
    reconciliation_ref: runModelInputObservationReconciliationRefSchema
      .nullable()
      .optional(),
    execution_job_id: z.string().min(1).max(128),
    actual_run_id: z.string().min(1).max(128),
    source_run_id: z.string().min(1).max(128),
    frontier_ref: z.string().min(1).max(512),
    frontier_revision: z.literal(1),
    basis_ref: runModelInputObservationArtifactRefSchema(
      "runtime_quality.acquisition_evaluation_basis",
    ),
    decision_ref: runModelInputObservationArtifactRefSchema(
      "runtime_quality.acquisition_evaluation_decision",
    ),
    candidate_content_hash: z.string().regex(/^sha256:[a-f0-9]{64}$/),
    observation_content_hash: z.string().regex(/^sha256:[a-f0-9]{64}$/),
    input_ref: runModelInputObservationArtifactRefSchema(
      "runtime.quality.generic_cycle_simulation_n5_input",
    ),
    execution_ref: runModelInputObservationArtifactRefSchema(
      "runtime.quality.generic_cycle_simulation_n5_execution",
    ),
    result_ref: runModelInputObservationArtifactRefSchema(
      "polisyos.runtime.joint_simulation_result",
    ),
    current_method_input_bindings_ref:
      runModelInputObservationArtifactRefSchema("foundry.input_bindings"),
    model_input_obligation_set_ref: runModelInputObservationArtifactRefSchema(
      "runtime.quality.model_input_obligation_set",
    ),
    context_job_ref: runModelInputObservationArtifactRefSchema(
      "runtime.quality.cycle_substrate_context_job",
    ),
    n4_source_ref: runModelInputObservationArtifactRefSchema(
      "runtime.generation_source_handoff",
    ),
    profile_ref: runModelInputObservationArtifactRefSchema(
      "runtime.quality.generic_cycle_simulation_profile",
    ),
    authority_purpose: z.literal("candidate_evaluation_retention_only"),
    recorded_predicate_provenance: z.literal("recomputed"),
    historical_replay_status: z.literal("reconciled"),
    currentness_status: z.literal("not_established"),
    observed_admission: z.literal(false),
    publication_authority: z.literal(false),
    limitations: runModelInputObservationTextListSchema,
    closure_residuals: runModelInputObservationTextListSchema,
  })
  .strict()
  .superRefine((observation, context) => {
    const hasReconciliationRef = observation.reconciliation_ref != null;
    if (
      (observation.observation_origin === "historical_reconciliation") !==
      hasReconciliationRef
    ) {
      context.addIssue({
        code: "custom",
        path: ["reconciliation_ref"],
        message: "run_model_input_observation_reconciliation_mismatch",
      });
    }
    for (const [field, values] of [
      ["limitations", observation.limitations],
      ["closure_residuals", observation.closure_residuals],
    ] as const) {
      if (
        values.some((value) => value.trim().length === 0) ||
        new Set(values).size !== values.length
      ) {
        context.addIssue({
          code: "custom",
          path: [field],
          message: `run_model_input_observation_${field}_invalid`,
        });
      }
    }
  });

export type RunModelInputInitialObservation = z.output<
  typeof runModelInputInitialObservationSchema
>;

export const runModelInputInitialObservationsSchema = z
  .object({
    scope: z.literal("exact_source_job"),
    source_job_id: z.string().min(1).max(128),
    core_run_id: z.string().min(1).max(128),
    actual_run_id: z.string().min(1).max(128).nullable().optional(),
    observations: z.array(runModelInputInitialObservationSchema).max(128),
    page: runModelInputInventoryPageSchema.optional(),
    inventory_status: z.enum(["complete", "limited"]),
    inventory_truncated: z.boolean(),
    limitation_codes: z.array(
      z.enum([
        "initial_observation_frontier_inventory_truncated",
        "initial_observation_history_unavailable",
      ]),
    ),
  })
  .strict()
  .superRefine((projection, context) => {
    const frontierRefs = projection.observations.map(
      (observation) => observation.frontier_ref,
    );
    if (
      new Set(frontierRefs).size !== frontierRefs.length ||
      frontierRefs.some(
        (frontierRef, index) =>
          index > 0 && frontierRefs[index - 1]! >= frontierRef,
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["observations"],
        message: "run_model_input_observations_not_deterministically_ordered",
      });
    }
    if (
      projection.observations.some(
        (observation) =>
          observation.execution_job_id !== projection.source_job_id ||
          observation.actual_run_id !== projection.actual_run_id,
      ) ||
      (projection.observations.length > 0 && projection.actual_run_id == null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["observations"],
        message: "run_model_input_observation_owner_binding_mismatch",
      });
    }
    const uniqueLimitations = new Set(projection.limitation_codes);
    const frontierInventoryTruncated = uniqueLimitations.has(
      "initial_observation_frontier_inventory_truncated",
    );
    if (
      uniqueLimitations.size !== projection.limitation_codes.length ||
      projection.inventory_truncated !== frontierInventoryTruncated ||
      (projection.inventory_status === "limited") !==
        projection.limitation_codes.length > 0 ||
      (projection.inventory_status === "complete" &&
        projection.observations.length === 0)
    ) {
      context.addIssue({
        code: "custom",
        path: ["inventory_status"],
        message: "run_model_input_observation_inventory_status_mismatch",
      });
    }
    validateRunModelInputInventoryWindow(
      projection.page,
      projection.observations.length,
      projection.inventory_truncated,
      context,
    );
  });

export type RunModelInputInitialObservationsProjection = z.output<
  typeof runModelInputInitialObservationsSchema
>;

const runModelInputUseBlockedSourceProjectionSchema = z
  .object({
    authority_purpose: z.literal("cycle_input_candidate_only"),
    blocked_execution_ref: artifactRefSchema,
    candidate_content_hash: z.string(),
    candidate_id: z.string(),
    currentness_status: z.literal("not_established"),
    cycle_index: z.number().int().nonnegative(),
    design_problem_ref: z.string(),
    model_input_obligation_set_ref: artifactRefSchema,
    publication_authority: z.literal(false),
    routing_report_ref: artifactRefSchema,
    run_id: z.string(),
    source_job_id: z.string(),
    status: z.literal("simulation_blocked"),
  })
  .strict();

const runModelInputUseN5SuccessorProjectionV1Schema = z
  .object({
    action_job_id: z.string().min(1),
    action_status: z.enum([
      "pending",
      "running",
      "completed",
      "failed",
      "not_established",
    ]),
    authority_purpose: z.literal("cycle_input_candidate_only"),
    blocked_source: runModelInputUseBlockedSourceProjectionSchema
      .nullable()
      .optional(),
    currentness_status: z.literal("not_established"),
    limitation_code: z.string().nullable().optional(),
    n5_execution_ref: artifactRefSchema.nullable().optional(),
    publication_authority: z.literal(false),
    result_body: runGenericCycleSimulationN5ResultBodySchema
      .nullable()
      .optional(),
    result_status: z.enum(["resolved", "not_established"]),
    run_id: z.string().min(1),
    schema_version: z.literal(
      "policyos.runtime.run_model_input_use_n5_successor_projection.v1",
    ),
    semantic_input_limitation_codes: z.array(z.string()),
    semantic_successor_ref: artifactRefSchema.nullable().optional(),
    simulation_result_ref: artifactRefSchema.nullable().optional(),
  })
  .strict();

const runModelInputUseN5SuccessorProjectionV2Schema = z
  .object({
    action_job_id: z.string().min(1),
    action_status: z.enum([
      "pending",
      "running",
      "completed",
      "failed",
      "not_established",
    ]),
    authority_purpose: z.literal("cycle_input_candidate_only"),
    basis_comparison_result: z
      .enum(["initial", "equivalent", "different", "not_established"])
      .nullable()
      .optional(),
    blocked_source: runModelInputUseBlockedSourceProjectionSchema
      .nullable()
      .optional(),
    current_action_phase_ref: artifactRefSchema.nullable().optional(),
    current_authority_decision_ref: artifactRefSchema.nullable().optional(),
    current_basis_limitations: z.array(z.string()),
    current_basis_ref: artifactRefSchema.nullable().optional(),
    current_semantic_successor_ref: artifactRefSchema.nullable().optional(),
    current_use_decision_ref: artifactRefSchema.nullable().optional(),
    currentness_status: z.literal("not_established"),
    evaluation_provenance: z
      .enum(["new_execution", "retained_prior"])
      .nullable()
      .optional(),
    frontier_ref: z.string().nullable().optional(),
    frontier_revision: z.number().int().nonnegative().nullable().optional(),
    frontier_selection: z
      .enum(["selected", "superseded", "not_established"])
      .nullable()
      .optional(),
    limitation_code: z.string().nullable().optional(),
    observed_admission: z.literal(false),
    original_action_job_id: z.string().nullable().optional(),
    original_execution_ref: artifactRefSchema.nullable().optional(),
    original_input_ref: artifactRefSchema.nullable().optional(),
    original_result_ref: artifactRefSchema.nullable().optional(),
    original_semantic_successor_ref: artifactRefSchema.nullable().optional(),
    predicate_provenance: z
      .enum(["recomputed", "not_established"])
      .nullable()
      .optional(),
    publication_authority: z.literal(false),
    result_body: runGenericCycleSimulationN5ResultBodySchema
      .nullable()
      .optional(),
    result_status: z.enum(["resolved", "not_established"]),
    run_id: z.string().min(1),
    schema_version: z.literal(
      "policyos.runtime.run_model_input_use_n5_successor_projection.v2",
    ),
    selected_basis_limitations: z.array(z.string()),
    selected_basis_ref: artifactRefSchema.nullable().optional(),
    semantic_input_limitation_codes: z.array(z.string()),
  })
  .strict();

export const runModelInputUseN5SuccessorProjectionSchema = z.discriminatedUnion(
  "schema_version",
  [
    runModelInputUseN5SuccessorProjectionV1Schema,
    runModelInputUseN5SuccessorProjectionV2Schema,
  ],
);

export type RunModelInputUseN5SuccessorProjection = z.output<
  typeof runModelInputUseN5SuccessorProjectionSchema
>;

export const runModelInputUseN5SuccessorResponseSchema = z
  .object({
    meta: apiMetaSchema,
    result: runModelInputUseN5SuccessorProjectionSchema,
  })
  .strict();

export type RunModelInputUseN5SuccessorResponse = z.output<
  typeof runModelInputUseN5SuccessorResponseSchema
>;

const runCandidateSimulationN5ResultBodySchema =
  runN5NumericalResultBodyBaseSchema
    .extend({
      schema_version: z.literal(
        "policyos.runtime.run_candidate_simulation_n5_result_body.v1",
      ),
      authority_purpose: z.literal("candidate_scenario_n5_only"),
      outcome_units: z.record(z.string().min(1), z.string().min(1)).default({}),
      unit_provenance: z
        .enum(["declared_candidate_model", "not_established"])
        .default("not_established"),
      model_declaration_ref: coreArtifactRefSchema.nullable().optional(),
    })
    .superRefine((body, context) => {
      validateN5NumericalResultBody(body, context);
      if (body.unit_provenance === "declared_candidate_model") {
        const ref = body.model_declaration_ref;
        if (
          Object.keys(body.outcome_units).length !==
            body.selected_outcomes.length ||
          body.selected_outcomes.some(
            (outcome) => !body.outcome_units[outcome]?.trim(),
          ) ||
          ref?.kind !==
            "runtime.quality.candidate_simulation_model_declaration" ||
          ref.media_type !== "application/json" ||
          ref.manifest_profile_sha256 == null
        ) {
          context.addIssue({
            code: "custom",
            message: "run_n5_result_body_declared_units_binding_invalid",
          });
        }
      } else if (
        Object.keys(body.outcome_units).length > 0 ||
        body.model_declaration_ref != null
      ) {
        context.addIssue({
          code: "custom",
          message: "run_n5_result_body_unqualified_units",
        });
      }
    });

const runFailedCandidateSimulationProjectionSchema = z
  .object({
    schema_version: z.literal(
      "policyos.runtime.run_failed_candidate_simulation_projection.v1",
    ),
    run_id: z.string().min(1),
    artifact_status: z.enum(["resolved", "not_established"]),
    authority_purpose: z
      .literal("candidate_observation_only")
      .default("candidate_observation_only"),
    publication_authority: z.literal(false).default(false),
    source_ref: coreArtifactRefSchema.nullable().optional(),
    source_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    limitation_code: z
      .enum([
        "candidate_n5_output_not_established",
        "candidate_n5_output_ambiguous",
      ])
      .nullable()
      .optional(),
    n5_observations: z
      .array(runCandidateSimulationN5ObservationSchema)
      .default([]),
    cycle_index: z.number().int().nonnegative().nullable().optional(),
    cycle_completed: z.literal(false).default(false),
    failed_stage: z
      .enum(["value_projection", "revision"])
      .nullable()
      .optional(),
    failure_source: z.literal("same_control_job").default("same_control_job"),
  })
  .strict()
  .superRefine((projection, context) => {
    const source = projection.source_ref;
    const sourceHash = projection.source_content_hash;
    if ((source == null) !== (sourceHash == null)) {
      context.addIssue({
        code: "custom",
        message: "failed_candidate_projection_source_pair_incomplete",
      });
    }
    if (
      source != null &&
      (source.kind !== "runtime.quality.candidate_simulation_execution" ||
        source.media_type !== "application/json" ||
        source.manifest_profile_sha256 == null)
    ) {
      context.addIssue({
        code: "custom",
        message: "failed_candidate_projection_source_ref_invalid",
      });
    }
    if (projection.artifact_status === "not_established") {
      if (
        projection.limitation_code == null ||
        projection.n5_observations.some((row) => row.result_body != null)
      ) {
        context.addIssue({
          code: "custom",
          message: "failed_candidate_projection_refusal_not_fail_closed",
        });
      }
      return;
    }
    if (
      source == null ||
      sourceHash == null ||
      projection.limitation_code != null ||
      projection.n5_observations.length === 0
    ) {
      context.addIssue({
        code: "custom",
        message: "failed_candidate_projection_resolved_source_missing",
      });
      return;
    }
    const linked = projection.n5_observations.filter((row) =>
      sameCoreArtifactRefView(row.n5_execution_ref, source),
    );
    const row = linked[0];
    if (
      linked.length !== 1 ||
      row == null ||
      row.status !== "joint_simulated" ||
      row.result_body_status !== "resolved" ||
      row.result_body == null ||
      row.lineage_status !== "resolved" ||
      row.lineage_limitation_code != null ||
      row.n4_source_ref == null ||
      row.context_job_ref == null ||
      row.n5_input_ref == null ||
      projection.n5_observations.some(
        (value) =>
          value.result_body != null &&
          !sameCoreArtifactRefView(value.n5_execution_ref, source),
      ) ||
      (projection.cycle_index != null &&
        row.cycle_index !== projection.cycle_index)
    ) {
      context.addIssue({
        code: "custom",
        message: "failed_candidate_projection_n5_observation_binding_invalid",
      });
    }
  });

function compareUnicodeCodePoints(left: string, right: string): number {
  const leftPoints = Array.from(
    left,
    (character) => character.codePointAt(0) ?? 0,
  );
  const rightPoints = Array.from(
    right,
    (character) => character.codePointAt(0) ?? 0,
  );
  const sharedLength = Math.min(leftPoints.length, rightPoints.length);
  for (let index = 0; index < sharedLength; index += 1) {
    const leftPoint = leftPoints[index]!;
    const rightPoint = rightPoints[index]!;
    if (leftPoint !== rightPoint) {
      return leftPoint - rightPoint;
    }
  }
  return leftPoints.length - rightPoints.length;
}

const runGenericCycleSimulationChildProfileBindingSchema = z
  .object({
    context_job_ref: runGenericCycleSimulationArtifactRefSchema,
    currentness_status: z.literal("not_established").default("not_established"),
    design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    historical_binding_status: z.enum(["resolved", "not_established"]),
    limitation_code: z.string().min(1).nullable().optional(),
    node_ref: z.string().min(1),
    profile_id: z.string().min(1),
    profile_ref: runGenericCycleSimulationArtifactRefSchema,
    profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    semantic_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    source_atom_refs: z.array(z.string()).min(1),
    source_ref: runGenericCycleSimulationArtifactRefSchema,
    source_result_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  })
  .strict()
  .superRefine((binding, context) => {
    const expectedNodeRef =
      "design-problem://" + binding.design_problem_ref.slice("sha256:".length);
    if (binding.node_ref !== expectedNodeRef) {
      context.addIssue({
        code: "custom",
        path: ["node_ref"],
        message: "generic_cycle_child_design_problem_node_mismatch",
      });
    }

    const requiredRefs = [
      ["source_ref", binding.source_ref, "runtime.generation_source_handoff"],
      [
        "context_job_ref",
        binding.context_job_ref,
        "runtime.quality.cycle_substrate_context_job",
      ],
      [
        "profile_ref",
        binding.profile_ref,
        "runtime.quality.generic_cycle_simulation_profile",
      ],
    ] as const;
    for (const [field, ref, kind] of requiredRefs) {
      if (ref.kind !== kind || ref.media_type !== "application/json") {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "generic_cycle_child_profile_ref_kind_invalid",
        });
      }
    }

    const sourceAtoms = binding.source_atom_refs;
    const atomsAreSorted = sourceAtoms.every(
      (atom, index) =>
        index === 0 ||
        compareUnicodeCodePoints(sourceAtoms[index - 1] ?? "", atom) <= 0,
    );
    if (sourceAtoms.length !== new Set(sourceAtoms).size || !atomsAreSorted) {
      context.addIssue({
        code: "custom",
        path: ["source_atom_refs"],
        message: "generic_cycle_child_source_atoms_not_canonical",
      });
    }

    if (
      (binding.historical_binding_status === "resolved" &&
        binding.limitation_code != null) ||
      (binding.historical_binding_status === "not_established" &&
        binding.limitation_code == null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["limitation_code"],
        message: "generic_cycle_child_binding_status_limitation_mismatch",
      });
    }
  });

const candidateValueMethodFiniteNumberSchema = z.number();

const candidateValueMethodDataTrustSchema = z
  .object({
    authority_ref: z.string().min(1),
    max_coverage: z.number().min(0).max(1).nullable().optional(),
    min_coverage: z.number().min(0).max(1).nullable().optional(),
    promotion_floor: z.number().min(0).max(1).nullable().optional(),
    tier: z.string().min(1),
    trust_cap: z.number().min(0).max(1),
    trust_multiplier: z.number().min(0).max(1),
  })
  .strict()
  .superRefine((trust, context) => {
    if (
      trust.min_coverage != null &&
      trust.max_coverage != null &&
      trust.min_coverage > trust.max_coverage
    ) {
      context.addIssue({
        code: "custom",
        path: ["min_coverage"],
        message: "candidate_value_method_data_trust_coverage_range_invalid",
      });
    }
  });

const candidateValueMethodOuterSetSchema = z
  .object({
    assumption_status: z.enum([
      "declared",
      "externally_supported",
      "stress_tested",
      "violated",
      "out_of_scope",
    ]),
    assumptions: z.array(z.string()).default([]),
    calibration_scope: z.record(z.string(), z.string()).default({}),
    coordinates: z.array(z.string()).default([]),
    data_trust: candidateValueMethodDataTrustSchema,
    epoch: z.string().min(1),
    identification_status: z.enum(["point", "partial", "proxy", "blocked"]),
    lower: z.array(candidateValueMethodFiniteNumberSchema).default([]),
    representation: z.enum([
      "interval_box",
      "polytope_support_functions",
      "scenario_set",
      "unknown",
    ]),
    representation_status: z.enum(["certified", "search_only", "unknown"]),
    solver_time_budget_ms: z.number().int().nonnegative().nullable().optional(),
    statistical_lower: z
      .array(candidateValueMethodFiniteNumberSchema)
      .nullable()
      .optional(),
    statistical_upper: z
      .array(candidateValueMethodFiniteNumberSchema)
      .nullable()
      .optional(),
    upper: z.array(candidateValueMethodFiniteNumberSchema).default([]),
    width: z.array(candidateValueMethodFiniteNumberSchema),
    world_model_record_ref: z.string().min(1),
  })
  .strict()
  .superRefine((valueSet, context) => {
    const hasStatisticalLower = valueSet.statistical_lower != null;
    const hasStatisticalUpper = valueSet.statistical_upper != null;
    if (valueSet.representation !== "interval_box") {
      if (
        valueSet.lower.length > 0 ||
        valueSet.upper.length > 0 ||
        hasStatisticalLower ||
        hasStatisticalUpper ||
        valueSet.coordinates.length > 0 ||
        valueSet.width.length > 0
      ) {
        context.addIssue({
          code: "custom",
          message: "candidate_value_method_non_interval_set_payload_invalid",
        });
      }
      return;
    }

    if (
      valueSet.lower.length === 0 ||
      valueSet.upper.length === 0 ||
      valueSet.coordinates.length === 0 ||
      valueSet.lower.length !== valueSet.upper.length ||
      valueSet.lower.length !== valueSet.coordinates.length ||
      valueSet.lower.some((lower, index) => lower > valueSet.upper[index]!)
    ) {
      context.addIssue({
        code: "custom",
        path: ["lower"],
        message: "candidate_value_method_interval_box_bounds_invalid",
      });
      return;
    }

    const expectedWidths = valueSet.lower.map((lower, index) =>
      Math.max(0, valueSet.upper[index]! - lower),
    );
    if (
      valueSet.width.length !== expectedWidths.length ||
      valueSet.width.some(
        (width, index) => Math.abs(width - expectedWidths[index]!) > 1e-12,
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["width"],
        message: "candidate_value_method_interval_box_width_invalid",
      });
    }
    if (
      hasStatisticalLower !== hasStatisticalUpper ||
      (hasStatisticalLower &&
        (valueSet.statistical_lower!.length !== valueSet.coordinates.length ||
          valueSet.statistical_upper!.length !== valueSet.coordinates.length ||
          valueSet.statistical_lower!.some(
            (lower, index) => lower > valueSet.statistical_upper![index]!,
          )))
    ) {
      context.addIssue({
        code: "custom",
        path: ["statistical_lower"],
        message: "candidate_value_method_statistical_bounds_invalid",
      });
    }
    if (
      valueSet.identification_status === "point" &&
      expectedWidths.some((width) => width > 1e-9)
    ) {
      context.addIssue({
        code: "custom",
        path: ["identification_status"],
        message: "candidate_value_method_point_set_not_tight",
      });
    }
    if (
      valueSet.identification_status === "proxy" &&
      expectedWidths.every((width) => width <= 1e-9)
    ) {
      context.addIssue({
        code: "custom",
        path: ["identification_status"],
        message: "candidate_value_method_proxy_set_not_bounded",
      });
    }
  });

const calendarObservationScopeSchema = z
  .object({
    population_ref: z.string().min(1),
    geography_ref: z.string().min(1),
    jurisdiction_ref: z.string().min(1),
    period_start: z.iso.date(),
    period_end: z.iso.date(),
    time_role: z.literal("observation_time"),
    period_basis: z.literal("calendar_year"),
  })
  .strict();

const runCandidateValueMethodProjectionSchema = z
  .object({
    assignment_provenance: z.literal("consumer_asserted"),
    authority_purpose: z.literal("candidate_source_rows_only"),
    discovery_limitations: z.array(z.string()).default([]),
    failure_kind: z
      .enum(["input_refused", "environment_unavailable", "not_established"])
      .nullable()
      .optional(),
    limitation_codes: z.array(z.string()).min(1),
    measurement_scope: calendarObservationScopeSchema
      .refine((scope) => scope.period_start <= scope.period_end)
      .nullable()
      .optional(),
    measurement_unit: z.string().min(1).nullable().optional(),
    method_selection_receipt_ref: coreArtifactRefSchema.nullable().optional(),
    native_report_ref: coreArtifactRefSchema.nullable().optional(),
    point_estimate: candidateValueMethodFiniteNumberSchema
      .nullable()
      .optional(),
    production_value_eligible: z.literal(false),
    publication_authority: z.literal(false),
    reason: z.string().nullable().optional(),
    record_ref: coreArtifactRefSchema.nullable().optional(),
    run_basis_ref: coreArtifactRefSchema.nullable().optional(),
    selected_method_fqn: z.string().nullable().optional(),
    source_request_ref: coreArtifactRefSchema.nullable().optional(),
    source_time_status: z.literal("not_established"),
    statistical_interval: z
      .tuple([
        candidateValueMethodFiniteNumberSchema,
        candidateValueMethodFiniteNumberSchema,
      ])
      .nullable()
      .optional(),
    status: z.enum(["completed", "refused", "not_established"]),
    value_outer_set: candidateValueMethodOuterSetSchema.nullable().optional(),
    value_ref: coreArtifactRefSchema.nullable().optional(),
  })
  .strict()
  .superRefine((method, context) => {
    const selectedRefs = [
      ["record_ref", method.record_ref, "runtime.candidate_value_method"],
      [
        "source_request_ref",
        method.source_request_ref,
        "runtime.value_owner_source_projection_request",
      ],
      [
        "run_basis_ref",
        method.run_basis_ref,
        "runtime.value_owner_method_run_basis",
      ],
      [
        "value_ref",
        method.value_ref,
        "runtime.value_outer_set_candidate_fixture",
      ],
      [
        "native_report_ref",
        method.native_report_ref,
        "ir.causal_effect_report",
      ],
      [
        "method_selection_receipt_ref",
        method.method_selection_receipt_ref,
        "runtime.value_owner_method_selection_receipt",
      ],
    ] as const;
    for (const [field, ref, expectedKind] of selectedRefs) {
      if (ref == null) continue;
      if (
        ref.kind !== expectedKind ||
        ref.media_type !== "application/json" ||
        ref.manifest_profile_sha256 == null
      ) {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "candidate_value_method_selected_ref_invalid",
        });
      }
    }

    if (method.status === "completed") {
      for (const [field, ref] of selectedRefs) {
        if (ref == null) {
          context.addIssue({
            code: "custom",
            path: [field],
            message: "candidate_value_method_completed_binding_missing",
          });
        }
      }
      if (
        method.value_outer_set == null ||
        !method.selected_method_fqn ||
        !method.measurement_unit ||
        method.point_estimate == null ||
        method.statistical_interval == null
      ) {
        context.addIssue({
          code: "custom",
          message: "candidate_value_method_completed_binding_missing",
        });
      }
    } else if (
      method.value_outer_set != null ||
      method.point_estimate != null ||
      method.statistical_interval != null ||
      method.measurement_scope != null
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_value_method_unverified_output_present",
      });
    }

    if (method.statistical_interval != null) {
      const [lower, upper] = method.statistical_interval;
      if (lower > upper) {
        context.addIssue({
          code: "custom",
          path: ["statistical_interval"],
          message: "candidate_value_method_statistical_interval_invalid",
        });
      }
    }
  });

const runGenericCycleSimulationN5ObservationSchema = z
  .object({
    atom_ids: z.array(z.string()).default([]),
    authority_blockers: z.array(z.string()).default([]),
    authority_purpose: z.literal("cycle_input_candidate_only"),
    candidate_id: z.string().min(1),
    candidate_value_method: runCandidateValueMethodProjectionSchema
      .nullable()
      .optional(),
    child_profile_family_ref: runGenericCycleSimulationArtifactRefSchema
      .nullable()
      .optional(),
    child_profile_set_ref: runGenericCycleSimulationArtifactRefSchema
      .nullable()
      .optional(),
    context_job_ref: runGenericCycleSimulationArtifactRefSchema,
    currentness_status: z.literal("not_established"),
    cycle_index: z.number().int().nonnegative(),
    design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    n4_source_ref: runGenericCycleSimulationArtifactRefSchema,
    n5_execution_ref: runGenericCycleSimulationArtifactRefSchema
      .nullable()
      .optional(),
    n5_input_ref: runGenericCycleSimulationArtifactRefSchema,
    n5_owner_join_status: z
      .enum([
        "resolved",
        "unavailable",
        "invalid",
        "mismatch",
        "not_established",
      ])
      .nullable()
      .optional(),
    n5_owner_join_limitation_code: z.string().min(1).nullable().optional(),
    n5_request_binding_status: z.enum(["resolved", "not_established"]),
    n5_request_content_hash: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    n8_authority_blockers: z.array(z.string()).default([]),
    n8_limitation_code: z.string().min(1).nullable().optional(),
    n5_interaction_evidence: runN5InteractionEvidenceSchema
      .nullable()
      .optional(),
    n8_numeric_interaction: z
      .enum(["none", "additive", "non_additive", "unsupported"])
      .nullable()
      .optional(),
    n8_numeric_interaction_basis: z
      .enum(["finite_checked_model_point_estimate_only", "not_established"])
      .nullable()
      .optional(),
    n8_interaction_sampling_status: z
      .enum(["estimated", "standard_error_not_estimated", "not_established"])
      .nullable()
      .optional(),
    n8_lineage_status: z.enum(["resolved", "not_established"]),
    n8_status: z.enum([
      "value_ready",
      "value_conditional",
      "value_blocked",
      "value_pending_n8",
    ]),
    n8_value_ref: z.string().nullable().optional(),
    node_ref: z.string().min(1),
    profile_ref: runGenericCycleSimulationArtifactRefSchema,
    profile_selection_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    publication_authority: z.literal(false),
    selected_outcomes: z.array(z.string()).default([]),
    executed_steps: z.array(z.number().int()).default([]),
    replication_seeds: z.array(z.number().int()).default([]),
    simulation_result_ref: runGenericCycleSimulationArtifactRefSchema
      .nullable()
      .optional(),
    simulation_result_body: runGenericCycleSimulationN5ResultBodySchema
      .nullable()
      .optional(),
    simulation_result_body_status: z
      .enum(["not_applicable", "resolved", "not_established"])
      .nullable()
      .optional(),
    simulation_result_body_limitation_code: z
      .enum([
        "generic_n5_result_body_request_binding_not_established",
        "generic_n5_result_body_selected_manifest_view_not_established",
        "generic_n5_result_body_execution_not_successful",
        "generic_n5_result_body_content_refused",
      ])
      .nullable()
      .optional(),
    status: z.enum([
      "joint_simulated",
      "simulation_pending_n5",
      "simulation_blocked",
    ]),
    world_model_record_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  })
  .strict()
  .superRefine((observation, context) => {
    validateRunN5InteractionScope(
      observation.n5_interaction_evidence,
      observation,
      context,
    );
    if (
      observation.candidate_value_method != null &&
      observation.n8_status !== "value_conditional"
    ) {
      context.addIssue({
        code: "custom",
        path: ["candidate_value_method"],
        message: "run_candidate_value_method_requires_conditional_n5",
      });
    }
    const expectedNodeRef =
      "design-problem://" +
      observation.design_problem_ref.slice("sha256:".length);
    if (observation.node_ref !== expectedNodeRef) {
      context.addIssue({
        code: "custom",
        path: ["node_ref"],
        message: "generic_cycle_n5_design_problem_node_mismatch",
      });
    }

    const requiredRefs = [
      [
        "n4_source_ref",
        observation.n4_source_ref,
        "runtime.generation_source_handoff",
      ],
      [
        "context_job_ref",
        observation.context_job_ref,
        "runtime.quality.cycle_substrate_context_job",
      ],
      [
        "profile_ref",
        observation.profile_ref,
        "runtime.quality.generic_cycle_simulation_profile",
      ],
      [
        "n5_input_ref",
        observation.n5_input_ref,
        "runtime.quality.generic_cycle_simulation_n5_input",
      ],
    ] as const;
    for (const [field, ref, kind] of requiredRefs) {
      if (ref.kind !== kind || ref.media_type !== "application/json") {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "generic_cycle_n5_required_ref_kind_invalid",
        });
      }
    }
    const optionalRefs = [
      [
        "child_profile_family_ref",
        observation.child_profile_family_ref,
        "runtime.quality.generic_cycle_simulation_child_profile_family",
      ],
      [
        "child_profile_set_ref",
        observation.child_profile_set_ref,
        "runtime.quality.recursive_n4_child_profile_set",
      ],
      [
        "n5_execution_ref",
        observation.n5_execution_ref,
        "runtime.quality.generic_cycle_simulation_n5_execution",
      ],
      [
        "simulation_result_ref",
        observation.simulation_result_ref,
        "polisyos.runtime.joint_simulation_result",
      ],
    ] as const;
    for (const [field, ref, kind] of optionalRefs) {
      if (
        ref != null &&
        (ref.kind !== kind || ref.media_type !== "application/json")
      ) {
        context.addIssue({
          code: "custom",
          path: [field],
          message: "generic_cycle_n5_optional_ref_kind_invalid",
        });
      }
    }

    const resultBody = observation.simulation_result_body;
    const resultRef = observation.simulation_result_ref;
    const resultBodyStatus = observation.simulation_result_body_status;
    const resultBodyLimitation =
      observation.simulation_result_body_limitation_code;
    if (resultRef == null) {
      if (
        resultBody != null ||
        (resultBodyStatus != null && resultBodyStatus !== "not_applicable") ||
        resultBodyLimitation != null
      ) {
        context.addIssue({
          code: "custom",
          path: ["simulation_result_body_status"],
          message: "generic_n5_result_body_without_result_ref",
        });
      }
    } else if (resultBody == null) {
      if (
        resultBodyStatus !== "not_established" ||
        resultBodyLimitation == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["simulation_result_body_status"],
          message: "generic_n5_result_body_unavailable_reason_missing",
        });
      }
    } else if (
      resultBodyStatus !== "resolved" ||
      resultBodyLimitation != null ||
      observation.status !== "joint_simulated" ||
      resultBody.artifact_ref.artifact_id !== resultRef.artifact_id ||
      resultBody.artifact_ref.kind !== resultRef.kind ||
      resultBody.artifact_ref.media_type !== resultRef.media_type ||
      resultBody.artifact_ref.manifest_profile_sha256 !==
        resultRef.manifest_profile_sha256 ||
      resultBody.world_model_record_content_hash !==
        observation.world_model_record_content_hash ||
      JSON.stringify(resultBody.atom_ids) !==
        JSON.stringify(observation.atom_ids) ||
      JSON.stringify(resultBody.selected_outcomes) !==
        JSON.stringify(observation.selected_outcomes)
    ) {
      context.addIssue({
        code: "custom",
        path: ["simulation_result_body"],
        message: "generic_n5_result_body_parent_binding_invalid",
      });
    }

    if (
      (observation.child_profile_family_ref == null) !==
      (observation.child_profile_set_ref == null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["child_profile_set_ref"],
        message: "generic_cycle_n5_child_family_set_pair_invalid",
      });
    }
    if (
      observation.status === "joint_simulated" &&
      observation.simulation_result_ref == null
    ) {
      context.addIssue({
        code: "custom",
        path: ["simulation_result_ref"],
        message: "generic_cycle_n5_success_result_missing",
      });
    }
    if (
      observation.status === "joint_simulated" &&
      observation.n5_execution_ref == null &&
      !["unavailable", "not_established"].includes(
        observation.n5_owner_join_status ?? "",
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["n5_execution_ref"],
        message: "generic_cycle_n5_success_owner_missing_without_limitation",
      });
    }
    const ownerStatus = observation.n5_owner_join_status;
    if (ownerStatus === "resolved") {
      if (
        observation.n5_owner_join_limitation_code != null ||
        observation.n5_request_binding_status !== "resolved" ||
        observation.n5_execution_ref == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["n5_owner_join_status"],
          message: "generic_cycle_n5_owner_join_resolved_invalid",
        });
      }
    } else if (ownerStatus != null) {
      if (
        observation.n5_owner_join_limitation_code == null ||
        ((ownerStatus === "invalid" || ownerStatus === "mismatch") &&
          (observation.status !== "simulation_blocked" ||
            observation.n8_status !== "value_blocked"))
      ) {
        context.addIssue({
          code: "custom",
          path: ["n5_owner_join_status"],
          message: "generic_cycle_n5_owner_join_refusal_invalid",
        });
      }
    } else if (observation.n5_owner_join_limitation_code != null) {
      context.addIssue({
        code: "custom",
        path: ["n5_owner_join_status"],
        message: "generic_cycle_n5_owner_join_status_missing",
      });
    }
    if (
      (observation.n5_request_binding_status === "resolved") !==
      (observation.n5_request_content_hash != null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["n5_request_content_hash"],
        message: "generic_cycle_n5_request_binding_shape_invalid",
      });
    }
    if (
      observation.n8_lineage_status === "resolved" &&
      observation.n5_request_binding_status !== "resolved"
    ) {
      context.addIssue({
        code: "custom",
        path: ["n8_lineage_status"],
        message: "generic_cycle_n8_request_binding_not_established",
      });
    }
    if (observation.n8_status === "value_conditional") {
      if (
        observation.n5_interaction_evidence == null ||
        observation.n8_numeric_interaction == null ||
        observation.n8_numeric_interaction_basis == null ||
        observation.n8_interaction_sampling_status == null ||
        observation.n8_numeric_interaction !==
          observation.n5_interaction_evidence.numeric_interaction ||
        observation.n8_numeric_interaction_basis !==
          observation.n5_interaction_evidence.numeric_interaction_basis ||
        observation.n8_interaction_sampling_status !==
          observation.n5_interaction_evidence.interaction_sampling_status
      ) {
        context.addIssue({
          code: "custom",
          path: ["n5_interaction_evidence"],
          message:
            "generic_cycle_n8_interaction_qualification_missing_or_mismatched",
        });
      }
      if (
        observation.n8_numeric_interaction === "unsupported" &&
        !observation.n8_authority_blockers.includes(
          "interaction_numeric_classification_unsupported",
        )
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_authority_blockers"],
          message: "generic_cycle_n8_unsupported_interaction_not_limited",
        });
      }
      if (
        observation.n8_interaction_sampling_status != null &&
        observation.n8_interaction_sampling_status !== "estimated" &&
        ![
          "interaction_sampling_not_established",
          "standard_error_not_estimated",
          "legacy_interaction_not_established",
        ].some((code) => observation.n8_authority_blockers.includes(code))
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_authority_blockers"],
          message: "generic_cycle_n8_unestimated_interaction_not_limited",
        });
      }
      if (observation.n8_lineage_status === "resolved") {
        if (
          observation.simulation_result_ref == null ||
          observation.n8_value_ref !==
            observation.simulation_result_ref.artifact_id ||
          observation.n8_limitation_code != null
        ) {
          context.addIssue({
            code: "custom",
            path: ["n8_value_ref"],
            message: "generic_cycle_n8_conditional_binding_invalid",
          });
        }
      } else if (
        observation.n8_limitation_code == null ||
        observation.n8_value_ref != null
      ) {
        context.addIssue({
          code: "custom",
          path: ["n8_limitation_code"],
          message: "generic_cycle_n8_conditional_limitation_missing",
        });
      }
    } else if (observation.n8_lineage_status === "resolved") {
      context.addIssue({
        code: "custom",
        path: ["n8_lineage_status"],
        message: "generic_cycle_n8_nonconditional_resolved_invalid",
      });
    }
    if (
      (observation.n8_lineage_status === "not_established") !==
      (observation.n8_limitation_code != null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["n8_limitation_code"],
        message: "generic_cycle_n8_limitation_shape_invalid",
      });
    }
  });

const runN6CycleSearchTerminalKindSchema = z.enum([
  "a_spec_gap",
  "tool_failure",
  "composition_invalid",
  "recursive_blocked",
  "search_ceiling_repair_required",
  "human_decision_required",
  "acquisition_required",
  "budget_exhausted",
  "frontier_stable",
  "grounded_admissible",
  "grounded_partial_admissible",
  "grounded_abstention",
]);

const n6TerminalStopProjections = {
  a_spec_gap: "not_stop",
  tool_failure: "not_stop",
  composition_invalid: "not_stop",
  recursive_blocked: "not_stop",
  search_ceiling_repair_required: "stop",
  human_decision_required: "not_stop",
  acquisition_required: "not_stop",
  budget_exhausted: "stop",
  frontier_stable: "stop",
  grounded_admissible: "stop",
  grounded_partial_admissible: "stop",
  grounded_abstention: "abstain",
} as const satisfies Record<
  z.infer<typeof runN6CycleSearchTerminalKindSchema>,
  "stop" | "abstain" | "not_stop"
>;

const runGenericCycleSimulationN6CycleHistoryEntrySchema = z
  .object({
    cycle_index: z.number().int().nonnegative(),
    design_problem_basis_ref: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable(),
    design_problem_ref: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    generation_cycle_run_terminal_status: z.enum(["completed", "blocked"]),
    grounding_current_valid: z.boolean(),
    grounding_status: z.enum([
      "current_valid",
      "grounded_shadow",
      "grounding_gap",
      "grounding_failed",
      "grounding_unavailable",
    ]),
    node_ref: z.string().min(1),
    refinement_decision: z.enum([
      "refine",
      "acquire",
      "reframe",
      "decompose",
      "human_decision",
      "abstain",
      "block_candidate",
      "stop",
    ]),
    search_iteration_status: z.enum([
      "blocked",
      "blocked_no_retry",
      "governance_required",
      "acquisition_required",
      "abstained",
      "stopped",
      "refined_shadow",
    ]),
    selected_candidate_content_hash: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    selected_candidate_ref: z.string().min(1),
    terminal_kind: runN6CycleSearchTerminalKindSchema,
    value_authority_blockers: z.array(z.string()),
    value_decision_grade: z
      .enum(["blocked", "low", "medium", "high"])
      .nullable(),
    value_ref: z.string().nullable(),
    value_status: z.enum([
      "value_pending_n8",
      "value_ready",
      "value_conditional",
      "value_blocked",
    ]),
    voi_next_action: z.enum(["advance", "stop", "escalate", "blocked"]),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.voi_next_action === "stop") {
      const decision = n6TerminalStopProjections[row.terminal_kind];
      if (
        decision === "not_stop" ||
        row.refinement_decision !== decision ||
        row.search_iteration_status !==
          (decision === "abstain" ? "abstained" : "stopped")
      ) {
        context.addIssue({
          code: "custom",
          message: "run_generic_n6_stop_projection_mismatch",
        });
      }
    } else if (
      row.refinement_decision === "stop" ||
      row.refinement_decision === "abstain" ||
      row.search_iteration_status === "stopped" ||
      row.search_iteration_status === "abstained"
    ) {
      context.addIssue({
        code: "custom",
        message: "run_generic_n6_stop_action_mismatch",
      });
    }
  });

const runGenericCycleSimulationProjectionFields = {
  ...runCandidateEvaluationAttemptFields,
  artifact_status: z.enum(["resolved", "not_established"]),
  authority_purpose: z
    .literal("cycle_input_candidate_only")
    .default("cycle_input_candidate_only"),
  child_profile_bindings: z
    .array(runGenericCycleSimulationChildProfileBindingSchema)
    .default([]),
  child_profile_family_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  child_profile_limitation_code: z.string().min(1).nullable().optional(),
  child_profile_set_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  child_profile_status: z.enum([
    "not_attempted",
    "resolved",
    "not_established",
  ]),
  credal_source_attempt_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  credal_source_limitation_code: z
    .enum([
      "candidate_source_authority_not_established",
      "candidate_source_attempt_replay_not_established",
    ])
    .nullable()
    .optional(),
  credal_source_status: z.literal("not_established").nullable().optional(),
  currentness_status: z.literal("not_established").default("not_established"),
  limitation_code: z.string().min(1).nullable().optional(),
  n4_source_limitation_code: z.string().min(1).nullable().optional(),
  n4_source_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  n4_source_status: z
    .enum(["resolved", "not_established"])
    .nullable()
    .optional(),
  n5_limitation_code: z.string().min(1).nullable().optional(),
  n5_observations: z
    .array(runGenericCycleSimulationN5ObservationSchema)
    .default([]),
  joint_parent_observations: z
    .array(runCandidateSimulationN5ObservationSchema)
    .optional(),
  joint_parent_status: z
    .enum(["resolved", "not_established"])
    .nullable()
    .optional(),
  joint_parent_limitation_code: z.string().min(1).nullable().optional(),
  n6_cycle_history: z
    .array(runGenericCycleSimulationN6CycleHistoryEntrySchema)
    .optional(),
  n6_cycle_history_limitation_code: z
    .literal("n6_cycle_history_not_emitted")
    .nullable()
    .optional(),
  n6_cycle_history_status: z
    .enum(["resolved", "not_established"])
    .nullable()
    .optional(),
  acquisition_history: z
    .array(
      z.union([
        runCandidateSimulationAcquisitionHistoryEntryV5Schema,
        runCandidateSimulationAcquisitionHistoryEntryV4Schema,
        runCandidateSimulationAcquisitionHistoryEntryV3Schema,
        runCandidateSimulationAcquisitionHistoryEntrySchema,
        runNativeGenericAcquisitionHistoryEntryV1Schema,
        runNativeGenericBlockedAcquisitionHistoryEntryV1Schema,
      ]),
    )
    .nullable()
    .optional(),
  acquisition_history_limitation_code: z.string().min(1).nullable().optional(),
  parent_context_job_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  parent_profile_id: z.string().min(1).nullable().optional(),
  parent_profile_ref: runGenericCycleSimulationArtifactRefSchema
    .nullable()
    .optional(),
  publication_authority: z.literal(false).default(false),
  recursive_cycle_checkpoint: runGenericCycleSimulationCheckpointSchema
    .nullable()
    .optional(),
  run_id: z.string().min(1),
  source_content_hash: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  source_ref: runGenericCycleSimulationArtifactRefSchema.nullable().optional(),
};

export const runGenericCycleSimulationProjectionSchema = z
  .discriminatedUnion("schema_version", [
    z
      .object({
        ...runGenericCycleSimulationProjectionFields,
        schema_version: z.literal(
          "policyos.runtime.run_generic_cycle_simulation_projection.v1",
        ),
      })
      .strict(),
    z
      .object({
        ...runGenericCycleSimulationProjectionFields,
        credal_source_limitation_code: z
          .enum([
            "candidate_source_authority_not_established",
            "candidate_source_attempt_replay_not_established",
          ])
          .nullable()
          .optional(),
        credal_source_status: z
          .literal("not_established")
          .nullable()
          .optional(),
        schema_version: z.literal(
          "policyos.runtime.run_generic_cycle_simulation_projection.v2",
        ),
      })
      .strict(),
    z
      .object({
        ...runGenericCycleSimulationProjectionFields,
        n6_cycle_history: z
          .array(runGenericCycleSimulationN6CycleHistoryEntrySchema)
          .optional(),
        n6_cycle_history_limitation_code: z
          .literal("n6_cycle_history_not_emitted")
          .nullable()
          .optional(),
        n6_cycle_history_status: z
          .enum(["resolved", "not_established"])
          .nullable()
          .optional(),
        schema_version: z.literal(
          "policyos.runtime.run_generic_cycle_simulation_projection.v3",
        ),
      })
      .strict(),
    z
      .object({
        ...runGenericCycleSimulationProjectionFields,
        credal_source_limitation_code: z
          .enum([
            "candidate_source_authority_not_established",
            "candidate_source_attempt_replay_not_established",
          ])
          .nullable()
          .optional(),
        credal_source_status: z
          .literal("not_established")
          .nullable()
          .optional(),
        n6_cycle_history: z
          .array(runGenericCycleSimulationN6CycleHistoryEntrySchema)
          .optional(),
        n6_cycle_history_limitation_code: z
          .literal("n6_cycle_history_not_emitted")
          .nullable()
          .optional(),
        n6_cycle_history_status: z
          .enum(["resolved", "not_established"])
          .nullable()
          .optional(),
        schema_version: z.literal(
          "policyos.runtime.run_generic_cycle_simulation_projection.v4",
        ),
      })
      .strict(),
    z
      .object({
        ...runGenericCycleSimulationProjectionFields,
        schema_version: z.literal(
          "policyos.runtime.run_generic_cycle_simulation_projection.v5",
        ),
      })
      .strict(),
  ])
  .superRefine((projection, context) => {
    if (
      projection.acquisition_history != null &&
      projection.artifact_status !== "resolved"
    ) {
      context.addIssue({
        code: "custom",
        path: ["acquisition_history"],
        message: "generic_projection_acquisition_history_source_not_resolved",
      });
    }
    if (
      projection.artifact_status !== "resolved" &&
      (projection.candidate_evaluation_attempts?.length ?? 0) > 0
    ) {
      context.addIssue({
        code: "custom",
        message: "candidate_attempt_source_not_resolved",
      });
    }
    const version = projection.schema_version;
    const hasJointParentExtension = projection.joint_parent_status != null;
    const hasOwnerJoinExtension = projection.n5_observations.some(
      (row) => row.n5_owner_join_status != null,
    );
    const hasV5Extension = hasJointParentExtension || hasOwnerJoinExtension;
    const isV5 =
      version === "policyos.runtime.run_generic_cycle_simulation_projection.v5";
    if (hasV5Extension !== isV5) {
      context.addIssue({
        code: "custom",
        path: ["schema_version"],
        message: "generic_projection_v5_schema_invalid",
      });
    }
    const parentRows = projection.joint_parent_observations ?? [];
    if (projection.joint_parent_status === "resolved") {
      const parent = parentRows[0];
      if (
        parentRows.length !== 1 ||
        projection.joint_parent_limitation_code != null ||
        parent == null ||
        parent.status !== "joint_simulated" ||
        parent.simulation_result_ref == null ||
        parent.simulation_ref == null ||
        parent.n5_interaction_evidence == null ||
        parent.n8_candidate_joint_selection_status !== "resolved" ||
        !["value_pending_n8", "value_conditional"].includes(
          parent.n8_status ?? "",
        ) ||
        parent.n8_joint_scope_status !== "not_established"
      ) {
        context.addIssue({
          code: "custom",
          path: ["joint_parent_status"],
          message: "generic_projection_parent_binding_invalid",
        });
      }
    } else if (projection.joint_parent_status === "not_established") {
      if (
        parentRows.length > 0 ||
        projection.joint_parent_limitation_code == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["joint_parent_limitation_code"],
          message: "generic_projection_parent_limitation_missing",
        });
      }
    } else if (
      parentRows.length > 0 ||
      projection.joint_parent_limitation_code != null
    ) {
      context.addIssue({
        code: "custom",
        path: ["joint_parent_status"],
        message: "generic_projection_parent_status_missing",
      });
    }
    const hasCredalAttemptProjection =
      projection.credal_source_attempt_ref != null ||
      projection.credal_source_status != null ||
      projection.credal_source_limitation_code != null;
    const credalAttemptExpected =
      version ===
        "policyos.runtime.run_generic_cycle_simulation_projection.v2" ||
      version === "policyos.runtime.run_generic_cycle_simulation_projection.v4";

    if (hasCredalAttemptProjection !== credalAttemptExpected) {
      context.addIssue({
        code: "custom",
        path: ["credal_source_attempt_ref"],
        message: "generic_projection_credal_version_binding_invalid",
      });
    }
    if (
      credalAttemptExpected &&
      (projection.credal_source_status !== "not_established" ||
        projection.credal_source_limitation_code == null ||
        projection.child_profile_status !== "not_established" ||
        projection.n5_observations.length > 0 ||
        (projection.credal_source_attempt_ref != null &&
          (projection.credal_source_attempt_ref.kind !==
            "runtime.quality.candidate_credal_source_attempt" ||
            projection.credal_source_attempt_ref.media_type !==
              "application/json")))
    ) {
      context.addIssue({
        code: "custom",
        path: ["credal_source_attempt_ref"],
        message: "generic_projection_credal_source_attempt_invalid",
      });
    }

    const hasN6CycleHistoryExtension =
      projection.n6_cycle_history_status != null ||
      projection.n6_cycle_history_limitation_code != null ||
      (projection.n6_cycle_history?.length ?? 0) > 0;
    const n6CycleHistoryExpected =
      version ===
        "policyos.runtime.run_generic_cycle_simulation_projection.v3" ||
      version ===
        "policyos.runtime.run_generic_cycle_simulation_projection.v4" ||
      (isV5 && hasN6CycleHistoryExtension);
    if (hasN6CycleHistoryExtension !== n6CycleHistoryExpected) {
      context.addIssue({
        code: "custom",
        path: ["n6_cycle_history_status"],
        message: "generic_projection_n6_version_binding_invalid",
      });
    }
    if (n6CycleHistoryExpected) {
      const history = projection.n6_cycle_history ?? [];
      if (
        projection.n6_cycle_history_status == null ||
        (projection.n6_cycle_history_status === "resolved" &&
          (history.length === 0 ||
            projection.n6_cycle_history_limitation_code != null)) ||
        (projection.n6_cycle_history_status === "not_established" &&
          (history.length > 0 ||
            projection.n6_cycle_history_limitation_code !==
              "n6_cycle_history_not_emitted"))
      ) {
        context.addIssue({
          code: "custom",
          path: ["n6_cycle_history_status"],
          message: "generic_projection_n6_history_status_invalid",
        });
      }
      const historyKeys = history.map((row) =>
        JSON.stringify([row.node_ref, row.cycle_index]),
      );
      if (new Set(historyKeys).size !== historyKeys.length) {
        context.addIssue({
          code: "custom",
          path: ["n6_cycle_history"],
          message: "generic_projection_n6_history_duplicate_cycle",
        });
      }
    }

    if (projection.artifact_status === "resolved") {
      if (
        projection.source_ref == null ||
        projection.source_content_hash == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["source_ref"],
          message: "generic_projection_compiled_source_missing",
        });
      }
      if (
        projection.n4_source_status === "resolved" &&
        (projection.n4_source_ref == null ||
          projection.n4_source_limitation_code != null ||
          projection.parent_context_job_ref == null ||
          projection.parent_profile_ref == null ||
          projection.parent_profile_id == null)
      ) {
        context.addIssue({
          code: "custom",
          path: ["n4_source_ref"],
          message: "generic_projection_n4_binding_missing",
        });
      }
      if (
        projection.child_profile_status === "resolved" &&
        (projection.child_profile_family_ref == null ||
          projection.child_profile_set_ref == null ||
          projection.child_profile_limitation_code != null ||
          projection.child_profile_bindings.length === 0 ||
          projection.child_profile_bindings.some(
            (row) => row.historical_binding_status !== "resolved",
          ))
      ) {
        context.addIssue({
          code: "custom",
          path: ["child_profile_bindings"],
          message: "generic_projection_child_binding_missing",
        });
      }
      if (
        projection.child_profile_status === "not_established" &&
        projection.child_profile_limitation_code == null
      ) {
        context.addIssue({
          code: "custom",
          path: ["child_profile_limitation_code"],
          message: "generic_projection_child_limitation_missing",
        });
      }
      return;
    }

    if (
      projection.source_content_hash != null ||
      projection.n4_source_status != null ||
      projection.child_profile_bindings.length > 0 ||
      projection.n5_observations.length > 0 ||
      hasJointParentExtension ||
      parentRows.length > 0 ||
      projection.joint_parent_limitation_code != null ||
      hasN6CycleHistoryExtension ||
      projection.limitation_code == null
    ) {
      context.addIssue({
        code: "custom",
        path: ["artifact_status"],
        message: "generic_projection_refusal_shape_invalid",
      });
    }
  });

const runSummarySchema = z
  .object({
    run_id: z.string(),
    source_kind: z.literal("core_run"),
    status: z.string(),
    run_terminality: runTerminalitySchema,
    cell_id: z.string().nullable().optional(),
    control_job_id: z.string().nullable().optional(),
    decision_review_required: z.boolean().default(false),
    decision_superseded_by_ref: coreArtifactRefSchema.nullable().optional(),
    decision_validity_checked_at: z.string().nullable().optional(),
    decision_validity_status: decisionValidityStatusSchema
      .nullable()
      .optional(),
    execution_profile: z.string().nullable().optional(),
    started_at: z.string().nullable().optional(),
    finished_at: z.string().nullable().optional(),
    duration_ms: z.number().nullable().optional(),
    tenant_id: z.string().nullable().optional(),
    has_trace: z.boolean().default(false),
    root_artifact_count: z.number().default(0),
    has_workflow_report: z.boolean().default(false),
    warnings: z.array(z.string()).optional(),
  })
  .strict();

const runConditionalTransportCandidateProjectionSchema = z
  .object({
    candidate_scope: z.literal("candidate_only"),
    candidate_disposition: z.enum([
      "not_run",
      "completed",
      "partial",
      "unsupported",
      "error",
    ]),
    requested_profile_id: z.string().min(1).max(160),
    requested_profile_revision: z.string().min(1).max(80),
    selection_identity: z.string().min(1).max(240),
    reason_code: z
      .string()
      .regex(/^[a-z][a-z0-9_]{1,95}$/)
      .nullable(),
    proposal_count: z.number().int().min(0),
    member_evaluation_count: z.number().int().min(0),
    completed_valid_member_count: z.number().int().min(0),
    identified_member_fraction: z.number().min(0).max(1).nullable(),
    identified_member_fraction_basis: z.literal(
      "selected_completed_valid_members",
    ),
    source_currentness: z.literal("unknown"),
    interpretation_limit: z.literal(
      "selected_family_member_outcomes_do_not_establish_whole_pag_class_probability_calibration_legal_applicability_or_protected_eligibility",
    ),
  })
  .strict()
  .superRefine((projection, context) => {
    if (
      projection.completed_valid_member_count >
      projection.member_evaluation_count
    ) {
      context.addIssue({
        code: "custom",
        path: ["completed_valid_member_count"],
        message:
          "conditional_transport_completed_member_count_exceeds_evaluations",
      });
    }
    const hasCompletedValidMembers =
      projection.completed_valid_member_count > 0;
    if (
      hasCompletedValidMembers !==
      (projection.identified_member_fraction !== null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["identified_member_fraction"],
        message: "conditional_transport_fraction_denominator_mismatch",
      });
    }
  }) satisfies z.ZodType<
  components["schemas"]["RunConditionalTransportCandidateProjection"]
>;

export type RunConditionalTransportCandidateProjectionView = z.output<
  typeof runConditionalTransportCandidateProjectionSchema
>;

/** Return one valid candidate projection, or null for absence and invalid input. */
export function parseRunConditionalTransportCandidateProjection(
  value: unknown,
): RunConditionalTransportCandidateProjectionView | null {
  if (value == null) {
    return null;
  }
  const parsed =
    runConditionalTransportCandidateProjectionSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

const directMethodRunProjectionSchema = z.custom<
  components["schemas"]["DirectMethodExecutionRunProjection"]
>((value) => {
  const result = parseRunExecutionHteProjection(value);
  return result.kind !== "invalid" && result.kind !== "absent";
});

const methodExecutionDiagnosticArtifactRefSchema = <Kind extends string>(
  kind: Kind,
) =>
  coreArtifactRefSchema
    .extend({
      kind: z.literal(kind),
      media_type: z.literal("application/json"),
      manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    })
    .strict();

const methodExecutionProducerEmissionDiagnosticSchema = z
  .object({
    emission_index: z.number().int().min(0),
    execute_result_status: z.enum(["ok", "failed", "not_established"]),
    output_ref_status: z.enum(["complete", "partial", "none"]),
    simulation_result_ref: methodExecutionDiagnosticArtifactRefSchema(
      "foundry.simulation_result",
    )
      .nullable()
      .optional(),
    method_execution_bundle_refs: z
      .array(
        methodExecutionDiagnosticArtifactRefSchema(
          "foundry.method_execution_bundle",
        ),
      )
      .max(8)
      .default([]),
    method_metric_binding_set_refs: z
      .array(
        methodExecutionDiagnosticArtifactRefSchema(
          "foundry.method_metric_binding_set",
        ),
      )
      .max(8)
      .default([]),
  })
  .strict()
  .superRefine((emission, context) => {
    const outputRefCount =
      Number(
        emission.simulation_result_ref !== undefined &&
          emission.simulation_result_ref !== null,
      ) +
      emission.method_execution_bundle_refs.length +
      emission.method_metric_binding_set_refs.length;
    const complete =
      emission.simulation_result_ref !== undefined &&
      emission.simulation_result_ref !== null &&
      emission.method_execution_bundle_refs.length === 1 &&
      emission.method_metric_binding_set_refs.length === 1;

    if (
      (emission.output_ref_status === "complete" && !complete) ||
      (emission.output_ref_status === "partial" && outputRefCount === 0) ||
      (emission.output_ref_status === "none" && outputRefCount !== 0)
    ) {
      context.addIssue({
        code: "custom",
        message: "method_execution_producer_diagnostic_status_mismatch",
      });
    }
  });

const methodExecutionProducerDiagnosticSchema = z
  .object({
    job_id: z.string().min(1).max(128),
    run_id: z.string().min(1).max(128),
    attempt: z.number().int().min(1),
    authority_status: z.literal("candidate_only").default("candidate_only"),
    emissions: z
      .array(methodExecutionProducerEmissionDiagnosticSchema)
      .max(16)
      .default([]),
    inventory_truncated: z.boolean().default(false),
    limitations: z
      .array(
        z.enum([
          "producer_diagnostic_only",
          "workflow_authority_not_established",
          "scientific_validity_not_established",
        ]),
      )
      .default([
        "producer_diagnostic_only",
        "workflow_authority_not_established",
        "scientific_validity_not_established",
      ]),
  })
  .strict()
  .superRefine((diagnostic, context) => {
    if (
      diagnostic.emissions.some(
        (emission, index) => emission.emission_index !== index,
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "method_execution_producer_diagnostic_order_invalid",
      });
    }
  });

export type MethodExecutionProducerDiagnosticView = z.output<
  typeof methodExecutionProducerDiagnosticSchema
>;

const selectedInputScopeRefSchema = coreArtifactRefSchema.extend({
  media_type: z.literal("application/json"),
  manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
});

const runRetainedFabricInputScopeSchema = z.strictObject({
  projection_ref: selectedInputScopeRefSchema.extend({
    kind: z.literal("scientist.retained_fabric_input_scope"),
  }),
  projection: z.strictObject({
    schema_version: z.literal("1.0"),
    run_id: z.string().min(1),
    simulation_result_ref: selectedInputScopeRefSchema.extend({
      kind: z.literal("foundry.simulation_result"),
    }),
    input_bindings_ref: selectedInputScopeRefSchema.extend({
      kind: z.literal("foundry.input_bindings"),
    }),
    resolved_binding_manifest_ref: selectedInputScopeRefSchema.extend({
      kind: z.literal("foundry.resolved_input_binding_manifest"),
    }),
    observations: z
      .array(
        z.strictObject({
          binding_id: z.string().min(1),
          scope: calendarObservationScopeSchema.refine(
            (scope) => scope.period_start <= scope.period_end,
          ),
          unit_id: z.string().min(1),
        }),
      )
      .min(1)
      .max(32),
    authority_purpose: z.literal("candidate_input_scope_review"),
    authoritative_for: z.tuple([]),
    may_not_use_for: z.tuple([
      z.literal("evidence_admission"),
      z.literal("source_currentness"),
      z.literal("publication"),
    ]),
    predicate_provenance: z.literal("recomputed"),
    source_currentness_status: z.literal("not_established"),
  }),
});

const runDetailsSchemaInner = z
  .object({
    run_id: z.string(),
    source_kind: z.literal("core_run"),
    status: z.string(),
    started_at: z.string().nullable().optional(),
    finished_at: z.string().nullable().optional(),
    duration_ms: z.number().nullable().optional(),
    tenant_id: z.string().nullable().optional(),
    cell_id: z.string().nullable().optional(),
    control_job_id: z.string().nullable().optional(),
    decision_review_required: z.boolean().default(false),
    decision_superseded_by_ref: coreArtifactRefSchema.nullable().optional(),
    decision_validity_checked_at: z.string().nullable().optional(),
    decision_validity_status: decisionValidityStatusSchema
      .nullable()
      .optional(),
    execution_profile: z.string().nullable().optional(),
    has_trace: z.boolean().default(false),
    has_workflow_report: z.boolean().default(false),
    capability_manifest_ref: coreArtifactRefSchema.nullable().optional(),
    manifest_ref: coreArtifactRefSchema.nullable().optional(),
    operator_diagnostic: operatorDiagnosticSchema.nullable().optional(),
    policy_design_case_projection: policyDesignCaseProjectionSchema
      .nullable()
      .optional(),
    candidate_simulation: z
      .union([
        runCandidateSimulationProjectionSchema,
        runFailedCandidateSimulationProjectionSchema,
      ])
      .nullable()
      .optional(),
    generic_cycle_simulation: runGenericCycleSimulationProjectionSchema
      .nullable()
      .optional(),
    // This persisted diagnostic is candidate-only; it does not establish
    // workflow authority, scientific validity, or publication authority.
    method_execution_producer_diagnostic:
      methodExecutionProducerDiagnosticSchema.nullable().optional(),
    // Runtime's current GET adds a bounded candidate-only direct-method
    // projection; its selected HTE summary is validated by the consuming view.
    method_execution_selection: directMethodRunProjectionSchema
      .nullable()
      .optional(),
    // Exact model-input action job IDs are discovery selectors only; each
    // result is fetched and independently authorized by the run/job endpoint.
    model_input_use_actions: runModelInputUseActionsSchema.optional(),
    // Historical initial observations remain candidate-only selectors; their
    // provenance and bounded inventory scope are validated before projection.
    model_input_initial_observations: runModelInputInitialObservationsSchema
      .nullable()
      .optional(),
    retained_fabric_input_scope: runRetainedFabricInputScopeSchema
      .nullable()
      .optional(),
    // This conditional family diagnostic remains candidate-only and cannot
    // establish transport authority, source currentness, or legal eligibility.
    conditional_transport_candidate:
      runConditionalTransportCandidateProjectionSchema.nullable().optional(),
    trace_ref: coreArtifactRefSchema.nullable().optional(),
    workflow_report_ref: coreArtifactRefSchema.nullable().optional(),
    root_artifacts: z.array(coreArtifactRefSchema).optional(),
    root_input_artifacts: z.array(coreArtifactRefSchema).optional(),
    warnings: z.array(z.string()).optional(),
  })
  .strict()
  .refine((run) => {
    const retained = run.retained_fabric_input_scope;
    if (!retained) return true;
    const { projection, projection_ref } = retained;
    const observations = projection.observations;
    const roots = run.root_artifacts ?? [];
    return (
      projection.run_id === run.run_id &&
      roots.filter((ref) => sameCoreArtifactRefView(ref, projection_ref))
        .length === 1 &&
      roots.filter((ref) =>
        sameCoreArtifactRefView(ref, projection.simulation_result_ref),
      ).length === 1 &&
      new Set(observations.map((row) => row.binding_id)).size ===
        observations.length
    );
  }, "retained_fabric_input_scope_binding_invalid");

export type RunDetailsView = z.output<typeof runDetailsSchemaInner>;

const runTimelineEventSchema = z.object({
  index: z.number(),
  timestamp: z.string(),
  phase: z.string(),
  event: z.string(),
  span_id: z.string().nullable().optional(),
  parent_span_id: z.string().nullable().optional(),
  input_artifact_ids: z.array(z.string()).optional(),
  output_artifact_ids: z.array(z.string()).optional(),
  input_artifact_refs: z.array(artifactRefSchema).optional(),
  output_artifact_refs: z.array(artifactRefSchema).optional(),
  metrics: z.record(z.string(), z.number()).optional(),
  warning_count: z.number().optional(),
  error_count: z.number().optional(),
});

const runTimelineSummarySchema = z.object({
  run_id: z.string(),
  total_events: z.number(),
  duration_ms: z.number().nullable().optional(),
  node_status_counts: z.record(z.string(), z.number()).optional(),
  phase_counts: z.record(z.string(), z.number()).optional(),
  cache_hits: z.number().optional(),
  cache_stores: z.number().optional(),
  cache_bypasses: z.number().optional(),
});

const runTimelineViewSchema = z.object({
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  summary: runTimelineSummarySchema,
  events: z.array(runTimelineEventSchema).optional(),
  notes: z.array(z.string()).optional(),
});

const runNodeRecordSchema = z.object({
  alias: z.string(),
  node_id: z.string().nullable().optional(),
  status: z.enum(["ok", "skip", "fail", "unknown"]),
  duration_ms: z.number(),
  observed_duration_ms: z.number().int().nonnegative().nullable().optional(),
  error_code: z.string().nullable().optional(),
  error_message: z.string().nullable().optional(),
  error_details: z.record(z.string(), z.unknown()).optional(),
  skip_reason: z.string().nullable().optional(),
  artifact_ids: z.array(z.string()).optional(),
  input_artifact_ids: z.array(z.string()).optional(),
  output_artifact_ids: z.array(z.string()).optional(),
  input_artifact_refs: z.array(artifactRefSchema).optional(),
  output_artifact_refs: z.array(artifactRefSchema).optional(),
});

const runErrorViewSchema = z.object({
  source: z.enum(["manifest", "workflow_report", "trace", "runtime"]),
  code: z.string(),
  message: z.string(),
  node_alias: z.string().nullable().optional(),
  timestamp: z.string().nullable().optional(),
  details: z.record(z.string(), z.unknown()).optional(),
});

const governanceIssueSchema = z.record(z.string(), z.unknown()).and(
  z.object({
    code: z.string().optional(),
    severity: z.string().optional(),
    message: z.string().optional(),
    pass_id: z.string().optional(),
  }),
);

const governanceDebugViewSchema = z.object({
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  verdict: z.string().nullable().optional(),
  issues: z.array(governanceIssueSchema).optional(),
  issue_summary: z.record(z.string(), z.number()).nullable().optional(),
  notes: z.array(z.string()).optional(),
  report_ref: artifactRefSchema.nullable().optional(),
  report_kind: z.string().nullable().optional(),
  report_schema_version: z.string().nullable().optional(),
  links: z
    .record(z.string(), artifactRefSchema.nullable())
    .nullable()
    .optional(),
  legal_executed: z.boolean().nullable().optional(),
  transport_summary: z.record(z.string(), z.unknown()).nullable().optional(),
  validation_trace: z.record(z.string(), z.unknown()).nullable().optional(),
  contract_warnings: z.array(z.string()).optional(),
  decision_validity: z.record(z.string(), z.unknown()).nullable().optional(),
  normative_summary: z.record(z.string(), z.unknown()).nullable().optional(),
  normative_arbitration_result_ref: artifactRefSchema.nullable().optional(),
  fallback_from_decision_packet: z.boolean().optional(),
});

const nodeDebugViewSchema = z.object({
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  alias: z.string(),
  record: runNodeRecordSchema,
  timeline_events: z.array(runTimelineEventSchema).optional(),
  cache_hits: z.number().optional(),
  cache_stores: z.number().optional(),
  cache_bypasses: z.number().optional(),
  notes: z.array(z.string()).optional(),
});

const agentPipelineCostEventSchema = z
  .object({
    event_id: z.string().min(1),
    origin_event_id: z.string().min(1).nullable().default(null),
    cost_origin: z.enum(["reported", "estimated", "reuse", "unknown"]),
    control_job_attempt: z.number().int().min(1).nullable().default(null),
    pre_admission_attempt_id: z
      .string()
      .regex(/^[a-f0-9]{32}$/)
      .nullable()
      .default(null),
    amount: z.string().nullable().default(null),
    cost_usd: z.number().nullable().default(null),
    settlement_status: z.enum(["pending", "committed", "unknown", "unmanaged"]),
    durability: z.enum(["ledger", "memory", "none"]).nullable().default(null),
    receipts: z.array(z.string()).default(() => []),
    payload_digest: z.string().min(1).nullable().default(null),
    model: z.string().nullable().default(null),
    provider: z.string().nullable().default(null),
  })
  .strict()
  .refine(
    (event) =>
      !(
        event.control_job_attempt != null &&
        event.pre_admission_attempt_id != null
      ),
    { message: "producer_attempt_attribution_is_ambiguous" },
  )
  .refine(
    (event) =>
      (event.control_job_attempt == null &&
        event.pre_admission_attempt_id == null) ||
      event.durability === "ledger",
    { message: "producer_attempt_attribution_requires_durable_ledger" },
  );

const agentPipelineUnattributedCostScalarSchema = z
  .object({
    source_kind: z.enum([
      "step_summary",
      "attempt_summary",
      "pipeline_summary",
      "performance_summary_llm",
      "performance_summary_variant_row",
    ]),
    source_field: z.enum([
      "cost_usd",
      "reported_cost_usd",
      "estimated_cost_usd",
    ]),
    claimed_value_usd: z.number().nonnegative(),
    scope: z.literal("not_established").default("not_established"),
    attempt: z.number().int().min(1).nullable().default(null),
    agent: z.string().nullable().default(null),
    model: z.string().nullable().default(null),
    model_variant_id: z.string().nullable().default(null),
    source_index: z.number().int().nonnegative().nullable().default(null),
  })
  .strict();

const agentPipelineStepSchema = z.object({
  attempt: z.number().int().min(1).default(1),
  agent: z.string(),
  action: z.string(),
  status: z.enum(["ok", "warn", "fail", "info"]).default("info"),
  timestamp: z.string().nullable().default(null),
  summary: z.string().nullable().default(null),
  details: z.record(z.string(), z.unknown()).default(() => ({})),
  details_cost_scope: z.literal("not_established").default("not_established"),
  prompt: z.string().nullable().default(null),
  response: z.string().nullable().default(null),
  model: z.string().nullable().default(null),
  provider: z.string().nullable().default(null),
  model_variant_id: z.string().nullable().default(null),
  latency_ms: z.number().int().nonnegative().nullable().default(null),
  observed_duration_ms: z.number().int().nonnegative().nullable().optional(),
  provider_latency_ms: z.number().int().nonnegative().nullable().optional(),
  cost_usd: z.number().nullable().default(null),
  reported_cost_usd: z.number().nullable().default(null),
  estimated_cost_usd: z.number().nullable().default(null),
  cost_origin: z
    .enum(["reported", "estimated", "reuse", "unknown"])
    .nullable()
    .default(null),
  cost_origin_counts: z
    .record(z.string(), z.number().int())
    .default(() => ({})),
  settlement_status_counts: z
    .record(z.string(), z.number().int())
    .default(() => ({})),
  settlement_event_ids: z.array(z.string()).default(() => []),
  cost_events: z.array(agentPipelineCostEventSchema).default(() => []),
  unattributed_cost_scalars: z
    .array(agentPipelineUnattributedCostScalarSchema)
    .default(() => []),
  token_usage: z.record(z.string(), z.number().int()).default(() => ({})),
});

const agentPipelineAttemptSchema = z.object({
  attempt: z.number().int().min(1),
  status: z.string().default("unknown"),
  verdict: z.string().nullable().default(null),
  started_at: z.string().nullable().default(null),
  finished_at: z.string().nullable().default(null),
  duration_ms: z.number().int().nonnegative().nullable().default(null),
  cost_usd: z.number().nullable().default(null),
  reported_cost_usd: z.number().nullable().default(null),
  estimated_cost_usd: z.number().nullable().default(null),
  cost_origin_counts: z
    .record(z.string(), z.number().int())
    .default(() => ({})),
  settlement_status_counts: z
    .record(z.string(), z.number().int())
    .default(() => ({})),
  steps: z.array(agentPipelineStepSchema).default(() => []),
  unattributed_cost_scalars: z
    .array(agentPipelineUnattributedCostScalarSchema)
    .default(() => []),
  notes: z.array(z.string()).default(() => []),
});

const retrievalPhaseTelemetrySchema = z.object({
  phase: z.string(),
  lane: z.string().nullable().optional(),
  duration_ms: z.number().optional(),
  observed_duration_ms: z.number().int().nonnegative().nullable().optional(),
  candidates_total: z.number().optional(),
  candidates_selected: z.number().optional(),
  docs_fetched: z.number().optional(),
});

const retrievalTelemetryViewSchema = z.object({
  mode: z.string().optional(),
  lane_used: z.string().optional(),
  metadata_docs_fetched: z.number().optional(),
  local_index_size_bytes: z.number().optional(),
  local_index_docs_total: z.number().optional(),
  candidates_filtered: z.number().optional(),
  candidates_promoted: z.number().optional(),
  phases: z.array(retrievalPhaseTelemetrySchema).optional(),
  notes: z.array(z.string()).optional(),
});

const preflightDiagnosticViewSchema = z.object({
  code: z.string(),
  severity: z.string().optional(),
  message: z.string(),
  path: z.array(z.string()).optional(),
  replanning_hints: z.array(z.string()).optional(),
  data: z.record(z.string(), z.unknown()).optional(),
});

const preflightReportViewSchema = z.object({
  ready_to_run: z.boolean().optional(),
  diagnostics: z.array(preflightDiagnosticViewSchema).optional(),
  notes: z.array(z.string()).optional(),
  report_ref: artifactRefSchema.nullable().optional(),
});

const evaluatorScoresViewSchema = z.object({
  kpi_score: z.number().optional(),
  uncertainty_score: z.number().optional(),
  constraints_score: z.number().optional(),
  data_quality_score: z.number().optional(),
  budget_score: z.number().optional(),
  total_score: z.number().optional(),
});

const evaluatorReportViewSchema = z.object({
  verdict: z.string().nullable().optional(),
  scores: evaluatorScoresViewSchema.optional(),
  reasons: z.array(z.string()).optional(),
  replanning_hints: z.array(z.string()).optional(),
  diagnostics: z.array(preflightDiagnosticViewSchema).optional(),
  notes: z.array(z.string()).optional(),
  report_ref: artifactRefSchema.nullable().optional(),
});

const iterationLifecycleViewSchema = z.object({
  iteration: z.number().optional(),
  state: z.string().optional(),
  stop_reason: z.string().nullable().optional(),
  last_verdict: z.string().nullable().optional(),
  state_ref: artifactRefSchema.nullable().optional(),
  notes: z.array(z.string()).optional(),
});

const reproducibilityViewSchema = z.object({
  seed: z.number().optional(),
  seed_source: z.string().nullable().optional(),
  determinism_tier: z.string().nullable().optional(),
  plan_hash: z.string().nullable().optional(),
  registry_hash: z.string().nullable().optional(),
  method_catalog_hash: z.string().nullable().optional(),
  data_snapshot_hash: z.string().nullable().optional(),
  input_bindings_hash: z.string().nullable().optional(),
  readiness: z.string().nullable().optional(),
  why_partial: z.array(z.string()).optional(),
  missing_refs: z.array(z.string()).optional(),
  suggested_next_step: z.string().nullable().optional(),
  manifest_ref: artifactRefSchema.nullable().optional(),
  notes: z.array(z.string()).optional(),
});

const performancePhaseBudgetSchema = z.object({
  budget_ms: z.number().nullable().optional(),
  category: z.string().optional(),
  duration_ms: z.number().optional(),
  measured_sample_count: z.number().int().nonnegative().optional(),
  over_by_ms: z.number().optional(),
  phase: z.string(),
  sample_count: z.number().int().nonnegative().optional(),
  status: z.string().optional(),
});

const runPerformanceSummarySchema = z
  .object({
    budget_summary: z.record(z.string(), z.unknown()).optional(),
    llm: z.record(z.string(), z.unknown()).optional(),
    phase_budgets: z.array(performancePhaseBudgetSchema).optional(),
    retrieval_phase_durations: z.record(z.string(), z.unknown()).optional(),
    schema_version: z.string().optional(),
    steps_by_action: z.record(z.string(), z.unknown()).optional(),
    variant_rows: z.array(z.record(z.string(), z.unknown())).optional(),
    variants: z.record(z.string(), z.unknown()).optional(),
  })
  .loose();

const agentPipelineViewSchema = z
  .object({
    run_id: z.string(),
    source_kind: z.literal("core_run"),
    total_attempts: z.number().int().nonnegative().default(0),
    cost_usd: z.number().nullable().default(null),
    reported_cost_usd: z.number().nullable().default(null),
    estimated_cost_usd: z.number().nullable().default(null),
    cost_origin_counts: z
      .record(z.string(), z.number().int())
      .default(() => ({})),
    settlement_status_counts: z
      .record(z.string(), z.number().int())
      .default(() => ({})),
    latest_verdict: z.string().nullable().default(null),
    attempts: z.array(agentPipelineAttemptSchema).default(() => []),
    owner_control_job_attempt: z.number().int().min(1).nullable().default(null),
    unattributed_cost_events: z
      .array(agentPipelineCostEventSchema)
      .default(() => []),
    unattributed_cost_scalars: z
      .array(agentPipelineUnattributedCostScalarSchema)
      .default(() => []),
    decision_packet_ref: artifactRefSchema.nullable().default(null),
    reflexion_terminal_ref: artifactRefSchema.nullable().default(null),
    retrieval: retrievalTelemetryViewSchema.nullable().default(null),
    execution_plan_ref: artifactRefSchema.nullable().default(null),
    method_catalog_snapshot_ref: artifactRefSchema.nullable().default(null),
    preflight: preflightReportViewSchema.nullable().default(null),
    evaluator: evaluatorReportViewSchema.nullable().default(null),
    iteration_lifecycle: iterationLifecycleViewSchema.nullable().default(null),
    reproducibility: reproducibilityViewSchema.nullable().default(null),
    performance_summary: runPerformanceSummarySchema.nullable().default(null),
    source: z.string().nullable().default(null),
    notes: z.array(z.string()).default(() => []),
  })
  .superRefine((pipeline, context) => {
    const hasCurrentProjection = (value: {
      cost_usd?: number | null;
      reported_cost_usd?: number | null;
      estimated_cost_usd?: number | null;
      cost_origin_counts?: Record<string, number>;
      settlement_status_counts?: Record<string, number>;
    }) =>
      value.cost_usd != null ||
      value.reported_cost_usd != null ||
      value.estimated_cost_usd != null ||
      Object.keys(value.cost_origin_counts ?? {}).length > 0 ||
      Object.keys(value.settlement_status_counts ?? {}).length > 0;

    if (pipeline.owner_control_job_attempt == null) {
      if (hasCurrentProjection(pipeline)) {
        context.addIssue({
          code: "custom",
          path: ["owner_control_job_attempt"],
          message:
            "agent_pipeline_current_cost_requires_verified_owner_context",
        });
      }
      pipeline.attempts?.forEach((attempt, attemptIndex) => {
        if (hasCurrentProjection(attempt)) {
          context.addIssue({
            code: "custom",
            path: ["attempts", attemptIndex],
            message:
              "agent_pipeline_current_cost_requires_verified_owner_context",
          });
        }
        attempt.steps?.forEach((step, stepIndex) => {
          if (hasCurrentProjection(step)) {
            context.addIssue({
              code: "custom",
              path: ["attempts", attemptIndex, "steps", stepIndex],
              message:
                "agent_pipeline_current_cost_requires_verified_owner_context",
            });
          }
        });
      });
    } else {
      pipeline.attempts?.forEach((attempt, attemptIndex) => {
        attempt.steps?.forEach((step, stepIndex) => {
          step.cost_events?.forEach((event, eventIndex) => {
            if (
              event.durability === "ledger" &&
              event.control_job_attempt !== pipeline.owner_control_job_attempt
            ) {
              context.addIssue({
                code: "custom",
                path: [
                  "attempts",
                  attemptIndex,
                  "steps",
                  stepIndex,
                  "cost_events",
                  eventIndex,
                  "control_job_attempt",
                ],
                message: "agent_pipeline_event_owner_attempt_mismatch",
              });
            }
          });
        });
      });
    }
    pipeline.unattributed_cost_events?.forEach((event, index) => {
      if (event.control_job_attempt != null) {
        context.addIssue({
          code: "custom",
          path: ["unattributed_cost_events", index, "control_job_attempt"],
          message: "unattributed_cost_event_claims_control_job_attempt",
        });
      }
    });
  });

const runWorkflowEdgeViewSchema = z.object({
  from_alias: z.string(),
  to_alias: z.string(),
});

const runWorkflowNodeViewSchema = z.object({
  alias: z.string(),
  node_id: z.string().nullable().optional(),
  depends_on: z.array(z.string()).optional(),
  depth: z.number(),
  status: z.enum(["ok", "skip", "fail", "unknown"]),
  duration_ms: z.number().int().nonnegative(),
  observed_duration_ms: z.number().int().nonnegative().nullable().optional(),
  error_code: z.string().nullable().optional(),
  error_message: z.string().nullable().optional(),
  artifact_ids: z.array(z.string()).optional(),
  input_artifact_ids: z.array(z.string()).optional(),
  output_artifact_ids: z.array(z.string()).optional(),
  input_artifact_refs: z.array(artifactRefSchema).optional(),
  output_artifact_refs: z.array(artifactRefSchema).optional(),
  heat: z.number().nullable().optional(),
});

const runWorkflowSummarySchema = z.object({
  workflow_id: z.string().nullable().optional(),
  error_policy: z.string().nullable().optional(),
  status: z.string().nullable().optional(),
  node_count: z.number(),
  edge_count: z.number(),
  ok_count: z.number(),
  skip_count: z.number(),
  fail_count: z.number(),
  max_depth: z.number(),
  critical_path_duration_ms: z
    .number()
    .int()
    .nonnegative()
    .nullable()
    .optional(),
});

const runWorkflowViewSchema = z.object({
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  summary: runWorkflowSummarySchema,
  nodes: z.array(runWorkflowNodeViewSchema).optional(),
  edges: z.array(runWorkflowEdgeViewSchema).optional(),
  workflow_spec_ref: artifactRefSchema.nullable().optional(),
  workflow_report_ref: artifactRefSchema.nullable().optional(),
  notes: z.array(z.string()).optional(),
});

const artifactLineageNodeSchema = z.object({
  artifact_id: z.string(),
  manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  role: z.string().nullable().optional(),
  kind: z.string().nullable().optional(),
  media_type: z.string().nullable().optional(),
  status: z.string(),
  byte_size: z.number(),
  depth: z.number(),
});

const artifactLineageEdgeSchema = z.object({
  parent_artifact_id: z.string(),
  parent_manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  child_artifact_id: z.string(),
  child_manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  role: z.string(),
});

const artifactLineageViewSchema = z.object({
  root_artifact_ids: z.array(z.string()).optional(),
  root_artifact_refs: z.array(artifactRefSchema).optional(),
  total_nodes: z.number(),
  total_edges: z.number(),
  total_size_bytes: z.number(),
  is_complete: z.boolean(),
  missing_artifact_ids: z.array(z.string()).optional(),
  corrupted_artifact_ids: z.array(z.string()).optional(),
  notes: z.array(z.string()).optional(),
  nodes: z.array(artifactLineageNodeSchema).optional(),
  edges: z.array(artifactLineageEdgeSchema).optional(),
});

const lineageCompactSummaryItemSchema = z.object({
  kind: z.enum([
    "source",
    "transform",
    "model",
    "agent",
    "result",
    "artifact",
    "dataset",
    "method",
    "unknown",
  ]),
  label: z.string(),
  id: z.string().nullable().optional(),
});

const lineageGraphNodeSchema = z.object({
  id: z.string(),
  kind: z.string(),
  label: z.string(),
  media_type: z.string().nullable().optional(),
  manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  timestamp: z.string().nullable().optional(),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

const lineageGraphEdgeSchema = z.object({
  source_id: z.string(),
  target_id: z.string(),
  relation: z.string(),
  source_manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  target_manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

const lineageExportLinksSchema = z.object({
  openlineage: z.string(),
  prov: z.string(),
});

const verificationMetadataSchema = z.object({
  hash: z.string().nullable().optional(),
  verification_status: z.enum(["verified", "pending", "disputed", "untraced"]),
  verified_by: z.string().nullable().optional(),
  verified_at: z.string().nullable().optional(),
  verification_method: z.string().nullable().optional(),
  freshness: z.enum(["current", "stale", "unknown"]),
  dispute_status: z.enum(["none", "disputed", "under_review", "resolved"]),
  temporal_scope: temporalScopeSchema,
});

export const lineageGraphViewSchema = z
  .object({
    id: z.string(),
    status: z.enum(["verified", "pending", "disputed", "untraced"]),
    hash: z.string().nullable().optional(),
    freshness: z.enum(["current", "stale", "unknown"]),
    compact_summary: z.array(lineageCompactSummaryItemSchema).optional(),
    nodes: z.array(lineageGraphNodeSchema).optional(),
    edges: z.array(lineageGraphEdgeSchema).optional(),
    root_artifact_refs: z.array(artifactRefSchema).optional(),
    selected_artifact_ref: coreArtifactRefSchema.nullable().optional(),
    profile_binding_status: z
      .enum(["verified", "not_established"])
      .nullable()
      .optional(),
    artifact_ref_provenance: z
      .enum(["run_output_ref", "reader_materialized"])
      .nullable()
      .optional(),
    source_run_id: z.string().nullable().optional(),
    exports: lineageExportLinksSchema,
    metadata: z.record(z.string(), z.unknown()).optional(),
    trust_metadata: verificationMetadataSchema.nullable().optional(),
  })
  .superRefine((lineage, context) => {
    if (
      lineage.profile_binding_status === "verified" &&
      !lineage.selected_artifact_ref
    ) {
      context.addIssue({
        code: "custom",
        message: "verified profile binding requires selected_artifact_ref",
        path: ["selected_artifact_ref"],
      });
    }
    if (
      lineage.profile_binding_status === "not_established" &&
      lineage.trust_metadata
    ) {
      context.addIssue({
        code: "custom",
        message: "unestablished profile binding cannot carry trust metadata",
        path: ["trust_metadata"],
      });
    }
  });

const unitRefSchema = z.object({
  code: z.string(),
  system: z.string(),
  display: z.string().nullable().optional(),
});

const lineageRefSchema = z
  .object({
    id: z.string(),
    hash: z.string().nullable().optional(),
    status: z.enum(["verified", "pending", "disputed", "untraced"]),
    freshness: z.enum(["current", "stale", "unknown"]),
    summary: z.record(z.string(), z.string()).optional(),
    compact_summary: z.array(lineageCompactSummaryItemSchema).optional(),
    reason_code: z.string().nullable().optional(),
    tracking_issue: z.string().nullable().optional(),
    trust_metadata: verificationMetadataSchema.nullable().optional(),
    artifact_ref: coreArtifactRefSchema.nullable().optional(),
    artifact_ref_provenance: z
      .enum(["run_output_ref", "reader_materialized"])
      .nullable()
      .optional(),
    source_run_id: z.string().nullable().optional(),
  })
  .superRefine((lineage, context) => {
    if (lineage.artifact_ref_provenance && !lineage.artifact_ref) {
      context.addIssue({
        code: "custom",
        message: "artifact_ref_provenance requires artifact_ref",
        path: ["artifact_ref_provenance"],
      });
    }
    if (lineage.artifact_ref && !lineage.artifact_ref.manifest_profile_sha256) {
      context.addIssue({
        code: "custom",
        message: "artifact_ref must select a manifest profile",
        path: ["artifact_ref", "manifest_profile_sha256"],
      });
    }
    if (
      lineage.artifact_ref_provenance === "run_output_ref" &&
      !lineage.source_run_id
    ) {
      context.addIssue({
        code: "custom",
        message: "run_output_ref provenance requires source_run_id",
        path: ["source_run_id"],
      });
    }
  });

const quantityUncertaintySchema = z.object({
  ci_80: z.tuple([z.number(), z.number()]).nullable().optional(),
  ci_95: z.tuple([z.number(), z.number()]).nullable().optional(),
  quantiles: z.record(z.string(), z.number()).optional(),
  method: z.string().nullable().optional(),
  identifiability: z.enum(["identified", "estimated", "assumed", "unknown"]),
  disputed: z.boolean(),
}) satisfies z.ZodType<QuantityUncertainty>;

export const quantityValueSchema = z.object({
  point: z.number().nullable().optional(),
  unit: unitRefSchema,
  metric_id: z.string().nullable().optional(),
  lineage: lineageRefSchema,
  uncertainty: quantityUncertaintySchema.nullable().optional(),
  time: temporalScopeSchema,
  quantity_class: z.enum(["decision", "telemetry", "layout", "debug"]),
  label: z.string().nullable().optional(),
}) satisfies z.ZodType<QuantityValueOutput>;

const comparabilityReportSchema = z.object({
  status: z.enum(["compatible", "warning", "blocked"]),
  warnings: z.array(z.string()).optional(),
  blocked_reasons: z.array(z.string()).optional(),
});

const lineageDeltaSchema = z.object({
  source_changed: z.boolean(),
  model_changed: z.boolean(),
  hash_changed: z.boolean(),
  freshness_changed: z.boolean(),
  verification_changed: z.string().nullable().optional(),
  notes: z.array(z.string()).optional(),
});

const deltaDistributionSchema = z.object({
  quantiles: z.record(z.string(), z.number()).optional(),
  mean_shift: z.number().nullable().optional(),
  median_shift: z.number().nullable().optional(),
  ci_overlap: z.boolean().nullable().optional(),
});

const deltaQuantitySchema = z.object({
  metric_id: z.string(),
  label: z.string(),
  a: quantityValueSchema.nullable().optional(),
  b: quantityValueSchema.nullable().optional(),
  delta_absolute: quantityValueSchema.nullable().optional(),
  delta_relative: quantityValueSchema.nullable().optional(),
  delta_distribution: deltaDistributionSchema.optional(),
  significance: z.enum([
    "improved",
    "worsened",
    "mixed",
    "uncertain",
    "not_comparable",
  ]),
  dominance: z.enum(["a", "b", "none", "mixed", "unknown"]),
  decision_salience: z.number(),
  lineage_delta: lineageDeltaSchema,
});

const comparisonFrameSchema = z.object({
  run_a: z.string(),
  run_b: z.string(),
  metric_set: z.array(z.string()).optional(),
  population: z.string().nullable().optional(),
  unit_policy: z.enum(["canonical", "source", "mixed"]),
  temporal_scope: temporalScopeSchema,
  scenario_scope: z.record(z.string(), z.unknown()).optional(),
  assumption_set: z.array(z.string()).optional(),
});

const compareCandidateSchema = z.object({
  run_id: z.string(),
  label: z.string().nullable().optional(),
  relation: z
    .enum(["baseline", "previous", "selected", "recommended"])
    .default("recommended"),
  status: z.string().nullable().optional(),
  started_at: z.string().nullable().optional(),
  finished_at: z.string().nullable().optional(),
  comparability: comparabilityReportSchema,
});

const scenarioStatusSchema = z.enum(["draft", "computed", "stale", "failed"]);
const scenarioLifecycleStatusSchema = z.enum([
  "generated",
  "draft",
  "saved",
  "promoted",
]);

export const scenarioConstraintSchema = z.object({
  id: z.string(),
  label: z.string(),
  field: z.string().nullable().optional(),
  severity: z.enum(["error", "warning"]),
  operator: z.string().nullable().optional(),
  value: quantityValueSchema.nullable().optional(),
  message: z.string().nullable().optional(),
});

export const scenarioAssumptionSchema = z.object({
  id: z.string(),
  label: z.string(),
  status: z.enum([
    "operator_assumption",
    "model_assumption",
    "observed_evidence",
    "disputed",
  ]),
  lineage: lineageRefSchema,
  description: z.string().nullable().optional(),
});

export const scenarioInterventionSchema = z.object({
  field: z.string(),
  operator: z.enum(["set", "add", "multiply", "remove"]),
  value: quantityValueSchema,
  baseline_value: quantityValueSchema.nullable().optional(),
  constraint_ids: z.array(z.string()).optional(),
});

export const scenarioRefSchema = z.object({
  id: z.string(),
  status: scenarioStatusSchema,
  baseline_run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  lineage: lineageRefSchema,
  assumption_ids: z.array(z.string()),
  manifest_hash: z.string().nullable().optional(),
});

export const scenarioManifestSchema = z.object({
  id: z.string(),
  baseline_run_id: z.string(),
  status: scenarioStatusSchema,
  lifecycle_status: scenarioLifecycleStatusSchema.optional(),
  revision: z.number().optional(),
  manifest_hash: z.string().optional(),
  temporal_scope: temporalScopeSchema,
  policy_question: z.string(),
  author: z.string(),
  affected_population: z.string().nullable().optional(),
  temporal_window: temporalRangeSchema.nullable().optional(),
  model_family: z.string(),
  model_version: z.string().nullable().optional(),
  model_lineage: lineageRefSchema,
  baseline_lineage: lineageRefSchema.nullable().optional(),
  baseline_hash: z.string().nullable().optional(),
  computed_at: z.string().nullable().optional(),
  saved_at: z.string().nullable().optional(),
  promoted_at: z.string().nullable().optional(),
  validity_window: temporalRangeSchema.nullable().optional(),
  known_limitations: z.array(z.string()).optional(),
  stale_reasons: z.array(z.string()).optional(),
  interventions: z.array(scenarioInterventionSchema),
  assumptions: z.array(scenarioAssumptionSchema),
  constraints: z.array(scenarioConstraintSchema).optional(),
});

export const scenarioCapabilitySchema = z.object({
  surface: z.string(),
  supported: z.boolean(),
  reason_code: z.string().nullable().optional(),
  metric_id: z.string().nullable().optional(),
  supported_modes: z
    .array(z.enum(["actual", "actual_vs_scenario", "scenario_only"]))
    .optional(),
  limitations: z.array(z.string()).optional(),
});

export const counterfactualMetricSchema = z.object({
  metric_id: z.string(),
  label: z.string(),
  actual: quantityValueSchema,
  counterfactual: quantityValueSchema,
  delta: quantityValueSchema,
  scenario_ref: scenarioRefSchema,
  assumption_ids: z.array(z.string()),
});

const runEvidenceNeedSchema = z.object({
  need_id: z.string(),
  metric: z.string(),
  geography: z.string().nullable().optional(),
  time_start: z.string().nullable().optional(),
  time_end: z.string().nullable().optional(),
  granularity: z.string().optional(),
  quality_min: z.number().optional(),
  purpose: z.string().optional(),
  matched_plan_ids: z.array(z.string()).optional(),
  notes: z.array(z.string()).optional(),
});

const runEvidencePlanSchema = z.object({
  plan_id: z.string(),
  metric_id: z.string(),
  connector_id: z.string(),
  dataset_id: z.string(),
  profile_id: z.string().nullable().optional(),
  source_lane: z.string().optional(),
  quality_min: z.number().optional(),
  filters: z.record(z.string(), z.array(z.string())).optional(),
  date_start: z.string().nullable().optional(),
  date_end: z.string().nullable().optional(),
  granularity: z.string().nullable().optional(),
  fallback_count: z.number().optional(),
  matched_need_ids: z.array(z.string()).optional(),
  notes: z.array(z.string()).optional(),
});

const runEvidencePromotionSchema = z.object({
  promotion_id: z.string(),
  metric_id: z.string(),
  connector_id: z.string(),
  dataset_id: z.string(),
  profile_id: z.string().nullable().optional(),
  source_lane: z.string().optional(),
  confidence: z.number().optional(),
  status: z.string().optional(),
  created_at: z.string().nullable().optional(),
  signals: z.array(z.string()).optional(),
  matched_plan_id: z.string().nullable().optional(),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

const runEvidenceContextViewSchema = z.object({
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  execution_plan_ref: artifactRefSchema.nullable().optional(),
  evidence_bundle_ref: artifactRefSchema.nullable().optional(),
  data_snapshot_ref: artifactRefSchema.nullable().optional(),
  data_view_request_ref: artifactRefSchema.nullable().optional(),
  data_view_request_profile_status: dataViewRequestProfileStatusSchema,
  input_bindings_ref: artifactRefSchema.nullable().optional(),
  fabric_retrieval_trace_ref: artifactRefSchema.nullable().optional(),
  materialization_refs: z.record(z.string(), artifactRefSchema).optional(),
  production_data_evidence_context: z
    .record(z.string(), z.unknown())
    .optional(),
  related_artifacts: z.array(artifactRefSchema).optional(),
  data_needs: z.array(runEvidenceNeedSchema).optional(),
  fetch_plans: z.array(runEvidencePlanSchema).optional(),
  promotion_candidates: z.array(runEvidencePromotionSchema).optional(),
  warnings: z.array(z.string()).optional(),
});

const legalQueryGenerationIntentSchema = z
  .object({
    basis_kind: z.enum([
      "legal_lex_entities_embedding",
      "legal_lex_facts_embedding",
      "legal_lex_provisions_embedding",
    ]),
    generation_id: z.string(),
    inventory_json: z.string(),
  })
  .strict();

const lexSearchResultItemSchema = z.object({
  fact_id: z.string(),
  subject_name: z.string(),
  predicate: z.string(),
  object_name: z.string(),
  fact_text: z.string(),
  confidence: z.number(),
  norm_type: z.string(),
  action_canon: z.string(),
  norm_type_canon: z.string(),
  condition_text_uk: z.string(),
  exception_text_uk: z.string(),
  procedure_text_uk: z.string(),
  thresholds_json: z.string(),
  source_quote_uk: z.string(),
  trust_tier: z.enum(["search_candidate", "grounded_fact", "normative_fact"]),
  grounding_status: z.enum([
    "exact_quote",
    "quote_without_offsets",
    "offsets_without_quote",
    "missing_quote",
  ]),
  canonical_status: z.enum(["canonicalized", "partially_canonicalized", "raw"]),
  reference_resolution_status: z.enum([
    "resolved",
    "partial",
    "unresolved",
    "not_applicable",
  ]),
  structure_quality: z.string(),
  constraint_type_canon: z.string(),
  legal_unit_subtype: z.string(),
  route_class: z.string(),
  empty_spo_retry_eligible: z.boolean(),
  audit_miss_prone: z.boolean(),
  reference_bearing: z.boolean(),
  threshold_bearing: z.boolean(),
  fused_confidence: z.number().nullable().optional(),
  confidence_breakdown_json: z.string(),
  consistency_score: z.number().nullable().optional(),
  hallucination_flags_json: z.string(),
  quality_band: z.string(),
  doc_id: z.string(),
  doc_family_id: z.string(),
  version_id: z.string(),
  jurisdiction: z.string(),
  top_domain: z.string(),
  effective_from: z.string(),
  effective_to: z.string(),
  temporal_state: z.string(),
  temporal_resolution_status: z.string(),
  temporal_source_scope: z.string(),
  temporal_source_kind: z.string(),
  temporal_confidence: z.number().nullable().optional(),
  temporal_provenance_json: z.string(),
  doc_name: z.string(),
  doc_reestr_code: z.string(),
  provision_anchor: z.string(),
  provision_citation: z.string(),
  similarity: z.number(),
});

const MIGRATION_RECEIPT_KIND = "runtime.migration_receipt";
const MIGRATION_RECEIPT_SCHEMA = "polisyos.runtime.MigrationReceipt";
const MIGRATION_RECEIPT_VERSION = "1.0";

const artifactManifestViewSchema = z.object({
  artifact_id: z.string(),
  manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  kind: z.string(),
  media_type: z.string(),
  byte_size: z.number(),
  created_at: z.string(),
  schema_name: z.string().nullable().optional(),
  schema_version: z.string().nullable().optional(),
  producer_component: z.string().nullable().optional(),
  producer_version: z.string().nullable().optional(),
  inputs: z
    .array(
      z.object({
        artifact_id: z.string(),
        manifest_profile_sha256: z
          .string()
          .regex(/^sha256:[0-9a-f]{64}$/)
          .nullable()
          .optional(),
        role: z.string(),
      }),
    )
    .optional(),
  migration_history: artifactManifestMigrationHistorySchema
    .nullable()
    .optional(),
  integrity_sha256: z.string(),
});

const artifactManifestValidatedViewSchema =
  artifactManifestViewSchema.superRefine((view, context) => {
    const history = view.migration_history;
    const reject = (path: Array<string | number>, message: string) =>
      context.addIssue({ code: "custom", path, message });
    const receipt =
      view.kind === MIGRATION_RECEIPT_KIND ||
      view.schema_name === MIGRATION_RECEIPT_SCHEMA;
    const session =
      view.kind === "fabric.record_session" ||
      view.schema_name === "polisyos.fabric.RecordSession";
    const carrier =
      view.kind === "runtime.migration_document.target" ||
      view.kind === "runtime.migration_document.source" ||
      view.schema_name === "polisyos.runtime.MigrationDocument";
    if (receipt || session || carrier) {
      if (
        !/^[a-f0-9]{64}$/u.test(view.integrity_sha256) ||
        view.artifact_id !== `sha256:${view.integrity_sha256}`
      ) {
        reject(["integrity_sha256"], "migration_artifact_digest_mismatch");
      }
      if (
        !view.manifest_profile_sha256 ||
        view.media_type !== "application/json"
      ) {
        reject(["manifest_profile_sha256"], "migration_selected_json_required");
      }
      if (
        session &&
        (view.kind !== "fabric.record_session" ||
          view.schema_name !== "polisyos.fabric.RecordSession" ||
          view.schema_version !== "2.0")
      ) {
        reject(["schema_version"], "record_session_current_view_required");
      }
      if (
        carrier &&
        (view.kind !== "runtime.migration_document.target" ||
          view.schema_name !== "polisyos.runtime.MigrationDocument" ||
          view.schema_version !== "1.0")
      ) {
        reject(
          ["schema_version"],
          "migration_document_current_target_required",
        );
      }
      if (receipt && history == null) {
        reject(["migration_history"], "migration_receipt_history_required");
      }
    }
    if (history == null) return;
    if (
      view.kind !== MIGRATION_RECEIPT_KIND ||
      view.media_type !== "application/json" ||
      view.schema_name !== MIGRATION_RECEIPT_SCHEMA ||
      view.schema_version !== MIGRATION_RECEIPT_VERSION
    ) {
      reject(
        ["migration_history"],
        "migration_history_parent_contract_mismatch",
      );
    }
    if (typeof view.manifest_profile_sha256 !== "string") {
      reject(
        ["manifest_profile_sha256"],
        "migration_history_parent_selected_profile_required",
      );
    }
    if (
      !coreArtifactRefSchema.safeParse(history.source_ref).success ||
      typeof history.source_ref.manifest_profile_sha256 !== "string"
    ) {
      reject(
        ["migration_history", "source_ref"],
        "migration_history_source_ref_not_selected",
      );
    }
    if (
      history.target_ref !== null &&
      (!coreArtifactRefSchema.safeParse(history.target_ref).success ||
        typeof history.target_ref.manifest_profile_sha256 !== "string")
    ) {
      reject(
        ["migration_history", "target_ref"],
        "migration_history_target_ref_not_selected",
      );
    }
    if (view.producer_version !== history.rule_version) {
      reject(["producer_version"], "migration_history_rule_version_mismatch");
    }
    if (!view.producer_component?.trim()) {
      reject(
        ["producer_component"],
        "migration_history_parent_producer_required",
      );
    }

    const converted = history.outcome === "converted";
    if (converted) {
      if (history.target_ref === null || history.reason !== null) {
        reject(
          ["migration_history"],
          "migration_history_converted_outcome_mismatch",
        );
      }
    } else if (
      history.target_ref !== null ||
      typeof history.reason !== "string" ||
      !history.reason.trim()
    ) {
      reject(
        ["migration_history"],
        "migration_history_refusal_outcome_mismatch",
      );
    }
    if (Date.parse(history.record_time) < Date.parse(history.event_time)) {
      reject(
        ["migration_history", "record_time"],
        "migration_history_record_precedes_event",
      );
    }

    const expectedInputCount = converted ? 2 : 1;
    const inputs = view.inputs ?? [];
    if (inputs.length !== expectedInputCount) {
      reject(["inputs"], "migration_history_parent_input_set_mismatch");
    }
    const sourceInput = inputs[0];
    if (
      !sourceInput ||
      sourceInput.role !== "migration.source" ||
      sourceInput.artifact_id !== history.source_ref.artifact_id ||
      typeof history.source_ref.manifest_profile_sha256 !== "string" ||
      sourceInput.manifest_profile_sha256 !==
        history.source_ref.manifest_profile_sha256
    ) {
      reject(["inputs", 0], "migration_history_source_input_profile_mismatch");
    }
    if (converted && history.target_ref !== null) {
      const targetInput = inputs[1];
      if (
        !targetInput ||
        targetInput.role !== "migration.target" ||
        targetInput.artifact_id !== history.target_ref.artifact_id ||
        typeof history.target_ref.manifest_profile_sha256 !== "string" ||
        targetInput.manifest_profile_sha256 !==
          history.target_ref.manifest_profile_sha256
      ) {
        reject(
          ["inputs", 1],
          "migration_history_target_input_profile_mismatch",
        );
      }
    }
  });

const decisionPacketOutlineEntrySchema = z.object({
  section_id: z.string(),
  title: z.string(),
  section_type: z.string().nullable().optional(),
});

const decisionPacketEffectSizeSchema = z.object({
  point: z.number().nullable().optional(),
  ci_80: z.tuple([z.number(), z.number()]).nullable().optional(),
  ci_95: z.tuple([z.number(), z.number()]).nullable().optional(),
  quantiles: z.record(z.string(), z.number()).nullable().optional(),
  identifiability: z
    .enum(["identified", "estimated", "assumed"])
    .nullable()
    .optional(),
  disputed: z.boolean().nullable().optional(),
  method: z.string().nullable().optional(),
});

const decisionPacketMetricSignificanceSchema = z.object({
  baseline_model_id: z.string().nullable().optional(),
  candidate_model_id: z.string().nullable().optional(),
  metric_direction: z.string().nullable().optional(),
  baseline_value: z.number().nullable().optional(),
  candidate_value: z.number().nullable().optional(),
  delta_value: z.number().nullable().optional(),
  test_id: z.string().nullable().optional(),
  test_label: z.string().nullable().optional(),
  p_value: z.number().nullable().optional(),
  p_adj: z.number().nullable().optional(),
  alpha: z.number().nullable().optional(),
  significant: z.boolean().nullable().optional(),
  effect_size: decisionPacketEffectSizeSchema.nullable().optional(),
  assumption_warnings: z.array(z.string()).optional(),
  calibration_warnings: z.array(z.string()).optional(),
});

const decisionPacketMetricComparisonRowSchema = z.object({
  metric_id: z.string(),
  metric_direction: z.string().nullable().optional(),
  baseline_model_id: z.string().nullable().optional(),
  candidate_model_id: z.string().nullable().optional(),
  baseline_value: z.number().nullable().optional(),
  candidate_value: z.number().nullable().optional(),
  delta_value: z.number().nullable().optional(),
  family_id: z.string().nullable().optional(),
  family_scope: z.string().nullable().optional(),
  sample_size_effective: z.number().int().nullable().optional(),
  resampling_method: z.string().nullable().optional(),
  test_id: z.string().nullable().optional(),
  test_label: z.string().nullable().optional(),
  statistic: z.number().nullable().optional(),
  effect_size: decisionPacketEffectSizeSchema.nullable().optional(),
  p_value: z.number().nullable().optional(),
  p_adj: z.number().nullable().optional(),
  alpha: z.number().nullable().optional(),
  significant: z.boolean().nullable().optional(),
  assumption_warnings: z.array(z.string()).optional(),
  calibration_warnings: z.array(z.string()).optional(),
});

const decisionPacketAuthoredBlockSchema = z.object({
  id: z.string().nullable().optional(),
  content: z.string(),
  author: z
    .enum(["citation", "human", "drafter", "formalizer", "critic"])
    .nullable()
    .optional(),
  author_agent_version: z.string().nullable().optional(),
  sources: z.array(z.object({ kind: z.string(), ref: z.string() })).optional(),
  timestamp: z.string().nullable().optional(),
  confidence: z.number().nullable().optional(),
  reviewed_by_human: z.boolean().nullable().optional(),
});

const decisionPacketPreviewSchema = z
  .object({
    document_outline: z.array(decisionPacketOutlineEntrySchema).optional(),
    metric_significance_by_metric: z
      .record(z.string(), decisionPacketMetricSignificanceSchema)
      .optional(),
    metric_validation_comparison_rows: z
      .array(decisionPacketMetricComparisonRowSchema)
      .optional(),
    blocks: z.array(decisionPacketAuthoredBlockSchema).optional(),
    narrative_blocks: z.array(decisionPacketAuthoredBlockSchema).optional(),
    evidence_summary_blocks: z
      .array(decisionPacketAuthoredBlockSchema)
      .optional(),
  })
  .loose();

const canonReadStatusSchema = z.enum([
  "not_applicable",
  "not_evaluated",
  "declared_bytes_conformant",
  "profile_absent_unqualified_candidate",
  "declared_unknown_candidate",
]);

// Older v1 servers omit this additive field; absence conveys no qualification.
const optionalCanonReadStatusSchema = canonReadStatusSchema
  .optional()
  .transform((status) => status ?? "not_evaluated");

const predictiveCoverageProhibitedUses = [
  "promotion",
  "publication",
  "policy_selection",
  "causal_effect_claim",
] as const;
const predictiveCoverageMayNotUseSchema = z
  .array(z.enum(predictiveCoverageProhibitedUses))
  .refine(
    (uses) =>
      uses.length === predictiveCoverageProhibitedUses.length &&
      new Set(uses).size === predictiveCoverageProhibitedUses.length &&
      predictiveCoverageProhibitedUses.every((use) => uses.includes(use)),
    "predictive coverage diagnostic must retain every prohibited use",
  );

const predictiveCoverageScenarioPreviewSchema = z.object({
  scenario_id: z.string(),
  metric_name: z.string(),
  interval_requested_count: z.number().int().nonnegative(),
  interval_available_count: z.number().int().nonnegative(),
  interval_evaluated_count: z.number().int().nonnegative(),
  interval_hit_count: z.number().int().nonnegative(),
  nominal_confidence_level: z.number().gt(0).lt(1).nullable().optional(),
  interval_type: z.string().nullable().optional(),
  observed_hit_rate: z.number().min(0).max(1).nullable().optional(),
});

const predictiveCoverageDiagnosticPreviewSchema = z.object({
  source_artifact_id: z.string(),
  source_manifest_profile_sha256: z.string(),
  source_schema_version: z.literal("1.0"),
  metric: z.literal("predictive_interval_coverage"),
  measurement_status: z.enum(["measured", "not_measured", "invalid_source"]),
  reason_code: z.enum([
    "none",
    "no_evaluated_intervals",
    "predictive_scope_not_established",
    "unsupported_report_scope",
    "malformed_report_shape",
    "malformed_interval_counts",
    "stored_hit_rate_mismatch",
  ]),
  assessment: z.literal("limited"),
  source_materialization: z.literal("reader_materialized"),
  canon_read_status: optionalCanonReadStatusSchema,
  producer_attestation_status: z.literal("not_established"),
  s10_metric_mapping_status: z.literal("not_established"),
  s10_threshold_status: z.literal("not_established"),
  issuer_status: z.literal("not_established"),
  effective_time_status: z.literal("not_established"),
  counterfactual_credibility_status: z.literal("not_established"),
  causal_effect_status: z.literal("not_established"),
  may_not_use_for: predictiveCoverageMayNotUseSchema,
  scenarios: z.array(predictiveCoverageScenarioPreviewSchema),
});

const distributionalHistogramBinSchema = z
  .object({
    lower_edge: z.number(),
    upper_edge: z.number(),
    probability: z.number().min(0).max(1),
  })
  .strict()
  .superRefine((bin, context) => {
    if (bin.lower_edge >= bin.upper_edge) {
      context.addIssue({
        code: "custom",
        path: ["upper_edge"],
        message: "distributional_histogram_bin_edges_not_increasing",
      });
    }
  });

const distributionalHistogramMoneyUnitSchema = z
  .object({
    kind: z.literal("money"),
    currency: z.string().regex(/^[A-Z]{3}$/u),
    nominal_year: z.number().int().min(1900).max(2100).nullable(),
    price_base: z.string().max(64).nullable(),
  })
  .strict();

const distributionalHistogramSourceRefSchema = z
  .object({
    artifact_id: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    kind: z.string().min(1),
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
  })
  .strict();

const measuredDistributionalHistogramSchema = z
  .object({
    authority_scope: z.literal("descriptive_only"),
    measurement_status: z.literal("measured"),
    reason_code: z.literal("none"),
    role: z.enum(["baseline", "counterfactual"]),
    slot_id: z.string().min(1),
    unit_id: z.string().min(1),
    unit: distributionalHistogramMoneyUnitSchema,
    source_snapshot_ref: distributionalHistogramSourceRefSchema,
    sample_size: z.number().int().positive(),
    weighting_mode: z.string().min(1),
    bins: z.array(distributionalHistogramBinSchema).min(1),
  })
  .strict();

const notMeasuredDistributionalHistogramSchema = z
  .object({
    authority_scope: z.literal("descriptive_only"),
    measurement_status: z.literal("not_measured"),
    reason_code: z.enum([
      "measurement_basis_absent",
      "selected_run_unavailable",
      "distribution_attempt_not_selected",
      "simulation_attempt_not_selected",
      "outcome_unit_not_established",
      "source_size_limit",
    ]),
    role: z.null(),
    slot_id: z.null(),
    unit_id: z.null(),
    unit: z.null(),
    source_snapshot_ref: z.null(),
    sample_size: z.null(),
    weighting_mode: z.null(),
    bins: z.array(distributionalHistogramBinSchema).length(0),
  })
  .strict();

const invalidSourceDistributionalHistogramSchema = z
  .object({
    authority_scope: z.literal("descriptive_only"),
    measurement_status: z.literal("invalid_source"),
    reason_code: z.enum([
      "measurement_basis_invalid",
      "selected_run_identity_mismatch",
      "leaf_not_selected_run_output",
      "simulation_invocation_not_selected",
      "execution_source_not_admitted",
      "source_edges_invalid",
      "source_snapshot_mismatch",
      "distribution_bins_invalid",
    ]),
    role: z.null(),
    slot_id: z.null(),
    unit_id: z.null(),
    unit: z.null(),
    source_snapshot_ref: z.null(),
    sample_size: z.null(),
    weighting_mode: z.null(),
    bins: z.array(distributionalHistogramBinSchema).length(0),
  })
  .strict();

/** Strict API-owned projection of one selected marginal distribution. */
export const distributionalHistogramPreviewSchema = z
  .discriminatedUnion("measurement_status", [
    measuredDistributionalHistogramSchema,
    notMeasuredDistributionalHistogramSchema,
    invalidSourceDistributionalHistogramSchema,
  ])
  .superRefine((histogram, context) => {
    if (histogram.measurement_status !== "measured") {
      return;
    }

    const probabilityTotal = histogram.bins.reduce(
      (total, bin) => total + bin.probability,
      0,
    );
    if (Math.abs(probabilityTotal - 1) > 1e-6) {
      context.addIssue({
        code: "custom",
        path: ["bins"],
        message: "distributional_histogram_probability_total_not_one",
      });
    }

    for (let index = 1; index < histogram.bins.length; index += 1) {
      const previousUpperEdge = histogram.bins[index - 1]?.upper_edge;
      const currentLowerEdge = histogram.bins[index]?.lower_edge;
      if (
        previousUpperEdge !== undefined &&
        currentLowerEdge !== undefined &&
        Math.abs(previousUpperEdge - currentLowerEdge) > 1e-9
      ) {
        context.addIssue({
          code: "custom",
          path: ["bins", index, "lower_edge"],
          message: "distributional_histogram_bins_not_contiguous",
        });
      }
    }
  });

const artifactContentPreviewSchema = z
  .object({
    artifact_id: z.string(),
    manifest_profile_sha256: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    kind: z.string(),
    media_type: z.string(),
    mode: z.enum(["json", "text", "binary"]),
    canon_read_status: optionalCanonReadStatusSchema,
    size_bytes: z.number().int().nonnegative(),
    max_bytes: z.number().int().positive(),
    truncated: z.boolean().default(false),
    preview: z.unknown().optional(),
    decision_packet_preview: decisionPacketPreviewSchema.nullable().optional(),
    predictive_coverage_diagnostic: predictiveCoverageDiagnosticPreviewSchema
      .nullable()
      .optional(),
    distributional_histogram: distributionalHistogramPreviewSchema
      .nullable()
      .optional(),
  })
  .superRefine((preview, context) => {
    if (
      preview.distributional_histogram &&
      preview.kind !== "ir.discrete_distribution_summary"
    ) {
      context.addIssue({
        code: "custom",
        path: ["distributional_histogram"],
        message: "distributional_histogram_kind_mismatch",
      });
    }
  });

const artifactSchemaViewSchema = z.object({
  artifact_id: z.string(),
  manifest_profile_sha256: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  kind: z.string(),
  media_type: z.string(),
  canon_read_status: optionalCanonReadStatusSchema,
  schema_name: z.string().nullable().optional(),
  schema_version: z.string().nullable().optional(),
  top_level_keys: z.array(z.string()).default([]),
});

const artifactManifestJoinViewSchema = artifactManifestViewSchema.pick({
  artifact_id: true,
  manifest_profile_sha256: true,
  kind: true,
  media_type: true,
  schema_name: true,
  schema_version: true,
});

/** Validate that inspector previews describe the exact selected manifest. */
export const artifactInspectorIntakeSchema = z
  .object({
    manifest: artifactManifestJoinViewSchema,
    content: artifactContentPreviewSchema.optional(),
    schema: artifactSchemaViewSchema.optional(),
  })
  .strict()
  .superRefine((intake, context) => {
    const { manifest, content, schema } = intake;
    if (!content && !schema) {
      context.addIssue({
        code: "custom",
        path: [],
        message: "artifact_inspector_intake_preview_required",
      });
      return;
    }

    for (const [viewName, view] of [
      ["content", content],
      ["schema", schema],
    ] as const) {
      if (!view) continue;
      if (view.artifact_id !== manifest.artifact_id) {
        context.addIssue({
          code: "custom",
          path: [viewName, "artifact_id"],
          message: "artifact_inspector_intake_artifact_id_mismatch",
        });
      }
      if (
        (view.manifest_profile_sha256 ?? null) !==
        (manifest.manifest_profile_sha256 ?? null)
      ) {
        context.addIssue({
          code: "custom",
          path: [viewName, "manifest_profile_sha256"],
          message: "artifact_inspector_intake_profile_mismatch",
        });
      }
      if (view.kind !== manifest.kind) {
        context.addIssue({
          code: "custom",
          path: [viewName, "kind"],
          message: "artifact_inspector_intake_kind_mismatch",
        });
      }
      if (view.media_type !== manifest.media_type) {
        context.addIssue({
          code: "custom",
          path: [viewName, "media_type"],
          message: "artifact_inspector_intake_media_type_mismatch",
        });
      }
    }

    if (schema) {
      if ((schema.schema_name ?? null) !== (manifest.schema_name ?? null)) {
        context.addIssue({
          code: "custom",
          path: ["schema", "schema_name"],
          message: "artifact_inspector_intake_schema_name_mismatch",
        });
      }
      if (
        (schema.schema_version ?? null) !== (manifest.schema_version ?? null)
      ) {
        context.addIssue({
          code: "custom",
          path: ["schema", "schema_version"],
          message: "artifact_inspector_intake_schema_version_mismatch",
        });
      }
    }

    if (
      content &&
      schema &&
      content.canon_read_status !== schema.canon_read_status
    ) {
      context.addIssue({
        code: "custom",
        path: ["schema", "canon_read_status"],
        message: "artifact_inspector_intake_status_mismatch",
      });
    }

    const diagnostic = content?.predictive_coverage_diagnostic;
    if (!content || !diagnostic) return;

    if (diagnostic.source_artifact_id !== content.artifact_id) {
      context.addIssue({
        code: "custom",
        path: [
          "content",
          "predictive_coverage_diagnostic",
          "source_artifact_id",
        ],
        message: "artifact_inspector_intake_diagnostic_artifact_id_mismatch",
      });
    }
    if (
      diagnostic.source_manifest_profile_sha256 !==
      (content.manifest_profile_sha256 ?? null)
    ) {
      context.addIssue({
        code: "custom",
        path: [
          "content",
          "predictive_coverage_diagnostic",
          "source_manifest_profile_sha256",
        ],
        message: "artifact_inspector_intake_diagnostic_profile_mismatch",
      });
    }
    if (diagnostic.canon_read_status !== content.canon_read_status) {
      context.addIssue({
        code: "custom",
        path: [
          "content",
          "predictive_coverage_diagnostic",
          "canon_read_status",
        ],
        message: "artifact_inspector_intake_diagnostic_status_mismatch",
      });
    }
    if (
      content.kind !== "ir.backtest_report" ||
      manifest.kind !== "ir.backtest_report"
    ) {
      context.addIssue({
        code: "custom",
        path: ["content", "kind"],
        message: "artifact_inspector_intake_diagnostic_kind_mismatch",
      });
    }
    if (manifest.schema_name !== "ir.backtest_report") {
      context.addIssue({
        code: "custom",
        path: ["manifest", "schema_name"],
        message: "artifact_inspector_intake_diagnostic_schema_name_mismatch",
      });
    }
    if (
      (manifest.schema_version ?? null) !== diagnostic.source_schema_version
    ) {
      context.addIssue({
        code: "custom",
        path: ["manifest", "schema_version"],
        message: "artifact_inspector_intake_diagnostic_schema_version_mismatch",
      });
    }
    if (content.mode !== "json") {
      context.addIssue({
        code: "custom",
        path: ["content", "mode"],
        message: "artifact_inspector_intake_diagnostic_mode_mismatch",
      });
    }
    if (
      content.media_type !== "application/json" ||
      manifest.media_type !== "application/json"
    ) {
      context.addIssue({
        code: "custom",
        path: ["content", "media_type"],
        message: "artifact_inspector_intake_diagnostic_media_type_mismatch",
      });
    }
  });

const bureaucraticGenreSchema = z.enum([
  "postanova_kmu",
  "zakonoproekt",
  "expert_vysnovok",
  "analitichna_zapyska",
]);

const bureaucraticTemplateRefSchema = z.object({
  id: z.string(),
  version: z.string(),
  genre: bureaucraticGenreSchema,
  jurisdiction: z.string(),
  locale: z.string(),
  legal_review_status: z.enum([
    "pending_external_review",
    "approved",
    "rejected",
  ]),
});

const bureaucraticAuthorshipSchema = z.object({
  author: z.string(),
  author_role: z.string(),
  agent_version: z.string().nullable().optional(),
  timestamp: z.string().nullable().optional(),
  reviewed_by_human: z.boolean(),
});

const bureaucraticBlockSchema: z.ZodType = z.lazy(() =>
  z.object({
    id: z.string(),
    kind: z.enum([
      "header",
      "requisites",
      "preamble",
      "legal_basis",
      "section",
      "article",
      "clause",
      "subclause",
      "paragraph",
      "list",
      "table",
      "quantity",
      "annex",
      "signature",
      "appendix",
    ]),
    title: z.string().nullable().optional(),
    text: z.string().nullable().optional(),
    level: z.number(),
    number: z.string().nullable().optional(),
    items: z.array(z.string()).optional(),
    quantity: quantityValueSchema.nullable().optional(),
    epistemic_origin: z.enum([
      "evidence_filled",
      "model_generated",
      "operator_filled",
      "imported",
    ]),
    authorship: bureaucraticAuthorshipSchema,
    provenance: z.array(lineageCompactSummaryItemSchema).optional(),
    raw_source_refs: z.array(z.string()).optional(),
    children: z.array(bureaucraticBlockSchema).optional(),
    metadata: z.record(z.string(), z.unknown()).optional(),
  }),
);

export const bureaucraticDocumentSchema = z.object({
  id: z.string(),
  packet_id: z.string(),
  genre: bureaucraticGenreSchema,
  jurisdiction: z.string(),
  template: bureaucraticTemplateRefSchema,
  status: z.enum(["draft", "signed_external", "archived"]),
  title: z.string(),
  language: z.string(),
  watermark: z.string(),
  render_timestamp: z.string(),
  packet_hash: z.string(),
  temporal_scope: temporalScopeSchema,
  trust_view: z.boolean(),
  blocks: z.array(bureaucraticBlockSchema),
  annexes: z.array(bureaucraticBlockSchema),
  epistemic_summary: z.object({
    evidence_filled: z.number(),
    model_generated: z.number(),
    operator_filled: z.number(),
    imported: z.number(),
  }),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

type CapabilityFeaturePayload = components["schemas"]["CapabilityFeatureInfo"];
export type CapabilityManifestPayload =
  components["schemas"]["CapabilityManifestResponse"];

const capabilityFeatureSchema = z.object({
  key: z.string(),
  label: z.string(),
  description: z.string(),
  category: z.string(),
  enabled: z.boolean().default(true),
  stage: z.enum(["active", "planned", "deferred"]).default("active"),
});

const capabilityExecutionPolicySchema = z
  .object({
    auto_materialization: z.boolean(),
    multimodel_nl: z.boolean(),
    producer_ref: z.string().min(1),
    required_preflight: z.boolean(),
  })
  .strict();

const authOrganizationActionSchema = z.object({
  permission: z.string().min(1),
  effect: z.enum(["allow", "deny"]),
  resource_kind: z.string().nullable(),
  resource_id: z.string().nullable(),
  status: z.enum([
    "allowed",
    "denied",
    "review_required",
    "contested",
    "revoked",
  ]),
  reason: z.string(),
});

const authOrganizationAppointmentSchema = z
  .object({
    appointment_id: z.string().min(1),
    revision: z.number().int().positive(),
    subject: z.string().min(1),
    issuer: z.string().min(1),
    tenant_id: z.string().min(1),
    cell_id: z.string().min(1),
    document_sha256: z.string().min(1),
    // Accept this optional wire field, then remove it so source text never enters the UI payload.
    selected_fragment: z.string().nullable().optional(),
    source_id: z.string().nullable(),
    effective_at: z.string(),
    expires_at: z.string(),
    recorded_at: z.string(),
    reason: z.string(),
    verifier: z.string().nullable(),
    status: z.enum(["verified", "review_required", "revoked"]),
    actions: z.array(authOrganizationActionSchema),
  })
  .transform(
    ({ selected_fragment: _selectedFragment, ...appointment }) => appointment,
  );

const authOrganizationAuthoritySchema = z.object({
  membership_revision: z.number().int().positive(),
  source_revision: z.number().int().nonnegative(),
  membership_source: z.string().nullable(),
  group_ids: z.array(z.string().min(1)),
  action_status: z.record(z.string(), z.string()),
  appointments: z.array(authOrganizationAppointmentSchema),
});

const authMeSchemaInternal = z.object({
  control_actor_ref: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  meta: apiMetaSchema,
  auth_session_revision: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/)
    .nullable()
    .optional(),
  user_id: z.string(),
  display_name: z.string(),
  tenant_id: z.string(),
  principal_type: z.enum(["anonymous", "service", "user"]).default("user"),
  cell_id: z.string().nullable().optional(),
  roles: z.array(z.string()).default([]),
  permissions: z.array(z.string()).default([]),
  mfa_verified: z.boolean().default(false),
  feature_overrides: z.record(z.string(), z.boolean()).default({}),
  organization_authority: authOrganizationAuthoritySchema.nullable().optional(),
});

export const capabilityManifestSchema = z.object({
  meta: apiMetaSchema,
  runtime_api_version: z.string().default("1.0.0"),
  shell_flavor: z.string().default("atlas"),
  default_execution_profile: z
    .enum(["dev", "research", "governed", "production"])
    .default("dev"),
  default_locale: z.enum(["en", "uk"]).default("en"),
  supported_execution_profiles: z
    .array(z.enum(["dev", "research", "governed", "production"]))
    .default(["dev", "research", "governed", "production"]),
  supported_locales: z.array(z.enum(["en", "uk"])).default(["en", "uk"]),
  state_store_backend: z.string().default("sqlite"),
  worker_backend: z.string().default("embedded"),
  security_posture: z.record(z.string(), z.unknown()).default({}),
  fallback_rules: z
    .looseObject({
      execution_policy: capabilityExecutionPolicySchema.optional(),
    })
    .default({}),
  workspaces: z.array(z.string()).default([]),
  features: z.array(capabilityFeatureSchema).default([]),
  constraints: z.record(z.string(), z.unknown()).default({}),
});

const capabilityTimeSchema = z
  .object({
    freshness: z.enum(["current", "stale", "unknown"]),
    observed_at: z.iso.datetime({ offset: true }),
    valid_from: z.iso.datetime({ offset: true }),
    valid_until: z.iso.datetime({ offset: true }).nullable(),
  })
  .strict()
  .superRefine((time, context) => {
    const comparison =
      time.valid_until === null
        ? null
        : compareExplicitInstants(time.valid_until, time.valid_from);
    if (time.valid_until !== null && (comparison === null || comparison <= 0)) {
      context.addIssue({
        code: "custom",
        path: ["valid_until"],
        message: "valid_until must be after valid_from",
      });
    }
  });

const capabilityDiscoveryPostureSchema = z
  .object({
    freshness_ref: z.string().nullable().optional(),
    producer_ref: z.string(),
    provenance_refs: z.array(z.string()),
    provider_result_digest: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    reason_codes: z.array(z.string()),
    snapshot_ref: z.string().nullable().optional(),
    state: z.enum([
      "discoverable",
      "no_match",
      "producer_missing",
      "producer_unavailable",
      "index_unavailable",
      "index_stale",
      "recall_unmeasured",
      "budget_cutoff",
      "incomplete",
    ]),
    time: capabilityTimeSchema,
  })
  .strict();

const capabilityExecutionPostureSchema = z
  .object({
    conformance_ref: z.string().nullable().optional(),
    discovery_provider_result_digest: z
      .string()
      .regex(/^sha256:[0-9a-f]{64}$/)
      .nullable()
      .optional(),
    operation_ref: z.string().nullable().optional(),
    policy_ref: z.string().nullable().optional(),
    producer_ref: z.string(),
    provenance_refs: z.array(z.string()),
    reason_codes: z.array(z.string()),
    state: z.enum([
      "executable",
      "not_executable",
      "operation_missing",
      "conformance_failed",
      "policy_disabled",
      "producer_missing",
      "execution_blocked",
      "not_established",
    ]),
    time: capabilityTimeSchema,
  })
  .strict();

const capabilityAuthorityPostureSchema = z
  .object({
    authority_purpose: z.string(),
    binding_ref: z.string().nullable().optional(),
    currentness_ref: z.string().nullable().optional(),
    producer_ref: z.string(),
    provenance_refs: z.array(z.string()),
    reason_codes: z.array(z.string()),
    state: z.enum([
      "admitted_authority",
      "candidate_only",
      "producer_missing",
      "bridge_missing",
      "artifact_missing",
      "invalid_source",
      "revalidation_required",
      "authority_blocked",
      "not_established",
    ]),
    time: capabilityTimeSchema,
  })
  .strict();

const searchCandidateSchema = z
  .object({
    authority_boundary: z.record(z.string(), z.unknown()).optional(),
    candidate_ref: z.string(),
    evidence_refs: z.array(z.string()),
    limitation_refs: z.array(z.string()),
    match_mode: z.enum([
      "exact",
      "alias",
      "lexical",
      "semantic",
      "relational",
      "derived",
    ]),
    may_not_use_for: z.array(z.string()),
    score: z.number(),
    source_layer: z.string(),
  })
  .strict();

const searchFrontierSchema = z
  .object({
    actual_cutoff: z.number().nullable().optional(),
    candidates: z.array(searchCandidateSchema),
    completeness_status: z.enum([
      "complete",
      "complete_no_match",
      "recall_unmeasured",
      "budget_cutoff",
      "index_stale",
      "producer_unavailable",
      "producer_missing",
    ]),
    configured_store_path: z.string().nullable().optional(),
    corpus_kind: z.enum([
      "canonical",
      "bounded_surrogate",
      "temp_store",
      "fixture",
    ]),
    corpus_path: z.string(),
    corpus_ref: z.string(),
    corpus_snapshot_hash: z.string(),
    evaluated_count: z.number(),
    incompleteness: z.record(z.string(), z.unknown()).optional(),
    incompleteness_reasons: z.array(z.string()),
    index_freshness: z.record(z.string(), z.unknown()).optional(),
    index_version_refs: z.array(z.string()),
    indexes_used: z.array(z.string()),
    no_hit_frontier: z.array(z.string()),
    query_expansion_traces: z.array(z.record(z.string(), z.unknown())),
    query_plan: z.record(z.string(), z.unknown()).optional(),
    rejected_candidates: z.array(searchCandidateSchema),
    replay_command: z.string(),
    replay_expected_output_hash: z.string(),
    replay_key: z.string(),
    request_ref: z.string(),
    requested_count: z.number(),
    returned_count: z.number(),
    schema_version: z.literal("policyos.core.contracts.search.v1"),
  })
  .strict();

const capabilityDiscoveryItemSchema = z
  .object({
    authoritative_for: z.array(z.string()),
    authority_purpose: z.string(),
    authority_result: capabilityAuthorityPostureSchema,
    capability_ref: z.string(),
    content_digest: z.string(),
    description: z.string(),
    discovery_result: capabilityDiscoveryPostureSchema,
    execution_result: capabilityExecutionPostureSchema,
    label: z.string(),
    may_not_use_for: z.array(z.string()),
    provenance_refs: z.array(z.string()),
    resource_kind: z.enum([
      "method",
      "dataset",
      "source",
      "legal_norm",
      "case",
      "agent",
    ]),
    rule_version: z.string(),
    schema_version: z.literal("policyos.capability_discovery.v1"),
    time: capabilityTimeSchema,
  })
  .strict();

const capabilityDiscoveryRequestSchema = z
  .object({
    audience: z.enum(["REVIEWER", "EXPERT", "MACHINE"]),
    resource_kinds: z.array(
      z.enum(["method", "dataset", "source", "legal_norm", "case", "agent"]),
    ),
    search: z
      .object({
        allowed_modes: z.array(
          z.enum([
            "exact",
            "alias",
            "lexical",
            "semantic",
            "relational",
            "derived",
          ]),
        ),
        authority_purpose: z.string(),
        budget: z.record(z.string(), z.unknown()).optional(),
        construct_refs: z.array(z.string()),
        intent: z.string(),
        query_text: z.string(),
        request_id: z.string(),
        required_layers: z.array(z.string()),
        rule_version: z.string(),
        schema_version: z.literal("policyos.core.contracts.search.v1"),
      })
      .strict(),
  })
  .strict();

export type CapabilityDiscoveryPayload =
  components["schemas"]["CapabilityDiscoveryResponse"];

export const capabilityDiscoveryResponseSchema: z.ZodType<CapabilityDiscoveryPayload> =
  z
    .object({
      audience: z.enum(["REVIEWER", "EXPERT", "MACHINE"]),
      authority_purpose: z.string(),
      frontier: searchFrontierSchema,
      meta: apiMetaSchema,
      provenance_refs: z.array(z.string()),
      request: capabilityDiscoveryRequestSchema,
      request_digest: z.string(),
      results: z.array(capabilityDiscoveryItemSchema),
      rule_version: z.string(),
      schema_version: z.literal("policyos.capability_discovery.v1"),
      time: capabilityTimeSchema,
    })
    .strict();

export const authMeSchema = authMeSchemaInternal;

export const healthSchema = z
  .object({
    meta: apiMetaSchema.nullish(),
    status: z.string().optional(),
    service: z.string().optional(),
    ts: z.string().optional(),
  })
  .catchall(
    z.union([
      z.string(),
      z.number(),
      z.boolean(),
      z.null(),
      z.array(z.unknown()),
      z.record(z.string(), z.unknown()),
    ]),
  );

export const runsListSchema = z.object({
  meta: apiMetaSchema,
  page: cursorPageSchema,
  runs: z.array(runSummarySchema).optional(),
});

export const runDetailsSchema = z
  .object({
    meta: apiMetaSchema,
    temporal_scope: temporalScopeSchema,
    run: runDetailsSchemaInner,
  })
  .strict();

export const runTimelineSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  timeline: runTimelineViewSchema,
});

export const runNodesSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  nodes: z.array(runNodeRecordSchema).optional(),
  notes: z.array(z.string()).optional(),
});

export const runLineageSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  lineage: artifactLineageViewSchema,
});

export const runQuantitiesSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  temporal_scope: temporalScopeSchema,
  quantities: z.array(quantityValueSchema).optional(),
  coverage: z
    .object({
      total: z.number(),
      decision: z.number(),
      telemetry: z.number(),
      layout: z.number(),
      debug: z.number(),
      traced: z.number(),
      untraced: z.number(),
    })
    .optional(),
  entries: z.array(z.record(z.string(), z.unknown())).optional(),
});

const fabricQualityRefSchema = z.object({
  status: z.enum(["passed", "warning", "failed", "unknown_quality"]),
  score: z.number().nullable().optional(),
  report_ref: z.string().nullable().optional(),
  reason_code: z.string().nullable().optional(),
  quality_surface: z.string().nullable().optional(),
  remediation_link: z.string().nullable().optional(),
});

const fabricAccessRefSchema = z.object({
  classification: z.string(),
  pii_tier: z.string(),
  tenant_scope: z.string(),
  redaction: z.enum(["none", "masked", "redacted", "aggregate_only", "denied"]),
  policy_ref: z.string().nullable().optional(),
});

const fabricLineageRefSchema = z
  .object({
    id: z.string(),
    status: z.enum(["verified", "pending", "disputed", "untraced"]),
    hash: z.string().nullable().optional(),
    compact_summary_ref: z.string().nullable().optional(),
    full_graph_ref: z.string().nullable().optional(),
    raw_evidence_refs: z.array(z.string()).optional(),
    export_links: z.record(z.string(), z.string()).optional(),
    reason_code: z.string().nullable().optional(),
    owner: z.string().nullable().optional(),
    tracking_issue: z.string().nullable().optional(),
    artifact_ref: coreArtifactRefSchema.nullable().optional(),
    artifact_ref_provenance: z
      .enum(["run_output_ref", "reader_materialized"])
      .nullable()
      .optional(),
    source_run_id: z.string().nullable().optional(),
  })
  .superRefine((lineage, context) => {
    if (lineage.artifact_ref_provenance && !lineage.artifact_ref) {
      context.addIssue({
        code: "custom",
        message: "artifact_ref_provenance requires artifact_ref",
        path: ["artifact_ref_provenance"],
      });
    }
    if (lineage.artifact_ref && !lineage.artifact_ref.manifest_profile_sha256) {
      context.addIssue({
        code: "custom",
        message: "artifact_ref must select a manifest profile",
        path: ["artifact_ref", "manifest_profile_sha256"],
      });
    }
    if (
      lineage.artifact_ref_provenance === "run_output_ref" &&
      !lineage.source_run_id
    ) {
      context.addIssue({
        code: "custom",
        message: "run_output_ref provenance requires source_run_id",
        path: ["source_run_id"],
      });
    }
  });

const fabricReplayRefSchema = z.object({
  status: z.enum(["replayable", "non_replayable", "unknown"]),
  manifest_ref: z.string().nullable().optional(),
  reason_code: z.string().nullable().optional(),
  source_reason: z.string().nullable().optional(),
  retention_alternative: z.string().nullable().optional(),
});

const fabricTypedGapSchema = z.object({
  status: z.enum([
    "untraced",
    "unknown_quality",
    "restricted",
    "non_replayable",
    "unsupported_temporal_scope",
  ]),
  reason_code: z.string().nullable().optional(),
  owner: z.string().nullable().optional(),
  quality_surface: z.string().nullable().optional(),
  remediation_link: z.string().nullable().optional(),
  access_policy: z.string().nullable().optional(),
  redaction_behavior: z.string().nullable().optional(),
  source_reason: z.string().nullable().optional(),
  retention_alternative: z.string().nullable().optional(),
  capability_endpoint: z.string().nullable().optional(),
});

const fabricDecisionDataSchema = z.object({
  id: z.string(),
  kind: z.enum(["quantity", "authored_text", "fact", "event", "claim"]),
  value: z.record(z.string(), z.unknown()),
  source_contract: z.object({
    id: z.string(),
    version: z.string(),
  }),
  quality: fabricQualityRefSchema,
  lineage: fabricLineageRefSchema,
  access: fabricAccessRefSchema,
  time: temporalRefSchema,
  replay: fabricReplayRefSchema,
  gaps: z.array(fabricTypedGapSchema).optional(),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

export const runFabricDecisionDataSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  source_kind: z.literal("core_run"),
  temporal_scope: temporalScopeSchema,
  decision_data: z.array(fabricDecisionDataSchema).optional(),
  coverage: z
    .object({
      total: z.number(),
      decision: z.number(),
      telemetry: z.number(),
      layout: z.number(),
      debug: z.number(),
      traced: z.number(),
      untraced: z.number(),
      naked_decision_values: z.number(),
      transitional_waivers: z.number(),
    })
    .optional(),
});

export const fabricSourceScorecardsSchema = z.object({
  meta: apiMetaSchema,
  schema_version: z.string(),
  generated_at: z.string().nullable().optional(),
  count: z.number(),
  scorecards: z.record(z.string(), z.record(z.string(), z.unknown())),
});

export const fabricQualityBatchSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  quality_refs: z.record(z.string(), fabricQualityRefSchema),
  coverage: z.record(z.string(), z.unknown()).optional(),
});

export const fabricTrustBatchSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  trust_refs: z.record(
    z.string(),
    z.object({
      quality: fabricQualityRefSchema,
      access: fabricAccessRefSchema,
      lineage: fabricLineageRefSchema,
      replay: fabricReplayRefSchema,
      time: temporalScopeSchema,
      gaps: z.array(fabricTypedGapSchema).optional(),
    }),
  ),
  coverage: z.record(z.string(), z.unknown()).optional(),
});

export const fabricReplaySchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  replay_refs: z.record(z.string(), fabricReplayRefSchema),
  status_counts: z.record(z.string(), z.number()),
  coverage: z.record(z.string(), z.unknown()).optional(),
});

const fabricImpactRecordSchema = z.object({
  subject_id: z.string(),
  subject_kind: z.enum(["lineage", "source_contract", "run", "decision_data"]),
  lineage_status: z.enum(["verified", "pending", "disputed", "untraced"]),
  quality_status: z.string().nullable().optional(),
  replay_status: z.string().nullable().optional(),
  downstream_refs: z.array(z.string()).optional(),
  upstream_refs: z.array(z.string()).optional(),
  affected_decision_data_ids: z.array(z.string()).optional(),
  source_contract_ids: z.array(z.string()).optional(),
  evidence_refs: z.array(z.string()).optional(),
  notes: z.array(z.string()).optional(),
});

export const fabricImpactAnalysisSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  impacts: z.array(fabricImpactRecordSchema).optional(),
  summary: z.record(z.string(), z.unknown()).optional(),
});

export const compareRunsSchema = z.object({
  meta: apiMetaSchema,
  status: z.enum(["computed", "client_computable"]),
  temporal_scope: temporalScopeSchema,
  comparison_frame: comparisonFrameSchema,
  comparability: comparabilityReportSchema,
  deltas: z.array(deltaQuantitySchema).optional(),
});

const compareCandidatePageSchema = cursorPageSchema.extend({
  limit: z.number().int().min(1).max(100),
  cursor: z.string().min(1).nullable().optional(),
  next_cursor: z.string().min(1).nullable().optional(),
  count: z.number().int().nonnegative(),
  total: z.number().int().nonnegative(),
});

export const compareCandidatesSchema = z
  .object({
    meta: apiMetaSchema,
    run_id: z.string(),
    candidates: z.array(compareCandidateSchema),
    page: compareCandidatePageSchema,
    ranking_scope: z.literal("page"),
  })
  .superRefine((payload, context) => {
    if (payload.page.count !== payload.candidates.length) {
      context.addIssue({
        code: "custom",
        path: ["page", "count"],
        message: "Compare-candidate page count must match its returned rows.",
      });
    }
    if (payload.page.count > payload.page.total) {
      context.addIssue({
        code: "custom",
        path: ["page", "total"],
        message: "Compare-candidate page count cannot exceed its total.",
      });
    }
    if (
      payload.page.next_cursor != null &&
      payload.page.next_cursor === payload.page.cursor
    ) {
      context.addIssue({
        code: "custom",
        path: ["page", "next_cursor"],
        message: "Compare-candidate continuation must advance the page.",
      });
    }
  });

export const temporalCapabilitiesSchema = z.object({
  meta: apiMetaSchema,
  capabilities: temporalCapabilitiesViewSchema,
});

export const scenarioListSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  scenarios: z.array(scenarioManifestSchema).optional(),
});

export const scenarioManifestResponseSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  scenario: scenarioManifestSchema,
});

export const scenarioCapabilitiesSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string().nullable().optional(),
  scenario_id: z.string().nullable().optional(),
  temporal_scope: temporalScopeSchema,
  capabilities: z.array(scenarioCapabilitySchema).optional(),
});

export const counterfactualMetricsSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  temporal_scope: temporalScopeSchema,
  scenario: scenarioManifestSchema,
  metrics: z.record(z.string(), counterfactualMetricSchema).optional(),
});

export const runEvidenceContextSchema = z.object({
  meta: apiMetaSchema,
  context: runEvidenceContextViewSchema,
});

export const governanceDebugSchema = z.object({
  meta: apiMetaSchema,
  debug: governanceDebugViewSchema,
});

export const promotionCandidatesSchema = z.object({
  meta: apiMetaSchema,
  candidates: z.array(runEvidencePromotionSchema).default([]),
});

export const promotionDecisionResponseSchema = z.object({
  meta: apiMetaSchema,
  promotion_id: z.string(),
  status: z.enum(["approved", "rejected"]),
  message: z.string(),
  binding_updated: z.boolean().default(false),
});

export const lexSearchRequestSchema = z
  .object({
    query: z.string().min(1).max(2000),
    top_k: z.number().int().min(1).max(100).default(20),
    output_dir: z.string().min(1),
    query_generation_intent: z
      .array(legalQueryGenerationIntentSchema)
      .nullable()
      .optional(),
  })
  .strict();

const legalRelationRefusalSchema = z
  .object({
    code: z.literal("legal_source_relation_verification_not_established"),
    status: z.literal("verification_missing"),
  })
  .strict();

export const lexSearchResponseSchema = z
  .object({
    meta: apiMetaSchema,
    query: z.string(),
    results: z.array(lexSearchResultItemSchema),
    total: z.number().int().nonnegative().nullable(),
    search_status: z.enum([
      "executed",
      "graph_missing",
      "search_failed",
      "relation_verification_missing",
    ]),
    search_mode: z.enum(["text", "vector"]).nullable(),
    vector_refusal_code: z.string().nullable(),
    legal_relation_refusal: legalRelationRefusalSchema.nullable().optional(),
  })
  .refine(
    (outcome) =>
      outcome.search_status === "executed"
        ? outcome.search_mode !== null &&
          outcome.total === outcome.results.length
        : outcome.search_mode === null &&
          outcome.total === null &&
          outcome.results.length === 0,
    "Inconsistent Lex search outcome",
  );

export const lexSearchProfileResponseSchema = z.discriminatedUnion("status", [
  z
    .object({
      meta: apiMetaSchema,
      status: z.literal("available"),
      output_dir: z.string().min(1),
      query_generation_intent: z.array(legalQueryGenerationIntentSchema).min(1),
    })
    .strict(),
  z
    .object({
      meta: apiMetaSchema,
      status: z.literal("refused"),
      output_dir: z.string().min(1),
      refusal_code: z.enum([
        "query_profile_generation_unavailable",
        "query_profile_malformed",
        "selected_generation_unavailable",
      ]),
    })
    .strict(),
]);

export const nodeDebugSchema = z.object({
  meta: apiMetaSchema,
  debug: nodeDebugViewSchema,
});

const feedbackRecordRef = artifactRefSchema.extend({
  artifact_id: z.string().min(1),
  kind: z.string().min(1),
  media_type: z.literal("application/json"),
  manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
});
const feedbackTime = z.iso.datetime({ offset: true });
const feedbackDecisionRef = feedbackRecordRef.extend({
  kind: z.literal("runtime_quality.agent_action_human_decision"),
});
const monitoringConsent = z.object({
  status: z.enum(["scheduled", "approved_pending_cost", "expired", "revoked"]),
  consent_record_ref: feedbackDecisionRef,
  terms: z.object({
    decision_packet_ref: feedbackRecordRef,
    expires_at: feedbackTime,
  }),
  cost_assessment_ref: feedbackRecordRef
    .extend({
      kind: z.literal("scientist.decision_monitoring_cost_assessment"),
    })
    .nullable(),
  revocation_record_ref: feedbackDecisionRef.nullable(),
});

/** Read only the recorded facts needed by the authenticated run inspector. */
export const runFeedbackSnapshotSchema = z.object({
  meta: apiMetaSchema.extend({ generated_at: feedbackTime }),
  feedback: z.object({
    run_id: z.string().min(1),
    decision_packet_ref: artifactRefSchema.nullish(),
    decision_validity: z
      .object({
        reasons: z.array(z.string()).default([]),
        lifecycle: z.object({
          monitoring_consent: monitoringConsent.nullable(),
        }),
      })
      .nullish(),
    readout: z.object({
      status: z.enum([
        "unknown",
        "current",
        "stale",
        "degraded",
        "review_required",
        "superseded",
        "reissued",
        "withdrawn",
        "revoked",
      ]),
      last_checked_at: feedbackTime.nullish(),
      next_actions: z.array(z.string()).default([]),
      limitations: z.array(z.string()).default([]),
      monitoring_subscription_status: z.literal("not_established"),
      actual_cost_status: z.literal("not_established"),
      next_review_at: z.null().optional(),
    }),
  }),
});

export const runErrorsSchema = z.object({
  meta: apiMetaSchema,
  run_id: z.string(),
  errors: z.array(runErrorViewSchema).optional(),
  notes: z.array(z.string()).optional(),
});

export const runAgentsSchema = z.object({
  meta: apiMetaSchema,
  pipeline: agentPipelineViewSchema,
});

export const runWorkflowSchema = z.object({
  meta: apiMetaSchema,
  workflow: runWorkflowViewSchema,
});

export const artifactManifestSchema = z.object({
  meta: apiMetaSchema,
  artifact: artifactManifestValidatedViewSchema,
});

export const artifactContentSchema = z.object({
  meta: apiMetaSchema,
  artifact: artifactContentPreviewSchema,
});

export const artifactSchemaSchema = z.object({
  meta: apiMetaSchema,
  schema: artifactSchemaViewSchema,
});

export const artifactLineageSchema = z.object({
  meta: apiMetaSchema,
  lineage: artifactLineageViewSchema,
});

export const bureaucraticEditableDocxSchema = z
  .object({
    filename: z.string().regex(/^[a-z0-9_-]+\.docx$/u),
    content_type: z.literal(
      "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    content_base64: z.string().min(4),
    content_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    byte_size: z.number().int().positive(),
  })
  .strict();

export const bureaucraticEditablePathSchema = z
  .object({
    block_id: z.literal("operator_note"),
    field: z.literal("text"),
    base_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    language: z.enum(["en", "uk"]),
  })
  .strict();

export type BureaucraticEditablePath = z.infer<
  typeof bureaucraticEditablePathSchema
>;

export const bureaucraticRenderSchema = z
  .object({
    meta: apiMetaSchema,
    document: bureaucraticDocumentSchema,
    editable_docx: bureaucraticEditableDocxSchema.nullable().optional(),
    editable_paths: z.array(bureaucraticEditablePathSchema).default([]),
  })
  .strict()
  .superRefine((rendered, context) => {
    if (
      rendered.document.language !== "en" &&
      rendered.document.language !== "uk"
    ) {
      context.addIssue({
        code: "custom",
        path: ["document", "language"],
        message: "bureaucratic_document_language_unsupported",
      });
    }
    const seen = new Set<string>();
    for (const [index, path] of rendered.editable_paths.entries()) {
      const key = `${path.block_id}.${path.field}`;
      if (seen.has(key)) {
        context.addIssue({
          code: "custom",
          path: ["editable_paths", index],
          message: "bureaucratic_editable_path_duplicate",
        });
      }
      seen.add(key);
      if (path.language !== rendered.document.language) {
        context.addIssue({
          code: "custom",
          path: ["editable_paths", index, "language"],
          message: "bureaucratic_editable_path_language_mismatch",
        });
      }
    }
  });

export type BureaucraticRenderResponse = z.infer<
  typeof bureaucraticRenderSchema
>;

const exactBureaucraticDraftRefSchema = coreArtifactRefSchema.superRefine(
  (ref, context) => {
    if (
      ref.kind !== "runtime.bureaucratic_draft" ||
      ref.media_type !== "application/json" ||
      !/^sha256:[0-9a-f]{64}$/u.test(ref.manifest_profile_sha256 ?? "")
    ) {
      context.addIssue({
        code: "custom",
        message: "bureaucratic_draft_ref_not_exact",
      });
    }
  },
);

const bureaucraticDraftChangeSchema = z
  .object({
    block_id: z.literal("operator_note"),
    field: z.literal("text"),
    before_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    after_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    language: z.enum(["en", "uk"]),
  })
  .strict();

const exactBureaucraticTemplateRefSchema =
  bureaucraticTemplateRefSchema.strict();

const exactBureaucraticDraftChangeSchema = z
  .array(bureaucraticDraftChangeSchema)
  .length(1);

function bureaucraticTemplateRefsMatch(
  left: z.infer<typeof exactBureaucraticTemplateRefSchema>,
  right: z.infer<typeof exactBureaucraticTemplateRefSchema>,
) {
  return (
    left.id === right.id &&
    left.version === right.version &&
    left.genre === right.genre &&
    left.jurisdiction === right.jurisdiction &&
    left.locale === right.locale &&
    left.legal_review_status === right.legal_review_status
  );
}

export const bureaucraticDraftVersionSchema = z
  .object({
    meta: apiMetaSchema,
    draft_ref: exactBureaucraticDraftRefSchema,
    draft_version: z.number().int().positive(),
    schema_version: z.literal("bureaucratic-draft.v1"),
    source_ref: coreArtifactRefSchema,
    source_packet_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    parent_draft_ref: exactBureaucraticDraftRefSchema.nullable().optional(),
    document: bureaucraticDocumentSchema,
    template_ref: exactBureaucraticTemplateRefSchema,
    rule_version_ref: z.null().optional(),
    rule_version_status: z.literal("not_established"),
    changed_fields: exactBureaucraticDraftChangeSchema,
    editable_paths: z.array(bureaucraticEditablePathSchema),
    actor_sub: z.string().min(1),
    actor_role: z.enum(["analyst", "admin"]),
    authored_at: z.iso.datetime({ offset: true }),
    created_at: z.iso.datetime({ offset: true }),
    currentness: z.enum(["current", "stale"]),
    currentness_reason: z.enum([
      "source_profile_matches",
      "source_profile_changed",
      "decision_validity_not_current",
    ]),
    recheck_status: z.enum([
      "selected_source_rechecked",
      "source_profile_changed",
      "decision_validity_not_current",
    ]),
  })
  .strict()
  .superRefine((draft, context) => {
    if (draft.document.language !== "en" && draft.document.language !== "uk") {
      context.addIssue({
        code: "custom",
        path: ["document", "language"],
        message: "bureaucratic_document_language_unsupported",
      });
    }
    if (
      !/^sha256:[0-9a-f]{64}$/u.test(
        draft.source_ref.manifest_profile_sha256 ?? "",
      ) ||
      draft.document.packet_id !== draft.source_ref.artifact_id ||
      `sha256:${draft.document.packet_hash}` !== draft.source_packet_sha256 ||
      !bureaucraticTemplateRefsMatch(
        draft.template_ref,
        draft.document.template,
      ) ||
      draft.document.metadata?.source_manifest_profile_sha256 !==
        draft.source_ref.manifest_profile_sha256
    ) {
      context.addIssue({
        code: "custom",
        path: ["source_ref"],
        message: "bureaucratic_draft_source_binding_invalid",
      });
    }
    if (draft.changed_fields[0]?.language !== draft.document.language) {
      context.addIssue({
        code: "custom",
        path: ["changed_fields", 0, "language"],
        message: "bureaucratic_draft_change_language_mismatch",
      });
    }
    if (
      (draft.currentness === "current" &&
        (draft.currentness_reason !== "source_profile_matches" ||
          draft.recheck_status !== "selected_source_rechecked")) ||
      (draft.currentness === "stale" &&
        !(
          (draft.currentness_reason === "source_profile_changed" &&
            draft.recheck_status === "source_profile_changed") ||
          (draft.currentness_reason === "decision_validity_not_current" &&
            draft.recheck_status === "decision_validity_not_current")
        ))
    ) {
      context.addIssue({
        code: "custom",
        path: ["currentness"],
        message: "bureaucratic_draft_currentness_binding_invalid",
      });
    }
    if (draft.currentness === "stale" && draft.editable_paths.length > 0) {
      context.addIssue({
        code: "custom",
        path: ["editable_paths"],
        message: "bureaucratic_stale_draft_has_editable_paths",
      });
    }
    const seen = new Set<string>();
    for (const [index, path] of draft.editable_paths.entries()) {
      const key = `${path.block_id}.${path.field}`;
      if (seen.has(key)) {
        context.addIssue({
          code: "custom",
          path: ["editable_paths", index],
          message: "bureaucratic_editable_path_duplicate",
        });
      }
      seen.add(key);
      if (path.language !== draft.document.language) {
        context.addIssue({
          code: "custom",
          path: ["editable_paths", index, "language"],
          message: "bureaucratic_editable_path_language_mismatch",
        });
      }
    }
  });

export type BureaucraticDraftVersion = z.infer<
  typeof bureaucraticDraftVersionSchema
>;

export const bureaucraticDraftExportSchema = z
  .object({
    meta: apiMetaSchema,
    draft_ref: exactBureaucraticDraftRefSchema,
    draft_version: z.number().int().positive(),
    schema_version: z.literal("bureaucratic-draft.v1"),
    source_ref: coreArtifactRefSchema,
    source_packet_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    template_ref: exactBureaucraticTemplateRefSchema,
    rule_version_ref: z.null().optional(),
    rule_version_status: z.literal("not_established"),
    changed_fields: exactBureaucraticDraftChangeSchema,
    format: z.enum(["html", "docx"]),
    content_type: z.string().min(1),
    filename: z.string().regex(/^[a-z0-9_-]+\.(html|docx)$/u),
    content: z.string().nullable().optional(),
    content_base64: z.string().min(4).nullable().optional(),
    content_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/u),
    byte_size: z.number().int().positive(),
    currentness: z.literal("current"),
    recheck_status: z.literal("selected_source_rechecked"),
  })
  .strict()
  .superRefine((exported, context) => {
    const hasContent = typeof exported.content === "string";
    const hasBase64 = typeof exported.content_base64 === "string";
    const representationMatches =
      exported.format === "html"
        ? hasContent && !hasBase64
        : !hasContent && hasBase64;
    const mediaTypeMatches =
      exported.format === "html"
        ? /^text\/html(?:;|$)/iu.test(exported.content_type) &&
          exported.filename.endsWith(".html")
        : exported.content_type ===
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document" &&
          exported.filename.endsWith(".docx");
    if (!representationMatches || !mediaTypeMatches) {
      context.addIssue({
        code: "custom",
        path: ["format"],
        message: "bureaucratic_draft_export_representation_invalid",
      });
    }
    if (
      !/^sha256:[0-9a-f]{64}$/u.test(
        exported.source_ref.manifest_profile_sha256 ?? "",
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["source_ref"],
        message: "bureaucratic_draft_export_source_ref_not_exact",
      });
    }
  });

export type BureaucraticDraftExport = z.infer<
  typeof bureaucraticDraftExportSchema
>;

export const bureaucraticExportSchema = z.object({
  meta: apiMetaSchema,
  document_id: z.string(),
  packet_id: z.string(),
  format: z.enum(["html", "pdf", "docx"]),
  content_type: z.string(),
  filename: z.string(),
  content: z.string(),
  metadata: z.record(z.string(), z.unknown()).optional(),
});

export const lineageResponseSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  lineage: lineageGraphViewSchema,
});

const lineageBatchResolutionSchema = z
  .object({
    requested_lineage_id: z.string(),
    resolved_lineage_id: z.string(),
  })
  .strict();

export const lineageBatchResponseSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  lineages: z.array(lineageGraphViewSchema).optional(),
  lineage_resolutions: z
    .array(lineageBatchResolutionSchema)
    .nullable()
    .optional(),
});

export const lineageExportResponseSchema = z.object({
  meta: apiMetaSchema,
  temporal_scope: temporalScopeSchema,
  lineage_id: z.string(),
  format: z.enum(["openlineage", "prov"]),
  payload: z.record(z.string(), z.unknown()),
});

export const humanDecisionDigestSchema =
  HumanDecisionPA2ReplaySelectorStructure.shape.source_ref;
const humanDecisionActionSchema =
  HumanDecisionAllowedDecisionStructure.shape.action;
export const humanDecisionReplaySelectorSchema =
  humanDecisionReplaySelectorStructure;

const humanDecisionGatePrecedence = [
  "invalid_source",
  "artifact_missing",
  "producer_missing",
  "revalidation_required",
  "blocked",
  "available",
] as const;

function humanDecisionSelectorEquals(
  left: z.infer<typeof humanDecisionReplaySelectorSchema> | null | undefined,
  right: z.infer<typeof humanDecisionReplaySelectorSchema> | null | undefined,
) {
  return JSON.stringify(left ?? null) === JSON.stringify(right ?? null);
}

function humanDecisionModesForAction(
  action: z.infer<typeof humanDecisionActionSchema>,
) {
  if (action === "approve") return ["ordinary", "override"] as const;
  if (action === "reject") return ["blocking"] as const;
  return ["ordinary"] as const;
}

function humanDecisionMultisetEquals(left: string[], right: string[]) {
  const sortedLeft = [...left].sort();
  const sortedRight = [...right].sort();
  return (
    sortedLeft.length === sortedRight.length &&
    sortedLeft.every((value, index) => value === sortedRight[index])
  );
}

export const humanDecisionGateResponseSchema =
  humanDecisionGateStructure.superRefine((value, context) => {
    const surfacedCodes = value.reasons.map((reason) => reason.code);
    const expectedStatus =
      value.reasons.length === 0
        ? "available"
        : humanDecisionGatePrecedence.find((status) =>
            value.reasons.some((reason) => reason.status === status),
          );
    if (value.status !== expectedStatus) {
      context.addIssue({
        code: "custom",
        message:
          "human-decision status must match fail-closed reason precedence",
        path: ["status"],
      });
    }
    if (
      value.reason_codes.length !== surfacedCodes.length ||
      value.reason_codes.some((code, index) => code !== surfacedCodes[index])
    ) {
      context.addIssue({
        code: "custom",
        message: "human-decision reason_codes must exactly project reasons",
        path: ["reason_codes"],
      });
    }
    if (value.decision_request) {
      const framingValues = [
        value.decision_request.framing_revision_ref,
        value.decision_request.framing_frame_id,
        value.decision_request.framing_scope_ref,
      ];
      const hasAnyFramingValue = framingValues.some((item) => item != null);
      const hasCompleteFramingValue = framingValues.every(
        (item) => item != null,
      );
      if (hasAnyFramingValue !== hasCompleteFramingValue) {
        context.addIssue({
          code: "custom",
          message: "human-decision framing selector must be complete",
          path: ["decision_request", "framing_revision_ref"],
        });
      }
    }
    if (value.status === "available" && !value.submission) {
      context.addIssue({
        code: "custom",
        message:
          "available human-decision gate requires server submission selectors",
        path: ["submission"],
      });
    }
    if (
      value.status === "available" &&
      (!value.decision_request ||
        !value.mandate ||
        !value.continuation ||
        !value.exposure.exposure_session_ref)
    ) {
      context.addIssue({
        code: "custom",
        message: "available gate requires complete pre-action surfaces",
        path: ["status"],
      });
    }
    if (value.status !== "available" && value.submission) {
      context.addIssue({
        code: "custom",
        message:
          "non-available human-decision gate cannot offer submission selectors",
        path: ["submission"],
      });
    }
    if (
      value.status === "available" &&
      !humanDecisionMultisetEquals(
        value.exposure.completed_artifact_digests,
        value.exposure.required_artifact_digests,
      )
    ) {
      context.addIssue({
        code: "custom",
        message: "available gate requires exact evidence-delivery multiplicity",
        path: ["exposure", "completed_artifact_digests"],
      });
    }
    if (
      value.contestability &&
      (value.contestability.source_ref !== value.source_ref ||
        value.contestability.case_id !== value.decision_request?.case_id)
    ) {
      context.addIssue({
        code: "custom",
        message: "contestability requires exact signed case and source binding",
        path: ["contestability"],
      });
    }
    if (
      value.submission &&
      !humanDecisionSelectorEquals(
        value.submission.selector,
        value.continuation,
      )
    ) {
      context.addIssue({
        code: "custom",
        message:
          "submission selector must equal the verified replay continuation",
        path: ["submission", "selector"],
      });
    }
    if (value.continuation) {
      const selector = value.continuation;
      if (
        selector.source_kind !== value.source_kind ||
        selector.source_ref !== value.source_ref ||
        selector.decision_request_ref !== value.decision_request_ref ||
        selector.decision_request_digest !== value.decision_request_digest ||
        selector.exposure_session_ref !== value.exposure.exposure_session_ref ||
        (selector.source_kind === "agent_action_authority" &&
          selector.action_kind !== value.mandate?.action_kind)
      ) {
        context.addIssue({
          code: "custom",
          message: "replay continuation must remain bound to the resolved gate",
          path: ["continuation"],
        });
      }
      if (
        selector.source_kind === "production_approval" &&
        new Set([
          selector.source_ref,
          selector.basis_ref,
          selector.basis_digest,
        ]).size !== 1
      ) {
        context.addIssue({
          code: "custom",
          message:
            "production replay source and basis selectors must be one signed CAS ref",
          path: ["continuation"],
        });
      }
      const binding = value.decision_request?.five_rights_binding;
      if (
        value.decision_request &&
        binding &&
        (binding.required_information_refs.length === 0 ||
          binding.required_role !== value.decision_request.required_role ||
          binding.decision_rights_matrix_ref !==
            value.decision_request.decision_rights_matrix_ref ||
          binding.required_channel !== value.exposure.channel ||
          binding.required_representation !== value.exposure.representation ||
          !humanDecisionMultisetEquals(
            value.exposure.required_artifact_digests,
            [selector.basis_digest, ...binding.required_information_refs],
          ))
      ) {
        context.addIssue({
          code: "custom",
          message:
            "five-rights binding differs from gate evidence presentation",
          path: ["decision_request", "five_rights_binding"],
        });
      }
    }
    if (value.submission) {
      const offeredActions = value.submission.allowed_decisions.map(
        (decision) => decision.action,
      );
      if (
        !value.decision_request ||
        offeredActions.length !==
          value.decision_request.available_actions.length ||
        offeredActions.some(
          (action, index) =>
            action !== value.decision_request?.available_actions[index],
        ) ||
        new Set(offeredActions).size !== offeredActions.length
      ) {
        context.addIssue({
          code: "custom",
          message: "submission actions must exactly match the signed request",
          path: ["submission", "allowed_decisions"],
        });
      }
      value.submission.allowed_decisions.forEach((decision, index) => {
        const expectedModes = humanDecisionModesForAction(decision.action);
        if (
          decision.decision_modes.length !== expectedModes.length ||
          decision.decision_modes.some(
            (mode, modeIndex) => mode !== expectedModes[modeIndex],
          )
        ) {
          context.addIssue({
            code: "custom",
            message: "decision modes must match the server action lattice",
            path: ["submission", "allowed_decisions", index, "decision_modes"],
          });
        }
      });
    }
  });

export const humanDecisionReviewEffectivenessSchema = z
  .object({
    advisory_signal_codes: z.array(z.string().min(1)),
    approval_count: z.number().int().nonnegative(),
    audit_predicate_provenance: z.literal("institutionally_supplied"),
    audit_read_error_count: z.number().int().nonnegative(),
    authoritative_for: z.array(
      z.enum([
        "review_effectiveness_measurement",
        "future_policy_calibration",
        "reviewer_load_observability",
      ]),
    ),
    authorization_allow_count: z.number().int().nonnegative(),
    blocking_count: z.number().int().nonnegative(),
    blocking_permitted: z.literal(false),
    candidate_human_decision_count: z.number().int().nonnegative(),
    completed_human_decision_count: z.number().int().nonnegative(),
    coverage_claim_scope: z.literal("retained_trail_bytes_only"),
    coverage_status: z.enum(["complete", "incomplete"]),
    dissent_count: z.number().int().nonnegative(),
    duplicate_authorization_request_count: z.number().int().nonnegative(),
    duplicate_record_event_count: z.number().int().nonnegative(),
    duplicate_record_request_count: z.number().int().nonnegative(),
    exact_join_count: z.number().int().nonnegative(),
    invalid_authorization_event_count: z.number().int().nonnegative(),
    invalid_record_event_count: z.number().int().nonnegative(),
    malformed_json_line_count: z.number().int().nonnegative(),
    may_not_use_for: z.array(
      z.enum([
        "current_run_closeout_block",
        "publication_block",
        "claim_support_downgrade",
        "authorization_writer_provenance",
        "forensic_tamper_detection",
      ]),
    ),
    measurement_status: z.literal("partial"),
    nonblank_line_count: z.number().int().nonnegative(),
    nonobject_line_count: z.number().int().nonnegative(),
    override_count: z.number().int().nonnegative(),
    parsed_object_count: z.number().int().nonnegative(),
    report_status_effect: z.literal("pass_advisory_only"),
    retained_or_missing_record_count: z.number().int().nonnegative(),
    review_count: z.number().int().nonnegative(),
    review_posture: z.literal("advisory"),
    review_time_established_count: z.literal(0),
    review_time_not_established_count: z.number().int().nonnegative(),
    review_time_status: z.literal("not_established"),
    reviewer_independence_rate: z.number().min(0).max(1).nullable().optional(),
    run_id: z.string().min(1),
    schema_version: z.literal(
      "policyos.runtime.human_decision_review_effectiveness.v1",
    ),
    separation_of_duty_attestation_rate: z
      .number()
      .min(0)
      .max(1)
      .nullable()
      .optional(),
    tenant_scope_unknown_record_event_count: z.number().int().nonnegative(),
    threshold_scope: z.literal("established_signals_only"),
    threshold_status: z.enum(["pass", "warn", "fail"]),
    trail_path_exists: z.boolean(),
    unmatched_authorization_count: z.number().int().nonnegative(),
    unmatched_record_event_count: z.number().int().nonnegative(),
  })
  .strict()
  .superRefine((value, context) => {
    const expectedAuthoritativeFor = [
      "review_effectiveness_measurement",
      "future_policy_calibration",
      "reviewer_load_observability",
    ];
    const expectedDeniedUses = [
      "current_run_closeout_block",
      "publication_block",
      "claim_support_downgrade",
      "authorization_writer_provenance",
      "forensic_tamper_detection",
    ];
    if (
      JSON.stringify(value.authoritative_for) !==
        JSON.stringify(expectedAuthoritativeFor) ||
      JSON.stringify(value.may_not_use_for) !==
        JSON.stringify(expectedDeniedUses)
    ) {
      context.addIssue({
        code: "custom",
        message: "review-effectiveness advisory authority boundary changed",
        path: ["authoritative_for"],
      });
    }
    const complete =
      value.trail_path_exists &&
      value.audit_read_error_count === 0 &&
      value.malformed_json_line_count === 0 &&
      value.nonobject_line_count === 0 &&
      value.invalid_authorization_event_count === 0 &&
      value.invalid_record_event_count === 0 &&
      value.tenant_scope_unknown_record_event_count === 0 &&
      value.unmatched_authorization_count === 0 &&
      value.unmatched_record_event_count === 0 &&
      value.duplicate_authorization_request_count === 0 &&
      value.duplicate_record_request_count === 0 &&
      value.duplicate_record_event_count === 0 &&
      value.retained_or_missing_record_count === 0 &&
      value.candidate_human_decision_count > 0 &&
      value.exact_join_count === value.authorization_allow_count &&
      value.exact_join_count === value.candidate_human_decision_count &&
      value.exact_join_count === value.completed_human_decision_count;
    if (
      value.exact_join_count > value.completed_human_decision_count ||
      value.coverage_status !== (complete ? "complete" : "incomplete")
    ) {
      context.addIssue({
        code: "custom",
        message:
          "review-effectiveness coverage contradicts retained-byte receipts",
        path: ["coverage_status"],
      });
    }
    if (
      value.review_count !== value.completed_human_decision_count ||
      value.review_time_not_established_count !== value.review_count
    ) {
      context.addIssue({
        code: "custom",
        message: "review-effectiveness measurement denominator changed",
        path: ["review_count"],
      });
    }
  });

export const humanDecisionCreateResponseReceiptSchema = z
  .object({
    durable_event_id: z.string().min(1),
    record: z.custom<unknown>(
      (value) =>
        typeof value === "object" && value !== null && !Array.isArray(value),
      { message: "human-decision record readback must be an object" },
    ),
    record_digest: humanDecisionDigestSchema,
    record_ref: humanDecisionDigestSchema,
    reservation_id: z.string().min(1),
    reservation_version: z.number().int().positive(),
    run_id: z.string().min(1),
  })
  .strict()
  .superRefine((value, context) => {
    if (value.record_ref !== value.record_digest) {
      context.addIssue({
        code: "custom",
        message: "human-decision create receipt is not content-bound",
        path: ["record_ref"],
      });
    }
  });

export type HumanDecisionCreateReceipt = z.output<
  typeof humanDecisionCreateResponseReceiptSchema
>;

export type HealthPayload = z.infer<typeof healthSchema>;
export type AuthMePayload = z.infer<typeof authMeSchema>;
export type RunsListPayload = z.infer<typeof runsListSchema>;
export type RunDetailsPayload = z.output<typeof runDetailsSchema>;
export type RunTimelinePayload = z.infer<typeof runTimelineSchema>;
export type RunNodesPayload = z.infer<typeof runNodesSchema>;
export type RunLineagePayload = z.infer<typeof runLineageSchema>;
export type RunQuantitiesPayload = z.infer<typeof runQuantitiesSchema>;
export type RunFabricDecisionDataPayload = z.infer<
  typeof runFabricDecisionDataSchema
>;
export type FabricSourceScorecardsPayload = z.infer<
  typeof fabricSourceScorecardsSchema
>;
export type FabricQualityBatchPayload = z.infer<
  typeof fabricQualityBatchSchema
>;
export type FabricTrustBatchPayload = z.infer<typeof fabricTrustBatchSchema>;
export type FabricReplayPayload = z.infer<typeof fabricReplaySchema>;
export type FabricImpactAnalysisPayload = z.infer<
  typeof fabricImpactAnalysisSchema
>;
export type CompareRunsPayload = z.infer<typeof compareRunsSchema>;
export type CompareCandidatesPayload = z.infer<typeof compareCandidatesSchema>;
export type TemporalCapabilitiesPayload = z.infer<
  typeof temporalCapabilitiesSchema
>;
export type ScenarioListPayload = z.infer<typeof scenarioListSchema>;
export type ScenarioManifestPayload = z.infer<
  typeof scenarioManifestResponseSchema
>;
export type ScenarioCapabilitiesPayload = z.infer<
  typeof scenarioCapabilitiesSchema
>;
export type CounterfactualMetricsPayload = z.infer<
  typeof counterfactualMetricsSchema
>;
export type RunEvidenceContextPayload = z.infer<
  typeof runEvidenceContextSchema
>;
export type GovernanceDebugPayload = z.infer<typeof governanceDebugSchema>;
export type PromotionCandidatesPayload = z.infer<
  typeof promotionCandidatesSchema
>;
export type PromotionDecisionResponsePayload = z.infer<
  typeof promotionDecisionResponseSchema
>;
export type LexSearchRequestPayload = z.infer<typeof lexSearchRequestSchema>;
export type LexSearchResponsePayload = z.infer<typeof lexSearchResponseSchema>;
export type NodeDebugPayload = z.infer<typeof nodeDebugSchema>;
export type RunErrorsPayload = z.infer<typeof runErrorsSchema>;
export type RunAgentsPayload = z.infer<typeof runAgentsSchema>;
export type RunWorkflowPayload = z.infer<typeof runWorkflowSchema>;
export type ArtifactManifestPayload = z.infer<typeof artifactManifestSchema>;
export type ArtifactContentPayload = z.infer<typeof artifactContentSchema>;
export type DistributionalHistogramPreview = z.infer<
  typeof distributionalHistogramPreviewSchema
>;
export type ArtifactSchemaPayload = z.infer<typeof artifactSchemaSchema>;
export type ArtifactLineagePayload = z.infer<typeof artifactLineageSchema>;
export type BureaucraticRenderPayload = z.infer<
  typeof bureaucraticRenderSchema
>;
export type BureaucraticExportPayload = z.infer<
  typeof bureaucraticExportSchema
>;
export type LineagePayload = z.infer<typeof lineageResponseSchema>;
export type LineageBatchPayload = z.infer<typeof lineageBatchResponseSchema>;
export type LineageExportPayload = z.infer<typeof lineageExportResponseSchema>;
export type HumanDecisionGatePayload = z.infer<
  typeof humanDecisionGateResponseSchema
>;
export type HumanDecisionReviewEffectivenessPayload = z.infer<
  typeof humanDecisionReviewEffectivenessSchema
>;

const predictiveCalibrationArtifactRefSchema = z
  .object({
    artifact_id: z.string().regex(/^sha256:[0-9a-f]{64}$/),
    kind: z.string().min(1),
    media_type: z.string().min(1),
    manifest_profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  })
  .strict();

const predictiveCalibrationJsonArtifactRefSchema =
  predictiveCalibrationArtifactRefSchema.extend({
    media_type: z.literal("application/json"),
  });

const predictiveCalibrationIntervalSupportSchema = z
  .object({
    bundle_ref: predictiveCalibrationJsonArtifactRefSchema.extend({
      kind: z.literal("ir.forecasting_uncertainty_bundle"),
    }),
    observed_source_ref: predictiveCalibrationJsonArtifactRefSchema.extend({
      kind: z.literal("fabric.data_snapshot"),
    }),
    method_fqn: z.literal("forecasting.univariate.exponential_smoothing@1.0.0"),
    target_metric: z.string().min(1).max(200),
    estimand: z.literal("predictive_interval_coverage").optional(),
    nominal_coverage: z.number().gt(0).lt(1),
    forecast_profile_member_ref: predictiveCalibrationJsonArtifactRefSchema
      .extend({ kind: z.literal("runtime.forecast_profile_member") })
      .nullish(),
    measurement_unit: z.string().min(1).nullish(),
  })
  .strict();

const predictiveCalibrationOutcomeRelationRefSchema =
  predictiveCalibrationJsonArtifactRefSchema.extend({
    kind: z.literal("runtime.forecast_outcome_level_relation"),
  });

const predictiveCalibrationObservedSeriesCoverageSchema = z
  .object({
    holdout_numerator: z.number().int().nonnegative(),
    holdout_denominator: z.number().int().positive(),
    holdout_coverage: z.number().min(0).max(1),
    estimand: z.literal("predictive_interval_coverage"),
    evidence_status: z.literal("recomputed"),
    authority_scope: z.literal("predictive_only"),
  })
  .strict()
  .refine(
    (coverage) =>
      coverage.holdout_numerator <= coverage.holdout_denominator &&
      coverage.holdout_coverage ===
        coverage.holdout_numerator / coverage.holdout_denominator,
    "Observed series coverage must use the recomputed holdout counts",
  );

const predictiveCalibrationOutcomeLevelSupportSchema = z
  .object({
    relation_ref: predictiveCalibrationOutcomeRelationRefSchema,
    target_variable: z.string().min(1),
    n4_metric_id: z.string().min(1),
    observed_target_metric: z.string().min(1),
    measurement_unit: z.string().min(1),
    observed_series_scope: calendarObservationScopeSchema,
    holdout_years: z.array(z.number().int().min(1).max(9999)).min(1),
    authority_scope: z.literal("predictive_only"),
    issuer_status: z.literal("not_established"),
    source_time_status: z.literal("not_established"),
    population_scope_status: z.literal("not_established"),
    counterfactual_credibility: z.literal("not_established"),
  })
  .strict()
  .refine((support) => {
    const scope = support.observed_series_scope;
    const start = Number(scope.period_start.slice(0, 4));
    const end = Number(scope.period_end.slice(0, 4));
    const first = support.holdout_years[0];
    return (
      scope.period_start <= scope.period_end &&
      first !== undefined &&
      support.holdout_years.every(
        (year, index) => year === first + index && year >= start && year <= end,
      )
    );
  }, "Outcome level support must use the selected consecutive holdout years");

const predictiveCalibrationObservedOutcomeLevelSchema = z.discriminatedUnion(
  "status",
  [
    z
      .object({
        status: z.literal("matched_candidate"),
        support: predictiveCalibrationOutcomeLevelSupportSchema,
      })
      .strict(),
    z.object({ status: z.literal("not_established") }).strict(),
  ],
);

// These are declared wire locators, not resolved or verified calibration evidence.
const predictiveCalibrationEvidenceLocatorSchema = z.union([
  z
    .string()
    .min(1)
    .refine((value) => value === value.trim(), {
      message: "Evidence reference must not be empty or padded",
    }),
  predictiveCalibrationArtifactRefSchema,
]);

const predictiveCalibrationAuthorityBoundarySchema = z
  .object({
    boundary_id: z
      .string()
      .regex(/^[a-z][a-z0-9_.-]*$/)
      .nullable()
      .optional(),
    authoritative_for: z.array(z.string()).min(1).max(20),
    may_not_use_for: z.array(z.string()).min(1).max(20),
    source_authority: z.enum([
      "deterministic_producer",
      "governed_config",
      "human_governance",
      "llm_candidate",
      "llm_critic",
      "llm_drafter",
    ]),
    posture: z.enum(["shadow", "advisory", "governed", "production"]),
    rule_version_refs: z.array(z.string()).min(1).max(20),
    evidence_kind: z
      .enum([
        "measurement",
        "derivation",
        "proxy",
        "transport",
        "bounds",
        "simulation",
        "elicitation",
        "incomparable_meet",
      ])
      .nullable()
      .optional(),
    decision_grade: decisionGradeSchema.nullable().optional(),
    evidence_basis: z
      .object({
        // These owner DTO fields carry heterogeneous typed evidence, not authority grants.
        producer_roots: z.array(z.unknown()).max(80).optional(),
        method_refs: z.array(z.string()).max(80).optional(),
        calibration_refs: z
          .array(predictiveCalibrationEvidenceLocatorSchema)
          .max(80)
          .optional(),
        counterexamples_closed: z.array(z.unknown()).max(80).optional(),
      })
      .strict()
      .nullable()
      .optional(),
    known_limits: z.array(z.string()).max(80).optional(),
  })
  .strict()
  .superRefine((boundary, ctx) => {
    if (
      boundary.source_authority.startsWith("llm_") &&
      boundary.posture !== "shadow"
    ) {
      ctx.addIssue({
        code: "custom",
        message: "LLM authority must remain shadow",
      });
    }
    // Match the owner's declaration consistency; parsing never verifies provenance
    // or grants the declared grade/posture any authority in the dashboard.
    if (
      boundary.evidence_kind === "simulation" &&
      simulationGradeRequiresCalibration(boundary.decision_grade) &&
      !boundary.evidence_basis?.calibration_refs?.length
    ) {
      ctx.addIssue({
        code: "custom",
        message:
          "Simulation boundary is missing declared calibration references",
      });
    }
  });

const predictiveCalibrationS10Schema = z
  .object({
    calibration_status: z.enum([
      "pass",
      "limit",
      "blocked",
      "not_applicable_non_observable",
      "insufficient_history",
    ]),
    forecast_tier: z.string().min(1).max(120),
    counterfactual_credibility: z.literal("not_established"),
    numerator: z.number().int().nonnegative().nullable(),
    denominator: z.number().int().nonnegative().nullable(),
    observed_pass_rate: z.number().min(0).max(1).nullable(),
    calibration_record_ref: z.string().nullable(),
    interval_support: predictiveCalibrationIntervalSupportSchema.nullish(),
    observed_series_coverage:
      predictiveCalibrationObservedSeriesCoverageSchema.optional(),
    outcome_binding_status: z.literal("not_established").nullable().optional(),
    limitation_refs: z.array(z.string()).optional(),
    authority_boundary: predictiveCalibrationAuthorityBoundarySchema
      .nullable()
      .optional(),
    may_not_use_for: z.array(z.string()).min(1).max(20).nullable().optional(),
  })
  .strict();

const predictiveCalibrationAssociationV5 =
  "polisyos.runtime.predictive_calibration_association.v5";
const predictiveCalibrationAssociationV6 =
  "polisyos.runtime.predictive_calibration_association.v6";
const predictiveCalibrationAssociationV7 =
  "polisyos.runtime.predictive_calibration_association.v7";

/** Identify wire versions that can distinguish unavailable observations. */
export function supportsPredictiveCalibrationSourceReconciliation(
  schemaVersion: string | undefined,
): boolean {
  return (
    schemaVersion === predictiveCalibrationAssociationV5 ||
    schemaVersion === predictiveCalibrationAssociationV6 ||
    schemaVersion === predictiveCalibrationAssociationV7
  );
}

const predictiveCalibrationAssociationSchema = z
  .object({
    schema_version: z.enum([
      "polisyos.runtime.predictive_calibration_association.v2",
      "polisyos.runtime.predictive_calibration_association.v3",
      "polisyos.runtime.predictive_calibration_association.v4",
      predictiveCalibrationAssociationV5,
      predictiveCalibrationAssociationV6,
      predictiveCalibrationAssociationV7,
    ]),
    event_id: z.string().min(1),
    intent_id: z.string().min(1).max(120),
    request_sha256: z.string().regex(/^[0-9a-f]{64}$/),
    run_id: z.string().min(1),
    control_run_id: z.string().min(1),
    job_id: z.string().min(1),
    tenant_id: z.string().min(1),
    cell_id: z.string().min(1),
    run_manifest_ref: predictiveCalibrationArtifactRefSchema,
    candidate_source_ref: predictiveCalibrationArtifactRefSchema,
    observed_source_ref: predictiveCalibrationArtifactRefSchema,
    model_spec_ref: predictiveCalibrationArtifactRefSchema,
    policy_spec_ref: predictiveCalibrationArtifactRefSchema,
    calibration_rule_ref: predictiveCalibrationArtifactRefSchema,
    backtest_report_ref: predictiveCalibrationArtifactRefSchema,
    empirical_evidence_ref: predictiveCalibrationArtifactRefSchema,
    uncertainty_bundle_ref: predictiveCalibrationArtifactRefSchema,
    value_data_profile_ref: predictiveCalibrationArtifactRefSchema
      .nullable()
      .optional(),
    forecast_profile_member_ref: predictiveCalibrationArtifactRefSchema
      .nullable()
      .optional(),
    profile_join_status: z
      .enum(["joined_candidate", "profileless_legacy"])
      .optional(),
    observed_outcome_relation_ref:
      predictiveCalibrationOutcomeRelationRefSchema.optional(),
    assessment: z.literal("limited"),
    authority_scope: z.literal("predictive_only"),
    issuer_status: z.literal("not_established"),
    source_time_status: z.literal("not_established"),
    population_scope_status: z.literal("not_established"),
    counterfactual_credibility_status: z.literal("not_established"),
    observed_numerator: z.number().int().nonnegative().nullable(),
    observed_denominator: z.number().int().positive().nullable(),
    observed_hit_rate: z.number().min(0).max(1).nullable(),
    nominal_confidence_level: z.number().gt(0).lt(1).nullable(),
    owner_suitability: z.enum(["supported", "limited", "blocked"]),
    s10: predictiveCalibrationS10Schema,
    evidence_reason_codes: z.array(z.string()),
    may_not_use_for: z.array(z.string()).min(1).max(40),
    created_at: z.iso.datetime({ offset: true }),
  })
  .strict()
  .superRefine((association, ctx) => {
    const reject = (message: string) =>
      ctx.addIssue({ code: "custom", message });
    const isOutcomeLevelVersion =
      association.schema_version === predictiveCalibrationAssociationV7;
    const supportsInterval =
      association.schema_version === predictiveCalibrationAssociationV6 ||
      isOutcomeLevelVersion;
    const supportsUnavailableObservations =
      supportsPredictiveCalibrationSourceReconciliation(
        association.schema_version,
      );
    const sourceUnavailable = association.evidence_reason_codes.includes(
      "backtest_source_not_established",
    );
    const observed = [
      association.observed_numerator,
      association.observed_denominator,
      association.observed_hit_rate,
    ];
    if (
      supportsUnavailableObservations &&
      sourceUnavailable &&
      observed.some((value) => value !== null)
    ) {
      reject("Unavailable observations cannot carry numeric claims");
    }
    if (observed.some((value) => value === null)) {
      if (observed.some((value) => value !== null)) {
        reject("Observed values must be a complete tuple");
      }
      if (
        !supportsUnavailableObservations ||
        !sourceUnavailable ||
        !association.s10.limitation_refs?.includes(
          "s10://calibration/fail-closed/backtest_source_not_established",
        )
      ) {
        reject(
          "Unavailable observations require the current source limitation",
        );
      }
      if (
        association.owner_suitability !== "limited" ||
        association.s10.calibration_status !== "blocked" ||
        association.s10.forecast_tier !== "blocked" ||
        association.s10.calibration_record_ref !== null ||
        association.s10.numerator !== null ||
        association.s10.denominator !== null ||
        association.s10.observed_pass_rate !== null
      ) {
        reject("Unavailable observations cannot carry calibration claims");
      }
    }
    const profile = association.value_data_profile_ref;
    const member = association.forecast_profile_member_ref;
    if (Boolean(profile) !== Boolean(member)) {
      reject("Value profile and forecast member must be selected together");
    }
    if (profile && member) {
      if (
        association.profile_join_status !== "joined_candidate" ||
        profile.kind !== "runtime.value_data_profile" ||
        member.kind !== "runtime.forecast_profile_member" ||
        profile.media_type !== "application/json" ||
        member.media_type !== "application/json"
      ) {
        reject("Invalid selected forecast profile binding");
      }
    } else if (
      association.profile_join_status !== undefined &&
      association.profile_join_status !== "profileless_legacy"
    ) {
      reject("Profileless association cannot claim a profile join");
    }

    const interval = association.s10.interval_support;
    if (
      (!supportsInterval && interval !== undefined) ||
      (interval &&
        (!sameCoreArtifactRefView(
          interval.bundle_ref,
          association.uncertainty_bundle_ref,
        ) ||
          !sameCoreArtifactRefView(
            interval.observed_source_ref,
            association.observed_source_ref,
          ) ||
          (member == null
            ? interval.forecast_profile_member_ref != null
            : !sameCoreArtifactRefView(
                interval.forecast_profile_member_ref,
                member,
              )) ||
          (member == null) !== (interval.measurement_unit == null) ||
          interval.nominal_coverage !== association.nominal_confidence_level))
    ) {
      reject("Invalid selected forecast interval binding");
    }

    if (
      (association.observed_outcome_relation_ref !== undefined &&
        (!isOutcomeLevelVersion || member == null)) ||
      (association.s10.observed_series_coverage !== undefined &&
        (!isOutcomeLevelVersion ||
          interval == null ||
          association.evidence_reason_codes.length !== 1 ||
          !sourceUnavailable))
    ) {
      reject("Invalid selected observed series coverage or outcome relation");
    }

    // v2 retains its historical diagnostic shape.
    if (
      association.schema_version !==
      "polisyos.runtime.predictive_calibration_association.v2"
    ) {
      const s10 = association.s10;
      if (
        s10.outcome_binding_status !== "not_established" ||
        !s10.limitation_refs?.includes(
          "s10://calibration/fail-closed/n4_outcome_target_binding_not_established",
        ) ||
        s10.forecast_tier !== "blocked" ||
        !s10.authority_boundary ||
        !s10.may_not_use_for ||
        JSON.stringify(s10.authority_boundary.may_not_use_for) !==
          JSON.stringify(s10.may_not_use_for) ||
        JSON.stringify(association.may_not_use_for) !==
          JSON.stringify(s10.may_not_use_for)
      ) {
        reject("Missing or inconsistent N4 outcome authority boundary");
      }
    }
  });

export const predictiveCalibrationResponseSchema = z
  .object({
    meta: z
      .object({
        request_id: z.string().min(1),
        generated_at: z.iso.datetime({ offset: true }),
        source_kinds: z.array(z.literal("core_run")),
      })
      .strict(),
    association_ref: predictiveCalibrationArtifactRefSchema,
    association: predictiveCalibrationAssociationSchema,
    observed_outcome_level:
      predictiveCalibrationObservedOutcomeLevelSchema.optional(),
  })
  .strict()
  .superRefine((response, ctx) => {
    const { association, observed_outcome_level: outcome } = response;
    const isOutcomeLevelVersion =
      association.schema_version === predictiveCalibrationAssociationV7;
    const support =
      outcome?.status === "matched_candidate" ? outcome.support : null;
    const interval = association.s10.interval_support;
    if (
      isOutcomeLevelVersion !== (outcome !== undefined) ||
      (support !== null &&
        (!sameCoreArtifactRefView(
          support.relation_ref,
          association.observed_outcome_relation_ref,
        ) ||
          support.holdout_years.length !==
            association.s10.observed_series_coverage?.holdout_denominator ||
          interval == null ||
          support.observed_target_metric !== interval.target_metric ||
          support.measurement_unit !== interval.measurement_unit))
    ) {
      ctx.addIssue({
        code: "custom",
        message: "Invalid outcome level projection",
      });
    }
  });
