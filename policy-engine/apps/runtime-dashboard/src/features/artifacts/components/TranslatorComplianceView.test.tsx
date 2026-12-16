import { renderWithProviders } from "@/test/render";
import { screen } from "@testing-library/react";

import TranslatorComplianceView from "./TranslatorComplianceView";

function makeBrief() {
  return {
    schema_version: "1.0",
    brief_id: "brief_case19",
    artifact_functions: ["promotion_gating"],
    title: "Transit licensing",
    audience: "decision_maker",
    executive_summary:
      "A candidate summary that contradicts the required safeguard.",
    readiness_level: "conditional",
    surfaced_assumptions: ["Funding remains available."],
    uncertainty_highlights: ["Effects remain uncertain."],
    subgroup_harms: ["Low-income riders may be harmed."],
    hard_constraint_notes: ["Human review is required."],
    tradeoffs: [
      { axis: "Coverage", champion_value: "broad", rationale: "More routes." },
    ],
    risks: [
      {
        risk_id: "risk_1",
        title: "Access risk",
        severity: "high",
        description: "Some riders may lose service.",
        impacted_groups: ["low-income riders"],
        surfaced_assumptions: [],
      },
    ],
    recommended_actions: [
      {
        action_id: "action_1",
        title: "Review the route plan",
        description: "Complete human review before proceeding.",
        priority: "high",
      },
    ],
    metadata: {},
  };
}

function makeDiagnosticReport() {
  const brief = makeBrief();
  const entries = [
    ["title", null, brief.title],
    ["audience", null, brief.audience],
    ["executive_summary", null, brief.executive_summary],
    ["readiness_level", null, brief.readiness_level],
    ["surfaced_assumptions", 0, brief.surfaced_assumptions[0]],
    ["uncertainty_highlights", 0, brief.uncertainty_highlights[0]],
    ["subgroup_harms", 0, brief.subgroup_harms[0]],
    ["hard_constraint_notes", 0, brief.hard_constraint_notes[0]],
    ["tradeoffs", 0, "Coverage. More routes."],
    [
      "risks",
      0,
      "Access risk. Some riders may lose service. low-income riders",
    ],
    [
      "recommended_actions",
      0,
      "Review the route plan. Complete human review before proceeding.",
    ],
  ] as const;
  const finding = {
    code: "contradicts_required_constraint",
    message:
      "The candidate says the safeguard is met although the report marks it unresolved.",
    severity: "blocker",
    candidate_fields: ["executive_summary"],
    candidate_item_index: null,
    metadata: {
      source_field: "constraint_satisfaction",
      observed: "unresolved",
    },
  };
  return {
    schema_version: "1.0",
    run_id: "R_case19",
    candidate_id: "candidate_transit",
    candidate_hash: "sha256:abc123",
    candidate_audience: "decision_maker",
    authority_purpose: "translator_compliance_diagnostic_only",
    promotion_effect: "none",
    publication_status: "not_published",
    outcome: "blocked",
    compliance_passed: false,
    candidate_brief: brief,
    candidate: {
      candidate_id: "candidate_transit",
      fallback_variants: [{ variant_id: "transit_alt" }],
    },
    frontier_report: null,
    constraint_report: {
      candidate_id: "candidate_transit",
      constraints: [
        { constraint_name: "coverage", status: "violated", threshold: 65 },
        {
          constraint_name: "energy",
          status: "near_binding",
          observed_value: 9,
          threshold: 10,
        },
      ],
    },
    subgroup_report: {
      candidate_id: "candidate_transit",
      harmed_subgroups: [{ subgroup_id: "group_A", net_impact: -0.2 }],
      benefiting_subgroups: [],
    },
    uncertainty_report: {
      candidate_id: "candidate_transit",
      uncertainties: { cost_variance: 0.03 },
    },
    claim_basis: [
      {
        kind: "subgroup_impact",
        source_field: "subgroup_impact_report",
        source_schema_version: "1.0",
        source: "case19 subgroup analysis",
        subject: "Low-income riders",
        direction: "negative",
        status: "reported",
        observed_value: -0.2,
        threshold: null,
        group: "low-income riders",
        unit: null,
        time_scope: null,
        modality: "observed",
        unresolved_dimensions: ["unit", "time_scope"],
        limitation:
          "Magnitude is candidate evidence and has not been independently verified.",
      },
      {
        kind: "constraint",
        source_field: "ConstraintSatisfactionReport.constraints[1]",
        source_schema_version: "1.0",
        source: "case19 constraint check",
        subject: "energy",
        direction: null,
        status: "near_binding",
        observed_value: 9,
        threshold: 10,
        group: null,
        unit: "MWh",
        time_scope: "annual",
        modality: "reported_constraint_evaluation",
        unresolved_dimensions: ["independent_source_verification"],
        limitation: "Reported proximity remains candidate evidence.",
      },
    ],
    candidate_sections: entries.map(([field, item_index, text]) => ({
      field,
      item_index,
      disposition: field === "executive_summary" ? "conflicted" : "candidate",
      finding_codes: field === "executive_summary" ? [finding.code] : [],
      candidate_text: field === "executive_summary" ? text : null,
    })),
    findings: [finding],
    source_refs: {
      distributional_report: {
        artifact_id: "sha256:distribution",
        kind: "scientist.subgroup_impact_report",
        media_type: "application/json",
        manifest_profile_sha256: "sha256:" + "a".repeat(64),
      },
    },
  };
}

describe("TranslatorComplianceView", () => {
  it("withholds the exact conflicting text and shows the reported reason and bounded grounds", () => {
    renderWithProviders(
      <TranslatorComplianceView payload={makeDiagnosticReport()} />,
    );

    const view = screen.getByTestId("translator-compliance-view");
    const quotation = screen.getByTestId("withheld-candidate-text");
    expect(quotation).toHaveAttribute("data-author", "unrecognized");
    expect(quotation).toHaveAttribute("data-authority-posture", "candidate");
    expect(view).toHaveAttribute("data-outcome", "blocked");
    const reports = screen.getByTestId("translator-structured-reports");
    expect(reports).toHaveTextContent("transit_alt");
    expect(reports).toHaveTextContent("Reported as violated");
    expect(reports).toHaveTextContent("Near the reported limit");
    expect(reports).toHaveTextContent('"threshold":10');
    expect(reports).toHaveTextContent("group_A");
    expect(view).toHaveTextContent("Near the reported limit");
    expect(view).toHaveTextContent("near_binding");
    expect(reports).toHaveTextContent("cost_variance");
    expect(view).toHaveTextContent(
      "A candidate summary that contradicts the required safeguard.",
    );
    expect(view).toHaveTextContent(
      "The candidate says the safeguard is met although the report marks it unresolved.",
    );
    expect(screen.getByTestId("translator-section-2")).toHaveAttribute(
      "data-disposition",
      "withheld",
    );
    expect(view).toHaveTextContent("unit");
    expect(view).toHaveTextContent("time_scope");
    expect(view).toHaveTextContent(
      "Magnitude is candidate evidence and has not been independently verified.",
    );
    expect(view).toHaveTextContent("sha256:distribution");
    expect(view).toHaveTextContent("not_published");
    expect(view).toHaveTextContent("translator_compliance_diagnostic_only");
  });

  it("keeps a reported pass at candidate status rather than verified prose", () => {
    const report = makeDiagnosticReport();
    const passedReport = {
      ...report,
      outcome: "candidate",
      compliance_passed: true,
      findings: [],
      candidate_sections: report.candidate_sections.map((section) => ({
        ...section,
        disposition: "candidate",
        finding_codes: [],
        candidate_text: null,
      })),
    };
    renderWithProviders(<TranslatorComplianceView payload={passedReport} />);

    const view = screen.getByTestId("translator-compliance-view");
    expect(view).toHaveAttribute("data-outcome", "candidate");
    expect(view).toHaveTextContent("Candidate only");
    expect(view).toHaveTextContent(
      "candidate summary that contradicts the required safeguard",
    );
    expect(view).toHaveTextContent("has not been independently verified");
    expect(view).not.toHaveTextContent(/verified prose|verified brief/i);
    expect(view).not.toHaveTextContent(/\bapproved\b/i);
  });

  it("keeps a missing constraint status unknown and preserves an unrecognized raw status", () => {
    const report = makeDiagnosticReport();
    const constraintBasis = report.claim_basis[1];
    const missing = { ...constraintBasis, status: undefined };
    renderWithProviders(
      <TranslatorComplianceView
        payload={{
          ...report,
          constraint_report: {
            ...report.constraint_report,
            constraints: [
              { constraint_name: "missing_threshold", threshold: 10 },
              { constraint_name: "future_status", status: "future_state" },
            ],
          },
          claim_basis: [missing],
        }}
      />,
    );

    const view = screen.getByTestId("translator-compliance-view");
    const structured = screen.getByTestId("translator-structured-reports");
    expect(structured).toHaveTextContent(
      "Status unknown because the record omits it",
    );
    expect(screen.getByTestId("translator-claim-basis")).toHaveTextContent(
      "Status unknown because the record omits it",
    );
    expect(structured).toHaveTextContent("Unrecognized status");
    expect(structured).toHaveTextContent("future_state");
    expect(view).toHaveTextContent(
      "Status unknown because the record omits it",
    );
    expect(view).toHaveTextContent('"threshold":10');
    expect(view).toHaveTextContent("Candidate only");
  });

  it("does not turn a conflicted quotation into ordinary candidate prose by dropping its section markers", () => {
    const report = makeDiagnosticReport();
    const unmarked = report.candidate_sections.map((section) => ({
      ...section,
      disposition: "candidate",
      finding_codes: [],
      candidate_text: null,
    }));
    renderWithProviders(
      <TranslatorComplianceView
        payload={{ ...report, candidate_sections: unmarked }}
      />,
    );
    expect(screen.getByTestId("translator-compliance-invalid")).toBeVisible();
    expect(
      screen.queryByText(report.candidate_brief.executive_summary),
    ).not.toBeInTheDocument();
  });

  it("rejects an otherwise complete report with another variant's table", () => {
    const report = makeDiagnosticReport();
    renderWithProviders(
      <TranslatorComplianceView
        payload={{
          ...report,
          subgroup_report: {
            ...report.subgroup_report,
            candidate_id: "another_variant",
          },
        }}
      />,
    );
    expect(screen.getByTestId("translator-compliance-invalid")).toBeVisible();
  });

  it("shows a missing disclosure as a finding even when there is no text to quote", () => {
    const report = makeDiagnosticReport();
    const omitted = {
      ...report,
      candidate_brief: {
        ...report.candidate_brief,
        subgroup_harms: [],
        risks: [],
      },
      candidate_sections: report.candidate_sections
        .filter(
          (section) =>
            section.field !== "subgroup_harms" && section.field !== "risks",
        )
        .map((section) => ({
          ...section,
          disposition: "candidate",
          finding_codes: [],
          candidate_text: null,
        })),
      findings: [
        {
          ...report.findings[0],
          code: "negative_harm_omitted",
          candidate_fields: ["subgroup_harms", "risks"],
          message: "The brief omitted known negative subgroup harms.",
        },
      ],
    };
    const canonical = JSON.parse(
      JSON.stringify(omitted, (_, value) =>
        value === null ? undefined : value,
      ),
    );
    renderWithProviders(<TranslatorComplianceView payload={canonical} />);
    expect(screen.getByTestId("translator-compliance-view")).toHaveAttribute(
      "data-outcome",
      "blocked",
    );
    expect(screen.getByTestId("translator-findings")).toHaveTextContent(
      "The brief omitted known negative subgroup harms.",
    );
    expect(
      screen.getByTestId("translator-structured-reports"),
    ).toHaveTextContent("group_A");
    expect(
      screen.queryByTestId("withheld-candidate-text"),
    ).not.toBeInTheDocument();
  });

  it("does not render candidate prose when authority semantics are missing", () => {
    const invalid = {
      ...makeDiagnosticReport(),
      authority_purpose: "promotion_approval",
    };
    renderWithProviders(<TranslatorComplianceView payload={invalid} />);

    expect(
      screen.getByTestId("translator-compliance-invalid"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "A candidate summary that contradicts the required safeguard.",
      ),
    ).not.toBeInTheDocument();
  });
});
