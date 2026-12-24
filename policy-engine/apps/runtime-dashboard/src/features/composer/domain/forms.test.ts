import {
  buildNaturalLanguageLaunchRequest,
  buildWorkflowLaunchRequest,
  modelProfileRecipientEndpoint,
  naturalLanguageLaunchSchema,
  workflowLaunchDraftSchema,
  workflowLaunchSchema,
} from "./forms";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";

const VALID_ARTIFACT_ID = `sha256:${"a".repeat(64)}`;
const OPENAI_PROFILE: ModelProfileInfo = {
  base_url: "https://api.openai.test/v1",
  capabilities: ["chat"],
  description: "Test profile",
  display_name: "Test model",
  enabled: true,
  input_cost_per_mtoken_usd: 0.4,
  model_id: "openai/gpt-5.4",
  output_cost_per_mtoken_usd: 1.2,
  profile_id: "openai_primary",
  provider: "openai",
  tags: [],
};
const SAME_MODEL_OTHER_RECIPIENT: ModelProfileInfo = {
  ...OPENAI_PROFILE,
  base_url: "https://proxy.gonka.test/v1",
  profile_id: "gonka_alternative",
  provider: "gonka",
};

describe("composer form schemas and mappers", () => {
  it("builds workflow payload from valid workflow form values", () => {
    const parsed = workflowLaunchSchema.parse({
      dataSourceType: "snapshot",
      dataSourceProfileSha256: "",
      dataSourceRef: VALID_ARTIFACT_ID,
      trinityRef: VALID_ARTIFACT_ID,
      policySpecRef: "",
      modelSpecRef: "",
      executionIntent: "Review blockers first",
      checkpointPolicy: "strict",
      expectedOutputs: [
        { kind: "decision_packet", description: "Decision packet" },
      ],
      governanceConstraints: [
        { scope: "legal", rule: "Surface blockers", severity: "blocker" },
      ],
      customParams: [{ key: "country", value: "UA" }],
    });

    expect(
      buildWorkflowLaunchRequest(parsed, {
        locale: "en",
        preflightEnabled: true,
        autoMaterializationEnabled: false,
      }),
    ).toMatchObject({
      mode: "workflow",
      checkpoint_policy: "strict",
      data_source: { data_snapshot_ref: VALID_ARTIFACT_ID },
      trinity_bundle_ref: VALID_ARTIFACT_ID,
      params: {
        country: "UA",
        operator_intent: "Review blockers first",
      },
    });
  });

  it("preserves only the explicit S2 input as a JSON object", () => {
    const inputParam = "layer2_s2_design_search_input";
    const input = { case_id: "composer-new-case", options: { rounds: 2 } };
    const rows = [
      { key: "control_plane_transition", value: "workspace_loop" },
      {
        key: "workspace_operation_id",
        value: "phase2.refine.layer2_s2_design_search",
      },
    ];
    const values = {
      dataSourceType: "snapshot",
      dataSourceRef: VALID_ARTIFACT_ID,
      trinityRef: "",
      policySpecRef: "",
      modelSpecRef: "",
      executionIntent: "",
      checkpointPolicy: "strict",
      expectedOutputs: [{ kind: "", description: "" }],
      governanceConstraints: [{ scope: "", rule: "", severity: "" }],
      customParams: [
        ...rows,
        { key: inputParam, value: JSON.stringify(input) },
        { key: "run_label", value: '{"name":"district"}' },
      ],
    };
    const context = {
      locale: "en",
      preflightEnabled: true,
      autoMaterializationEnabled: false,
    };

    expect(
      buildWorkflowLaunchRequest(workflowLaunchSchema.parse(values), context)
        .params,
    ).toMatchObject({ [inputParam]: input, run_label: '{"name":"district"}' });

    const profile = `sha256:${"a".repeat(64)}`;
    const selectedWorkspace = workflowLaunchSchema.parse({
      ...values,
      executionIntent: "Would spillover invalidate the staged rollout?",
      dataSourceProfileSha256: profile,
      customParams: [
        ...values.customParams,
        { key: "design_workspace_base_run", value: "R_selected_district" },
        { key: "design_workspace_scenario", value: "counterexample" },
      ],
    });
    expect(
      buildWorkflowLaunchRequest(selectedWorkspace, context),
    ).toMatchObject({
      data_source: {
        data_snapshot_ref: {
          artifact_id: VALID_ARTIFACT_ID,
          kind: "fabric.data_snapshot",
          manifest_profile_sha256: profile,
        },
      },
      params: {
        [inputParam]: input,
        design_workspace_base_run: "R_selected_district",
        design_workspace_scenario: "counterexample",
        operator_intent: "Would spillover invalidate the staged rollout?",
      },
    });

    const emptyObject = workflowLaunchSchema.parse({
      ...values,
      customParams: [...rows, { key: inputParam, value: "{}" }],
    });
    expect(
      buildWorkflowLaunchRequest(emptyObject, context).params?.[inputParam],
    ).toEqual({});

    for (const value of [undefined, "{", "[]", "null", '"text"']) {
      const invalid = {
        ...values,
        customParams:
          value === undefined ? rows : [...rows, { key: inputParam, value }],
      };
      expect(workflowLaunchSchema.safeParse(invalid).success).toBe(false);
      expect(workflowLaunchDraftSchema.safeParse(invalid).success).toBe(true);
    }

    const otherOperation = workflowLaunchSchema.parse({
      ...values,
      customParams: [
        rows[0],
        { key: "workspace_operation_id", value: "phase2.refine.other" },
        { key: inputParam, value: JSON.stringify(input) },
      ],
    });
    expect(
      buildWorkflowLaunchRequest(otherOperation, context).params,
    ).toMatchObject({
      [inputParam]: JSON.stringify(input),
    });
  });

  it("sends the selected full DataViewRequestRef and preserves legacy string calls", () => {
    const profile = `sha256:${"c".repeat(64)}`;
    const selected = workflowLaunchSchema.parse({
      dataSourceType: "view",
      dataSourceRef: VALID_ARTIFACT_ID,
      dataSourceProfileSha256: profile,
      trinityRef: "",
      policySpecRef: "",
      modelSpecRef: "",
      executionIntent: "Use the selected profile-bound request",
      checkpointPolicy: "strict",
      expectedOutputs: [
        { kind: "decision_packet", description: "Decision packet" },
      ],
      governanceConstraints: [
        { scope: "legal", rule: "Surface blockers", severity: "blocker" },
      ],
      customParams: [],
    });

    const typedBody = buildWorkflowLaunchRequest(selected, {
      locale: "en",
      preflightEnabled: true,
      autoMaterializationEnabled: false,
    });
    expect(typedBody.data_source).toEqual({
      data_view_request_ref: {
        artifact_id: VALID_ARTIFACT_ID,
        kind: "ir.data_view_request",
        media_type: "application/json",
        manifest_profile_sha256: profile,
      },
    });

    const { dataSourceProfileSha256: _selectedProfile, ...legacyValues } =
      selected;
    const legacy = workflowLaunchSchema.parse(legacyValues);
    expect(
      buildWorkflowLaunchRequest(legacy, {
        locale: "en",
        preflightEnabled: true,
        autoMaterializationEnabled: false,
      }).data_source,
    ).toEqual({ data_view_request_ref: VALID_ARTIFACT_ID });
  });

  it("refuses malformed supplied profile selectors instead of dropping them", () => {
    const malformed = workflowLaunchSchema.safeParse({
      dataSourceType: "view",
      dataSourceRef: VALID_ARTIFACT_ID,
      dataSourceProfileSha256: "sha256:short",
      trinityRef: "",
      policySpecRef: "",
      modelSpecRef: "",
      executionIntent: "",
      checkpointPolicy: "strict",
      expectedOutputs: [
        { kind: "decision_packet", description: "Decision packet" },
      ],
      governanceConstraints: [
        { scope: "legal", rule: "Surface blockers", severity: "blocker" },
      ],
      customParams: [],
    });

    const malformedIssuePaths = malformed.success
      ? []
      : malformed.error.issues.map((issue) => issue.path.join("."));
    expect(malformed.success).toBe(false);
    expect(malformedIssuePaths).toContain("dataSourceProfileSha256");

    const misplaced = workflowLaunchSchema.safeParse({
      dataSourceType: "snapshot",
      dataSourceRef: VALID_ARTIFACT_ID,
      dataSourceProfileSha256: `sha256:${"f".repeat(64)}`,
      trinityRef: "",
      policySpecRef: "",
      modelSpecRef: "",
      executionIntent: "",
      checkpointPolicy: "strict",
      expectedOutputs: [
        { kind: "decision_packet", description: "Decision packet" },
      ],
      governanceConstraints: [
        { scope: "legal", rule: "Surface blockers", severity: "blocker" },
      ],
      customParams: [],
    });
    expect(misplaced.success).toBe(false);
  });

  it.each(["snapshot", "bindings", "view"] as const)(
    "refuses a malformed %s artifact ID before building a workflow request",
    (dataSourceType) => {
      const result = workflowLaunchSchema.safeParse({
        dataSourceType,
        dataSourceRef: "sha256:short",
        dataSourceProfileSha256:
          dataSourceType === "view" ? VALID_ARTIFACT_ID : "",
        trinityRef: "",
        policySpecRef: "",
        modelSpecRef: "",
        executionIntent: "",
        checkpointPolicy: "strict",
        expectedOutputs: [
          { kind: "decision_packet", description: "Decision packet" },
        ],
        governanceConstraints: [
          { scope: "legal", rule: "Surface blockers", severity: "blocker" },
        ],
        customParams: [],
      });

      expect(result.success).toBe(false);
      expect(
        result.success
          ? []
          : result.error.issues.map((issue) => issue.path.join(".")),
      ).toContain("dataSourceRef");
    },
  );

  it.each(["trinityRef", "policySpecRef", "modelSpecRef"] as const)(
    "refuses a malformed workflow %s instead of forwarding it",
    (field) => {
      const result = workflowLaunchSchema.safeParse({
        dataSourceType: "snapshot",
        dataSourceRef: VALID_ARTIFACT_ID,
        dataSourceProfileSha256: "",
        trinityRef: "",
        policySpecRef: "",
        modelSpecRef: "",
        [field]: "sha256:short",
        executionIntent: "",
        checkpointPolicy: "strict",
        expectedOutputs: [
          { kind: "decision_packet", description: "Decision packet" },
        ],
        governanceConstraints: [
          { scope: "legal", rule: "Surface blockers", severity: "blocker" },
        ],
        customParams: [],
      });

      expect(result.success).toBe(false);
      expect(
        result.success
          ? []
          : result.error.issues.map((issue) => issue.path.join(".")),
      ).toContain(field);
    },
  );

  it("binds the chosen profile when different recipients expose the same model ID", () => {
    const parsed = naturalLanguageLaunchSchema.parse({
      nlRequest: "Assess affordability impacts",
      executionIntent: "Show blockers first",
      domainHint: "labor",
      selectedLlmModels: ["gonka_alternative"],
      maxParallelModels: 4,
      runBudgetUsd: "25",
      perModelBudgetUsd: "",
      maxIterations: 3,
      checkpointPolicy: "lenient",
      nlDataSourceRef: "sha256:snapshot",
      expectedOutputs: [
        { kind: "decision_packet", description: "Decision packet" },
      ],
      governanceConstraints: [
        { scope: "budget", rule: "Stop if over budget", severity: "warning" },
      ],
    });

    const request = buildNaturalLanguageLaunchRequest(parsed, {
      locale: "uk",
      llmProfiles: [OPENAI_PROFILE, SAME_MODEL_OTHER_RECIPIENT],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 3,
      maxIterationsConstraint: 5,
    });
    expect(request).not.toHaveProperty("run_budget_scope");
    expect(request).not.toHaveProperty("candidate_acquisition_intent");
    expect(request).toMatchObject({
      request: "Assess affordability impacts",
      llm_model: "openai/gpt-5.4",
      llm_models: ["openai/gpt-5.4"],
      llm_profile_ids: ["gonka_alternative"],
      max_parallel_models: 1,
      run_budget_usd: 25,
      checkpoint_policy: "lenient",
      data_source: { data_snapshot_ref: "sha256:snapshot" },
    });

    const second = {
      ...OPENAI_PROFILE,
      profile_id: "second",
      model_id: "model-b",
    };
    const third = {
      ...OPENAI_PROFILE,
      profile_id: "third",
      model_id: "model-c",
    };
    const group = {
      ...parsed,
      selectedLlmModels: ["third", "second", "openai_primary"],
    };
    const context = {
      locale: "en",
      llmProfiles: [OPENAI_PROFILE, second, third, SAME_MODEL_OTHER_RECIPIENT],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 2,
      maxIterationsConstraint: 5,
      compareProfiles: true,
    };
    expect(buildNaturalLanguageLaunchRequest(group, context)).toMatchObject({
      llm_model: "model-c",
      llm_models: ["model-c", "model-b", OPENAI_PROFILE.model_id],
      llm_profile_ids: group.selectedLlmModels,
      max_parallel_models: 2,
      run_budget_usd: 25,
    });
    expect(() =>
      buildNaturalLanguageLaunchRequest(group, {
        ...context,
        compareProfiles: false,
      }),
    ).toThrow("model_profile_unavailable");
    for (const ids of [
      ["second", "second"],
      ["openai_primary", "gonka_alternative"],
      ["second", "missing"],
      [...group.selectedLlmModels, "extra"],
    ]) {
      expect(() =>
        buildNaturalLanguageLaunchRequest(
          { ...parsed, selectedLlmModels: ids },
          context,
        ),
      ).toThrow("model_profile_unavailable");
    }
    expect(() =>
      buildNaturalLanguageLaunchRequest(group, {
        ...context,
        llmProfiles: [OPENAI_PROFILE, second, { ...third, enabled: false }],
      }),
    ).toThrow("model_profile_unavailable");
  });

  it("requires one current enabled profile before creating a launch request", () => {
    const value = naturalLanguageLaunchSchema.parse({
      nlRequest: "Assess affordability",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["missing_profile"],
      maxParallelModels: 1,
      runBudgetUsd: "",
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: "",
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "budget", rule: "", severity: "warning" },
      ],
    });
    expect(() =>
      buildNaturalLanguageLaunchRequest(value, {
        locale: "en",
        llmProfiles: [OPENAI_PROFILE],
        preflightEnabled: true,
        autoMaterializationEnabled: true,
        maxParallelConstraint: 1,
        maxIterationsConstraint: 1,
      }),
    ).toThrow("model_profile_unavailable");

    const disabled = { ...OPENAI_PROFILE, enabled: false };
    expect(() =>
      buildNaturalLanguageLaunchRequest(
        { ...value, selectedLlmModels: [OPENAI_PROFILE.profile_id] },
        {
          locale: "en",
          llmProfiles: [disabled],
          preflightEnabled: true,
          autoMaterializationEnabled: true,
          maxParallelConstraint: 1,
          maxIterationsConstraint: 1,
        },
      ),
    ).toThrow("model_profile_unavailable");

    expect(() =>
      buildNaturalLanguageLaunchRequest(
        { ...value, selectedLlmModels: [OPENAI_PROFILE.profile_id] },
        {
          locale: "en",
          llmProfiles: [
            {
              ...OPENAI_PROFILE,
              base_url: "https://provider.test/v1?token=secret",
            },
          ],
          preflightEnabled: true,
          autoMaterializationEnabled: true,
          maxParallelConstraint: 1,
          maxIterationsConstraint: 1,
        },
      ),
    ).toThrow("model_profile_unavailable");
  });

  it("shows only credential-free profile endpoints", () => {
    expect(modelProfileRecipientEndpoint(OPENAI_PROFILE)).toBe(
      "https://api.openai.test/v1",
    );
    expect(
      modelProfileRecipientEndpoint({
        base_url: "https://user:secret@provider.test/v1",
      }),
    ).toBeNull();
    expect(
      modelProfileRecipientEndpoint({
        base_url: "https://provider.test/v1?token=secret",
      }),
    ).toBeNull();
  });

  it.each([
    "hard_total_usd",
    "metered_paid_producers_and_bounded_candidate",
  ] as const)("sends the explicitly selected %s budget scope", (scope) => {
    const parsed = naturalLanguageLaunchSchema.parse({
      nlRequest: "Assess affordability",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 1,
      runBudgetUsd: "12.5",
      runBudgetScope: scope,
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: "",
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "budget", rule: "", severity: "warning" },
      ],
    });
    const body = buildNaturalLanguageLaunchRequest(parsed, {
      locale: "en",
      llmProfiles: [OPENAI_PROFILE],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 1,
      maxIterationsConstraint: 1,
    });
    expect(body.run_budget_scope).toBe(scope);
    expect(body.run_budget_usd).toBe(12.5);
  });

  it("requires a finite explicit amount only for the limited budget scope", () => {
    const base = {
      nlRequest: "Assess affordability",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 1,
      runBudgetUsd: "",
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: "",
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "budget", rule: "", severity: "warning" },
      ],
    };
    const limited = "metered_paid_producers_and_bounded_candidate";
    for (const amount of ["", "   ", "Infinity", "1e309", "-1"]) {
      const result = naturalLanguageLaunchSchema.safeParse({
        ...base,
        runBudgetScope: limited,
        runBudgetUsd: amount,
      });
      expect(result).toMatchObject({
        success: false,
        error: {
          issues: expect.arrayContaining([
            expect.objectContaining({
              path: ["runBudgetUsd"],
              message: "pages.composer.runBudgetScope.limitedBudgetRequired",
            }),
          ]),
        },
      });
    }
    for (const amount of ["0", "5", "12.5"]) {
      expect(
        naturalLanguageLaunchSchema.safeParse({
          ...base,
          runBudgetScope: limited,
          runBudgetUsd: amount,
        }).success,
      ).toBe(true);
    }
    expect(naturalLanguageLaunchSchema.safeParse(base).success).toBe(true);
    expect(
      naturalLanguageLaunchSchema.safeParse({
        ...base,
        runBudgetScope: "hard_total_usd",
      }).success,
    ).toBe(true);
  });

  it("requires explicit limited scope and finite cap for a bounded experiment", () => {
    const base = naturalLanguageLaunchSchema.parse({
      nlRequest: "Assess affordability",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 1,
      runBudgetUsd: "5",
      runBudgetScope: "metered_paid_producers_and_bounded_candidate",
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: "",
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "budget", rule: "", severity: "warning" },
      ],
    });
    const context = {
      locale: "en",
      llmProfiles: [OPENAI_PROFILE],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 1,
      maxIterationsConstraint: 1,
    };
    expect(buildNaturalLanguageLaunchRequest(base, context)).not.toHaveProperty(
      "candidate_acquisition_intent",
    );
    const selected = naturalLanguageLaunchSchema.parse({
      ...base,
      boundedCandidateExperiment: true,
    });
    expect(buildNaturalLanguageLaunchRequest(selected, context)).toMatchObject({
      candidate_acquisition_intent: "bounded_experiment_voi_unknown",
      run_budget_scope: "metered_paid_producers_and_bounded_candidate",
      run_budget_usd: 5,
    });
    for (const change of [
      { runBudgetScope: "" as const },
      { runBudgetScope: "hard_total_usd" as const },
      { runBudgetUsd: "" },
      { runBudgetUsd: "1e309" },
    ]) {
      expect(
        naturalLanguageLaunchSchema.safeParse({ ...selected, ...change })
          .success,
      ).toBe(false);
      expect(() =>
        buildNaturalLanguageLaunchRequest({ ...selected, ...change }, context),
      ).toThrow("candidate_experiment_budget_scope_or_amount_invalid");
    }
  });

  it("keeps predictive basis refs typed, exact, and all-or-none", () => {
    const digest = (char: string) => `sha256:${char.repeat(64)}`;
    const parsed = naturalLanguageLaunchSchema.parse({
      nlRequest: "Compare the selected policy candidate.",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 1,
      runBudgetUsd: "",
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: digest("a"),
      nlDataSourceProfileSha256: digest("b"),
      valueDataProfileArtifactId: digest("c"),
      valueDataProfileSha256: digest("d"),
      valueDataUnitId: "UA",
      modelSpecArtifactId: digest("e"),
      modelSpecProfileSha256: digest("f"),
      policySpecArtifactId: digest("1"),
      policySpecProfileSha256: digest("2"),
      calibrationRuleArtifactId: digest("3"),
      calibrationRuleProfileSha256: digest("4"),
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "candidate", rule: "", severity: "warning" },
      ],
    });
    const body = buildNaturalLanguageLaunchRequest(parsed, {
      locale: "en",
      llmProfiles: [OPENAI_PROFILE],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 1,
      maxIterationsConstraint: 1,
    });

    expect(body.joint_interaction_candidate_intent).toBe(
      "n4_unique_parent_source_members.v1",
    );
    expect(body.data_source).toEqual({
      data_snapshot_ref: {
        artifact_id: digest("a"),
        kind: "fabric.data_snapshot",
        media_type: "application/json",
        manifest_profile_sha256: digest("b"),
      },
    });
    expect(body.value_data_profile_ref).toEqual({
      artifact_id: digest("c"),
      kind: "runtime.value_data_profile",
      media_type: "application/json",
      manifest_profile_sha256: digest("d"),
    });
    expect(body.value_data_unit_id).toBe("UA");
    expect(body.model_spec_ref?.kind).toBe("ir.model_spec");
    expect(body.policy_spec_ref?.kind).toBe("ir.policy_spec");
    expect(body.calibration_rule_ref?.kind).toBe(
      "ir.forecast_calibration_rule",
    );

    expect(
      naturalLanguageLaunchSchema.safeParse({
        ...parsed,
        policySpecProfileSha256: "",
      }).success,
    ).toBe(false);
    expect(
      naturalLanguageLaunchSchema.safeParse({
        ...parsed,
        modelSpecProfileSha256: "sha256:short",
      }).success,
    ).toBe(false);
  });

  it("selects an exact snapshot for an ordinary NL request", () => {
    const digest = (char: string) => `sha256:${char.repeat(64)}`;
    const parsed = naturalLanguageLaunchSchema.parse({
      nlRequest: "Compare the selected source revisions.",
      executionIntent: "",
      domainHint: "custom",
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 1,
      runBudgetUsd: "",
      perModelBudgetUsd: "",
      maxIterations: 1,
      checkpointPolicy: "strict",
      nlDataSourceRef: digest("a"),
      nlDataSourceProfileSha256: digest("b"),
      expectedOutputs: [{ kind: "candidate", description: "" }],
      governanceConstraints: [
        { scope: "candidate", rule: "", severity: "warning" },
      ],
    });
    const context = {
      locale: "en",
      llmProfiles: [OPENAI_PROFILE],
      preflightEnabled: true,
      autoMaterializationEnabled: true,
      maxParallelConstraint: 1,
      maxIterationsConstraint: 1,
    };
    const body = buildNaturalLanguageLaunchRequest(parsed, context);
    expect(body).not.toHaveProperty("joint_interaction_candidate_intent");
    expect(body).not.toHaveProperty("value_data_profile_ref");
    expect(body.data_source).toEqual({
      data_snapshot_ref: {
        artifact_id: digest("a"),
        kind: "fabric.data_snapshot",
        media_type: "application/json",
        manifest_profile_sha256: digest("b"),
      },
    });

    const changedProfile = naturalLanguageLaunchSchema.parse({
      ...parsed,
      nlDataSourceProfileSha256: digest("c"),
    });
    expect(buildNaturalLanguageLaunchRequest(changedProfile, context)).toEqual({
      ...body,
      data_source: {
        data_snapshot_ref: {
          artifact_id: digest("a"),
          kind: "fabric.data_snapshot",
          media_type: "application/json",
          manifest_profile_sha256: digest("c"),
        },
      },
    });
    for (const change of [
      { nlDataSourceRef: "" },
      { nlDataSourceRef: "sha256:short" },
      { nlDataSourceProfileSha256: "sha256:short" },
      { valueDataProfileArtifactId: digest("d") },
    ]) {
      expect(
        naturalLanguageLaunchSchema.safeParse({ ...parsed, ...change }).success,
      ).toBe(false);
    }
  });
});
