import type {
  PolicyRevision,
  PolicyRevisionPreview,
} from "@/features/runs/api/policyRevision";

function locator(content: string, profile: string) {
  return {
    artifact_id: `sha256:${content.repeat(64)}`,
    manifest_profile_sha256: `sha256:${profile.repeat(64)}`,
  };
}

export const initialPolicyRevision: PolicyRevision = {
  document: {
    schema_version: "policy_revision.document.v1",
    run_id: "R_policy_revision_district_access",
    base_edition: 1,
    base: locator("a", "b"),
    variant_id: "repair-intake",
    stage: "intake",
    district: "north",
    group: "resident",
    channel: "counter",
    title: "Repair intake",
    maximum_wait_days: 2,
  },
  current_edition: 1,
  predecessor_edition: null,
  comparison: locator("c", "d"),
  outcome: {
    selected_cases: 250,
    completed_cases: 180,
    altered_cases: 220,
    latest_projected_completion_on: "2026-01-17",
    limitations: [
      "candidate_timing_requires_process_owner_confirmation",
      "scenario_future_delivery_uses_described_process_assumptions",
    ],
    next_action: "Confirm the scope with the process owner.",
  },
  selected_by: null,
  selected_at: null,
  can_edit: true,
  can_prepare_offline: false,
  authority_purpose: "local_candidate_design",
};

export const issuedPolicyRevision: PolicyRevision = {
  ...initialPolicyRevision,
  document: {
    ...initialPolicyRevision.document,
    base_edition: 2,
    base: locator("e", "f"),
    maximum_wait_days: 20,
  },
  current_edition: 2,
  predecessor_edition: 1,
  comparison: locator("1", "2"),
  outcome: {
    ...initialPolicyRevision.outcome,
    completed_cases: 0,
    latest_projected_completion_on: null,
  },
  selected_by: "editor",
  selected_at: "2026-01-19T12:00:00Z",
};

export const policyRevisionPreview: PolicyRevisionPreview = {
  preview: locator("3", "4"),
  before: initialPolicyRevision.document,
  after: { ...initialPolicyRevision.document, maximum_wait_days: 20 },
  effect: "recalculation",
  selected_cases: 250,
  affected_readers: ["case_reviewer", "decision_reader"],
};
