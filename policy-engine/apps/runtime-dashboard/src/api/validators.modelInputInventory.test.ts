import {
  runModelInputInitialObservationsSchema,
  runModelInputUseActionsSchema,
} from "./validators";

const hash = (character: string) => `sha256:${character.repeat(64)}`;
const observationRefKinds = {
  basis_ref: "runtime_quality.acquisition_evaluation_basis",
  decision_ref: "runtime_quality.acquisition_evaluation_decision",
  input_ref: "runtime.quality.generic_cycle_simulation_n5_input",
  execution_ref: "runtime.quality.generic_cycle_simulation_n5_execution",
  result_ref: "polisyos.runtime.joint_simulation_result",
  current_method_input_bindings_ref: "foundry.input_bindings",
  model_input_obligation_set_ref: "runtime.quality.model_input_obligation_set",
  context_job_ref: "runtime.quality.cycle_substrate_context_job",
  n4_source_ref: "runtime.generation_source_handoff",
  profile_ref: "runtime.quality.generic_cycle_simulation_profile",
};

function artifactRef(kind: string, character: string) {
  return {
    artifact_id: `artifact-${character}`,
    kind,
    media_type: "application/json",
    manifest_profile_sha256: hash(character),
  };
}

function initialObservation(frontierRef = "frontier-a") {
  return {
    subject_kind: "initial_observation",
    observation_origin: "ordinary_completion",
    execution_job_id: "source-job-1",
    actual_run_id: "actual-run-1",
    source_run_id: "source-run-1",
    frontier_ref: frontierRef,
    frontier_revision: 1,
    ...Object.fromEntries(
      Object.entries(observationRefKinds).map(([field, kind], index) => [
        field,
        artifactRef(kind, "0123456789abcdef"[index]!),
      ]),
    ),
    candidate_content_hash: hash("a"),
    observation_content_hash: hash("b"),
    authority_purpose: "candidate_evaluation_retention_only",
    recorded_predicate_provenance: "recomputed",
    historical_replay_status: "reconciled",
    currentness_status: "not_established",
    observed_admission: false,
    publication_authority: false,
    limitations: ["candidate_observation_only"],
    closure_residuals: ["currentness_not_established"],
  };
}

function observationInventory() {
  return {
    scope: "exact_source_job",
    source_job_id: "source-job-1",
    core_run_id: "core-run-1",
    actual_run_id: "actual-run-1",
    observations: [initialObservation()],
    page: {
      limit: 2,
      cursor: null,
      next_cursor: "next-page",
      count: 2,
      total: 4,
    },
    inventory_status: "limited",
    inventory_truncated: true,
    limitation_codes: ["initial_observation_frontier_inventory_truncated"],
  };
}

describe("model-input inventory projection validators", () => {
  it("accepts only bounded action pages with matching truncation semantics", () => {
    const inventory = {
      run_id: "run-1",
      source_job_id: "source-job-1",
      scope: "discovery_only",
      actions: [{ action_job_id: "action-1", job_state: "completed" }],
      page: {
        limit: 2,
        cursor: null,
        next_cursor: "next-page",
        count: 2,
        total: 4,
      },
      inventory_status: "limited",
      inventory_truncated: true,
      limitation_codes: ["action_inventory_truncated"],
    };

    expect(runModelInputUseActionsSchema.safeParse(inventory).success).toBe(
      true,
    );
    expect(
      runModelInputUseActionsSchema.safeParse({
        ...inventory,
        page: { ...inventory.page, count: 1 },
      }).success,
    ).toBe(false);
  });

  it("binds observations to one source job and requires deterministic frontier order", () => {
    const valid = observationInventory();
    expect(
      runModelInputInitialObservationsSchema.safeParse(valid).success,
    ).toBe(true);
    expect(
      runModelInputInitialObservationsSchema.safeParse({
        ...valid,
        observations: [
          { ...valid.observations[0], execution_job_id: "other-job" },
        ],
      }).success,
    ).toBe(false);
    expect(
      runModelInputInitialObservationsSchema.safeParse({
        ...valid,
        observations: [
          initialObservation("frontier-b"),
          initialObservation("frontier-a"),
        ],
      }).success,
    ).toBe(false);
  });

  it("keeps reconciled observations candidate-only and checks inventory flags", () => {
    const valid = observationInventory();
    const reconciled = {
      ...initialObservation(),
      observation_origin: "historical_reconciliation",
      reconciliation_ref: artifactRef(
        "runtime_quality.generic_model_input_initial_reconciliation",
        "f",
      ),
    };
    expect(
      runModelInputInitialObservationsSchema.safeParse({
        ...valid,
        observations: [reconciled],
      }).success,
    ).toBe(true);
    expect(
      runModelInputInitialObservationsSchema.safeParse({
        ...valid,
        observations: [{ ...reconciled, publication_authority: true }],
      }).success,
    ).toBe(false);
    expect(
      runModelInputInitialObservationsSchema.safeParse({
        ...valid,
        inventory_truncated: false,
      }).success,
    ).toBe(false);
  });
});
