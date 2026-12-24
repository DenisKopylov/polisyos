import { z } from "zod";

import type { NaturalLanguageRunRequest } from "@/api/hooks/useLaunchNlRun";
import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";
import type { WorkflowRunRequest } from "@/api/hooks/useLaunchRun";

const checkpointPolicySchema = z.enum(["strict", "lenient", "disabled"]);
const manifestProfileSha256Pattern = /^sha256:[0-9a-f]{64}$/u;
const artifactIdPattern = /^sha256:[0-9a-fA-F]{64}$/u;
const s2DesignSearchOperationId = "phase2.refine.layer2_s2_design_search";
const s2DesignSearchInputSchema = z.record(z.string(), z.unknown());
export const DESIGN_SEARCH_INPUT_PARAMETER = "layer2_s2_design_search_input";
const DESIGN_WORKSPACE_BASE_RUN_PARAM = "design_workspace_base_run";
export const DESIGN_SEARCH_INPUT_ERROR =
  "pages.composer.policySearchObjectError";

const workflowArtifactIdSchema = z
  .string()
  .trim()
  .min(1)
  .refine(
    (value) => artifactIdPattern.test(value),
    "pages.composer.artifactIdInvalid",
  );

const optionalWorkflowArtifactIdSchema = z
  .string()
  .trim()
  .refine(
    (value) => value === "" || artifactIdPattern.test(value),
    "pages.composer.artifactIdInvalid",
  );

const paramSchema = z.object({
  key: z.string(),
  value: z.string(),
});

/** Return the credential-free recipient shown alongside one selected profile. */
export function modelProfileRecipientEndpoint(
  profile: Pick<ModelProfileInfo, "base_url">,
): string | null {
  try {
    const endpoint = new URL(profile.base_url);
    if (
      !["http:", "https:"].includes(endpoint.protocol) ||
      endpoint.username ||
      endpoint.password ||
      endpoint.search ||
      endpoint.hash
    ) {
      return null;
    }
    return `${endpoint.origin}${endpoint.pathname.replace(/\/+$/u, "")}`;
  } catch {
    return null;
  }
}

function workflowCustomParams(rows: ParamFormValue[]): Record<string, string> {
  const params: Record<string, string> = {};
  for (const { key, value } of rows) {
    const name = key.trim();
    if (name) params[name] = value;
  }
  return params;
}

function isS2DesignSearchWorkflow(
  params: Readonly<Record<string, unknown>>,
): boolean {
  return (
    params.control_plane_transition === "workspace_loop" &&
    params.workspace_operation_id === s2DesignSearchOperationId
  );
}

/** Whether the workflow selects an owner-installed design workspace base. */
export function hasDesignWorkspaceSelection(rows: ParamFormValue[]): boolean {
  const params = workflowCustomParams(rows);
  return (
    isS2DesignSearchWorkflow(params) &&
    Boolean(params[DESIGN_WORKSPACE_BASE_RUN_PARAM]?.trim())
  );
}

function parseS2DesignSearchInput(value: string): unknown {
  try {
    return JSON.parse(value);
  } catch {
    return undefined;
  }
}

/** Whether the explicit S2 operation lacks its required JSON object. */
export function hasInvalidDesignSearchInput(rows: ParamFormValue[]): boolean {
  const params = workflowCustomParams(rows);
  return (
    isS2DesignSearchWorkflow(params) &&
    !s2DesignSearchInputSchema.safeParse(
      parseS2DesignSearchInput(params[DESIGN_SEARCH_INPUT_PARAMETER] ?? ""),
    ).success
  );
}

const outputSchema = z.object({
  kind: z.string(),
  description: z.string(),
});

const governanceConstraintSchema = z.object({
  scope: z.string(),
  rule: z.string(),
  severity: z.string(),
});

const workflowLaunchFieldsSchema = z.object({
  dataSourceType: z.enum(["snapshot", "bindings", "view"]),
  dataSourceRef: workflowArtifactIdSchema,
  dataSourceProfileSha256: z
    .string()
    .trim()
    .refine(
      (value) => value === "" || manifestProfileSha256Pattern.test(value),
      "pages.composer.dataSource.profileSelectorInvalid",
    )
    .default(""),
  trinityRef: optionalWorkflowArtifactIdSchema,
  policySpecRef: optionalWorkflowArtifactIdSchema,
  modelSpecRef: optionalWorkflowArtifactIdSchema,
  executionIntent: z.string(),
  checkpointPolicy: checkpointPolicySchema,
  expectedOutputs: z.array(outputSchema).min(1),
  governanceConstraints: z.array(governanceConstraintSchema).min(1),
  customParams: z.array(paramSchema),
});

function validateWorkflowProfileSelection(
  values: {
    dataSourceType: "snapshot" | "bindings" | "view";
    dataSourceProfileSha256: string;
    customParams: ParamFormValue[];
  },
  context: z.RefinementCtx,
) {
  if (
    values.dataSourceProfileSha256 &&
    values.dataSourceType === "snapshot" &&
    !hasDesignWorkspaceSelection(values.customParams)
  ) {
    context.addIssue({
      code: "custom",
      message: "pages.composer.dataSource.profileSelectorRequiresView",
      path: ["dataSourceProfileSha256"],
    });
  }
}

export const workflowLaunchSchema = workflowLaunchFieldsSchema
  .superRefine(validateWorkflowProfileSelection)
  .superRefine((values, context) => {
    if (hasInvalidDesignSearchInput(values.customParams)) {
      context.addIssue({
        code: "custom",
        message: DESIGN_SEARCH_INPUT_ERROR,
        path: ["customParams"],
      });
    }
  });

export const workflowLaunchDraftSchema = workflowLaunchFieldsSchema
  .extend({
    dataSourceRef: z.string(),
    trinityRef: z.string(),
    policySpecRef: z.string(),
    modelSpecRef: z.string(),
  })
  .strict()
  .superRefine(validateWorkflowProfileSelection);

/** Whether the limited scope lacks a usable explicit USD amount. */
export function hasInvalidLimitedRunBudget(
  scope: string | undefined,
  amount: string | undefined,
): boolean {
  const budget = (amount ?? "").trim();
  return (
    scope === "metered_paid_producers_and_bounded_candidate" &&
    (budget === "" || !Number.isFinite(Number(budget)) || Number(budget) < 0)
  );
}

export const naturalLanguageLaunchSchema = z
  .object({
    nlRequest: z.string().trim().min(1),
    executionIntent: z.string(),
    domainHint: z.string(),
    // The persisted form key is retained for draft compatibility. Its values
    // are exact profile IDs, never provider model IDs.
    selectedLlmModels: z.array(z.string().trim().min(1)).min(1).max(3),
    maxParallelModels: z.number().int().min(1),
    runBudgetUsd: z.string(),
    runBudgetScope: z
      .enum([
        "",
        "hard_total_usd",
        "metered_paid_producers_and_bounded_candidate",
      ])
      .default(""),
    boundedCandidateExperiment: z.boolean().default(false),
    perModelBudgetUsd: z.string(),
    maxIterations: z.number().int().min(1),
    checkpointPolicy: checkpointPolicySchema,
    nlDataSourceRef: z.string(),
    nlDataSourceProfileSha256: z
      .string()
      .trim()
      .refine(
        (value) => value === "" || manifestProfileSha256Pattern.test(value),
        "pages.composer.dataSource.profileSelectorInvalid",
      )
      .default(""),
    valueDataProfileArtifactId: z.string().trim().default(""),
    valueDataProfileSha256: z.string().trim().default(""),
    valueDataUnitId: z.string().trim().default(""),
    modelSpecArtifactId: z.string().trim().default(""),
    modelSpecProfileSha256: z.string().trim().default(""),
    policySpecArtifactId: z.string().trim().default(""),
    policySpecProfileSha256: z.string().trim().default(""),
    calibrationRuleArtifactId: z.string().trim().default(""),
    calibrationRuleProfileSha256: z.string().trim().default(""),
    expectedOutputs: z.array(outputSchema).min(1),
    governanceConstraints: z.array(governanceConstraintSchema).min(1),
  })
  .superRefine((values, context) => {
    if (
      values.boundedCandidateExperiment &&
      values.runBudgetScope !== "metered_paid_producers_and_bounded_candidate"
    ) {
      context.addIssue({
        code: "custom",
        message: "pages.composer.candidateExperiment.requirements",
        path: ["boundedCandidateExperiment"],
      });
    }
    if (
      hasInvalidLimitedRunBudget(values.runBudgetScope, values.runBudgetUsd)
    ) {
      context.addIssue({
        code: "custom",
        message: "pages.composer.runBudgetScope.limitedBudgetRequired",
        path: ["runBudgetUsd"],
      });
    }
    const predictiveFields = [
      "valueDataProfileArtifactId",
      "valueDataProfileSha256",
      "valueDataUnitId",
      "modelSpecArtifactId",
      "modelSpecProfileSha256",
      "policySpecArtifactId",
      "policySpecProfileSha256",
      "calibrationRuleArtifactId",
      "calibrationRuleProfileSha256",
    ] as const;
    const selected = predictiveFields.some((field) => values[field] !== "");
    if (
      (selected || values.nlDataSourceProfileSha256 !== "") &&
      !artifactIdPattern.test(values.nlDataSourceRef.trim())
    ) {
      context.addIssue({
        code: "custom",
        message: "pages.composer.artifactIdInvalid",
        path: ["nlDataSourceRef"],
      });
    }
    if (!selected) return;

    const requiredFields = [
      "nlDataSourceProfileSha256",
      ...predictiveFields,
    ] as const;
    for (const field of requiredFields) {
      if (values[field].trim() === "") {
        context.addIssue({
          code: "custom",
          message: "pages.composer.predictiveInputs.bundleIncomplete",
          path: [field],
        });
      }
    }
    for (const field of [
      "valueDataProfileSha256",
      "modelSpecProfileSha256",
      "policySpecProfileSha256",
      "calibrationRuleProfileSha256",
    ] as const) {
      const value = values[field].trim();
      if (value !== "" && !manifestProfileSha256Pattern.test(value)) {
        context.addIssue({
          code: "custom",
          message: "pages.composer.predictiveInputs.profileInvalid",
          path: [field],
        });
      }
    }
  });

export type WorkflowLaunchFormInputValues = z.input<
  typeof workflowLaunchSchema
>;
export type WorkflowLaunchFormValues = z.output<typeof workflowLaunchSchema>;
export type NaturalLanguageLaunchFormInputValues = z.input<
  typeof naturalLanguageLaunchSchema
>;
export type NaturalLanguageLaunchFormValues = z.output<
  typeof naturalLanguageLaunchSchema
>;
export type ExpectedOutputFormValue = z.infer<typeof outputSchema>;
export type GovernanceConstraintFormValue = z.infer<
  typeof governanceConstraintSchema
>;
export type ParamFormValue = z.infer<typeof paramSchema>;

function toExpectedOutputSpecs(outputs: ExpectedOutputFormValue[]) {
  return outputs
    .filter((item) => item.kind.trim() || item.description.trim())
    .map((item, index) => ({
      output_id: `output_${index + 1}`,
      metric_id: item.kind.trim() || `artifact_${index + 1}`,
      comparator: ">=",
      target_value: "",
      tolerance: null,
      notes: item.description.trim() ? [item.description.trim()] : [],
    }));
}

function toGovernanceConstraintSpecs(
  constraints: GovernanceConstraintFormValue[],
) {
  return constraints
    .filter((item) => item.scope.trim() || item.rule.trim())
    .map((item, index) => ({
      constraint_id: `${item.scope.trim() || "constraint"}_${index + 1}`,
      kind: item.scope.trim() || "policy",
      severity: item.severity.trim() || "warning",
      value: item.rule.trim() ? { rule: item.rule.trim() } : {},
      notes: item.rule.trim() ? [item.rule.trim()] : [],
    }));
}

export function buildWorkflowLaunchRequest(
  values: WorkflowLaunchFormValues,
  context: {
    locale: string;
    preflightEnabled: boolean;
    autoMaterializationEnabled: boolean;
  },
): WorkflowRunRequest {
  const validatedValues = workflowLaunchSchema.parse(values);
  const customParams = workflowCustomParams(validatedValues.customParams);
  const params: Record<string, unknown> = {
    operator_intent: validatedValues.executionIntent.trim() || null,
    expected_outputs: toExpectedOutputSpecs(validatedValues.expectedOutputs),
    governance_constraints: toGovernanceConstraintSpecs(
      validatedValues.governanceConstraints,
    ),
    atlas_context: {
      locale_preference: context.locale,
      preflight_expected: context.preflightEnabled,
      auto_materialization: context.autoMaterializationEnabled,
    },
    ...customParams,
  };

  if (isS2DesignSearchWorkflow(params)) {
    if (hasDesignWorkspaceSelection(validatedValues.customParams)) {
      params.operator_intent = validatedValues.executionIntent.trim() || null;
    }
    params[DESIGN_SEARCH_INPUT_PARAMETER] = s2DesignSearchInputSchema.parse(
      parseS2DesignSearchInput(
        customParams[DESIGN_SEARCH_INPUT_PARAMETER] ?? "",
      ),
    );
  }

  const sourceArtifactId = validatedValues.dataSourceRef;
  const selectedProfile = validatedValues.dataSourceProfileSha256;
  const profileRef = {
    artifact_id: sourceArtifactId,
    media_type: "application/json",
    manifest_profile_sha256: selectedProfile,
  } as const;

  let dataSource: WorkflowRunRequest["data_source"];
  switch (validatedValues.dataSourceType) {
    case "snapshot":
      dataSource = {
        data_snapshot_ref: selectedProfile
          ? { ...profileRef, kind: "fabric.data_snapshot" }
          : sourceArtifactId,
      };
      break;
    case "bindings":
      dataSource = {
        input_bindings_ref: selectedProfile
          ? { ...profileRef, kind: "foundry.input_bindings" }
          : sourceArtifactId,
      };
      break;
    case "view":
      dataSource = {
        data_view_request_ref: selectedProfile
          ? { ...profileRef, kind: "ir.data_view_request" }
          : sourceArtifactId,
      };
      break;
  }

  const body: WorkflowRunRequest = {
    mode: "workflow",
    checkpoint_policy: validatedValues.checkpointPolicy,
    data_source: dataSource,
    params,
  };

  if (validatedValues.trinityRef.trim()) {
    body.trinity_bundle_ref = validatedValues.trinityRef.trim();
  }
  if (validatedValues.policySpecRef.trim()) {
    body.policy_spec_ref = validatedValues.policySpecRef.trim();
  }
  if (validatedValues.modelSpecRef.trim()) {
    body.model_spec_ref = validatedValues.modelSpecRef.trim();
  }

  return body;
}

/** Resolve every recipient in selection order. Registry order is not a user choice. */
export function resolveLaunchProfiles(
  selectedIds: readonly string[],
  profiles: readonly ModelProfileInfo[],
  compare: boolean,
): ModelProfileInfo[] | null {
  if (
    selectedIds.length === 0 ||
    selectedIds.length > (compare ? 3 : 1) ||
    new Set(selectedIds).size !== selectedIds.length
  )
    return null;

  const selected: ModelProfileInfo[] = [];
  const models = new Set<string>();
  for (const id of selectedIds) {
    const matches = profiles.filter((profile) => profile.profile_id === id);
    const profile = matches[0];
    if (
      !id.trim() ||
      matches.length !== 1 ||
      !profile?.enabled ||
      !profile.provider.trim() ||
      !profile.model_id.trim() ||
      models.has(profile.model_id) ||
      modelProfileRecipientEndpoint(profile) === null
    )
      return null;
    selected.push(profile);
    models.add(profile.model_id);
  }
  return selected;
}

export function buildNaturalLanguageLaunchRequest(
  values: NaturalLanguageLaunchFormValues,
  context: {
    locale: string;
    llmProfiles: readonly ModelProfileInfo[];
    compareProfiles?: boolean;
    preflightEnabled: boolean;
    autoMaterializationEnabled: boolean;
    maxParallelConstraint: number;
    maxIterationsConstraint: number;
  },
): NaturalLanguageRunRequest {
  if (
    values.boundedCandidateExperiment &&
    (values.runBudgetScope !== "metered_paid_producers_and_bounded_candidate" ||
      hasInvalidLimitedRunBudget(values.runBudgetScope, values.runBudgetUsd))
  ) {
    throw new Error("candidate_experiment_budget_scope_or_amount_invalid");
  }
  const selectedProfileIds = values.selectedLlmModels.map((value) =>
    value.trim(),
  );
  const selected = resolveLaunchProfiles(
    selectedProfileIds,
    context.llmProfiles,
    context.compareProfiles === true,
  );
  const selectedProfile = selected?.[0];
  if (!selected || !selectedProfile) {
    throw new Error("model_profile_unavailable");
  }
  const models = selected.map((profile) => profile.model_id);

  const parsedRunBudget = values.runBudgetUsd.trim()
    ? Number(values.runBudgetUsd)
    : null;
  const parsedPerModelBudget = values.perModelBudgetUsd.trim()
    ? Number(values.perModelBudgetUsd)
    : null;

  const body: NaturalLanguageRunRequest = {
    request: values.nlRequest.trim(),
    domain_hint: values.domainHint || null,
    max_iterations: Math.max(
      1,
      Math.min(values.maxIterations, context.maxIterationsConstraint),
    ),
    llm_model: selectedProfile.model_id,
    llm_models: models,
    llm_profile_ids: selected.map((profile) => profile.profile_id),
    max_parallel_models: Math.max(
      1,
      Math.min(
        selected.length,
        values.maxParallelModels,
        context.maxParallelConstraint,
      ),
    ),
    run_budget_usd:
      parsedRunBudget != null && Number.isFinite(parsedRunBudget)
        ? parsedRunBudget
        : null,
    per_model_budget_usd:
      parsedPerModelBudget != null && Number.isFinite(parsedPerModelBudget)
        ? parsedPerModelBudget
        : null,
    checkpoint_policy: values.checkpointPolicy,
    expected_outputs: toExpectedOutputSpecs(values.expectedOutputs),
    governance_constraints: toGovernanceConstraintSpecs(
      values.governanceConstraints,
    ),
    execution_plan: {
      operator_intent: values.executionIntent.trim() || null,
      require_preflight: context.preflightEnabled,
      auto_materialization: context.autoMaterializationEnabled,
    },
    context: {
      locale_preference: context.locale,
      dynamic_text_policy: "source_text_only",
    },
  };

  if (values.runBudgetScope !== "") {
    body.run_budget_scope = values.runBudgetScope;
  }
  if (values.boundedCandidateExperiment) {
    body.candidate_acquisition_intent = "bounded_experiment_voi_unknown";
  }

  const snapshotId = values.nlDataSourceRef.trim();
  const snapshotProfile = values.nlDataSourceProfileSha256.trim();
  if (snapshotId) {
    body.data_source = {
      data_snapshot_ref: snapshotProfile
        ? {
            artifact_id: snapshotId,
            kind: "fabric.data_snapshot",
            media_type: "application/json",
            manifest_profile_sha256: snapshotProfile,
          }
        : snapshotId,
    };
  }

  if (values.valueDataProfileArtifactId.trim()) {
    body.joint_interaction_candidate_intent =
      "n4_unique_parent_source_members.v1";
    body.value_data_profile_ref = {
      artifact_id: values.valueDataProfileArtifactId.trim(),
      kind: "runtime.value_data_profile",
      media_type: "application/json",
      manifest_profile_sha256: values.valueDataProfileSha256.trim(),
    };
    body.value_data_unit_id = values.valueDataUnitId.trim();
    body.model_spec_ref = {
      artifact_id: values.modelSpecArtifactId.trim(),
      kind: "ir.model_spec",
      media_type: "application/json",
      manifest_profile_sha256: values.modelSpecProfileSha256.trim(),
    };
    body.policy_spec_ref = {
      artifact_id: values.policySpecArtifactId.trim(),
      kind: "ir.policy_spec",
      media_type: "application/json",
      manifest_profile_sha256: values.policySpecProfileSha256.trim(),
    };
    body.calibration_rule_ref = {
      artifact_id: values.calibrationRuleArtifactId.trim(),
      kind: "ir.forecast_calibration_rule",
      media_type: "application/json",
      manifest_profile_sha256: values.calibrationRuleProfileSha256.trim(),
    };
  }

  return body;
}
