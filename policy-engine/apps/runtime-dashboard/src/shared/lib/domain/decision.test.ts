import {
  metricIdentifiability,
  parseDecisionCardPayload,
  readPacketReviewSignals,
} from "@/shared/lib/domain/decision";

describe("decision domain", () => {
  it("promotes every positive expert signal to human review", () => {
    const records = [
      {
        policy_answer: { needs_expert_review: true },
        legal_verification: { needs_expert_review: false },
        diagnostics_summary: {
          requires_expert_review: false,
          human_review_needed: false,
        },
      },
      {
        legal_verification: { needs_expert_review: " TRUE " },
        diagnostics_summary: {
          requires_expert_review: "false",
          human_review_needed: false,
        },
      },
      {
        diagnostics_summary: {
          requires_expert_review: true,
          human_review_needed: false,
        },
      },
    ];

    for (const record of records) {
      expect(readPacketReviewSignals(record)).toEqual({
        expert: true,
        human: true,
      });
    }
  });

  it("does not infer expert review from a human-review signal", () => {
    expect(
      readPacketReviewSignals({
        diagnostics_summary: { human_review_needed: true },
      }),
    ).toEqual({ expert: null, human: true });
    expect(
      readPacketReviewSignals({
        diagnostics_summary: { human_review_needed: false },
      }),
    ).toEqual({ expert: null, human: false });
  });

  it("establishes no expert review only from two nested false signals and no conflicting diagnostic", () => {
    const nestedFalse = {
      policy_answer: { needs_expert_review: false },
      legal_verification: { needs_expert_review: false },
    };

    expect(readPacketReviewSignals(nestedFalse)).toEqual({
      expert: false,
      human: null,
    });
    expect(
      readPacketReviewSignals({
        ...nestedFalse,
        diagnostics_summary: {
          requires_expert_review: " false ",
          human_review_needed: false,
        },
      }),
    ).toEqual({ expert: false, human: false });
  });

  it("keeps partial or invalid expert signals unknown unless another source is positive", () => {
    expect(
      readPacketReviewSignals({
        policy_answer: { needs_expert_review: false },
        legal_verification: { needs_expert_review: false },
        diagnostics_summary: { requires_expert_review: "unconfirmed" },
      }),
    ).toEqual({ expert: null, human: null });
    expect(
      readPacketReviewSignals({
        policy_answer: { needs_expert_review: false },
        diagnostics_summary: {
          requires_expert_review: false,
          human_review_needed: false,
        },
      }),
    ).toEqual({ expert: null, human: false });
    expect(
      readPacketReviewSignals({
        policy_answer: { needs_expert_review: false },
        legal_verification: { needs_expert_review: false },
        diagnostics_summary: { requires_expert_review: null },
      }),
    ).toEqual({ expert: null, human: null });
    expect(
      readPacketReviewSignals({
        policy_answer: { needs_expert_review: false },
        legal_verification: { needs_expert_review: false },
        diagnostics_summary: "malformed-summary",
      }),
    ).toEqual({ expert: null, human: null });
  });

  it("keeps positive review badges when the summary is absent", () => {
    const parsed = parseDecisionCardPayload({
      policy_answer: { needs_expert_review: true },
      simulation_results: {},
    });

    expect(parsed?.diagnosticsBadges).toEqual([
      { label: "human-review:required", ownerKind: "warn" },
      { label: "expert-review:required", ownerKind: "warn" },
    ]);
  });

  it("retains a required badge when structured fields disagree", () => {
    const record = {
      policy_answer: { needs_expert_review: false },
      legal_verification: { needs_expert_review: false },
      diagnostics_summary: {
        requires_expert_review: false,
        human_review_needed: false,
      },
      diagnostic_badges: [
        { kind: "warn", label: "expert-review:required" },
        { kind: "ok", label: "expert-review:not_required" },
        { kind: "ok", label: "human-review:not_required" },
      ],
      simulation_results: {},
    };

    expect(readPacketReviewSignals(record)).toEqual({
      expert: true,
      human: true,
    });
    expect(parseDecisionCardPayload(record)?.diagnosticsBadges).toEqual([
      { label: "expert-review:required", ownerKind: "warn" },
      { label: "human-review:required", ownerKind: "warn" },
    ]);
    expect(
      readPacketReviewSignals({
        ...record,
        diagnostic_badges: [{ label: "human-review:required" }],
      }),
    ).toEqual({ expert: false, human: true });
    expect(
      readPacketReviewSignals({
        diagnostic_badges: [{ label: "expert-review:not_required" }],
      }),
    ).toEqual({ expert: null, human: null });
  });

  it("withholds explicit review labels contradicted by positive packet signals", () => {
    const parsed = parseDecisionCardPayload({
      diagnostic_badges: [
        { kind: "warn", label: "human-review:not_required" },
        { kind: "info", label: "human-review:unknown" },
        { kind: "ok", label: "expert-review:not_required" },
        { kind: "info", label: "expert-review:unknown" },
        { kind: "info", label: "owner:preserved" },
      ],
      policy_answer: { needs_expert_review: true },
      legal_verification: { needs_expert_review: false },
      diagnostics_summary: {
        human_review_needed: false,
        requires_expert_review: false,
      },
      feedback: { issues: [], verdict: "review" },
      simulation_results: {},
    });

    expect(parsed?.diagnosticsBadges).toEqual([
      { label: "owner:preserved", ownerKind: "info" },
      { label: "human-review:required", ownerKind: "warn" },
      { label: "expert-review:required", ownerKind: "warn" },
    ]);
  });

  it.each([
    "decision_admissible",
    " decision_admissible ",
    "\tdecision_admissible",
    "decision_admissible\n",
    "withdrawn",
    "future",
    "",
    " ",
    null,
    1,
  ])(
    "keeps the wire verdict on cards and packets unchanged (%j)",
    (verdict) => {
      const expected = typeof verdict === "string" ? verdict : null;
      const card = parseDecisionCardPayload({
        verdict,
        confidence: "HIGH",
        key_metrics: [],
        issues: {},
      });
      const packet = parseDecisionCardPayload({ governance: { verdict } });
      expect(card?.verdict).toBe(expected);
      expect(packet?.verdict).toBe(expected);
    },
  );

  it("keeps conditional model range separate and gate-ineligible on decision cards", () => {
    const parsed = parseDecisionCardPayload({
      verdict: "REVIEW",
      confidence: "MEDIUM",
      policy_summary: "Conditional model range example",
      key_metrics: [
        {
          name: "GDP Change",
          metric_id: "gdp_change",
          value: 2.5,
          ci_lower: 2.1,
          ci_upper: 3.1,
          unit: "%",
          interval_semantics: "heuristic_range",
          conditional_model_range: [-4, 9],
          conditional_model_metric_id: "gdp_change",
          conditional_model_unit: "%",
          conditional_model_scope: "declared_model_only",
          conditional_model_gate_eligible: false,
          conditional_model_range_semantics:
            "member_mean_difference_given_declared_models",
        },
      ],
    });

    expect(parsed?.keyMetrics[0]).toMatchObject({
      metricId: "gdp_change",
      ciLower: 2.1,
      ciUpper: 3.1,
      conditionalModelSensitivity: {
        lower: -4,
        upper: 9,
        scope: "declared_model_only",
        gateEligible: false,
        rangeSemantics: "member_mean_difference_given_declared_models",
      },
    });

    const promoted = parseDecisionCardPayload({
      verdict: "REVIEW",
      confidence: "MEDIUM",
      policy_summary: "Conditional model range example",
      key_metrics: [
        {
          name: "GDP Change",
          metric_id: "gdp_change",
          value: 2.5,
          unit: "%",
          conditional_model_range: [-4, 9],
          conditional_model_metric_id: "gdp_change",
          conditional_model_unit: "%",
          conditional_model_scope: "declared_model_only",
          conditional_model_gate_eligible: true,
          conditional_model_range_semantics:
            "member_mean_difference_given_declared_models",
        },
      ],
    });
    expect(
      promoted?.keyMetrics[0]?.conditionalModelSensitivity,
    ).toBeUndefined();

    const mismatchedMetric = parseDecisionCardPayload({
      verdict: "REVIEW",
      confidence: "MEDIUM",
      policy_summary: "Mismatched model range example",
      key_metrics: [
        {
          name: "GDP Change",
          metric_id: "gdp_change",
          value: 2.5,
          unit: "%",
          conditional_model_range: [-4, 9],
          conditional_model_metric_id: "unemployment_change",
          conditional_model_unit: "%",
          conditional_model_scope: "declared_model_only",
          conditional_model_gate_eligible: false,
          conditional_model_range_semantics:
            "member_mean_difference_given_declared_models",
        },
      ],
    });
    expect(
      mismatchedMetric?.keyMetrics[0]?.conditionalModelSensitivity,
    ).toBeUndefined();

    const mismatchedUnit = parseDecisionCardPayload({
      verdict: "REVIEW",
      confidence: "MEDIUM",
      policy_summary: "Mismatched model range example",
      key_metrics: [
        {
          name: "GDP Change",
          metric_id: "gdp_change",
          value: 2.5,
          unit: "%",
          conditional_model_range: [-4, 9],
          conditional_model_metric_id: "gdp_change",
          conditional_model_unit: "fraction",
          conditional_model_scope: "declared_model_only",
          conditional_model_gate_eligible: false,
          conditional_model_range_semantics:
            "member_mean_difference_given_declared_models",
        },
      ],
    });
    expect(
      mismatchedUnit?.keyMetrics[0]?.conditionalModelSensitivity,
    ).toBeUndefined();
  });

  it("projects admitted interval-only reports as evidence without creating a key metric", () => {
    const envelope_ref = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
    };
    const interval = {
      confidence_level: 0.8,
      envelope_ref,
      inference_method: "bootstrap",
      interval_semantics: "confidence_interval",
      lower: 1,
      point: 2.5,
      source: "causal",
      upper: 4,
    };
    const packet = {
      governance: { verdict: "review" },
      simulation_results: null,
      uncertainty_bounds: { causal_effect_ci_level: 0.95 },
      uncertainty: { intervals_by_metric: { causal_effect: interval } },
    };
    const read = parseDecisionCardPayload(packet);
    expect(read?.keyMetrics).toEqual([]);
    expect(read?.reportedIntervals).toEqual([
      {
        metricId: "causal_effect",
        interval: {
          lower: 1,
          upper: 4,
          point: 2.5,
          level: 0.8,
          semantics: "confidence_interval",
          method: null,
          inferenceMethod: "bootstrap",
          source: "causal",
          envelopeRef: {
            artifactId: envelope_ref.artifact_id,
            manifestProfileSha256: envelope_ref.manifest_profile_sha256,
          },
        },
      },
    ]);

    const withExistingMetric = parseDecisionCardPayload({
      ...packet,
      simulation_results: { gdp_change: 0.025 },
      uncertainty: {
        intervals_by_metric: {
          gdp_change: interval,
          causal_effect: interval,
          econometric_effect: {
            ...interval,
            envelope_ref: {
              ...envelope_ref,
              manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
            },
          },
          alternate_method: { ...interval, inference_method: "bayesian" },
        },
      },
    });
    expect(
      withExistingMetric?.reportedIntervals?.map((row) => row.metricId),
    ).toEqual(["econometric_effect", "alternate_method"]);

    const missingLevel = parseDecisionCardPayload({
      ...packet,
      uncertainty: {
        intervals_by_metric: {
          causal_effect: { ...interval, confidence_level: null },
        },
      },
    });
    expect(missingLevel?.reportedIntervals?.[0]?.interval.level).toBeNull();
    expect(
      parseDecisionCardPayload({
        ...packet,
        uncertainty: {
          intervals_by_metric: {
            causal_effect: { ...interval, upper: null },
          },
        },
      })?.reportedIntervals,
    ).toEqual([]);
  });

  it.each(["card", "packet"])(
    "preserves missing group totals, explicit zero and cohort shares in a %s",
    (artifact) => {
      const rows = [
        {
          cohort_label: "Observed zero",
          population_share: 0,
          delta: 1,
          primary_delta: 1,
        },
        {
          cohort_label: "Unreported share",
          population_share: null,
          delta: -1,
          primary_delta: -1,
        },
      ];
      const totals = {
        winners_count: 6,
        winners_share: 0.12,
        losers_count: null,
        losers_share: 0,
      };
      const payload =
        artifact === "card"
          ? {
              confidence: "medium",
              key_metrics: [],
              policy_summary: "Sparse group totals.",
              verdict: "review",
              distributional: { ...totals, breakdowns: [["Group", rows]] },
            }
          : {
              governance: { verdict: "review" },
              distributional: {
                ...totals,
                breakdowns: [{ dimension_label: "Group", cohorts: rows }],
              },
            };

      expect(parseDecisionCardPayload(payload)?.distributional).toMatchObject({
        winnersCount: 6,
        winnersShare: 0.12,
        losersCount: null,
        losersShare: 0,
        breakdowns: [
          { rows: [{ populationShare: 0 }, { populationShare: null }] },
        ],
      });
    },
  );

  it("reconciles agent rows through the uniquely bound cohort partition", () => {
    const reportRef = `sha256:${"a".repeat(64)}`;
    const profileRef = `sha256:${"b".repeat(64)}`;
    const sourceRef = `sha256:${"c".repeat(64)}`;
    const packet = {
      governance: { verdict: "review" },
      distributional: {
        report_ref: reportRef,
        report_selector_ref: {
          artifact_id: reportRef,
          kind: "ir.distributional_report",
          media_type: "application/json",
          manifest_profile_sha256: profileRef,
        },
        source_simulation_ref: sourceRef,
        winners_count: 2,
        losers_count: 2,
        neutral_count: 1,
        winners_share: 0.4,
        losers_share: 0.4,
        neutral_share: 0.2,
        vulnerable_losers_count: 1,
        outcome_basis: {
          kind: "modeled_cohort_partition",
          dimension: "income_quintile",
          metric_id: "income_change_pct",
          report_artifact_id: reportRef,
          report_manifest_profile_sha256: profileRef,
          source_simulation_ref: sourceRef,
          winners_cohort_ids: ["Q3", "Q4"],
          losers_cohort_ids: ["Q1", "Q5"],
          neutral_cohort_ids: ["Q2"],
          denominator_count: "10",
          denominator_scope: "selected_modeled_agent_rows",
          population_coverage_status: "not_established",
        },
        breakdowns: [
          {
            dimension: "income_quintile",
            dimension_label: "Income quintiles",
            primary_metric: "income_change_pct",
            denominator_count: 10,
            denominator_scope: "selected_modeled_agent_rows",
            population_coverage_status: "not_established",
            cohorts: [
              {
                cohort_id: "Q1",
                cohort_label: "Q1",
                member_count: 2,
                population_share: 0.2,
                delta: -1,
                is_vulnerable: true,
                impact_direction: "positive",
              },
              {
                cohort_id: "Q2",
                cohort_label: "Q2",
                member_count: 2,
                population_share: 0.2,
                delta: 1,
                is_vulnerable: false,
                impact_direction: "negative",
              },
              {
                cohort_id: "Q3",
                cohort_label: "Q3",
                member_count: 2,
                population_share: 0.2,
                delta: 1,
                is_vulnerable: false,
                impact_direction: "neutral",
              },
              {
                cohort_id: "Q4",
                cohort_label: "Q4",
                member_count: 2,
                population_share: 0.2,
                delta: -1,
                is_vulnerable: false,
                impact_direction: "negative",
              },
              {
                cohort_id: "Q5",
                cohort_label: "Q5",
                member_count: 2,
                population_share: 0.2,
                delta: 1,
                is_vulnerable: false,
                impact_direction: "positive",
              },
            ],
          },
        ],
      },
    };
    const parsed = parseDecisionCardPayload(packet)?.distributional;
    expect(parsed?.modeledRowsDenominator).toEqual({
      count: 10,
      scope: "selected_modeled_agent_rows",
      populationCoverageStatus: "not_established",
    });
    expect(parsed?.breakdowns[0]).toMatchObject({
      denominator: { count: 10 },
      rows: [
        { cohortId: "Q1", memberCount: 2, denominator: { count: 10 } },
        { cohortId: "Q2", memberCount: 2, denominator: { count: 10 } },
        { cohortId: "Q3", memberCount: 2, denominator: { count: 10 } },
        { cohortId: "Q4", memberCount: 2, denominator: { count: 10 } },
        { cohortId: "Q5", memberCount: 2, denominator: { count: 10 } },
      ],
    });

    const mixed = structuredClone(packet);
    mixed.distributional.breakdowns[0].cohorts[1].member_count = 1;
    const mixedRead = parseDecisionCardPayload(mixed)?.distributional;
    expect(mixedRead?.breakdowns[0]).not.toHaveProperty("denominator");
    for (const row of mixedRead?.breakdowns[0].rows ?? []) {
      expect(row).not.toHaveProperty("memberCount");
      expect(row).not.toHaveProperty("denominator");
    }

    const staleAggregate = structuredClone(packet);
    staleAggregate.distributional.winners_share = 0.3;
    expect(
      parseDecisionCardPayload(staleAggregate)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const staleSource = structuredClone(packet);
    staleSource.distributional.report_selector_ref.artifact_id = `sha256:${"d".repeat(64)}`;
    expect(
      parseDecisionCardPayload(staleSource)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const wrongBucket = structuredClone(packet);
    wrongBucket.distributional.outcome_basis.winners_cohort_ids = [
      "Q3",
      "missing",
    ];
    expect(
      parseDecisionCardPayload(wrongBucket)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const unsafeCount = structuredClone(packet);
    unsafeCount.distributional.breakdowns[0].denominator_count =
      Number.MAX_SAFE_INTEGER + 1;
    expect(
      parseDecisionCardPayload(unsafeCount)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const mismatchedFlatCount = structuredClone(packet);
    Reflect.set(
      mismatchedFlatCount.distributional.breakdowns[0].cohorts[0],
      "metadata",
      {
        "policyos.distributional.modeled_cohort_denominator.v1": {
          schema_version: "1.0",
          member_count: 1,
          denominator_count: 10,
          denominator_scope: "selected_modeled_agent_rows",
          population_coverage_status: "not_established",
        },
      },
    );
    expect(
      parseDecisionCardPayload(mismatchedFlatCount)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const duplicateDimension = structuredClone(packet);
    duplicateDimension.distributional.breakdowns.push({
      ...structuredClone(duplicateDimension.distributional.breakdowns[0]),
      primary_metric: "employment_change_pct",
    });
    expect(
      parseDecisionCardPayload(duplicateDimension)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const wrongSelectorKind = structuredClone(packet);
    wrongSelectorKind.distributional.report_selector_ref.kind =
      "ir.other_report";
    expect(
      parseDecisionCardPayload(wrongSelectorKind)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const wrongMediaType = structuredClone(packet);
    wrongMediaType.distributional.report_selector_ref.media_type = "text/plain";
    expect(
      parseDecisionCardPayload(wrongMediaType)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const wrongProfile = structuredClone(packet);
    wrongProfile.distributional.report_selector_ref.manifest_profile_sha256 =
      "profile";
    expect(
      parseDecisionCardPayload(wrongProfile)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const matchingInvalidRefs = structuredClone(packet);
    matchingInvalidRefs.distributional.report_ref = "report";
    matchingInvalidRefs.distributional.report_selector_ref.artifact_id =
      "report";
    matchingInvalidRefs.distributional.outcome_basis.report_artifact_id =
      "report";
    matchingInvalidRefs.distributional.report_selector_ref.manifest_profile_sha256 =
      "profile";
    matchingInvalidRefs.distributional.outcome_basis.report_manifest_profile_sha256 =
      "profile";
    expect(
      parseDecisionCardPayload(matchingInvalidRefs)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const unsupportedDimension = structuredClone(packet);
    unsupportedDimension.distributional.outcome_basis.dimension =
      "income_group";
    unsupportedDimension.distributional.breakdowns[0].dimension =
      "income_group";
    expect(
      parseDecisionCardPayload(unsupportedDimension)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const nonCanonicalCount = structuredClone(packet);
    Reflect.set(
      nonCanonicalCount.distributional.breakdowns[0].cohorts[0],
      "member_count",
      "2,",
    );
    expect(
      parseDecisionCardPayload(nonCanonicalCount)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const nonCanonicalAggregate = structuredClone(packet);
    Reflect.set(nonCanonicalAggregate.distributional, "winners_count", "0x2");
    expect(
      parseDecisionCardPayload(nonCanonicalAggregate)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const missingSourceBinding = structuredClone(packet);
    Reflect.deleteProperty(
      missingSourceBinding.distributional.outcome_basis,
      "source_simulation_ref",
    );
    expect(
      parseDecisionCardPayload(missingSourceBinding)?.distributional
        ?.modeledRowsDenominator,
    ).toBeUndefined();

    const historicalNullSource = structuredClone(packet);
    Reflect.set(
      historicalNullSource.distributional,
      "source_simulation_ref",
      null,
    );
    Reflect.deleteProperty(
      historicalNullSource.distributional.outcome_basis,
      "source_simulation_ref",
    );
    expect(
      parseDecisionCardPayload(historicalNullSource)?.distributional
        ?.modeledRowsDenominator,
    ).toEqual({
      count: 10,
      scope: "selected_modeled_agent_rows",
      populationCoverageStatus: "not_established",
    });
  });

  it("preserves a near-zero reported estimate and the exact diagnostic limitation", () => {
    const parsed = parseDecisionCardPayload({
      governance: { verdict: "review" },
      causal: {
        status: "success",
        point_estimate: -1.9800560336114032e-14,
        diagnostics: [
          {
            test_name: "pre_trend_parallelism",
            passed: true,
            details: {
              identification_authority: false,
              limitation:
                "Non-rejection cannot establish untreated potential-outcome parallel trends.",
            },
          },
        ],
      },
    });

    expect(parsed?.causalReport).toEqual({
      status: "success",
      statusReason: null,
      pointEstimate: -1.9800560336114032e-14,
      diagnosticsAvailable: true,
      limitations: [
        "Non-rejection cannot establish untreated potential-outcome parallel trends.",
      ],
    });
  });

  it("preserves the selected report when diagnostics are absent or empty", () => {
    const packet = { governance: { verdict: "review" } };
    const causal = {
      status: "input_invalid",
      status_reason: "DiD requires both treated and control groups",
      point_estimate: null,
    };

    expect(parseDecisionCardPayload(packet)?.causalReport).toBeUndefined();
    expect(
      parseDecisionCardPayload({ ...packet, causal })?.causalReport,
    ).toEqual({
      status: "input_invalid",
      statusReason: "DiD requires both treated and control groups",
      pointEstimate: null,
      diagnosticsAvailable: false,
      limitations: [],
    });
    expect(
      parseDecisionCardPayload({
        ...packet,
        causal: { ...causal, diagnostics: [] },
      })?.causalReport?.diagnosticsAvailable,
    ).toBe(false);
  });

  it.each([
    {
      name: "not testable",
      status: "not_testable",
      statistic: null,
      p: null,
      available: false,
    },
    {
      name: "no detected pretrend",
      status: "no_detected_pretrend",
      statistic: 0,
      p: 1,
      available: true,
    },
    {
      name: "detected violation",
      status: "evidence_of_violation",
      statistic: 2,
      p: 0.01,
      available: true,
    },
    {
      name: "missing test statistic",
      status: "no_detected_pretrend",
      statistic: null,
      p: 1,
      available: false,
    },
    {
      name: "unknown status",
      status: "unknown",
      statistic: 0,
      p: 1,
      available: false,
    },
  ])(
    "preserves the selected estimate with a $name diagnostic",
    ({ status, statistic, p, available }) => {
      const digest = (digit: string) => `sha256:${digit.repeat(64)}`;
      const report = parseDecisionCardPayload({
        causal_projection_status: "reconciled",
        causal: {
          report_ref: digest("1"),
          report_manifest_profile_sha256: digest("2"),
          method_result_ref: {
            artifact_id: digest("3"),
            kind: "scientist.method_result.causal.inference.did",
            media_type: "application/json",
            manifest_profile_sha256: digest("4"),
          },
          observational_source_ref: {
            artifact_id: digest("5"),
            kind: "ir.observational_data",
            media_type: "application/json",
            manifest_profile_sha256: digest("6"),
          },
          status: "success",
          method: "difference_in_differences",
          inference_method: "asymptotic",
          point_estimate: 3,
          confidence_interval: [2, 4],
          confidence_level: 0.95,
          n_treated: 3,
          n_control: 3,
          pre_periods: status === "not_testable" ? 2 : 3,
          post_periods: 4,
          diagnostics: [
            {
              test_name: "pre_trend_parallelism",
              statistic,
              p_value: p,
              details: { status, identification_authority: false },
            },
            { test_name: "parallel_trends_warning", details: { status } },
          ],
        },
      })?.causalReport;

      expect(report?.pointEstimate).toBe(3);
      expect(report?.selectedBasis?.interval).toMatchObject({
        lower: 2,
        upper: 4,
        level: 0.95,
      });
      expect(report?.diagnosticsAvailable).toBe(available);
    },
  );

  it("preserves opaque owner verdict labels without guessing a decision grade", () => {
    const novel = parseDecisionCardPayload({
      confidence: "medium",
      issues: {},
      key_metrics: [],
      policy_summary: "Opaque owner verdict",
      verdict: "future-owner-grade",
    });
    const familiarSpelling = parseDecisionCardPayload({
      confidence: "medium",
      issues: {},
      key_metrics: [],
      policy_summary: "Familiar spelling is still owner data",
      verdict: "approved",
    });

    expect(novel?.verdict).toBe("future-owner-grade");
    expect(familiarSpelling?.verdict).toBe("approved");
  });

  it("preserves owner issue labels opaquely without inferring severity authority", () => {
    const parsed = parseDecisionCardPayload({
      feedback: {
        issues: [
          {
            message: "Owner-authored issue detail",
            pass_id: "future-owner-pass",
            severity: "novel-owner-severity",
          },
          {
            pass_id: "familiar-spelling",
            severity: "blocker",
          },
        ],
        verdict: "review",
      },
      simulation_results: {},
    });

    expect(parsed?.diagnosticsBadges).toEqual([
      {
        label: "future-owner-pass: Owner-authored issue detail",
        ownerKind: "novel-owner-severity",
      },
      { label: "familiar-spelling", ownerKind: "blocker" },
    ]);
    expect(parsed?.issues).toEqual({
      blockedPasses: [],
      blockerCount: null,
      infoCount: null,
      warningCount: null,
    });
    expect(parsed?.confidence).toBeNull();
    expect(parsed?.verdict).toBe("review");
  });

  it("preserves every generated identifiability member and rejects extensions as unknown", () => {
    const generatedMembers = [
      "assumed",
      "estimated",
      "identified",
      "unknown",
    ] as const;

    for (const identifiability of generatedMembers) {
      const parsed = parseDecisionCardPayload({
        feedback: { issues: [], verdict: "review" },
        metric_significance: {
          score: { effect_size: { identifiability, point: 0.5 } },
        },
        simulation_results: { score: 0.5 },
      });

      expect(parsed?.keyMetrics[0]?.identifiability).toBe(identifiability);
    }

    const extension = parseDecisionCardPayload({
      feedback: { issues: [], verdict: "review" },
      metric_significance: {
        score: {
          effect_size: {
            identifiability: "novel_owner_extension",
            point: 0.5,
          },
        },
      },
      simulation_results: { score: 0.5 },
    });

    expect(extension?.keyMetrics[0]).not.toHaveProperty("identifiability");
    expect(metricIdentifiability(extension?.keyMetrics[0] ?? {})).toBe(
      "unknown",
    );
  });

  it("preserves explicit badges without truncation or summary inference", () => {
    const parsed = parseDecisionCardPayload({
      confidence: "medium",
      diagnostic_badges: [
        { kind: "ok", label: "transport:direct" },
        { kind: "??", label: "custom:unknown" },
        null,
        { kind: "warn", label: "warn" },
        { kind: "fail", label: null },
        { kind: "fail", label: "fail" },
        { kind: "unknown", label: "unknown" },
        { kind: "ok", label: "sixth-supplied" },
      ],
      diagnostics_summary: {
        human_review_needed: false,
        legal_executed: false,
        uncertainty_available: false,
      },
      distributional: {
        breakdowns: [
          [
            "Region",
            [
              {
                cohort_label: "North",
                direction: "down",
                is_vulnerable: true,
                population_share: "0.4",
                primary_delta: "-0.6",
              },
              {
                cohort_label: "South",
                direction: "up",
                population_share: "0.6",
                primary_delta: "0.3",
              },
            ],
          ],
        ],
        gini_after: "0.25",
        gini_before: "0.3",
        gini_delta: "-0.05",
        losers_count: "2",
        losers_share: "0.2",
        winners_count: "10",
        vulnerable_losers_count: 1,
        winners_share: "0.8",
      },
      generated_at: "2026-03-09T10:00:00Z",
      issues: {
        blocked_passes: ["transport", null],
        blocker_count: "1",
        info_count: "3",
        warning_count: "2",
      },
      key_metrics: [
        {
          ci_level: "0.9",
          ci_lower: "10",
          ci_upper: "15",
          name: "GDP Change",
          unit: "%",
          value: "12.5",
        },
        {
          value: "n/a",
        },
      ],
      intervention_count: "2",
      policy_summary: "Explicit summary",
      run_id: "run-card",
      total_duration_ms: "1200",
      verdict: "approved",
    });

    expect(parsed).toEqual({
      confidence: "medium",
      diagnosticsBadges: [
        { label: "transport:direct", ownerKind: "ok" },
        { label: "custom:unknown", ownerKind: "??" },
        { label: "warn", ownerKind: "warn" },
        { label: "fail", ownerKind: "fail" },
        { label: "unknown", ownerKind: "unknown" },
        { label: "sixth-supplied", ownerKind: "ok" },
      ],
      distributional: {
        breakdowns: [
          {
            dimensionLabel: "Region",
            rows: [
              {
                cohortLabel: "North",
                direction: "down",
                isVulnerable: true,
                populationShare: 0.4,
                primaryDelta: -0.6,
              },
              {
                cohortLabel: "South",
                direction: "up",
                isVulnerable: false,
                populationShare: 0.6,
                primaryDelta: 0.3,
              },
            ],
          },
        ],
        giniAfter: 0.25,
        giniBefore: 0.3,
        giniDelta: -0.05,
        losersCount: 2,
        losersShare: 0.2,
        vulnerableLosersCount: 1,
        winnersCount: 10,
        winnersShare: 0.8,
      },
      generatedAt: "2026-03-09T10:00:00Z",
      interventionCount: 2,
      issues: {
        blockedPasses: ["transport"],
        blockerCount: 1,
        infoCount: 3,
        warningCount: 2,
      },
      keyMetrics: [
        {
          ciLevel: 0.9,
          ciLower: 10,
          ciUpper: 15,
          formatted: "+12.50",
          name: "GDP Change",
          unit: "%",
          value: 12.5,
        },
      ],
      metricComparisons: [],
      metricValidationFamilyAdjustment: null,
      reportedIntervals: [],
      policySummary: "Explicit summary",
      runId: "run-card",
      sourceKind: "decision_card",
      totalDurationMs: 1200,
      verdict: "approved",
    });
  });

  it("preserves partial summary values and leaves missing or invalid booleans unknown", () => {
    const mixed = parseDecisionCardPayload({
      diagnostics_summary: {
        transport_status: "owner_transport_variant",
        legal_executed: "false",
        replay_readiness: "candidate-replay-state",
        human_review_needed: null,
        uncertainty_available: "not established",
      },
      simulation_results: {},
    });

    expect(mixed?.diagnosticsBadges).toEqual([
      { label: "transport:owner_transport_variant", ownerKind: null },
      { label: "legal:not_run", ownerKind: null },
      { label: "replay:candidate-replay-state", ownerKind: null },
      { label: "human-review:unknown", ownerKind: null },
      { label: "uncertainty:unknown", ownerKind: null },
    ]);

    const missing = parseDecisionCardPayload({
      diagnostics_summary: {
        transport_status: "direct",
        replay_readiness: "ready",
      },
      simulation_results: {},
    });
    expect(missing?.diagnosticsBadges).toEqual([
      { label: "transport:direct", ownerKind: null },
      { label: "legal:unknown", ownerKind: null },
      { label: "replay:ready", ownerKind: null },
      { label: "human-review:unknown", ownerKind: null },
      { label: "uncertainty:unknown", ownerKind: null },
    ]);

    expect(
      parseDecisionCardPayload({
        diagnostics_summary: null,
        simulation_results: {},
      })?.diagnosticsBadges,
    ).toEqual([]);
  });

  it("preserves opaque packet diagnostics without deriving confidence or severity", () => {
    const parsed = parseDecisionCardPayload({
      diagnostics_summary: {
        human_review_needed: true,
        legal_executed: false,
        replay_readiness: "incomplete",
        transport_status: "non_transportable",
        uncertainty_available: false,
      },
      distributional: {
        breakdowns: [
          {
            cohorts: [
              {
                cohort_label: "Low income",
                delta: "-0.7",
                impact_direction: "down",
                is_vulnerable: true,
                population_share: "0.2",
              },
              {
                cohort_label: "High income",
                delta: "0.1",
                impact_direction: "up",
                population_share: "0.8",
              },
            ],
            dimension_label: "Income",
          },
        ],
        losers_count: "4",
        losers_share: "0.25",
        overall_gini_after: "0.35",
        overall_gini_before: "0.4",
        overall_gini_delta: "-0.05",
        winners_count: "12",
        vulnerable_losers_count: 1,
        winners_share: "0.75",
      },
      feedback: {
        issues: [
          { pass_id: "transport", severity: "blocker" },
          { severity: "warning" },
          { severity: "info" },
        ],
        verdict: "fail",
      },
      generated_at: "2026-03-09T11:00:00Z",
      policy_ir: {
        policy_spec: {
          interventions: [{}, {}],
        },
      },
      run_id: "run-packet",
      run_timeline: {
        summary: {
          duration_ms: "4567",
        },
      },
      simulation_results: {
        custom_metric: 5,
        gdp_change: 0.12,
        unemployment_change: -0.01,
      },
      metric_significance: {
        gdp_change: {
          alpha: 0.05,
          effect_size: {
            identifiability: "assumed",
            method: "bayesian",
            point: 0.12,
          },
          p_adj: 0.01,
          p_value: 0.01,
          significant: true,
          test_label: "DeLong AUC",
        },
      },
      metric_validation_comparisons: [
        {
          alpha: 0.05,
          assumption_warnings: ["paired_test"],
          baseline_model_id: "baseline",
          baseline_value: 0.71,
          candidate_model_id: "candidate",
          candidate_value: 0.76,
          ci_high: 0.08,
          ci_level: 0.95,
          ci_low: 0.01,
          delta_value: 0.05,
          effect_size: 0.05,
          family_id: "holdout_v1:baseline_vs_candidate",
          family_scope: "per_candidate",
          metric_direction: "higher_is_better",
          metric_id: "accuracy",
          p_adj: 0.02,
          p_value: 0.02,
          significant: true,
          statistic: 0.8,
          test_id: "mcnemar_exact",
          test_label: "McNemar exact",
        },
      ],
      metric_validation_family_adjustment: {
        alpha: 0.05,
        dependency_assumption: "arbitrary",
        error_rate_target: "FWER",
        hypotheses_total: 1,
        method: "holm",
      },
      uncertainty_bounds: {
        gdp_change_ci_level: 0.95,
        gdp_change_lower: 0.1,
        gdp_change_upper: 0.14,
      },
    });

    expect(parsed).toEqual({
      confidence: null,
      diagnosticsBadges: [
        { label: "transport:non_transportable", ownerKind: null },
        { label: "legal:not_run", ownerKind: null },
        { label: "replay:incomplete", ownerKind: null },
        { label: "human-review:required", ownerKind: "warn" },
        { label: "uncertainty:not_available", ownerKind: null },
        { label: "transport", ownerKind: "blocker" },
        { label: "Owner issue 2", ownerKind: "warning" },
        { label: "Owner issue 3", ownerKind: "info" },
      ],
      distributional: {
        breakdowns: [
          {
            dimensionLabel: "Income",
            rows: [
              {
                cohortLabel: "Low income",
                direction: "down",
                isVulnerable: true,
                populationShare: 0.2,
                primaryDelta: -0.7,
              },
              {
                cohortLabel: "High income",
                direction: "up",
                isVulnerable: false,
                populationShare: 0.8,
                primaryDelta: 0.1,
              },
            ],
          },
        ],
        giniAfter: 0.35,
        giniBefore: 0.4,
        giniDelta: -0.05,
        losersCount: 4,
        losersShare: 0.25,
        vulnerableLosersCount: 1,
        winnersCount: 12,
        winnersShare: 0.75,
      },
      generatedAt: "2026-03-09T11:00:00Z",
      interventionCount: 2,
      issues: {
        blockedPasses: [],
        blockerCount: null,
        infoCount: null,
        warningCount: null,
      },
      keyMetrics: [
        {
          ciLevel: 0.95,
          ciLower: 0.1,
          ciUpper: 0.14,
          alpha: 0.05,
          effectSize: 0.12,
          formatted: "+12.00",
          identifiability: "assumed",
          name: "GDP Change",
          pAdj: 0.01,
          pValue: 0.01,
          significant: true,
          testLabel: "DeLong AUC",
          uncertaintyMethod: "bayesian",
          unit: "%",
          value: 12,
        },
        {
          ciLevel: null,
          ciLower: null,
          ciUpper: null,
          formatted: "-1.00",
          name: "Unemployment Change",
          unit: "%",
          value: -1,
        },
      ],
      metricComparisons: [
        {
          alpha: 0.05,
          assumptionWarnings: ["paired_test"],
          baselineModelId: "baseline",
          baselineValue: 0.71,
          calibrationWarnings: [],
          candidateModelId: "candidate",
          candidateValue: 0.76,
          ciHigh: 0.08,
          ciLevel: 0.95,
          ciLow: 0.01,
          deltaValue: 0.05,
          effectSize: 0.05,
          familyId: "holdout_v1:baseline_vs_candidate",
          familyScope: "per_candidate",
          id: "baseline:candidate:accuracy:0",
          metricDirection: "higher_is_better",
          metricId: "accuracy",
          metricLabel: "Accuracy",
          pAdj: 0.02,
          pValue: 0.02,
          resamplingMethod: null,
          sampleSizeEffective: null,
          significant: true,
          statistic: 0.8,
          testId: "mcnemar_exact",
          testLabel: "McNemar exact",
        },
      ],
      metricValidationFamilyAdjustment: {
        alpha: 0.05,
        dependencyAssumption: "arbitrary",
        errorRateTarget: "FWER",
        hypothesesTotal: 1,
        method: "holm",
      },
      reportedIntervals: [],
      policySummary: "Policy with 2 intervention(s)",
      runId: "run-packet",
      sourceKind: "decision_packet",
      totalDurationMs: 4567,
      verdict: "fail",
    });
  });

  it("keeps absent confidence unknown while deriving non-authority display fields", () => {
    const parsed = parseDecisionCardPayload({
      feedback: {
        issues: [{ severity: "warning" }],
        verdict: "pass",
      },
      policy_ir: {},
      run_id: "run-fallback",
      simulation_results: {
        custom_score: 1.25,
        schema_version: "v1",
      },
    });

    expect(parsed).toMatchObject({
      confidence: null,
      keyMetrics: [
        {
          formatted: "+1.25",
          name: "Custom Score",
          value: 1.25,
        },
      ],
      policySummary: "Policy data attached",
      verdict: "pass",
    });
    expect(parseDecisionCardPayload({ run_id: "no-shape" })).toBeNull();
    expect(parseDecisionCardPayload(null)).toBeNull();
  });
});
