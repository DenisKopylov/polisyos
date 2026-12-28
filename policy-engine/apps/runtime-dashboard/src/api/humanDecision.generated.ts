// Generated from HumanDecisionGateResponse in the Runtime OpenAPI snapshot.

import { z } from "zod";

export const HumanDecisionContestabilitySurfaceStructure = z
  .object({
    case_id: z.string().min(1).max(200),
    href: z.string().min(1).max(1000),
    source_ref: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
  })
  .strict();

export const HumanDecisionPA2ReplaySelectorStructure = z
  .object({
    action_kind: z.string().max(120).regex(new RegExp("^[a-z][a-z0-9_.:-]*$")),
    basis_digest: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    basis_ref: z.string().min(1).max(300),
    decision_request_digest: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    decision_request_ref: z.string().min(1).max(300),
    exposure_session_ref: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    operational_authority: z.literal(false),
    presentation_contract_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    principal_binding_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    reviewer_separation_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    source_kind: z.literal("agent_action_authority"),
    source_ref: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
  })
  .strict();

export const HumanDecisionProductionReplaySelectorStructure = z
  .object({
    basis_digest: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    basis_ref: z.string().min(1).max(300),
    decision_request_digest: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    decision_request_ref: z.string().min(1).max(300),
    exposure_session_ref: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    operational_authority: z.literal(false),
    presentation_contract_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    principal_binding_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    reviewer_separation_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    source_kind: z.literal("production_approval"),
    source_ref: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
  })
  .strict();

export const HumanDecisionFiveRightsBindingStructure = z
  .object({
    decision_class_id: z.string().min(1).max(120),
    decision_rights_matrix_ref: z.string().min(1).max(300),
    required_channel: z.enum(["reviewer_console", "governed_review"]),
    required_information_refs: z.array(z.string().min(1)).max(20),
    required_representation: z.literal("full"),
    required_role: z.enum([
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
    schema_version: z.string().min(1),
    time_rule: z.literal(
      "intersection_of_signed_validity_intervals_pre_action",
    ),
  })
  .strict();

export const FiveRightsRequirementStructure = z
  .object({
    right_decision: z.string().min(1).max(300),
    right_format_channel: z.string().min(1).max(300),
    right_information: z.string().min(1).max(500),
    right_person: z.string().min(1).max(300),
    right_time: z.string().min(1).max(300),
    schema_version: z.string().min(1),
  })
  .strict();

export const HumanDecisionFramingRevisionReferenceSurfaceStructure = z
  .object({
    artifact_id: z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    kind: z.literal("runtime.quality.problem_framing_revision"),
    manifest_profile_sha256: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    media_type: z.literal("application/json"),
  })
  .strict();

export const HumanDecisionRequestSurfaceStructure = z
  .object({
    available_actions: z.array(
      z.enum([
        "request_evidence",
        "approve",
        "reject",
        "revise_scope",
        "escalate",
      ]),
    ),
    case_id: z.string().min(1).max(200),
    decidable_until: z.iso.datetime({ offset: true }).nullable().optional(),
    decision_due_at: z.iso.datetime({ offset: true }).nullable().optional(),
    decision_rights_matrix_ref: z.string().min(1).max(300),
    delegation_contract_ref: z.string().min(1).max(300),
    five_rights_binding: HumanDecisionFiveRightsBindingStructure,
    five_rights_requirements: FiveRightsRequirementStructure,
    framing_frame_id: z.string().min(1).max(120).nullable().optional(),
    framing_revision_ref:
      HumanDecisionFramingRevisionReferenceSurfaceStructure.nullable().optional(),
    framing_scope_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
      .nullable()
      .optional(),
    requested_at: z.iso.datetime({ offset: true }),
    required_role: z.enum([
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
  })
  .strict();

export const HumanDecisionExposureSurfaceStructure = z
  .object({
    channel: z.string().min(1).max(160).nullable().optional(),
    completed_artifact_digests: z.array(
      z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    ),
    exposure_session_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
      .nullable()
      .optional(),
    renderer_id: z.string().min(1).max(240).nullable().optional(),
    renderer_version: z.string().min(1).max(80).nullable().optional(),
    representation: z
      .enum(["full", "redacted", "truncated"])
      .nullable()
      .optional(),
    required_artifact_digests: z.array(
      z.string().regex(new RegExp("^sha256:[0-9a-f]{64}$")),
    ),
  })
  .strict();

export const HumanDecisionMandateSurfaceStructure = z
  .object({
    action_kind: z.string().max(120).regex(new RegExp("^[a-z][a-z0-9_.:-]*$")),
    mandate_owner_ref: z.string().min(1).max(300),
    mandate_record_ref: z.string().min(1).max(300),
    operation_id: z.string().min(1).max(200),
    valid_from: z.iso.datetime({ offset: true }),
    valid_until: z.iso.datetime({ offset: true }),
  })
  .strict();

export const HumanDecisionGateReasonStructure = z
  .object({
    code: z.string().min(1).max(160),
    message: z.string().min(1).max(500),
    status: z.enum([
      "invalid_source",
      "artifact_missing",
      "producer_missing",
      "revalidation_required",
      "blocked",
      "available",
    ]),
  })
  .strict();

export const HumanDecisionAllowedDecisionStructure = z
  .object({
    action: z.enum([
      "request_evidence",
      "approve",
      "reject",
      "revise_scope",
      "escalate",
    ]),
    decision_modes: z
      .array(z.enum(["ordinary", "override", "blocking"]))
      .min(1)
      .max(2),
  })
  .strict();

export const HumanDecisionSubmissionSurfaceStructure = z
  .object({
    allowed_decisions: z
      .array(HumanDecisionAllowedDecisionStructure)
      .min(1)
      .max(5),
    operational_authority: z.literal(false),
    selector: z.discriminatedUnion("source_kind", [
      HumanDecisionPA2ReplaySelectorStructure,
      HumanDecisionProductionReplaySelectorStructure,
    ]),
  })
  .strict();

export const humanDecisionGateStructure = z
  .object({
    contestability:
      HumanDecisionContestabilitySurfaceStructure.nullable().optional(),
    continuation: z
      .discriminatedUnion("source_kind", [
        HumanDecisionPA2ReplaySelectorStructure,
        HumanDecisionProductionReplaySelectorStructure,
      ])
      .nullable()
      .optional(),
    decision_request:
      HumanDecisionRequestSurfaceStructure.nullable().optional(),
    decision_request_digest: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
      .nullable()
      .optional(),
    decision_request_ref: z.string().nullable(),
    exposure: HumanDecisionExposureSurfaceStructure,
    governed_action_key: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
      .nullable()
      .optional(),
    mandate: HumanDecisionMandateSurfaceStructure.nullable().optional(),
    operational_authority: z.literal(false),
    reason_codes: z.array(z.string().min(1)),
    reasons: z.array(HumanDecisionGateReasonStructure),
    resolved_at: z.iso.datetime({ offset: true }),
    run_id: z.string().min(1),
    source_kind: z.enum(["agent_action_authority", "production_approval"]),
    source_ref: z
      .string()
      .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
      .nullable()
      .optional(),
    status: z.enum([
      "invalid_source",
      "artifact_missing",
      "producer_missing",
      "revalidation_required",
      "blocked",
      "available",
    ]),
    submission: HumanDecisionSubmissionSurfaceStructure.nullable().optional(),
    tenant_id: z.string().min(1),
    verifier_epoch: z.string().min(1),
  })
  .strict();

export const humanDecisionReplaySelectorStructure =
  humanDecisionGateStructure.shape.continuation.unwrap().unwrap();

// Generated from ArtifactManifestView.migration_history in the Runtime OpenAPI snapshot.

export const artifactManifestMigrationHistorySchema = z
  .object({
    current_authority: z.literal("not_established"),
    event_time: z.iso.datetime({ offset: true }),
    family: z.string().min(1),
    outcome: z.enum(["converted", "blocked", "error"]),
    purpose: z.literal("migration_verification"),
    reason: z.string().nullable(),
    record_time: z.iso.datetime({ offset: true }),
    rule_version: z.string().min(1),
    source_ref: z
      .object({
        artifact_id: z.string(),
        kind: z.string(),
        manifest_profile_sha256: z
          .string()
          .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
          .nullable()
          .optional(),
        media_type: z.string(),
      })
      .strict(),
    source_version: z.string().min(1),
    target_ref: z
      .object({
        artifact_id: z.string(),
        kind: z.string(),
        manifest_profile_sha256: z
          .string()
          .regex(new RegExp("^sha256:[0-9a-f]{64}$"))
          .nullable()
          .optional(),
        media_type: z.string(),
      })
      .strict()
      .nullable(),
    target_version: z.string().min(1),
  })
  .strict();
