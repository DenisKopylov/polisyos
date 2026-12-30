import { screen, within } from "@testing-library/react";

import type { RunInspectorSummary } from "@/features/runs/context/RunInspectorContext";
import {
  parseDecisionCardPayload,
  type DecisionCardViewModel,
} from "@/shared/lib/domain/decision";
import { renderWithProviders } from "@/test/render";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";
import type { GeneratedProjectionAuthority } from "@/shared/lib/domain/projectionFailClosed";
import { resolveGovernanceBlockerProjection } from "@/shared/lib/domain/governance";

import { RunExplainabilityPanel } from "./RunExplainabilityPanel";

vi.mock("@/shared/charts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/charts")>()),
  RadarChart: () => <div data-testid="synthetic-evidence-coverage" />,
}));

function summaryFixture(): RunInspectorSummary {
  return {
    artifactRefs: [],
    decisionHeadline: "Owner decision headline",
    decisionScore: untracedDecisionQuantity({
      metricId: "run.decision_score",
      point: null,
    }),
    decisionView: null,
    evidenceContext: {
      dataNeeds: [{ needId: "need-1" }],
      fetchPlans: [{ planId: "plan-1" }],
    },
    governanceIssues: [],
    governanceBlockerProjection: {
      blockerCount: 1,
      infoCount: 0,
      source: "report",
      state: "blocked",
      unknownCount: 0,
      warningCount: 2,
    },
    governanceSummary: {
      blocker: 1,
      info: 0,
      unknown: 0,
      warning: 2,
    },
    impactRows: [],
    pipeline: {
      evaluator: {
        diagnostics: [],
        reasons: ["Owner evaluator reason"],
        verdict: "future_evaluator_verdict",
      },
      preflight: {
        diagnostics: [
          {
            message: "Owner preflight diagnostic",
            severity: "future_preflight_severity",
          },
        ],
        notes: [],
      },
      reproducibility: {
        notes: [],
        readiness: "future_reproducibility_readiness",
        why_partial: [],
      },
    },
    primaryIssue: null,
    run: {
      started_at: "2026-07-22T08:00:00Z",
      status: "future_run_state",
    },
    transportStatus: "future_transport_state",
  } as unknown as RunInspectorSummary;
}

describe("RunExplainabilityPanel authority bindings", () => {
  it("keeps derived explainability summaries diagnostic and reserves recorded provenance for lineage DTOs", () => {
    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summaryFixture()} />,
    );

    for (const label of [
      "Evidence needs identified",
      "Evidence collection planned",
      "Run analysis",
      "Governance review",
    ]) {
      expect(
        screen.getByText(label, { selector: "[data-provenance-source]" }),
      ).toHaveAttribute("data-provenance-source", "diagnostic-summary");
    }
  });

  it.each([
    [
      "2026-07-22T08:00:00Z",
      undefined,
      "Started at 2026-07-22T08:00:00Z · Finished at Unknown",
    ],
    [
      undefined,
      "2026-07-23T01:01:00+04:00",
      "Started at Unknown · Finished at 2026-07-23T01:01:00+04:00",
    ],
    [
      "2026-11-01T01:30:00-04:00",
      "2026-11-01T01:30:00-05:00",
      "Started at 2026-11-01T01:30:00-04:00 · Finished at 2026-11-01T01:30:00-05:00",
    ],
    [
      "invalid",
      "2026-07-22T08:00:00",
      "Started at Unknown · Finished at Unknown",
    ],
  ])(
    "keeps diagnostic start %s separate from finish %s",
    (started_at, finished_at, expected) => {
      const summary = summaryFixture();
      if (!summary.run) throw new Error("missing test run");
      renderWithProviders(
        <RunExplainabilityPanel
          level="deep"
          summary={{
            ...summary,
            run: { ...summary.run, started_at, finished_at },
          }}
        />,
      );
      expect(screen.getByText(expected)).toBeInTheDocument();
      expect(screen.queryByText("Analysis executed")).not.toBeInTheDocument();
    },
  );

  it("shows reported failures and warnings without a made-up pass count", () => {
    const summary = summaryFixture();
    summary.decisionScore = {
      ...summary.decisionScore,
      point: 0.54,
      lineage: {
        id: "artifact:sha256:fixture",
        status: "verified",
        freshness: "current",
      },
    };
    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summary} />,
    );
    const selector = '[data-authority-source="governance_count"]';
    expect(screen.getAllByText(/.+/, { selector })).toHaveLength(2);
    expect(screen.getByText("Failed: 1", { selector })).toBeVisible();
    expect(screen.getByText("Warnings: 2", { selector })).toBeVisible();
    expect(
      screen.queryByText(/checks? passed/i, { selector }),
    ).not.toBeInTheDocument();
  });

  it("keeps a missing governance source unknown in reader text", () => {
    const summary = summaryFixture();
    summary.governanceBlockerProjection = resolveGovernanceBlockerProjection({
      issue_summary: { blocker_count: 0 },
    });
    summary.governanceSummary = {
      blocker: null,
      info: null,
      unknown: null,
      warning: null,
    };

    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summary} />,
    );

    expect(
      screen.getByText(
        "The report is unavailable. It is unknown whether anything blocks the decision.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("0 blockers, 0 warnings."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("0 passed")).not.toBeInTheDocument();
  });

  it("does not synthesize evidence coverage benchmarks or a local conclusion", () => {
    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summaryFixture()} />,
    );

    expect(
      screen.queryByTestId("synthetic-evidence-coverage"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Decision concluded")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Decision ready for review."),
    ).not.toBeInTheDocument();
  });

  it("withholds attribution for mixed-unit metrics on the run overview", () => {
    const summary = summaryFixture();
    summary.decisionView = parseDecisionCardPayload({
      run_id: "owner-run",
      verdict: "review_required",
      confidence: "HIGH",
      policy_summary: "Owner policy summary",
      key_metrics: [
        { name: "Annual spending", value: 1200, unit: "USD" },
        { name: "Employment share", value: 5, unit: "%" },
      ],
    });
    expect(
      summary.decisionView?.keyMetrics.map((metric) => metric.unit),
    ).toEqual(["USD", "%"]);

    renderWithProviders(
      <RunExplainabilityPanel level="summary" summary={summary} />,
    );

    expect(screen.queryByText("1205.0000")).not.toBeInTheDocument();
    expect(screen.queryByText("Base prediction")).not.toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "Attribution" })).getByText(
        "Unavailable",
      ),
    ).toBeVisible();
  });

  it("does not promote same-unit outcome metrics to a method decomposition", () => {
    const summary = summaryFixture();
    summary.decisionScore.lineage.status = "verified";
    summary.decisionView = parseDecisionCardPayload({
      run_id: "owner-run",
      verdict: "review_required",
      confidence: "HIGH",
      policy_summary: "Owner policy summary",
      key_metrics: [
        { name: "First outcome", value: 100, unit: "USD" },
        { name: "Second outcome", value: 2, unit: "USD" },
      ],
    });

    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summary} />,
    );

    expect(screen.queryByText("First outcome")).not.toBeInTheDocument();
    expect(screen.queryByText("102.0000")).not.toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "Attribution" })).getByText(
        "Unavailable",
      ),
    ).toBeVisible();
    expect(
      within(
        screen.getByRole("region", { name: "Factor importance" }),
      ).getByText("Unavailable"),
    ).toBeVisible();
  });

  it("keeps cohort outcome deltas out of a feature-importance ranking", () => {
    const summary = summaryFixture();
    summary.impactRows = [
      { display: "+2.25", label: "First cohort", value: 2.25 },
      { display: "-0.75", label: "Second cohort", value: -0.75 },
    ];

    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summary} />,
    );

    expect(
      screen.queryByRole("img", { name: /factors sorted by importance/ }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Final estimate")).not.toBeInTheDocument();
    expect(
      within(
        screen.getByRole("region", { name: "Factor importance" }),
      ).getByText("Unavailable"),
    ).toBeVisible();
  });

  it("keeps preflight evaluator and reproducibility vocabularies out of decision-grade presentation", () => {
    renderWithProviders(
      <RunExplainabilityPanel level="deep" summary={summaryFixture()} />,
    );

    const ownerLabels = [
      ["Preflight", "future_preflight_severity"],
      ["Evaluator", "future_evaluator_verdict"],
      ["Reproducibility", "future_reproducibility_readiness"],
    ] as const;
    for (const [label, ownerStatus] of ownerLabels) {
      const item = screen.getByRole("button", {
        name: `${label}: ${ownerStatus}`,
      });
      expect(item).not.toHaveAttribute("data-decision-grade-presentation");
    }
  });

  it("does not pass an evaluator verdict through the decision-grade bridge", () => {
    const summary = summaryFixture();
    summary.decisionScore.lineage.status = "verified";
    summary.decisionView = {
      confidence: null,
      diagnosticsBadges: [],
      distributional: null,
      generatedAt: null,
      interventionCount: 0,
      issues: {
        blockedPasses: [],
        blockerCount: null,
        infoCount: null,
        warningCount: null,
      },
      keyMetrics: [],
      metricComparisons: [],
      metricValidationFamilyAdjustment: null,
      policySummary: "Owner policy summary",
      runId: "owner-run",
      sourceKind: "decision_card",
      totalDurationMs: 0,
      verdict: "future_owner_decision_grade",
    } satisfies DecisionCardViewModel;

    renderWithProviders(
      <RunExplainabilityPanel level="glance" summary={summary} />,
    );

    expect(
      screen.queryByText("future_owner_decision_grade"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Unknown decision grade")).toBeVisible();
    expect(
      screen.getByRole("group", {
        name: "Unknown decision grade. From the decision grade field",
      }),
    ).toHaveAttribute(
      "data-owner-decision-grade",
      "future_owner_decision_grade",
    );
    expect(
      screen.queryByText("future_evaluator_verdict"),
    ).not.toBeInTheDocument();
  });

  it("preserves producer projection blockers through the rebound blocker card", () => {
    const summary = summaryFixture();
    summary.decisionScore.lineage.status = "verified";
    const projection = {
      authority_role: "projection_only",
      closeout_truth: {
        blockers: [
          {
            code: "future_owner_blocker",
            message: "Owner-supplied blocker message",
            severity: "future_owner_severity",
          },
        ],
        can_closeout: false,
        status: "future_owner_status",
        verdict: "future_owner_verdict",
      },
      evidence_class: "future_owner_evidence_class",
      generated_at: "2026-07-22T08:00:00Z",
      may_not_be_used_for: ["runtime_closeout_authority"],
      primary_state: "future_owner_primary_state",
      projection_policy: "reads_policy_design_case_only",
      provenance_kind: "runtime_projection",
      states: ["future_owner_projection_state"],
      surface: "run_explainability",
    } satisfies GeneratedProjectionAuthority;
    summary.run!.policy_design_case_projection = projection;

    renderWithProviders(
      <RunExplainabilityPanel level="summary" summary={summary} />,
    );

    expect(screen.getByTestId("blocker-card")).toHaveAttribute(
      "data-producer-blocker-code",
      "future_owner_blocker",
    );
    expect(screen.getByText("Owner-supplied blocker message")).toBeVisible();
    expect(screen.getByText("future_owner_severity")).toHaveAttribute(
      "data-owner-severity",
      "future_owner_severity",
    );
  });
});
