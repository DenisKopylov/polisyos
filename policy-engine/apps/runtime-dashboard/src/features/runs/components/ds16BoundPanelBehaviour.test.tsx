import { http, HttpResponse } from "msw";
import type { RunAuthorityProjection } from "@polisyos/runtime-api-client";
import { act, screen, waitFor, within } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { queryKeys } from "@/api/queryKeys";
import {
  authAwareRuntimeFetch,
  readAuthSessionGeneration,
  readAuthSessionState,
  setAuthAccessToken,
} from "@/app/auth/authSession";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { PublicSectorReadinessPanel } from "./PublicSectorReadinessPanel";
import { ScientificDepthPanel } from "./ScientificDepthPanel";

/**
 * DS16-C05 — the two behavioural properties C02 could not carry.
 *
 * C02's gate is structural. It named these two and assigned them here, because no AST
 * can decide either one:
 *
 *   1. TYPED REFUSAL AT RUNTIME. A bound panel whose producer supplies no value must
 *      render the typed refusal. Writable now only because C03 serves a
 *      `RefusedAuthorityValue` with a discriminated `state` rather than an absent key —
 *      an optional field is how "unavailable" silently becomes "zero".
 *   2. THE LABEL-CHANNEL CARRIER. C02 ruled key SELECTION structurally closed but key
 *      IDENTITY a bounded declared limitation: nothing in the AST separates
 *      `t("readiness.high")` from `t("readiness.sectionTitle")`, because the difference
 *      lives in DS6's catalog. The named divergence is a reviewer approving a
 *      value-bearing key. The carrier is here: a panel that hardcodes a verdict renders
 *      the same text no matter what the producer served, and following the producer is
 *      a property only a running panel can demonstrate.
 */

const RUN_ID = "run-ds16-c05";
const ENDPOINT = "*/api/v1/runs/:runId/authority-values";

type StressScenarios = NonNullable<RunAuthorityProjection["stress_scenarios"]>;

const R6_RUN_ID = "R_133e994dcaaa28a8";
// Retained secured R6 response, SHA-256 0b350f201accf453fabc34a06c329bc0e0cffe3273fb354fb44720485542380b.
const R6_STRESS_SCENARIOS = {
  intent_ref: {
    artifact_id:
      "sha256:e7da445fa89a9145035a247bf2d2029f36dcb9529f4015d8ea61e1a927c3ad49",
    kind: "runtime.control_job_payload.workflow_run",
    manifest_profile_sha256:
      "sha256:38d0f17ad33b80b904b20368c01628f3051e86b6c1291a36176e431e0eb77f0b",
    media_type: "application/json",
  },
  passed_count: 1,
  predicate_status: "recomputed",
  report_ref: {
    artifact_id:
      "sha256:4b617b43c4a56ba26aad3dd0a86f97eb3e5033b218f9f491f48a444281ef1214",
    kind: "scientist.stress_test_report",
    manifest_profile_sha256:
      "sha256:380da717fe3771f44b302da298b23d1d4bd4845ffdad5bfbc10c434e06a656ad",
    media_type: "application/json",
  },
  robustness_score: 0.5,
  scenario_evidence: {
    cases: [
      {
        objective_value: 9962.5,
        occurrence_index: 0,
        parameter_values: {
          subsidy_rate: 0.125,
        },
        scenario_id: "initial:0",
        source_ref: {
          artifact_id:
            "sha256:bf93efbed4b77d6ae138cd358cae026c25aa36fd3e09dd2570ed5da7bbe85198",
          kind: "scientist.stress_objective_source",
          manifest_profile_sha256:
            "sha256:d78160b44b1b1d90b3b17e4d6ab93a9bdccbf7a9dce26d97051bcd318806d223",
          media_type: "application/json",
        },
        status: "passed",
        warning_code: null,
        warning_reason: null,
      },
      {
        objective_value: 9925.0,
        occurrence_index: 1,
        parameter_values: {
          subsidy_rate: 0.25,
        },
        scenario_id: "initial:1",
        source_ref: {
          artifact_id:
            "sha256:fec87c91cb6b3e3b6181f7333a94d1e61003a02fb8dcf09abe555a7d1aaf576b",
          kind: "scientist.stress_objective_source",
          manifest_profile_sha256:
            "sha256:c6b3e1ce258f9707fe02c95887befecb01fb6d4423280186bddb11d2fdaacf56",
          media_type: "application/json",
        },
        status: "failed",
        warning_code: "objective_collapse",
        warning_reason:
          "Objective 9925.000000 violates threshold 9950.000000 (badness -9925.000000 >= -9950.000000; direction maximize)",
      },
    ],
    direction: "maximize",
    max_iterations: 2,
    metric_id: "government_balance",
    outcome_basis_ref: {
      artifact_id:
        "sha256:4de3876f493bd443d1b1d6100828b36c1f7bbf1433b0484535f5017788e091d1",
      kind: "scientist.stress_outcome_basis",
      manifest_profile_sha256:
        "sha256:d6c1675c8a1cf960a8700b047acd9d741ad384cb9a0879b2194cc113384e12e5",
      media_type: "application/json",
    },
    parameter_specs: [
      {
        lower_bound: 0.125,
        name: "subsidy_rate",
        unit: "ratio",
        upper_bound: 0.25,
      },
    ],
    plan_ref: {
      artifact_id:
        "sha256:1ba7ad88ed3226246ef765e2e322435a4a1043e9e75a7f563ecdfa6dde1c6774",
      kind: "scientist.adversarial_plan",
      manifest_profile_sha256:
        "sha256:1b95d4b90c84ed038d59ddc17109a09ef2aec02942bf3b6eea48c663375a1c3b",
      media_type: "application/json",
    },
    rule_spec:
      '{"direction":"maximize","expected_unit":"usd","kind":"raw_metric","metric_name":"government_balance","rule_version":"1.0"}',
    seed: null,
    stop_on_first_vulnerability: false,
    strategy: "grid_extreme",
    tail_percentile: null,
    threshold: 9950.0,
    unit: "usd",
  },
  schema_version: "polisyos.runtime.workflow_stress_refutation_projection.v1",
  score_profile: "finite_binary_scenario_v1",
  score_reason: "source_bound_occurrences_recomputed",
  score_status: "available",
  total_scenarios_evaluated: 2,
} satisfies StressScenarios;

// Retained secured R1 response read by the separate R4 Runtime process.
// SHA-256 d7a2de4e72c69870fd84e209c584d440cdb236da68adb30b49ac2eb1301ad239.
const R1_AUTHORITY_VALUES = {
  run_id: "run-eval-safety",
  inventory_version: "ds16-c05.1",
  retirement_commit: "bc1d01001",
  values: [
    {
      value_id: "readiness.composite_verdict",
      surface: "readiness",
      state: "refused",
      refusal_code: "no_runtime_composition_rule",
      reason:
        "No governed artifact defines how a readiness verdict is composed. The retired surface derived one from local thresholds, regexes, dwell state and disputes; the inputs are served by their own owners, the composition rule does not exist.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "readiness.lens_projection",
      surface: "readiness",
      state: "refused",
      refusal_code: "owned_by_another_surface",
      reason:
        "Stakeholder-lens projection is audience mapping, owned by the DS0/DS3 audience grammar. DS16 references that grammar and may not re-derive it.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: "atlas audience mapping (DS0/DS3)",
    },
    {
      value_id: "readiness.fairness_audit",
      surface: "readiness",
      state: "refused",
      refusal_code: "analysis_not_runtime_resident",
      reason:
        "Fairness analysis is resident in the offline scientist and foundry packages and has no presence in the HTTP runtime. Serving it would establish an analysis capability, which this slice explicitly does not claim.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "readiness.harm_assessment",
      surface: "readiness",
      state: "refused",
      refusal_code: "analysis_not_runtime_resident",
      reason:
        "Harm assessment is resident in the offline scientist and foundry packages and has no presence in the HTTP runtime. Serving it would establish an analysis capability, which this slice explicitly does not claim.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "readiness.embargo_overlay",
      surface: "readiness",
      state: "refused",
      refusal_code: "no_runtime_producer",
      reason:
        "No embargo concept exists anywhere in the source tree under any name; the retired overlay was constructed entirely on the surface.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "readiness.slow_review",
      surface: "readiness",
      state: "refused",
      refusal_code: "no_runtime_producer",
      reason:
        "Slow-review requirements were derived from browser dwell state held in local storage. Dwell time is interaction state and never became a runtime value.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "readiness.revocation_ledger",
      surface: "readiness",
      state: "refused",
      refusal_code: "no_runtime_producer",
      reason:
        "No revocation ledger exists. The one 'revocation' token in the served schema is a step-up authentication class on a reissue endpoint, an unrelated concept.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts",
      owner_surface: null,
    },
    {
      value_id: "scientific.identifiability_remedy",
      surface: "scientific",
      state: "refused",
      refusal_code: "no_runtime_estimator",
      reason:
        "Identifiability state is served on QuantityUncertainty and was bound correctly by the retired surface. The REMEDY — which dataset, RCT or instrument would repair it, and its acquisition ref — requires an acquisition planner that does not exist in the source tree.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/scientificDepth.ts",
      owner_surface: null,
    },
    {
      value_id: "scientific.sensitivity_e_value",
      surface: "scientific",
      state: "refused",
      refusal_code: "no_runtime_estimator",
      reason:
        "The selected E-value serves sensitivity diagnostics. Governed decisions require independently admitted effect evidence.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/scientificDepth.ts",
      owner_surface: null,
    },
    {
      value_id: "scientific.cohort_timeline",
      surface: "scientific",
      state: "refused",
      refusal_code: "analysis_not_runtime_resident",
      reason:
        "Cohort transition analysis is resident offline and is not served per run; the retired timeline interpolated shares that no runtime computation produced.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/scientificDepth.ts",
      owner_surface: null,
    },
    {
      value_id: "scientific.stress_ranking",
      surface: "scientific",
      state: "refused",
      refusal_code: "no_runtime_producer",
      reason:
        "This projection has no selected stress ranking for the run. Scientist stress tests can produce reports for configured scenarios.",
      retired_from:
        "apps/runtime-dashboard/src/features/runs/domain/scientificDepth.ts",
      owner_surface: null,
    },
  ],
  sensitivity_diagnostic: {
    schema_version: "polisyos.runtime.run_sensitivity_diagnostic_projection.v1",
    authority_purpose: "diagnostic_candidate_only",
    predicate_status: "recomputed",
    method_fqn: "causal.treatment_effects.tmle@1.0.0",
    effect_scale: "risk_ratio",
    profile: "selected_binary_tmle_risk_ratio.v1",
    risk_ratio: 1.9111978724097343,
    e_value: 3.2308491275122937,
    result_ref: {
      artifact_id:
        "sha256:99c65bc2bdd16e38315a266066e5b7e6588f708fc8c7365209b115e5c0f085fe",
      kind: "ir.sensitivity_result",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:c8d325c7adafa2019be596f4bd22e4ad4948c6f84f25e7d064f8caaf672061e8",
    },
    observation_ref: {
      artifact_id:
        "sha256:f7cb5fa8b58228178f0264a2f63990b1dac22ee3fe2ab11f9f1cca15280be853",
      kind: "ir.observational_data",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:7ae8ed5040e5f40c8907d4d047468eb7e465038799d365654540405e2e5138e2",
    },
    estimand_ref: {
      artifact_id:
        "sha256:36a621bb2d16b7a5094342d6f4c12cb99c2c5269f691a7a47055726bb8f14690",
      kind: "ir.estimand_ast",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:67a85f2623a7f3e1dfcf2498c25acaff37eaf9a898c046de29cf61e2dd27f0a1",
    },
    method_result_ref: {
      artifact_id:
        "sha256:771d5a41fb66314bfdd9211ee4417967afd15a88ffd10791226f099f08a19a71",
      kind: "scientist.method_result.causal.treatment_effects",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:5463550113a4addf1684f4d34ead99fa0686bd26dbd7cf4b2f698cab019ac06b",
    },
    method_evidence_ref: {
      artifact_id:
        "sha256:1674c5097d5f1d9b89bc29cdc17ed2ba9dc0745b443f38fcdda2af7faf480ece",
      kind: "scientist.method_evidence",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:d35182a9743294e351980825fa3b94a2d0e618f8a5b3d6b7a356430f8f2c37e9",
    },
    base_sensitivity_ref: {
      artifact_id:
        "sha256:4e0e85949c858857dde345b2d2a2e43900643282b8110af822142b4066f045b7",
      kind: "ir.sensitivity_result",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:195891b0479e632e8addcd2b934d3063c8261a22b7f2ce29fc00373f48c71d32",
    },
    causal_completion_ref: {
      artifact_id:
        "sha256:ca9989001635332b1cafd29aa847cf2f55df6f61d6da47e13cf0943545dccb57",
      kind: "core.run_invocation_attempt",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:ea7b7e6cb5cdb8e44405d05940e24b44bd1288020db73cf9e2c12216e579db24",
    },
    diagnostic_completion_ref: {
      artifact_id:
        "sha256:eb26097c010267787710739641e9ff9f164a34bcc62d0b7d43ebfb06935a01e2",
      kind: "core.run_invocation_attempt",
      media_type: "application/json",
      manifest_profile_sha256:
        "sha256:9bf22a06b70083aea39ee45c71a7b82aa036086d0303213a99e92cd97d5c2a00",
    },
  },
} satisfies RunAuthorityProjection;

type Refusal = {
  owner_surface: string | null;
  reason: string;
  refusal_code: string;
  retired_from: string;
  state: "refused";
  surface: "readiness" | "scientific";
  value_id: string;
};

function refusal(overrides: Partial<Refusal> & { value_id: string }): Refusal {
  return {
    owner_surface: null,
    reason: `reason for ${overrides.value_id}`,
    refusal_code: "no_runtime_producer",
    retired_from: "apps/runtime-dashboard/src/features/runs/domain/x.ts",
    state: "refused",
    surface: "readiness",
    ...overrides,
  };
}

/** Row lookup through Testing Library queries rather than container node access. */
function rowFor(valueId: string) {
  return screen
    .queryAllByTestId("authority-refusal")
    .find((row) => row.getAttribute("data-value-id") === valueId);
}

function serve(
  values: readonly Refusal[],
  {
    beforeResponse,
    responseRunId = RUN_ID,
    stressScenarios,
  }: {
    beforeResponse?: Promise<void>;
    responseRunId?: string;
    stressScenarios?: StressScenarios;
  } = {},
) {
  return serveProjection(
    {
      inventory_version: "ds16-c05.1",
      retirement_commit: "bc1d01001",
      run_id: responseRunId,
      stress_scenarios: stressScenarios,
      values,
    },
    beforeResponse,
  );
}

function serveProjection(
  projection: Record<string, unknown>,
  beforeResponse?: Promise<void>,
) {
  const requestedRuns: string[] = [];
  server.use(
    http.get(ENDPOINT, async ({ params }) => {
      requestedRuns.push(String(params.runId));
      await beforeResponse;
      return HttpResponse.json(projection);
    }),
  );
  return requestedRuns;
}

async function waitForSettledProjection(
  queryClient: QueryClient,
  selectedRunId: string,
  returnedRunId: string,
) {
  await waitFor(() => {
    const query = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["runs", selectedRunId, "authority-values"] })
      .find((candidate) => candidate.state.data !== undefined);
    expect(query?.state.status).toBe("success");
    expect(query?.state.data).toMatchObject({ run_id: returnedRunId });
  });
}

describe("DS16-C05 bound panel behaviour", () => {
  it("renders the producer's typed refusal, with its reason and code, on the glass", async () => {
    serve([
      refusal({
        reason:
          "No governed artifact defines how a readiness verdict is composed.",
        refusal_code: "no_runtime_composition_rule",
        value_id: "readiness.composite_verdict",
      }),
      refusal({
        owner_surface: "atlas audience mapping (DS0/DS3)",
        reason: "Stakeholder-lens projection is audience mapping.",
        refusal_code: "owned_by_another_surface",
        value_id: "readiness.lens_projection",
      }),
    ]);

    renderWithProviders(<PublicSectorReadinessPanel runId={RUN_ID} />);

    const verdict = await screen.findByText(
      "No governed artifact defines how a readiness verdict is composed.",
    );
    // The refusal reaches the glass as a typed refusal: its state, its reason code and
    // its owning surface are all present, not flattened into a bare "unavailable".
    expect(verdict).toHaveAttribute("data-state", "refused");
    expect(verdict).toHaveAttribute(
      "data-refusal-code",
      "no_runtime_composition_rule",
    );
    expect(verdict).toHaveAttribute(
      "data-value-id",
      "readiness.composite_verdict",
    );

    const lens = screen.getByText(
      "Stakeholder-lens projection is audience mapping.",
    );
    expect(lens).toHaveAttribute(
      "data-refusal-code",
      "owned_by_another_surface",
    );
    expect(lens).toHaveAttribute(
      "data-owner-surface",
      "atlas audience mapping (DS0/DS3)",
    );
  });

  it("renders nothing beyond the sanctioned refusal when the producer serves no member", async () => {
    serve([]);

    renderWithProviders(<PublicSectorReadinessPanel runId={RUN_ID} />);

    const panel = await screen.findByTestId("public-sector-readiness-panel");
    expect(panel).toHaveTextContent("Unavailable");
    // No invented placeholder row, and no zero.
    expect(
      screen.queryAllByTestId("authority-refusal"),
      "an empty producer answer must not be padded with a placeholder",
    ).toHaveLength(0);
    expect(panel.textContent).not.toContain("0");
  });

  it("follows the producer rather than itself — the label-channel carrier", async () => {
    // A panel that hardcoded a verdict would render identically for both payloads.
    // Requiring the output to CHANGE with the producer is what catches it, and it is
    // a property no AST can check.
    serve([
      refusal({
        reason: "first producer answer",
        refusal_code: "no_runtime_estimator",
        value_id: "readiness.fairness_audit",
      }),
    ]);
    const first = renderWithProviders(
      <PublicSectorReadinessPanel runId={RUN_ID} />,
    );
    await screen.findByText("first producer answer");
    expect(rowFor("readiness.fairness_audit")).toHaveAttribute(
      "data-refusal-code",
      "no_runtime_estimator",
    );
    first.unmount();

    serve([
      refusal({
        reason: "second producer answer",
        refusal_code: "analysis_not_runtime_resident",
        value_id: "readiness.harm_assessment",
      }),
    ]);
    renderWithProviders(<PublicSectorReadinessPanel runId={RUN_ID} />);
    await screen.findByText("second producer answer");

    // The first payload's content is gone: nothing was retained locally.
    expect(screen.queryByText("first producer answer")).not.toBeInTheDocument();
    expect(rowFor("readiness.fairness_audit")).toBeUndefined();
    expect(rowFor("readiness.harm_assessment")).toHaveAttribute(
      "data-refusal-code",
      "analysis_not_runtime_resident",
    );
  });

  it("renders only its own surface's members, on the producer's partition", async () => {
    serve([
      refusal({ surface: "readiness", value_id: "readiness.slow_review" }),
      refusal({ surface: "scientific", value_id: "scientific.stress_ranking" }),
    ]);

    const readiness = renderWithProviders(
      <PublicSectorReadinessPanel runId={RUN_ID} />,
    );
    await waitFor(() => expect(rowFor("readiness.slow_review")).toBeDefined());
    expect(rowFor("scientific.stress_ranking")).toBeUndefined();
    readiness.unmount();

    renderWithProviders(<ScientificDepthPanel runId={RUN_ID} />);
    await waitFor(() =>
      expect(rowFor("scientific.stress_ranking")).toBeDefined(),
    );
    expect(rowFor("readiness.slow_review")).toBeUndefined();
  });

  it("shares one historical read and keeps absent scientific diagnostics withheld", async () => {
    const requestedRuns = serve([
      refusal({ surface: "readiness", value_id: "readiness.slow_review" }),
      refusal({ surface: "scientific", value_id: "scientific.stress_ranking" }),
    ]);

    renderWithProviders(
      <>
        <PublicSectorReadinessPanel runId={RUN_ID} />
        <ScientificDepthPanel runId={RUN_ID} />
      </>,
    );

    const ranking = await screen.findByText(
      "reason for scientific.stress_ranking",
    );
    expect(ranking).toHaveAttribute("data-state", "refused");
    expect(
      await screen.findByText("reason for readiness.slow_review"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("stress-scenario-diagnostics"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("run-sensitivity-diagnostic"),
    ).not.toBeInTheDocument();
    expect(requestedRuns).toEqual([RUN_ID]);
  });

  it("renders the secured R1 candidate and withdraws it until the exact source returns", async () => {
    const requestedRuns = serveProjection(R1_AUTHORITY_VALUES);
    const runId = R1_AUTHORITY_VALUES.run_id;
    const { queryClient } = renderWithProviders(
      <>
        <PublicSectorReadinessPanel runId={runId} />
        <ScientificDepthPanel runId={runId} />
      </>,
    );

    const diagnostic = await screen.findByRole("region", {
      name: "Sensitivity to unmeasured confounding",
    });
    const panel = within(diagnostic);
    expect(diagnostic).toHaveAttribute(
      "data-authority-purpose",
      "diagnostic_candidate_only",
    );
    expect(panel.getByText("Diagnostic candidate only")).toBeVisible();
    expect(panel.getByTestId("run-sensitivity-e-value")).toHaveTextContent(
      /^3\.2308491275122937$/u,
    );
    expect(panel.getByTestId("run-sensitivity-risk-ratio")).toHaveTextContent(
      /^1\.9111978724097343$/u,
    );
    expect(
      panel.getByText(R1_AUTHORITY_VALUES.sensitivity_diagnostic.method_fqn),
    ).toBeVisible();
    expect(
      panel.getByText(
        R1_AUTHORITY_VALUES.sensitivity_diagnostic.result_ref.artifact_id,
      ),
    ).toBeInTheDocument();
    expect(requestedRuns).toEqual([runId]);
    expect(screen.getAllByTestId("authority-refusal")).toHaveLength(11);
    expect(rowFor("scientific.stress_ranking")).toHaveAttribute(
      "data-refusal-code",
      "no_runtime_producer",
    );
    expect(
      screen.queryByTestId("stress-scenario-diagnostics"),
    ).not.toBeInTheDocument();

    let finishWithdrawal!: () => void;
    const withdrawal = new Promise<void>((resolve) => {
      finishWithdrawal = resolve;
    });
    const withdrawnRequests = serveProjection(
      { ...R1_AUTHORITY_VALUES, sensitivity_diagnostic: undefined },
      withdrawal,
    );
    const key = ["runs", runId, "authority-values"];
    const revalidation = queryClient.refetchQueries({ queryKey: key });
    try {
      await waitFor(() => expect(withdrawnRequests).toEqual([runId]));
      await waitFor(() => expect(diagnostic).not.toBeInTheDocument());
      expect(screen.queryAllByTestId("authority-refusal")).toHaveLength(0);
    } finally {
      finishWithdrawal();
      await act(() => revalidation);
    }
    expect(
      screen.queryByTestId("run-sensitivity-diagnostic"),
    ).not.toBeInTheDocument();
    await waitForSettledProjection(queryClient, runId, runId);
    await waitFor(() =>
      expect(screen.getAllByTestId("authority-refusal")).toHaveLength(11),
    );

    const restoredRequests = serveProjection(R1_AUTHORITY_VALUES);
    await act(() => queryClient.refetchQueries({ queryKey: key }));
    expect(
      await screen.findByTestId("run-sensitivity-e-value"),
    ).toHaveTextContent(/^3\.2308491275122937$/u);
    expect(restoredRequests).toEqual([runId]);
  });

  it.each([
    ["a different run", "another-run", {}],
    [
      "an additive effect",
      R1_AUTHORITY_VALUES.run_id,
      { effect_scale: "risk_difference" },
    ],
    [
      "a supplied predicate",
      R1_AUTHORITY_VALUES.run_id,
      { predicate_status: "consumer_asserted" },
    ],
    [
      "an authority promotion",
      R1_AUTHORITY_VALUES.run_id,
      { authority_purpose: "publication" },
    ],
    [
      "a nonnumeric diagnostic",
      R1_AUTHORITY_VALUES.run_id,
      { e_value: "3.23" },
    ],
    ["an invalid risk ratio", R1_AUTHORITY_VALUES.run_id, { risk_ratio: 0 }],
    [
      "missing selected artifact profile",
      R1_AUTHORITY_VALUES.run_id,
      {
        result_ref: {
          ...R1_AUTHORITY_VALUES.sensitivity_diagnostic.result_ref,
          manifest_profile_sha256: null,
        },
      },
    ],
  ])("withholds the sensitivity values for %s", async (_, runId, fields) => {
    const selectedRun = R1_AUTHORITY_VALUES.run_id;
    const requestedRuns = serveProjection({
      ...R1_AUTHORITY_VALUES,
      run_id: runId,
      sensitivity_diagnostic: {
        ...R1_AUTHORITY_VALUES.sensitivity_diagnostic,
        ...fields,
      },
    });
    const { queryClient } = renderWithProviders(
      <ScientificDepthPanel runId={selectedRun} />,
    );
    await waitFor(() => expect(requestedRuns).toEqual([selectedRun]));
    await waitForSettledProjection(queryClient, selectedRun, runId);
    const matching = runId === selectedRun;
    await waitFor(() => {
      const row = rowFor("scientific.stress_ranking");
      expect(Boolean(row)).toBe(matching);
      expect(row?.getAttribute("data-refusal-code")).toBe(
        matching ? "no_runtime_producer" : undefined,
      );
      expect(screen.queryAllByTestId("authority-refusal")).toHaveLength(
        matching
          ? R1_AUTHORITY_VALUES.values.filter(
              (member) => member.surface === "scientific",
            ).length
          : 0,
      );
    });
    const reason = screen.queryByText(
      "This projection has no selected stress ranking for the run. " +
        "Scientist stress tests can produce reports for configured scenarios.",
    );
    expect(Boolean(reason)).toBe(matching);
    expect(
      screen.queryByTestId("run-sensitivity-diagnostic"),
    ).not.toBeInTheDocument();
    expect(requestedRuns).toEqual([selectedRun]);
  });

  it("renders the ordered R6 scenarios while stress ranking remains refused", async () => {
    const ranking = refusal({
      surface: "scientific",
      value_id: "scientific.stress_ranking",
      reason:
        "This projection has no selected stress ranking for the run. Scientist stress tests can produce reports for configured scenarios.",
    });
    const requestedRuns = serve([ranking], {
      responseRunId: R6_RUN_ID,
      stressScenarios: R6_STRESS_SCENARIOS,
    });
    const { queryClient } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    const panel = within(
      await screen.findByTestId("stress-scenario-diagnostics"),
    );
    expect(
      panel.getByText(
        "Share of Level 5 scenarios that meet the stated criteria",
      ),
    ).toBeVisible();
    expect(panel.getByText(R6_STRESS_SCENARIOS.score_reason)).toBeVisible();
    expect(
      panel.getByTestId("stress-scenario-pass-fraction"),
    ).toHaveTextContent("0.5");
    expect(panel.getByTestId("stress-scenario-threshold")).toHaveTextContent(
      /9950\s*usd/iu,
    );
    expect(panel.getByText("government_balance")).toBeVisible();
    expect(panel.getByText("maximize")).toBeVisible();

    const bounds = within(
      panel.getByRole("table", { name: "Parameter ranges" }),
    );
    expect(bounds.getByText("subsidy_rate")).toBeVisible();
    expect(bounds.getByText("0.125")).toBeVisible();
    expect(bounds.getByText("0.25")).toBeVisible();

    const rows = panel.getAllByTestId("stress-scenario-row");
    expect(rows.map((row) => row.getAttribute("data-scenario-id"))).toEqual([
      "initial:0",
      "initial:1",
    ]);
    expect(rows.map((row) => row.getAttribute("data-source-artifact"))).toEqual(
      R6_STRESS_SCENARIOS.scenario_evidence.cases.map(
        (scenario) => scenario.source_ref.artifact_id,
      ),
    );

    const first = within(panel.getByRole("row", { name: /initial:0/u }));
    expect(first.getByText("0.125")).toBeVisible();
    expect(first.getByText("9962.5")).toBeVisible();
    expect(first.getByText("passed")).toBeVisible();
    const second = within(panel.getByRole("row", { name: /initial:1/u }));
    expect(second.getByText("0.25")).toBeVisible();
    expect(second.getByText("9925")).toBeVisible();
    expect(second.getByText("failed")).toBeVisible();
    expect(second.getByText("objective_collapse")).toBeVisible();
    expect(
      second.getByText(
        /Objective 9925\.000000 violates threshold 9950\.000000/u,
      ),
    ).toBeVisible();

    expect(rowFor("scientific.stress_ranking")).toHaveAttribute(
      "data-state",
      "refused",
    );
    expect(rowFor("scientific.stress_ranking")).toHaveAttribute(
      "data-refusal-code",
      "no_runtime_producer",
    );
    expect(requestedRuns).toEqual([R6_RUN_ID]);

    let finishWithdrawal!: () => void;
    const withdrawal = new Promise<void>((resolve) => {
      finishWithdrawal = resolve;
    });
    const withdrawnRanking = {
      ...ranking,
      reason: "Ranking remains unavailable after withdrawal.",
    };
    const withdrawnRequests = serve([withdrawnRanking], {
      beforeResponse: withdrawal,
      responseRunId: R6_RUN_ID,
    });
    const revalidation = queryClient.refetchQueries({
      queryKey: ["runs", R6_RUN_ID, "authority-values"],
    });
    try {
      await waitFor(() => expect(withdrawnRequests).toEqual([R6_RUN_ID]));
      await waitFor(() =>
        expect(
          screen.queryByTestId("stress-scenario-diagnostics"),
        ).not.toBeInTheDocument(),
      );
    } finally {
      finishWithdrawal();
      await act(() => revalidation);
    }
    expect(await screen.findByText(withdrawnRanking.reason)).toBeVisible();
    expect(
      screen.queryByTestId("stress-scenario-diagnostics"),
    ).not.toBeInTheDocument();
    expect(rowFor("scientific.stress_ranking")).toHaveAttribute(
      "data-state",
      "refused",
    );
  });

  it("requires a fresh diagnostic read for a different cell in the same tenant", async () => {
    const ranking = refusal({
      surface: "scientific",
      value_id: "scientific.stress_ranking",
    });
    serve([ranking], {
      responseRunId: R6_RUN_ID,
      stressScenarios: R6_STRESS_SCENARIOS,
    });

    const { queryClient } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    expect(
      await screen.findByTestId("stress-scenario-diagnostics"),
    ).toBeVisible();

    const otherCellRanking = {
      ...ranking,
      reason: "Ranking remains unavailable in the new cell.",
    };
    const newScopeRequests = serve([otherCellRanking], {
      responseRunId: R6_RUN_ID,
    });
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        await currentAuth;
        return HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          cell_id: "cell-b",
        });
      }),
    );
    const authRead = queryClient.refetchQueries({
      queryKey: queryKeys.authMe(),
    });
    try {
      await waitFor(() =>
        expect(
          screen.queryByTestId("stress-scenario-diagnostics"),
        ).not.toBeInTheDocument(),
      );
      expect(newScopeRequests).toHaveLength(0);
    } finally {
      finishAuthRead();
      await act(() => authRead);
    }

    expect(await screen.findByText(otherCellRanking.reason)).toBeVisible();
    expect(
      screen.queryByTestId("stress-scenario-diagnostics"),
    ).not.toBeInTheDocument();
    expect(newScopeRequests).toEqual([R6_RUN_ID]);
  });

  it("waits for the replacement session's own principal before reading diagnostics", async () => {
    const ranking = refusal({
      surface: "scientific",
      value_id: "scientific.stress_ranking",
    });
    serve([ranking], {
      responseRunId: R6_RUN_ID,
      stressScenarios: R6_STRESS_SCENARIOS,
    });

    const { queryClient, unmount } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    expect(
      await screen.findByTestId("stress-scenario-diagnostics"),
    ).toBeVisible();

    const replacement = {
      ...TEST_AUTH_ME_RESPONSE,
      tenant_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
      user_id: "replacement-analyst",
      cell_id: "cell-b",
    };
    const authReads: (string | null)[] = [];
    const replacementRunReads: (string | null)[] = [];
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async ({ request }) => {
        authReads.push(request.headers.get("authorization"));
        await currentAuth;
        return HttpResponse.json(replacement);
      }),
      http.get(ENDPOINT, ({ request }) => {
        replacementRunReads.push(request.headers.get("authorization"));
        return new HttpResponse(null, { status: 403 });
      }),
    );

    try {
      act(() => setAuthAccessToken("replacement-run-view-session"));
      await waitFor(() =>
        expect(
          screen.queryByTestId("stress-scenario-diagnostics"),
        ).not.toBeInTheDocument(),
      );
      await waitFor(() =>
        expect(authReads.length + replacementRunReads.length).toBeGreaterThan(
          0,
        ),
      );
      expect(replacementRunReads).toHaveLength(0);
      expect(authReads).toEqual(["Bearer replacement-run-view-session"]);

      finishAuthRead();
      await waitFor(() =>
        expect(replacementRunReads).toEqual([
          "Bearer replacement-run-view-session",
        ]),
      );
      expect(queryClient.getQueryData(queryKeys.authMe())).toEqual(replacement);
      expect(
        screen.queryByTestId("stress-scenario-diagnostics"),
      ).not.toBeInTheDocument();
    } finally {
      finishAuthRead();
      unmount();
      setAuthAccessToken(null);
    }
  });

  it("accepts a byte-identical principal reply freshly received for a replacement session", async () => {
    const ranking = refusal({
      surface: "scientific",
      value_id: "scientific.stress_ranking",
    });
    const runReads = serve([ranking], {
      responseRunId: R6_RUN_ID,
      stressScenarios: R6_STRESS_SCENARIOS,
    });
    const authReads: (string | null)[] = [];
    server.use(
      http.get("*/api/v1/auth/me", ({ request }) => {
        authReads.push(request.headers.get("authorization"));
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    const { queryClient, unmount } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    try {
      expect(
        await screen.findByTestId("stress-scenario-diagnostics"),
      ).toBeVisible();
      expect(authReads).toEqual([null]);
      expect(runReads).toEqual([R6_RUN_ID]);

      act(() => setAuthAccessToken("replacement-same-principal"));
      await waitFor(() => expect(runReads).toEqual([R6_RUN_ID, R6_RUN_ID]));
      expect(
        await screen.findByTestId("stress-scenario-diagnostics"),
      ).toBeVisible();
      expect(authReads).toEqual([null, "Bearer replacement-same-principal"]);
      expect(queryClient.getQueryData(queryKeys.authMe())).toEqual(
        TEST_AUTH_ME_RESPONSE,
      );
    } finally {
      unmount();
      setAuthAccessToken(null);
    }
  });

  it("withholds diagnostics when an unrelated 401 expires the same session generation", async () => {
    const ranking = refusal({
      surface: "scientific",
      value_id: "scientific.stress_ranking",
    });
    const runReads = serve([ranking], {
      responseRunId: R6_RUN_ID,
      stressScenarios: R6_STRESS_SCENARIOS,
    });
    const location = globalThis.location.origin;
    const unrelatedUrl = new URL("/api/v1/control/connectors", location);
    const refreshUrl = import.meta.env.VITE_AUTH_REFRESH_URL?.trim();
    server.use(
      http.get(
        unrelatedUrl.href,
        () => new HttpResponse(null, { status: 401 }),
      ),
    );
    if (refreshUrl) {
      server.use(
        http.post(
          new URL(refreshUrl, location).href,
          () => new HttpResponse(null, { status: 401 }),
        ),
      );
    }

    setAuthAccessToken("expiring-run-view-session");
    const generation = readAuthSessionGeneration();
    const { queryClient, unmount } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    try {
      expect(
        await screen.findByTestId("stress-scenario-diagnostics"),
      ).toBeVisible();
      let otherStatus: number | undefined;
      await act(async () => {
        const otherResponse = await authAwareRuntimeFetch(
          new Request(unrelatedUrl),
        );
        otherStatus = otherResponse.status;
      });
      expect(otherStatus).toBe(401);
      expect(readAuthSessionGeneration()).toBe(generation);
      expect(readAuthSessionState().status).toBe("expired");
      await waitFor(() =>
        expect(
          screen.queryByTestId("stress-scenario-diagnostics"),
        ).not.toBeInTheDocument(),
      );
      await act(() =>
        queryClient.refetchQueries({
          queryKey: ["runs", R6_RUN_ID, "authority-values"],
        }),
      );
      expect(runReads).toEqual([R6_RUN_ID]);
    } finally {
      unmount();
      setAuthAccessToken(null);
    }
  });

  it("withholds stress diagnostics for a different returned run", async () => {
    const requestedRuns = serve(
      [
        refusal({
          surface: "scientific",
          value_id: "scientific.stress_ranking",
        }),
      ],
      {
        responseRunId: "foreign-run",
        stressScenarios: R6_STRESS_SCENARIOS,
      },
    );

    const { queryClient } = renderWithProviders(
      <ScientificDepthPanel runId={R6_RUN_ID} />,
    );
    await waitFor(() => expect(requestedRuns).toEqual([R6_RUN_ID]));
    await waitForSettledProjection(queryClient, R6_RUN_ID, "foreign-run");
    await waitFor(() => {
      expect(rowFor("scientific.stress_ranking")).toBeUndefined();
      expect(screen.queryAllByTestId("authority-refusal")).toHaveLength(0);
      expect(
        screen.queryByText("reason for scientific.stress_ranking"),
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("stress-scenario-diagnostics"),
    ).not.toBeInTheDocument();
    expect(requestedRuns).toEqual([R6_RUN_ID]);
  });

  it("composes no summary over the refusals", async () => {
    serve([
      refusal({ value_id: "readiness.composite_verdict" }),
      refusal({ value_id: "readiness.fairness_audit" }),
      refusal({ value_id: "readiness.harm_assessment" }),
    ]);

    renderWithProviders(<PublicSectorReadinessPanel runId={RUN_ID} />);
    await screen.findByText("reason for readiness.composite_verdict");

    // Eleven honest refusals are the product. A count, a share or a score over them is
    // the DS4-C23 sin rebuilt one layer up, so the glass carries no such number.
    const text =
      screen.getByTestId("public-sector-readiness-panel").textContent ?? "";
    expect(text).not.toMatch(/\b3\b/u);
    expect(text).not.toMatch(/%/u);
    expect(text).not.toMatch(/\bof\s+\d/iu);
  });
});
