import {
  normalizeSimulationPayload,
  readModeledRowsDenominator,
} from "@/shared/lib/domain/simulation";

describe("simulation domain", () => {
  it("uses a content-bound 80% interval and ignores a broken typed record before legacy fallback", () => {
    const envelopeRef = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      manifest_profile_sha256: "b".repeat(64),
    };
    const model = normalizeSimulationPayload("scientist.decision_packet", {
      simulation_results: { documented: 0.4, legacy: 0.4 },
      uncertainty_bounds: {
        documented_lower: 0.15,
        documented_upper: 0.65,
        documented_ci_level: 0.95,
        legacy_lower: 0.2,
        legacy_upper: 0.6,
        legacy_ci_level: 0.8,
      },
      uncertainty: {
        intervals_by_metric: {
          documented: {
            lower: 0.2,
            upper: 0.6,
            point: 0.4,
            confidence_level: 0.8,
            interval_semantics: "credible_interval",
            propagation_method: "monte_carlo",
            source: "calibration",
            envelope_ref: envelopeRef,
          },
          legacy: {
            lower: 0.6,
            upper: 0.2,
            confidence_level: 0.95,
            interval_semantics: "confidence_interval",
          },
        },
      },
    });
    expect(
      model?.metrics.find((metric) => metric.key === "documented"),
    ).toMatchObject({
      ciLower: 0.2,
      ciUpper: 0.6,
      ciLevel: 0.8,
      reportedInterval: {
        lower: 0.2,
        upper: 0.6,
        point: 0.4,
        level: 0.8,
        semantics: "credible_interval",
        method: "monte_carlo",
        source: "calibration",
        envelopeRef: {
          artifactId: envelopeRef.artifact_id,
          manifestProfileSha256: envelopeRef.manifest_profile_sha256,
        },
      },
    });
    expect(
      model?.metrics.find((metric) => metric.key === "legacy"),
    ).toMatchObject({
      ciLower: 0.2,
      ciUpper: 0.6,
      ciLevel: 0.8,
    });
  });

  it("normalizes metrics payloads with bounds, series, and embedded distributional data", () => {
    const model = normalizeSimulationPayload("foundry.metrics", {
      distributional: {
        breakdowns: [
          {
            cohorts: [
              {
                cohort_id: "low",
                cohort_label: "Low income",
                impact_direction: "down",
                is_vulnerable: true,
                metric_deltas: { delta: -0.5 },
                population_share: "0.2",
              },
            ],
            dimension: "income_group",
            gini_after: "0.35",
            gini_before: "0.4",
            gini_delta: "-0.05",
            primary_metric: "delta",
          },
        ],
        losers_count: "4",
        losers_share: "0.25",
        overall_gini_after: "0.35",
        overall_gini_before: "0.4",
        overall_gini_delta: "-0.05",
        winners_count: "12",
        winners_share: "0.75",
      },
      extra_metric_history: [5, 6, 7],
      series_comparison: {
        observed_income: {
          model: [11, 13],
          real: [10, 12],
          time: [1, 2],
        },
      },
      time_series: {
        gdp_change: {
          baseline: [1, 2],
          lower_1sigma: [0.8, 1.8],
          policy: [3, 4],
          upper_1sigma: [1.2, 2.2],
        },
      },
      metric_significance: {
        gdp_change: {
          alpha: 0.05,
          assumption_warnings: ["paired_test"],
          effect_size: 0.12,
          p_adj: 0.01,
          p_value: 0.01,
          significant: true,
          test_label: "Paired t-test",
        },
      },
      uncertainty_bounds: {
        gdp_change_ci_level: 0.95,
        gdp_change_lower: 0.1,
        gdp_change_upper: 0.14,
        inflation_change_point: -0.03,
      },
      values: {
        gdp_change: 0.12,
        inflation_change: -0.03,
        schema_version: "v1",
      },
    });

    expect(model).toMatchObject({
      boundsByMetric: {
        gdp_change: {
          ciLevel: 0.95,
          lower: 0.1,
          point: null,
          upper: 0.14,
        },
        inflation_change: {
          ciLevel: null,
          lower: null,
          point: -0.03,
          upper: null,
        },
      },
      distributional: {
        breakdowns: [
          {
            cohorts: [
              {
                cohortId: "low",
                cohortLabel: "Low income",
                delta: -0.5,
                impactDirection: "down",
                isVulnerable: true,
                populationShare: 0.2,
              },
            ],
            dimensionLabel: "Income Group",
            primaryMetric: "delta",
          },
        ],
      },
      notes: [],
      sourceKind: "metrics",
    });
    expect(model?.metrics).toEqual([
      {
        ciLevel: 0.95,
        ciLower: 0.1,
        ciUpper: 0.14,
        alpha: 0.05,
        assumptionWarnings: ["paired_test"],
        effectSize: 0.12,
        formatted: "+12.00",
        key: "gdp_change",
        label: "GDP Change",
        pAdj: 0.01,
        pValue: 0.01,
        significant: true,
        testLabel: "Paired t-test",
        unit: "%",
        value: 12,
      },
      {
        ciLevel: null,
        ciLower: null,
        ciUpper: null,
        formatted: "-3.00",
        key: "inflation_change",
        label: "Inflation Change",
        unit: "%",
        value: -3,
      },
    ]);
    expect(model?.timeSeries).toEqual([
      {
        id: "gdp_change",
        label: "Gdp Change",
        mode: "baseline_policy",
        axisKind: "ordinal_step",
        points: [
          {
            baseline: 1,
            lower1: 0.8,
            lower2: null,
            policy: 3,
            step: 0,
            upper1: 1.2,
            upper2: null,
          },
          {
            baseline: 2,
            lower1: 1.8,
            lower2: null,
            policy: 4,
            step: 1,
            upper1: 2.2,
            upper2: null,
          },
        ],
        supportsUncertainty: true,
      },
      {
        id: "observed_income",
        label: "Observed Income",
        mode: "observed_fitted",
        axisKind: "source_time",
        points: [
          { fitted: 11, observed: 10, step: 1 },
          { fitted: 13, observed: 12, step: 2 },
        ],
        supportsUncertainty: false,
      },
      {
        id: "extra_metric_history",
        label: "Extra Metric History",
        mode: "single",
        axisKind: "ordinal_step",
        points: [
          { step: 0, value: 5 },
          { step: 1, value: 6 },
          { step: 2, value: 7 },
        ],
        supportsUncertainty: false,
      },
    ]);
  });

  it("does not label an unbound raw breakdown as the selected modeled population", () => {
    const payload = {
      breakdowns: [
        {
          dimension: "income_group",
          dimension_label: "Income groups",
          primary_metric: "income_change_pct",
          cohorts: [
            {
              cohort_id: "lower",
              cohort_label: "Lower half",
              population_share: 0.5,
              metric_deltas: { income_change_pct: -1 },
              metadata: {
                "policyos.distributional.modeled_cohort_denominator.v1": {
                  schema_version: "1.0",
                  member_count: 5,
                  denominator_count: 10,
                  denominator_scope: "selected_modeled_agent_rows",
                  population_coverage_status: "not_established",
                },
              },
            },
            {
              cohort_id: "upper",
              cohort_label: "Upper half",
              population_share: 0.5,
              metric_deltas: { income_change_pct: 1 },
              metadata: {
                "policyos.distributional.modeled_cohort_denominator.v1": {
                  schema_version: "1.0",
                  member_count: 5,
                  denominator_count: 10,
                  denominator_scope: "selected_modeled_agent_rows",
                  population_coverage_status: "not_established",
                },
              },
            },
          ],
        },
      ],
    };
    const normalized = normalizeSimulationPayload(
      "ir.distributional_report",
      payload,
    );
    expect(normalized?.distributional?.breakdowns[0]).not.toHaveProperty(
      "denominator",
    );
    expect(
      normalized?.distributional?.breakdowns[0]?.cohorts[0],
    ).not.toHaveProperty("memberCount");

    const missingVersion = structuredClone(payload);
    const missingVersionBasis = missingVersion.breakdowns[0].cohorts[1]
      .metadata[
      "policyos.distributional.modeled_cohort_denominator.v1"
    ] as Record<string, unknown>;
    delete missingVersionBasis.schema_version;
    expect(
      normalizeSimulationPayload("ir.distributional_report", missingVersion)
        ?.distributional?.breakdowns[0],
    ).not.toHaveProperty("denominator");

    const staleCount = structuredClone(payload);
    staleCount.breakdowns[0].cohorts[1].metadata[
      "policyos.distributional.modeled_cohort_denominator.v1"
    ].member_count = 4;
    expect(
      normalizeSimulationPayload("ir.distributional_report", staleCount)
        ?.distributional?.breakdowns[0],
    ).not.toHaveProperty("denominator");
  });

  it("rejects unsafe integer denominators before rendering them", () => {
    expect(
      readModeledRowsDenominator({
        denominator_count: Number.MAX_SAFE_INTEGER + 1,
        denominator_scope: "selected_modeled_agent_rows",
        population_coverage_status: "not_established",
      }),
    ).toBeNull();
    expect(
      readModeledRowsDenominator({
        denominator_count: "9".repeat(400),
        denominator_scope: "selected_modeled_agent_rows",
        population_coverage_status: "not_established",
      }),
    ).toBeNull();
  });

  it("preserves missing chart slots and distinguishes source time from ordinal steps", () => {
    const model = normalizeSimulationPayload("foundry.metrics", {
      loss_history: [1, null, 3],
      series_comparison: {
        calendar_gap: {
          time: [2019, 2020, 2021],
          real: [10, null, 12],
          model: [11, null, 13],
        },
        invalid_time_coordinate: {
          time: [2019, "2020", 2021],
          real: [20, 21, 22],
          model: [30, 31, 32],
        },
        null_time_coordinate: {
          time: [2019, null, 2021],
          real: [40, 41, 42],
          model: [50, 51, 52],
        },
        no_time_axis: {
          time: null,
          real: [60, null, 62],
          model: [70, null, 72],
        },
        longer_time_axis: {
          time: [2019, 2020, 2021],
          real: [80, 81],
          model: [90],
        },
      },
      time_series: {
        baseline_policy: {
          baseline: [100, null, 102],
          policy: [110, null, 112],
        },
        empty_bounds: {
          baseline: [1, 2],
          policy: [2, 3],
          lower_1sigma: [null, null],
          upper_1sigma: [null, null],
        },
        zero_bound: {
          baseline: [1, 2],
          policy: [2, 3],
          lower_1sigma: [0, null],
        },
      },
    });
    if (!model) {
      throw new Error("metrics payload should produce a simulation model");
    }

    const seriesById = new Map(
      model.timeSeries.map((series) => [series.id, series]),
    );
    expect(seriesById.get("calendar_gap")).toMatchObject({
      axisKind: "source_time",
      points: [
        { step: 2019, observed: 10, fitted: 11 },
        { step: 2020, observed: null, fitted: null },
        { step: 2021, observed: 12, fitted: 13 },
      ],
    });
    expect(seriesById.get("invalid_time_coordinate")).toMatchObject({
      axisKind: "source_time",
      points: [
        { step: 2019, observed: 20, fitted: 30 },
        { step: null, observed: 21, fitted: 31 },
        { step: 2021, observed: 22, fitted: 32 },
      ],
    });
    expect(seriesById.get("null_time_coordinate")).toMatchObject({
      axisKind: "source_time",
      points: [
        { step: 2019, observed: 40, fitted: 50 },
        { step: null, observed: 41, fitted: 51 },
        { step: 2021, observed: 42, fitted: 52 },
      ],
    });
    expect(seriesById.get("no_time_axis")).toMatchObject({
      axisKind: "ordinal_step",
      points: [
        { step: 0, observed: 60, fitted: 70 },
        { step: 1, observed: null, fitted: null },
        { step: 2, observed: 62, fitted: 72 },
      ],
    });
    expect(seriesById.get("longer_time_axis")).toMatchObject({
      axisKind: "source_time",
      points: [
        { step: 2019, observed: 80, fitted: 90 },
        { step: 2020, observed: 81, fitted: null },
        { step: 2021, observed: null, fitted: null },
      ],
    });
    expect(seriesById.get("baseline_policy")).toMatchObject({
      axisKind: "ordinal_step",
      points: [
        { step: 0, baseline: 100, policy: 110 },
        { step: 1, baseline: null, policy: null },
        { step: 2, baseline: 102, policy: 112 },
      ],
    });
    expect(seriesById.get("empty_bounds")).toMatchObject({
      supportsUncertainty: false,
    });
    expect(seriesById.get("zero_bound")).toMatchObject({
      supportsUncertainty: true,
      points: [{ lower1: 0 }, { lower1: null }],
    });
    expect(seriesById.get("loss_history")).toMatchObject({
      axisKind: "ordinal_step",
      points: [
        { step: 0, value: 1 },
        { step: 1, value: null },
        { step: 2, value: 3 },
      ],
    });
  });

  it("normalizes calibration reports into metrics, charts, and fit summaries", () => {
    const model = normalizeSimulationPayload("foundry.calibration_report", {
      calibrated_params: {
        beta: "0.3",
      },
      fit_quality: {
        per_target: {
          gdp: {
            mae: "0.8",
            mse: "1.0",
            n: "100",
            r2: "0.9",
            rmse: "1.2",
          },
        },
      },
      grad_norm_history: [0.9, null, 0.4],
      loss_history: [3, null, 1],
      series_comparison: {
        gdp: {
          model: [1.1, null, 2.1],
          real: [1, null, 2],
          time: [0, 1, 2],
        },
      },
      total_loss: "0.25",
      uncertainties: {
        method: "bootstrap",
        params: ["seed", 2],
      },
      uncertainty_envelopes: {
        beta: {
          confidence_interval: [0.2, 0.4],
        },
      },
    });

    expect(model).toMatchObject({
      calibration: {
        fitRows: [
          {
            mae: 0.8,
            mse: 1,
            n: 100,
            r2: 0.9,
            rmse: 1.2,
            target: "gdp",
          },
        ],
        gradNormHistory: [0.9, null, 0.4],
        lossHistory: [3, null, 1],
        params: [
          {
            ciLower: 0.2,
            ciUpper: 0.4,
            name: "beta",
            value: 0.3,
          },
        ],
        series: [
          {
            axisKind: "source_time",
            points: [
              { fitted: 1.1, observed: 1, step: 0 },
              { fitted: null, observed: null, step: 1 },
              { fitted: 2.1, observed: 2, step: 2 },
            ],
            target: "gdp",
          },
        ],
        totalLoss: 0.25,
        uncertaintyMethod: "bootstrap",
        uncertaintyParams: ["seed", "2"],
      },
      metrics: [
        expect.objectContaining({
          formatted: "+0.25",
          key: "total_loss",
          label: "Total Loss",
        }),
      ],
      sourceKind: "calibration_report",
    });
    expect(
      model?.timeSeries.find((series) => series.id === "gdp"),
    ).toMatchObject({
      axisKind: "source_time",
      points: [
        { step: 0, observed: 1, fitted: 1.1 },
        { step: 1, observed: null, fitted: null },
        { step: 2, observed: 2, fitted: 2.1 },
      ],
    });
  });

  it("normalizes uncertainty envelopes and scientist result payloads", () => {
    const envelope = normalizeSimulationPayload("ir.uncertainty_envelope", {
      confidence_interval: [1.2, 1.8],
      confidence_level: "0.95",
      interval_semantics: "central",
      point_estimate: "1.5",
      propagation_method: "bootstrap",
      source: "monte_carlo",
    });

    expect(envelope).toMatchObject({
      envelope: {
        ciLevel: 0.95,
        ciLower: 1.2,
        ciUpper: 1.8,
        intervalSemantics: "central",
        pointEstimate: 1.5,
        propagationMethod: "bootstrap",
        source: "monte_carlo",
      },
      sourceKind: "uncertainty_envelope",
    });

    const scientist = normalizeSimulationPayload(
      "scientist.simulation_results",
      {
        custom_delta: 2.5,
      },
    );

    expect(scientist).toMatchObject({
      metrics: [
        expect.objectContaining({
          formatted: "+2.50",
          key: "custom_delta",
          label: "Custom Delta",
          value: 2.5,
        }),
      ],
      notes: ["No time series arrays were detected."],
      sourceKind: "scientist.simulation_results",
    });
  });

  it("threshold perturbations cannot add authority clothing", () => {
    const belowThreshold = normalizeSimulationPayload("foundry.metrics", {
      values: { anchor: 100, observed: 32 },
    });
    const aboveThreshold = normalizeSimulationPayload("foundry.metrics", {
      values: { anchor: 100, observed: 67 },
    });

    for (const model of [belowThreshold, aboveThreshold]) {
      expect(model?.metrics).toHaveLength(2);
      expect(model?.metrics.every((metric) => !("severity" in metric))).toBe(
        true,
      );
    }
  });

  it("adds empty-state notes for ref-only simulation artifacts", () => {
    expect(
      normalizeSimulationPayload("foundry.simulation_result", {
        artifact_ref: "artifact-1",
      }),
    ).toMatchObject({
      metrics: [],
      notes: [
        "SimulationResult mostly stores refs; inspect linked artifacts for full metrics and charts.",
        "No numeric metrics were detected in this payload.",
        "No time series arrays were detected.",
      ],
      sourceKind: "foundry.simulation_result",
    });
    expect(normalizeSimulationPayload("foundry.metrics", null)).toBeNull();
  });

  it("normalizes formal metric-validation reports into comparison tables", () => {
    const model = normalizeSimulationPayload(
      "scientist.metric_validation_report",
      {
        comparisons: [
          {
            baseline_model_id: "baseline",
            baseline_value: 0.71,
            candidate_model_id: "candidate",
            candidate_value: 0.76,
            delta_value: 0.05,
            family_id: "holdout_v1:baseline_vs_candidate",
            family_scope: "per_candidate",
            metric_direction: "higher_is_better",
            metric_id: "accuracy",
            significance: {
              alpha: 0.05,
              assumption_flags: ["low_discordance"],
              ci_high: 0.08,
              ci_level: 0.95,
              ci_low: 0.01,
              effect_size: 0.05,
              p_value_adj: 0.02,
              p_value_raw: 0.02,
              reject_null_adj: true,
              statistic: 0.8,
              test_id: "mcnemar_exact",
            },
          },
        ],
        family_adjustment: {
          alpha: 0.05,
          dependency_assumption: "arbitrary",
          error_rate_target: "FWER",
          hypotheses_total: 1,
          method: "holm",
        },
      },
    );

    expect(model).toMatchObject({
      metricComparisons: [
        {
          alpha: 0.05,
          assumptionWarnings: ["low_discordance"],
          baselineModelId: "baseline",
          baselineValue: 0.71,
          candidateModelId: "candidate",
          candidateValue: 0.76,
          ciHigh: 0.08,
          ciLevel: 0.95,
          ciLow: 0.01,
          deltaValue: 0.05,
          effectSize: 0.05,
          familyId: "holdout_v1:baseline_vs_candidate",
          familyScope: "per_candidate",
          metricId: "accuracy",
          metricLabel: "Accuracy",
          pAdj: 0.02,
          pValue: 0.02,
          significant: true,
          statistic: 0.8,
          testId: "mcnemar_exact",
        },
      ],
      metricValidationFamilyAdjustment: {
        alpha: 0.05,
        dependencyAssumption: "arbitrary",
        errorRateTarget: "FWER",
        hypothesesTotal: 1,
        method: "holm",
      },
      notes: [
        "Formal metric validation focuses on pairwise comparisons and multiplicity-adjusted significance.",
        "No time series arrays were detected.",
      ],
      sourceKind: "metric_validation_report",
    });
    expect(model?.metrics).toEqual([]);
  });
});
