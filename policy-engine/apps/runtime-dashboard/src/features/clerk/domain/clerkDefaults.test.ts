import { buildNaturalLanguageLaunchRequest } from "@/features/composer";

import { buildClerkFormDefaults } from "./clerkDefaults";

const profile = {
  base_url: "https://api.openai.test/v1",
  description: "Test model",
  display_name: "Test model",
  enabled: true,
  model_id: "openai/gpt-5.4",
  profile_id: "openai_primary",
  provider: "openai",
};

describe("clerk launch defaults", () => {
  it("preserves an omitted budget scope in the emitted request", () => {
    const values = buildClerkFormDefaults(profile.profile_id);
    const body = buildNaturalLanguageLaunchRequest(
      { ...values, nlRequest: "Assess the policy." },
      {
        locale: "en",
        llmProfiles: [profile],
        preflightEnabled: true,
        autoMaterializationEnabled: true,
        maxParallelConstraint: 1,
        maxIterationsConstraint: 10,
      },
    );
    expect(values.runBudgetScope).toBe("");
    expect(body).not.toHaveProperty("run_budget_scope");
    expect(values.boundedCandidateExperiment).toBe(false);
    expect(body).not.toHaveProperty("candidate_acquisition_intent");
  });
});
