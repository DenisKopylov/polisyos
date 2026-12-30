import { render, screen, within } from "@testing-library/react";
import { renderWithProviders } from "@/test/render";

import {
  legacyLimitedProjection,
  pointSummary,
} from "@/test/fixtures/decisionPacketHte";

import {
  MonographLayout,
  buildDecisionPacketDocument,
} from "./MonographLayout";

const packetPreview = {
  analysis_limits: {
    decision_packet_degraded: true,
    labels: ["decision_packet_degraded", "missing_optional_inputs"],
  },
  causal: {
    point_estimate: 0.13,
    status: "transportable",
  },
  degraded_paths: [
    {
      reason: "source_verification_report_load_failed",
    },
  ],
  distributional: {
    breakdowns: [
      {
        cohorts: [
          {
            cohort_label: "Low income",
            delta: -0.7,
            impact_direction: "down",
            is_vulnerable: true,
            population_share: 0.22,
          },
          {
            cohort_label: "High income",
            delta: 0.14,
            impact_direction: "up",
            population_share: 0.78,
          },
        ],
        dimension_label: "Income",
      },
    ],
    losers_count: 4,
    losers_share: 0.24,
    overall_gini_after: 0.35,
    overall_gini_before: 0.4,
    overall_gini_delta: -0.05,
    winners_count: 12,
    winners_share: 0.76,
  },
  document_outline: [
    {
      section_id: "policy_answer",
      section_type: "policy",
      title: "Recommendation",
    },
    {
      section_id: "policy_summary",
      section_type: "intervention",
      title: "Intervention scope",
    },
    {
      section_id: "evidence",
      section_type: "evidence",
      title: "Evidence and uncertainty",
    },
    {
      section_id: "governance",
      section_type: "governance",
      title: "Governance and legal basis",
    },
  ],
  feedback: {
    issues: [{ pass_id: "transport", severity: "blocker" }],
    verdict: "reject",
  },
  generated_at: "2026-04-22T08:00:00Z",
  hypotheses: ["Pilot exemptions remain unverified."],
  intervention_legal_basis_map: {
    verified_option_1: ["Article 1"],
  },
  legal_verification: {
    verification_cycles_completed: 2,
    verified_claim_count: 4,
  },
  metric_significance: {
    gdp_change: {
      alpha: 0.05,
      p_adj: 0.02,
      p_value: 0.02,
      significant: true,
      test_label: "McNemar exact",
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
      delta_value: 0.05,
      metric_direction: "higher_is_better",
      metric_id: "accuracy",
      p_adj: 0.02,
      p_value: 0.02,
      significant: true,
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
  notes: ["Export keeps provenance strip in print."],
  policy_answer: {
    executive_summary:
      "Reject the current package until source coverage is closed.",
    missing_evidence: ["Appendix 2 still lacks a verified citation."],
    needs_expert_review: true,
  },
  policy_summary: "Targeted licensing reform for regional carriers.",
  replay: {
    determinism_tier: "replay_grade",
    effective_seed: 123,
    missing_refs: ["norm_pack_ref"],
    readiness: "partial",
    strategy_hint: "scientist",
    suggested_next_step: "Persist norm_pack_ref for replay completeness.",
  },
  run_id: "run-monograph",
  run_timeline: {
    summary: {
      duration_ms: 4567,
    },
  },
  simulation_results: {
    gdp_change: 0.12,
    unemployment_change: -0.01,
  },
  source_coverage: {
    unresolved_critical_gaps: [
      {
        description: "Approval annex remains unverified.",
      },
    ],
  },
  uncertainty_bounds: {
    gdp_change_ci_level: 0.95,
    gdp_change_lower: 0.1,
    gdp_change_upper: 0.14,
  },
  verified_findings: ["Licensing remains mandatory under Article 1."],
};

describe("MonographLayout", () => {
  it("labels packet generation time and leaves the policy epoch unestablished", () => {
    const generatedAt = "2026-12-29T12:34:56Z";
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      generated_at: generatedAt,
    });
    expect(document).not.toBeNull();

    renderWithProviders(<MonographLayout document={document!} />);

    expect(screen.getByText(/Generated:.*2026/)).toHaveTextContent(generatedAt);
    expect(screen.getByTestId("time-semantics")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(screen.getByTestId("time-semantics-as-of")).toHaveTextContent(
      "Time not established",
    );
  });

  it("retains a standalone deterministic interval in its evidence section", () => {
    const artifactId = `sha256:${"a".repeat(64)}`;
    const profile = `sha256:${"b".repeat(64)}`;
    const document = buildDecisionPacketDocument({
      governance: { verdict: "review" },
      simulation_results: null,
      uncertainty: {
        intervals_by_metric: {
          econometric_effect: {
            confidence_level: null,
            envelope_ref: {
              artifact_id: artifactId,
              manifest_profile_sha256: profile,
            },
            interval_semantics: "deterministic_bounds",
            lower: 1.4,
            source: "causal",
            upper: 2.2,
          },
        },
      },
    });
    const evidence = document?.sections.find(
      (section) => section.id === "evidence",
    );
    expect(evidence?.highlightsTitle).toBe("Reported intervals");
    expect(evidence?.highlights?.join(" ")).toContain(
      "Econometric Effect · Deterministic bounds 1.4 to 2.2 · causal.",
    );
    expect(evidence?.highlights?.join(" ")).not.toContain("%");
    expect(evidence?.definitions).toEqual([
      { term: "Econometric Effect source artifact", definition: artifactId },
      {
        term: "Econometric Effect source manifest profile",
        definition: profile,
      },
    ]);
    render(<MonographLayout document={document!} />);
    expect(
      screen.getByText(
        "Econometric Effect · Deterministic bounds 1.4 to 2.2 · causal.",
      ),
    ).toBeVisible();
    expect(screen.getByText(artifactId)).toBeVisible();
    expect(screen.getByText(profile)).toBeVisible();
  });

  it.each([0.8, null])(
    "retains an interval-only level %s alongside causal limits in reading and print",
    (level) => {
      const limitation = "Parallel trends do not establish identification.";
      const document = buildDecisionPacketDocument({
        governance: { verdict: "review" },
        simulation_results: null,
        uncertainty_bounds: { causal_effect_ci_level: 0.95 },
        uncertainty: {
          intervals_by_metric: {
            causal_effect: {
              confidence_level: level,
              inference_method: "bootstrap",
              interval_semantics: "confidence_interval",
              lower: 1,
              point: 2.5,
              source: "causal",
              upper: 4,
            },
          },
        },
        causal: {
          diagnostics: [{ details: { limitation }, test_name: "pre_trend" }],
          point_estimate: 2.5,
          status: "success",
        },
      });
      const evidence = document?.sections.find(
        (section) => section.id === "evidence",
      );
      expect(evidence?.highlightsTitle).toBe(
        "Causal report and reported intervals",
      );
      expect(evidence?.highlights).toContain(limitation);
      const intervalCopy = evidence?.highlights?.find((line) =>
        line.startsWith("Causal Effect · Confidence interval"),
      );
      expect(intervalCopy).toContain(level === null ? "level unknown" : "80%");
      expect(intervalCopy).not.toContain("95%");
      expect(evidence?.lede).toBeUndefined();

      render(<MonographLayout document={document!} />);
      expect(screen.getByText(intervalCopy!)).toBeVisible();
      expect(screen.getAllByText(limitation)).toHaveLength(2);
    },
  );

  it("does not render an interval when the upper bound is missing", () => {
    const document = buildDecisionPacketDocument({
      governance: { verdict: "review" },
      run_id: "run-missing-interval-bound",
      simulation_results: { gdp_change: 0.12 },
      uncertainty_bounds: { gdp_change_lower: 0.1, gdp_change_ci_level: 0.8 },
      uncertainty: {
        intervals_by_metric: {
          gdp_change: {
            confidence_level: 0.8,
            inference_method: "bootstrap",
            interval_semantics: "confidence_interval",
            lower: 0.1,
            source: "gdp",
            upper: null,
          },
        },
      },
    });
    const evidence = document?.sections.find(
      (section) => section.id === "evidence",
    );
    expect(document).not.toBeNull();
    expect(
      evidence?.highlights?.some((line) => line.includes("interval")),
    ).not.toBe(true);

    render(<MonographLayout document={document!} />);
    expect(screen.queryByText(/Confidence interval/)).toBeNull();
    expect(screen.queryByText(/0\.1 to 0\.14/)).toBeNull();
  });

  it.each([0.8, null])(
    "uses only the reported level %s in reading and print copy",
    (level) => {
      const document = buildDecisionPacketDocument({
        ...packetPreview,
        uncertainty_bounds: {
          gdp_change_ci_level: level,
          gdp_change_lower: 0.1,
          gdp_change_upper: 0.14,
        },
      });
      const evidence = document?.sections.find(
        (section) => section.id === "evidence",
      );
      const scopedCopy = [
        evidence?.lede,
        evidence?.marginNotes?.[0]?.body,
      ].join(" ");
      expect(scopedCopy).toContain(level === null ? "level unknown" : "80%");
      expect(scopedCopy).not.toContain("95%");
    },
  );

  it("reports modeled shares separately when a comparison is incomplete", () => {
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      distributional: {
        ...packetPreview.distributional,
        winners_count: 6,
        winners_share: 0.12,
        losers_count: null,
        losers_share: null,
      },
    });
    const distributional = document?.sections.find(
      (section) => section.id === "distributional",
    );
    expect(distributional?.lede).toContain("Winner share 12%");
    expect(distributional?.lede).toContain("Loser share unavailable");
    expect(distributional?.lede).not.toContain("worsen");
    expect(
      distributional?.paragraphs
        .map((paragraph) => paragraph.content)
        .join(" "),
    ).toContain("Loser count unavailable");
  });

  it("binds distributional shares and cohort counts to selected modeled rows", () => {
    const reportRef = `sha256:${"a".repeat(64)}`;
    const profileRef = `sha256:${"b".repeat(64)}`;
    const sourceRef = `sha256:${"c".repeat(64)}`;
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      distributional: {
        ...packetPreview.distributional,
        report_ref: reportRef,
        report_selector_ref: {
          artifact_id: reportRef,
          kind: "ir.distributional_report",
          media_type: "application/json",
          manifest_profile_sha256: profileRef,
        },
        source_simulation_ref: sourceRef,
        winners_count: 1,
        losers_count: 1,
        neutral_count: 0,
        winners_share: 0.5,
        losers_share: 0.5,
        neutral_share: 0,
        vulnerable_losers_count: 1,
        outcome_basis: {
          kind: "modeled_cohort_partition",
          dimension: "income_quintile",
          metric_id: "income_change_pct",
          report_artifact_id: reportRef,
          report_manifest_profile_sha256: profileRef,
          source_simulation_ref: sourceRef,
          winners_cohort_ids: ["upper"],
          losers_cohort_ids: ["lower"],
          neutral_cohort_ids: [],
          denominator_count: "10",
          denominator_scope: "selected_modeled_agent_rows",
          population_coverage_status: "not_established",
        },
        breakdowns: [
          {
            dimension: "income_quintile",
            dimension_label: "Income groups",
            primary_metric: "income_change_pct",
            primary_metric_unit: "percent",
            denominator_count: 10,
            denominator_scope: "selected_modeled_agent_rows",
            population_coverage_status: "not_established",
            cohorts: [
              {
                cohort_id: "lower",
                cohort_label: "Lower half",
                member_count: 5,
                population_share: 0.5,
                delta: -0.7,
                impact_direction: "negative",
                is_vulnerable: true,
              },
              {
                cohort_id: "upper",
                cohort_label: "Upper half",
                member_count: 5,
                population_share: 0.5,
                delta: 0.14,
                impact_direction: "positive",
                is_vulnerable: false,
              },
            ],
          },
        ],
      },
    });
    const distributional = document?.sections.find(
      (section) => section.id === "distributional",
    );

    expect(distributional?.lede).toContain(
      "Shares among 10 selected modeled rows",
    );
    expect(distributional?.lede).toContain(
      "External target-population coverage is not established",
    );
    expect(distributional?.highlights?.[0]).toContain(
      "Lower half: 5/10 selected modeled rows (50%)",
    );
  });

  it.each([false, true])(
    "keeps the diagnostic caveat in evidence and recommendation with authored copy %s",
    (authored) => {
      const limitation =
        "Non-rejection cannot establish untreated potential-outcome parallel trends.";
      const copy = [{ author: "human", content: "Review the estimate." }];
      const document = buildDecisionPacketDocument({
        ...packetPreview,
        causal: {
          status: "success",
          point_estimate: 0,
          diagnostics: [
            {
              test_name: "pre_trend_parallelism",
              passed: true,
              details: { identification_authority: false, limitation },
            },
          ],
        },
        ...(authored
          ? { evidence_summary_blocks: copy, narrative_blocks: copy }
          : {}),
      });

      const evidence = document?.sections.find(
        (section) => section.id === "evidence",
      );
      const recommendation = document?.sections.find(
        (section) => section.id === "policy_answer",
      );
      expect(evidence?.highlights).toContain("Reported point estimate 0.");
      expect(evidence?.highlights).toContain(limitation);
      expect(recommendation?.highlights).toContain(limitation);
      expect(evidence?.highlights).toContain(
        "Causal identification remains unestablished in this summary.",
      );

      render(<MonographLayout document={document!} />);
      expect(screen.getAllByText(limitation)).toHaveLength(2);
      expect(screen.getByText("Reported point estimate 0.")).toBeVisible();
    },
  );

  it("renders the selected estimate with untestable pretrends as descriptive only", () => {
    const digest = (digit: string) => `sha256:${digit.repeat(64)}`;
    const limitation =
      "Non-rejection cannot establish untreated potential-outcome parallel trends.";
    const document = buildDecisionPacketDocument({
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
          kind: "ir.observation_method_input",
          media_type: "application/json",
          manifest_profile_sha256: digest("6"),
        },
        status: "success",
        point_estimate: 3,
        method: "difference_in_differences",
        inference_method: "asymptotic",
        confidence_interval: [2, 4],
        confidence_level: 0.95,
        n_treated: 3,
        n_control: 3,
        pre_periods: 2,
        post_periods: 4,
        measurement_status: "source_declared",
        outcome_representation: {
          representation_ref: {
            artifact_id: digest("7"),
            kind: "catalog.variable_representation",
            media_type: "application/json",
            manifest_profile_sha256: digest("8"),
          },
          semantic_definition_ref: {
            artifact_id: digest("9"),
            kind: "catalog.variable_semantic_definition",
            media_type: "application/json",
            manifest_profile_sha256: digest("a"),
          },
          unit_id: "g",
          scale_to_unit: "1",
          population_ref: "fixture.ux06.panel",
          temporal_granularity: "step",
          time_support: "period_average",
        },
        diagnostics: [
          {
            test_name: "pre_trend_parallelism",
            statistic: null,
            p_value: null,
            passed: false,
            details: {
              status: "not_testable",
              reason: "insufficient_pre_periods",
              identification_authority: false,
              limitation,
            },
          },
        ],
      },
    });

    expect(document?.sections.map((section) => section.id)).toEqual([
      "candidate_causal_result",
    ]);
    render(<MonographLayout document={document!} />);
    for (const text of [
      "Point estimate · 3",
      "Reported 95% confidence interval · 2 – 4",
      "Unit · g",
      "Declared measurement population · fixture.ux06.panel",
      "Declared measurement granularity · step",
      "Declared measurement time support · Period Average",
      "Pre-treatment periods · 2",
      "Post-treatment periods · 4",
      "Active temporal scope not established.",
      "Report diagnostics unavailable",
      "Descriptive candidate view. Causal identification remains unestablished.",
      limitation,
    ]) {
      expect(screen.getByText(text)).toBeVisible();
    }
    expect(
      screen.queryByText(/winner|recommendation/i),
    ).not.toBeInTheDocument();
  });

  it("builds and renders a glyphed reading document from a decision packet", () => {
    const document = buildDecisionPacketDocument(packetPreview);
    expect(document).not.toBeNull();

    render(<MonographLayout document={document!} />);

    expect(
      screen.getByRole("heading", {
        name: /reject the current package until source coverage is closed/i,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("navigation", {
        name: /decision packet table of contents/i,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: /evidence and uncertainty/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/verified findings/i)).toBeInTheDocument();
    expect(
      screen.getAllByText(/licensing remains mandatory/i).length,
    ).toBeGreaterThan(0);
  });

  it("carries a bounded HTE preview into the reading and print document with traversable refs", () => {
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      hte: pointSummary(),
    });
    expect(document).not.toBeNull();
    expect(
      document?.sections.find((section) => section.id === "hte_outcome"),
    ).toMatchObject({
      hteProjection: { status: "valid" },
    });

    renderWithProviders(<MonographLayout document={document!} />);

    expect(screen.getByTestId("hte-outcome-point-value")).toHaveTextContent(
      "0.25",
    );
    expect(screen.getByRole("link", { name: "Point result" })).toHaveAttribute(
      "href",
      expect.stringContaining("ir.hte_point_result"),
    );
    expect(screen.getByRole("navigation")).toHaveTextContent(/HTE outcome/i);
  });

  it("carries the typed limited legacy projection through the monograph reading surface", () => {
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      hte: null,
      hte_projection_status: "legacy_limited",
      hte_legacy_limited: legacyLimitedProjection(),
    });
    expect(document).not.toBeNull();
    expect(
      document?.sections.find((section) => section.id === "hte_outcome"),
    ).toMatchObject({
      hteProjection: { status: "valid" },
    });

    renderWithProviders(<MonographLayout document={document!} />);

    const outcome = screen.getByTestId("hte-outcome");
    expect(outcome).toHaveAttribute("data-hte-outcome-kind", "legacy_limited");
    expect(outcome).toHaveTextContent("0.25");
    expect(outcome).toHaveTextContent(
      "meaning and coverage are not established",
    );
    expect(within(outcome).queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("Decision packet coverage and replay", () => {
  function renderPacket(fields: Record<string, unknown>) {
    const document = buildDecisionPacketDocument({
      ...packetPreview,
      degraded_paths: [],
      ...fields,
    });
    expect(document).not.toBeNull();
    render(<MonographLayout document={document!} />);
    return document;
  }

  it("keeps complete packet lists visible without attaching gaps to prose positions", () => {
    const missingEvidence = [
      "The archive omits the licensing register.",
      "The route schedule has no regional breakdown.",
      "The service inventory has no verified edition.",
      "The accessible fleet count is not current.",
      "The current evening accessible departure count after 21:00 is missing.",
      "No owner attestation covers the current timetable.",
      "The late service count remains unresolved.",
    ];
    const findings = Array.from(
      { length: 6 },
      (_, index) => `Verified finding ${index + 1}.`,
    );
    const hypotheses = Array.from(
      { length: 6 },
      (_, index) => `Open hypothesis ${index + 1}.`,
    );
    const notes = Array.from(
      { length: 6 },
      (_, index) => `Packet note ${index + 1}.`,
    );
    const narrativeBlocks = [
      { author: "human", content: "The first reviewed statement." },
      { author: "human", content: "The second reviewed statement." },
    ];
    const variants = [
      { missingEvidence, narrativeBlocks },
      {
        missingEvidence: [
          missingEvidence[4],
          ...missingEvidence.slice(0, 4),
          ...missingEvidence.slice(5),
        ],
        narrativeBlocks: [...narrativeBlocks].reverse(),
      },
    ];

    for (const variant of variants) {
      const document = buildDecisionPacketDocument({
        ...packetPreview,
        hypotheses,
        narrative_blocks: variant.narrativeBlocks,
        notes,
        policy_answer: {
          ...packetPreview.policy_answer,
          missing_evidence: variant.missingEvidence,
        },
        verified_findings: findings,
      });
      expect(document).not.toBeNull();

      const section = (id: string) =>
        document?.sections.find((candidate) => candidate.id === id);
      const recommendation = section("policy_answer");
      expect(recommendation?.footnotes).toBeUndefined();
      expect(section("governance")?.highlights).toEqual(findings);
      expect(section("analysis_limits")?.highlights).toEqual(notes);
      const rendered = render(<MonographLayout document={document!} />);
      const list = screen.getByRole("list", {
        name: "Missing evidence for this decision",
      });
      const hypothesisList = screen.getByRole("list", {
        name: "Hypotheses to check",
      });
      expect(
        within(hypothesisList)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(hypotheses);
      const items = within(list).getAllByRole("listitem");
      expect(items.map((item) => item.textContent)).toEqual(
        variant.missingEvidence,
      );
      for (const item of items) {
        expect(item).toBeVisible();
      }
      expect(within(list).queryByRole("link")).toBeNull();

      const recommendationRegion = screen.getByRole("region", {
        name: "Recommendation",
      });
      expect(within(recommendationRegion).queryByRole("link")).toBeNull();
      rendered.unmount();
    }
  });

  it("retains all assumptions, limits and failures as section notes without inventing claim links", () => {
    const labels = Array.from({ length: 9 }, (_, i) => `restriction_${i}`);
    const warnings = Array.from({ length: 7 }, (_, i) => `assumption ${i}`);
    const degraded = Array.from({ length: 8 }, (_, i) => ({
      reason: `offline store ${i}`,
    }));
    const doc = renderPacket({
      analysis_limits: { labels, decision_packet_degraded: true },
      degraded_paths: degraded,
      metric_validation_comparisons: [
        {
          ...packetPreview.metric_validation_comparisons[0],
          assumption_warnings: warnings,
        },
      ],
    });
    const section = (id: string) => doc?.sections.find((s) => s.id === id);
    expect(
      section("analysis_limits")?.footnotes?.map((note) => note.body),
    ).toEqual(degraded.map((row) => row.reason));
    for (const row of degraded)
      expect(screen.getByText(row.reason)).toBeVisible();
    for (const warning of warnings) {
      expect(
        screen.getByText(new RegExp(`accuracy.*${warning}`, "i")),
      ).toBeVisible();
    }
    expect(screen.getByText(/restriction 8/i)).toBeVisible();
    expect(screen.queryByRole("link", { name: /^Footnote / })).toBeNull();
  });

  it("keeps owner review visible next to authored prose and preserves all modeled groups", () => {
    const cohorts = Array.from({ length: 7 }, (_, i) => ({
      cohort_label: `Visitor ${i}`,
      delta: i === 6 ? -0.000001 : i,
      population_share: 0.1,
    }));
    const doc = renderPacket({
      run_timeline: null,
      narrative_blocks: [
        { id: "one", author: "human", content: "Reviewed background." },
      ],
      policy_answer: {
        executive_summary: "Check the transport option.",
        needs_expert_review: true,
      },
      source_coverage: null,
      governance: null,
      legal_verification: null,
      verified_findings: [],
      distributional: {
        breakdowns: [
          {
            dimension_label: "Age",
            primary_metric: "waiting",
            primary_metric_unit: "min",
            cohorts,
          },
          {
            dimension_label: "Area",
            primary_metric: "distance",
            primary_metric_unit: "km",
            cohorts: [
              {
                cohort_label: "Remote site",
                delta: -12,
                population_share: 0.3,
              },
            ],
          },
        ],
      },
    });
    const policy = screen.getByRole("region", { name: "Recommendation" });
    expect(within(policy).getByText("Reviewed background.")).toBeVisible();
    expect(
      within(policy).getByText(/requirement for expert review/),
    ).toBeVisible();
    expect(screen.getByText(/Visitor 6.*0\.000001 min/)).toBeVisible();
    expect(screen.getByText(/Remote site.*12 km/)).toBeVisible();
    expect(screen.queryByText(/largest negative delta/)).toBeNull();
    expect(screen.queryByText(/ · 0 ms/)).toBeNull();
    expect(
      doc?.sections
        .flatMap((section) => section.marginNotes ?? [])
        .some((n) => /-p[0-9]+$/.test(n.anchorId)),
    ).toBe(false);
  });

  it("shows the coverage limitation on a packet without governance or source assessment", () => {
    const document = buildDecisionPacketDocument({
      governance: null,
      legal_verification: null,
      policy_summary: "A candidate for consideration.",
      run_id: "run-coverage-unassessed",
      schema_version: "3.4",
      source_coverage: null,
      verified_findings: [],
    });
    expect(document).not.toBeNull();
    render(<MonographLayout document={document!} />);

    expect(
      screen.getByRole("heading", { name: "Source coverage" }),
    ).toBeVisible();
    expect(
      screen.getByText("Source coverage is not established."),
    ).toBeVisible();
  });

  it.each([
    { name: "omitted coverage", coverage: undefined },
    { name: "empty coverage object", coverage: {} },
    {
      name: "malformed gap list",
      coverage: { unresolved_critical_gaps: "bad-shape" },
    },
    {
      name: "malformed gap entry",
      coverage: { unresolved_critical_gaps: [{ description: 1 }] },
    },
  ])("keeps $name unestablished", ({ coverage }) => {
    renderPacket({ source_coverage: coverage });

    expect(
      screen.getByText("Source coverage is not established."),
    ).toBeVisible();
    expect(
      screen.queryByText(/lists no unresolved critical gaps/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/i)).not.toBeInTheDocument();
  });

  it("reports zero only for an explicit assessed empty list", () => {
    renderPacket({
      source_coverage: { unresolved_critical_gaps: [] },
      degraded_paths: [
        {
          component: "scientist.build_decision_packet",
          degraded: true,
          operation: "load_verified_policy_report",
          reason: "verified_policy_report_load_failed",
        },
      ],
    });

    expect(
      screen.getByText(
        "The source verification report lists no unresolved critical gaps.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(/source verification report could not be loaded/i),
    ).not.toBeInTheDocument();
  });

  it.each([null, { unresolved_critical_gaps: [] }])(
    "preserves a source-report load failure even when the packet carries %j",
    (coverage) => {
      renderPacket({
        source_coverage: coverage,
        degraded_paths: [
          {
            component: "scientist.build_decision_packet",
            degraded: true,
            details: { artifact_key: "source_verification_report_ref" },
            operation: "load_source_verification_report",
            reason: "source_verification_report_load_failed",
          },
        ],
      });

      expect(
        screen.getByText(
          "The source verification report could not be loaded. Source coverage is not established.",
        ),
      ).toBeVisible();
      expect(
        screen.queryByText(/lists no unresolved critical gaps/i),
      ).not.toBeInTheDocument();
    },
  );

  it("renders every assessed gap as an individual note", () => {
    const gaps = Array.from({ length: 8 }, (_, index) => ({
      category: "missing_source",
      description: `The archive is missing appendix ${index + 1}.`,
      gap_id: `gap-${index + 1}`,
      severity: "critical",
    }));
    const document = renderPacket({
      source_coverage: { unresolved_critical_gaps: gaps },
    });

    expect(
      screen.getByText(
        "The source verification report lists 8 unresolved critical gaps.",
      ),
    ).toBeVisible();
    expect(
      document?.sections.find((item) => item.id === "governance")?.footnotes,
    ).toHaveLength(8);
    for (const { description } of gaps) {
      expect(screen.getByText(description)).toBeVisible();
    }
  });

  it("preserves uncertainty if one review signal is missing and a limitation is malformed", () => {
    const doc = renderPacket({
      legal_verification: { needs_expert_review: false },
      policy_answer: {
        missing_evidence: ["Missing service data", {}, "Missing fare tables"],
      },
      analysis_limits: { labels: ["old_data"] },
    });
    const paragraphs = doc?.sections.find(
      (item) => item.id === "policy_answer",
    )?.paragraphs;
    expect(
      paragraphs?.some((item) =>
        item.content.includes("does not establish whether expert review"),
      ),
    ).toBe(true);
    expect(screen.getByText("Missing service data")).toBeVisible();
    expect(
      screen.getByText("A limitation in this packet could not be read."),
    ).toBeVisible();
    expect(screen.getByText("Missing fare tables")).toBeVisible();
    expect(
      screen.getByText("The packet’s overall degradation status is unknown."),
    ).toBeVisible();
  });

  it.each([true, false])(
    "keeps human and expert obligations distinct in authored packets (expert %s)",
    (expert) => {
      const doc = renderPacket({
        narrative_blocks: [
          { id: "one", author: "human", content: "Background note." },
        ],
        diagnostics_summary: {
          requires_expert_review: expert,
          human_review_needed: true,
        },
        legal_verification: { needs_expert_review: false },
        policy_answer: { needs_expert_review: false },
      });
      const rows =
        doc?.sections.find((section) => section.id === "policy_answer")
          ?.paragraphs ?? [];
      const review = rows.find((row) => row.id === "policy_answer-review");
      expect(review?.author).toBeNull();
      expect(review?.content).toMatch(
        expert
          ? /requirement for expert review/
          : /human review and records no separate requirement for expert review/,
      );
      expect(rows[0]?.content).toMatch(/Recorded governance verdict/);
      expect(rows.at(-1)?.content).toBe("Background note.");
      expect(
        screen.queryByText(/do not indicate that expert review/),
      ).not.toBeInTheDocument();
    },
  );

  it("preserves an explicit expert warning in the recommendation text", () => {
    const doc = renderPacket({
      policy_answer: { needs_expert_review: false },
      legal_verification: { needs_expert_review: false },
      diagnostics_summary: {
        requires_expert_review: false,
        human_review_needed: true,
      },
      diagnostic_badges: [{ label: "expert-review:required", kind: "warn" }],
    });
    const rows =
      doc?.sections.find((section) => section.id === "policy_answer")
        ?.paragraphs ?? [];
    const review = rows.find((row) => row.id === "policy_answer-review");
    expect(review?.content).toContain("Complete that review");
    expect(review?.content).not.toContain("no separate requirement");
    expect(review?.author).toBeNull();
  });

  it("keeps unknown expert review distinct when human review is required", () => {
    const doc = renderPacket({
      diagnostics_summary: { human_review_needed: true },
      policy_answer: { needs_expert_review: undefined },
      legal_verification: { needs_expert_review: false },
    });
    const rows =
      doc?.sections.find((section) => section.id === "policy_answer")
        ?.paragraphs ?? [];
    expect(
      rows.find((row) => row.id === "policy_answer-review")?.content,
    ).toMatch(/A separate requirement for expert review is not established/);
  });

  it("keeps missing expert-review fields unestablished", () => {
    renderPacket({
      legal_verification: {
        ...packetPreview.legal_verification,
        needs_expert_review: undefined,
      },
      policy_answer: {
        ...packetPreview.policy_answer,
        needs_expert_review: undefined,
      },
    });

    expect(
      screen.getAllByText(
        "This preview does not establish whether expert review is required.",
      ),
    ).toHaveLength(2);
  });

  it("reports explicit absence of an expert-review requirement without inferring clearance", () => {
    renderPacket({
      legal_verification: {
        ...packetPreview.legal_verification,
        needs_expert_review: false,
      },
      policy_answer: {
        ...packetPreview.policy_answer,
        needs_expert_review: false,
      },
    });

    expect(
      screen.getAllByText(
        "The available packet fields do not indicate that expert review is required.",
      ),
    ).toHaveLength(2);
    expect(
      screen.queryByText(/clear-to-act status is established/i),
    ).not.toBeInTheDocument();
  });

  it("describes verification counts as report contents and preserves their legal limit", () => {
    renderPacket({
      legal_verification: {
        verification_cycles_completed: 1,
        verified_claim_count: 2,
      },
    });

    expect(
      screen.getByText(
        "2 verified claims recorded in the legal verification report. 1 review cycle completed according to that report.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Any counts shown here describe the verification report included in this packet. They do not establish that a cited provision authorizes this actor to take the intervention during the relevant period.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(/grounds 2 verified claims|legal spine/i),
    ).not.toBeInTheDocument();
  });

  it.each([
    {
      legal_verification: { verified_claim_count: 1 },
      expected:
        "1 verified claim recorded in the legal verification report. The completed review-cycle count is not established.",
    },
    {
      legal_verification: { verification_cycles_completed: 1 },
      expected:
        "1 review cycle recorded as completed in the legal verification report. The verified-claim count is not established.",
    },
  ])(
    "keeps a partial legal verification count scoped",
    ({ legal_verification, expected }) => {
      renderPacket({ legal_verification });
      expect(screen.getByText(expected)).toBeVisible();
    },
  );

  it("does not invent zero counts when legal verification counts are absent or malformed", () => {
    renderPacket({
      legal_verification: {
        verification_cycles_completed: -1,
        verified_claim_count: "unknown",
      },
    });

    expect(
      screen.getByText(
        "Verified-claim and completed review-cycle counts are not established in the available legal verification report.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(
        /verified claims recorded in the legal verification report/i,
      ),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/completed review cycle/i),
    ).not.toBeInTheDocument();
  });

  it("counts only populated intervention-to-law references and shows the map limit", () => {
    renderPacket({
      intervention_legal_basis_map: {
        empty_entry: [],
        invalid_entry: "Article 2",
        mapped_entry: ["Article 1"],
      },
    });

    expect(
      screen.getByText(
        "Interventions linked to cited legal-basis entries · 1.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Mapped Entry — Article 1")).toBeVisible();
    expect(
      screen.getByText(
        "The preview shows at most four entries and up to three references for each. These references help reviewers locate cited law. They do not establish whether a provision applies to this actor, action, or period.",
      ),
    ).toBeVisible();
  });

  it.each([undefined, {}, { readiness: "ready" }, { readiness: 1 }])(
    "does not derive replay readiness from malformed or omitted declaration %j",
    (replay) => {
      renderPacket({ replay });

      expect(
        screen.getByText("Replay readiness is not established."),
      ).toBeVisible();
      expect(
        screen.getByText("Missing replay reference fields are unestablished."),
      ).toBeVisible();
      expect(screen.getByText("Availability unestablished")).toBeVisible();
      expect(screen.getByText("Execution unestablished")).toBeVisible();
    },
  );

  it.each(["partial", "incomplete"])(
    "keeps %s readiness and fallback visible in the summary",
    (readiness) => {
      const missingRefs = Array.from(
        { length: 8 },
        (_, index) => `ref_${index + 1}`,
      );
      renderPacket({
        replay: {
          fallback_from_decision_packet: true,
          missing_refs: missingRefs,
          readiness,
        },
      });

      expect(
        screen.getByText(
          `The packet declares ${readiness} replay readiness. The packet declares a decision-packet fallback.`,
        ),
      ).toBeVisible();
      expect(
        screen.getByText("The packet lists 8 missing replay reference fields."),
      ).toBeVisible();
      for (const reference of missingRefs) {
        expect(screen.getByText(reference)).toBeVisible();
      }
    },
  );

  it("shows exact declared references and leaves availability and execution unestablished", () => {
    const registryRef = `sha256:${"a".repeat(64)}`;
    const planRef = `sha256:${"b".repeat(64)}`;
    renderPacket({
      artifacts: { exec_plan_ref: planRef },
      inputs: { registry_bundle_ref: registryRef },
      replay: {
        missing_refs: [],
        readiness: "complete",
        strategy_hint: "foundry",
      },
    });

    expect(
      screen.getByText("The packet declares complete replay readiness."),
    ).toBeVisible();
    expect(screen.getByText(registryRef)).toBeVisible();
    expect(screen.getByText(planRef)).toBeVisible();
    expect(
      screen.getByText("The packet lists no missing replay reference fields."),
    ).toBeVisible();
    expect(screen.getByText("Availability unestablished")).toBeVisible();
    expect(screen.getByText("Execution unestablished")).toBeVisible();
    expect(screen.queryByText(/can be rerun/i)).not.toBeInTheDocument();
  });
});
