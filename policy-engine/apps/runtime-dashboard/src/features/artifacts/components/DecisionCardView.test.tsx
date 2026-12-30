import { screen, within } from "@testing-library/react";

import { renderArtifactViewer } from "@/features/artifacts/components/ArtifactViewerRegistry";
import { resolveArtifactPreviewPayload } from "@/features/artifacts/domain/typedPreview";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import {
  EpochSemanticsProvider,
  type EpochSemantics,
  useEpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { renderWithProviders, waitForObservedAuthMe } from "@/test/render";
import {
  legacyLimitedProjection,
  pointSummary,
} from "@/test/fixtures/decisionPacketHte";

vi.mock("@/shared/charts", () => ({
  UncertaintyBand: ({
    bands,
    identifiability,
    boundFormat,
  }: {
    bands: Array<{ level: number }>;
    identifiability: string;
    boundFormat?: Intl.NumberFormatOptions;
  }) => (
    <div
      data-identifiability={identifiability}
      data-level={bands[0]?.level}
      data-bound-min-fraction={boundFormat?.minimumFractionDigits}
      data-bound-max-fraction={boundFormat?.maximumFractionDigits}
      data-testid="decision-metric-uncertainty"
    />
  ),
}));

import DecisionCardView from "./DecisionCardView";

const unrelatedCurrentEpoch: EpochSemantics = {
  asOf: "2026-11-29T10:00:00Z",
  asOfReason: null,
  currentEpochRef: `sha256:${"c".repeat(64)}`,
  epochRefs: [`sha256:${"c".repeat(64)}`],
  kind: "admitted",
  projectionSemanticHash: `sha256:${"d".repeat(64)}`,
  revalidationRequired: false,
  status: "current",
  validityStatus: "active",
};

function ParentEpochStatusProbe() {
  const epoch = useEpochSemantics();
  return <span data-testid="parent-epoch-status">{epoch.status}</span>;
}

function decisionPacketWithHTE(hte: unknown) {
  return {
    feedback: { issues: [], verdict: "review" },
    simulation_results: { gdp_change: 0.12 },
    run_id: "run-hte-route",
    hte,
  };
}

describe("DecisionCardView", () => {
  it("renders explicit labels in source order and appends positive review requirements", () => {
    const labels = [
      "transport:direct",
      "custom:opaque-kind",
      "replay:ready",
      "legal:checked",
      "owner-supplied-sixth-label",
      "human-review:required",
      "expert-review:required",
    ] as const;
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          diagnostic_badges: [
            { kind: "ok", label: labels[0] },
            { kind: "??", label: labels[1] },
            null,
            { kind: "ok", label: labels[2] },
            { kind: "warn", label: "human-review:not_required" },
            { kind: "ok", label: "expert-review:not_required" },
            { kind: "ok", label: labels[3] },
            { kind: "custom", label: labels[4] },
          ],
          legal_verification: { needs_expert_review: false },
          policy_answer: { needs_expert_review: true },
          feedback: { issues: [], verdict: "review" },
          simulation_results: {},
        }}
      />,
    );

    const target = screen.getByTestId("decision-packet-print-target");
    const renderedLabels = Array.from(
      within(target).getAllByText(/./, {
        selector: "[data-owner-diagnostic-kind]",
      }),
      (badge) => badge.textContent,
    );
    expect(renderedLabels).toEqual(labels);
    const renderedKinds = Array.from(
      within(target).getAllByText(/./, {
        selector: "[data-owner-diagnostic-kind]",
      }),
      (badge) => badge.getAttribute("data-owner-diagnostic-kind"),
    );
    expect(renderedKinds).toEqual(labels.map(() => "neutral"));
  });

  it("shows unknown summary booleans without inferring review or legal states", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          diagnostics_summary: {
            human_review_needed: "unconfirmed",
            uncertainty_available: 1,
          },
          feedback: { issues: [], verdict: "review" },
          simulation_results: {},
        }}
      />,
    );

    const target = screen.getByTestId("decision-packet-print-target");
    const renderedLabels = Array.from(
      within(target).getAllByText(/./, {
        selector: "[data-owner-diagnostic-kind]",
      }),
      (badge) => badge.textContent,
    );
    expect(renderedLabels).toEqual([
      "transport:not_available",
      "legal:unknown",
      "replay:not_available",
      "human-review:unknown",
      "uncertainty:unknown",
    ]);
    expect(target).not.toHaveTextContent("legal:checked");
    expect(target).not.toHaveTextContent("legal:not_run");
    expect(target).not.toHaveTextContent("human-review:not_required");
  });

  it("rejects the same live assessment if its only limitation is removed", async () => {
    const limitation = "claim_ledger_export.claims[0].support_status=contested";
    const mixed = {
      confidence: "MEDIUM",
      decision_authority_scope: "internal_export_assessment_only",
      decision_can_authorize_action: false,
      decision_freshness: "current",
      decision_next_step: "Review the contested evidence.",
      decision_status: "valid",
      decision_audience: "reviewer",
      decision_status_source: "payload.continuous_governance.status",
      decision_version_source:
        "payload.claim_current_head.head_generation+head_content_hash",
      decision_suitability: "limited",
      decision_version: `generation=0 sha256:${"a".repeat(64)}`,
      decision_warnings: [limitation],
      issues: { blocker_count: 0, warning_count: 1 },
      key_metrics: [],
      policy_summary: "A disputed estimate",
      run_id: "retained-run",
      source_hash: "dc8ece3c182a8ecb",
      decision_assessment_sha256:
        "sha256:fa3e2c1b6ab5e5223cb0e4f2f75f7315753e350b4647490b6b050c0a30ebce34",
      verdict: "REVIEW",
    };
    const renderCard = (payload: unknown) => (
      <DecisionCardView
        artifactKind="scientist.decision_grade_export"
        payload={payload}
      />
    );
    const rendered = renderWithProviders(<></>);
    // The feature flag provider remounts its children when identity is verified.
    await waitForObservedAuthMe(rendered.queryClient);
    rendered.rerender(renderCard(mixed));
    const metadata = await screen.findByTestId(
      "decision-grade-export-metadata",
    );
    expect(within(metadata).getByText(limitation)).toBeVisible();

    rendered.rerender(
      renderCard({
        ...mixed,
        decision_warnings: [],
        issues: { blocker_count: 0, warning_count: 0 },
        decision_suitability: "admissible",
        verdict: "APPROVE",
      }),
    );
    expect(
      screen.queryByTestId("decision-card-candidate"),
    ).not.toBeInTheDocument();
    expect(
      await screen.findByText(/Unable to parse decision payload/u),
    ).toBeVisible();
    expect(screen.queryByText("APPROVE")).not.toBeInTheDocument();

    rendered.rerender(renderCard(mixed));
    const restored = await screen.findByTestId(
      "decision-grade-export-metadata",
    );
    expect(within(restored).getByText(limitation)).toBeVisible();
    rendered.rerender(renderCard({ ...mixed, decision_warnings: [] }));
    expect(screen.getByText(/Unable to parse decision payload/u)).toBeVisible();
    expect(
      screen.queryByTestId("decision-grade-export-metadata"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("decision-card-candidate"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("No warnings recorded")).not.toBeInTheDocument();
  });

  it.each([
    {
      locale: "en",
      labels: {
        actionPermission: "Action permission",
        audience: "Intended audience",
        authorityScope: "Authority scope",
        freshness: "Freshness",
        internalStatus: "Internal status",
        nextStep: "Next step",
        noActionPermission: "No permission to act",
        statusSource: "Status source",
        suitability: "Suitability",
        version: "Decision version",
        versionSource: "Version source",
        warnings: "Warnings",
        noWarnings: "No warnings recorded",
      },
    },
    {
      locale: "uk",
      labels: {
        actionPermission: "Дозвіл на дію",
        audience: "Аудиторія",
        authorityScope: "Межі повноважень",
        freshness: "Актуальність",
        internalStatus: "Внутрішній статус",
        nextStep: "Наступний крок",
        noActionPermission: "Дія не дозволена",
        statusSource: "Джерело статусу",
        suitability: "Придатність",
        version: "Версія рішення",
        versionSource: "Джерело версії",
        warnings: "Попередження",
        noWarnings: "Попереджень не зафіксовано",
      },
    },
  ])(
    "shows the live export metadata in $locale without promoting its internal verdict",
    async ({ locale, labels }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const decisionView = (
        <DecisionCardView
          artifactKind="scientist.decision_grade_export"
          payload={{
            confidence: "HIGH",
            decision_audience: "public",
            decision_authority_scope: "internal_export_assessment_only",
            decision_can_authorize_action: false,
            decision_freshness: "current",
            decision_next_step:
              "Have an authorized person review this current export.",
            decision_status: "valid",
            decision_status_source: "payload.continuous_governance.status",
            decision_suitability: "admissible",
            decision_version: `generation=0 sha256:${"a".repeat(64)}`,
            decision_version_source:
              "payload.claim_current_head.head_generation+head_content_hash",
            decision_warnings: [],
            source_hash: "63522999b37b6be5",
            decision_assessment_sha256:
              "sha256:06d3cff4bcdac0441d5631e653cc9526221bea99df1b283232db6606caccdee4",
            generated_at: "2026-12-15T10:00:00Z",
            issues: { blocker_count: 0, warning_count: 0 },
            key_metrics: [],
            policy_summary: "Internal assessment only.",
            run_id: "current-export-run",
            verdict: "APPROVE",
          }}
        />
      );

      const rendered = renderWithProviders(<></>);
      try {
        await waitForObservedAuthMe(rendered.queryClient);
        rendered.rerender(decisionView);
        const metadata = await screen.findByTestId(
          "decision-grade-export-metadata",
        );
        expect(within(metadata).getByText(labels.internalStatus)).toBeVisible();
        expect(within(metadata).getByText("valid")).toBeVisible();
        expect(within(metadata).getByText(labels.statusSource)).toBeVisible();
        expect(
          within(metadata).getByText("payload.continuous_governance.status"),
        ).toBeVisible();
        expect(within(metadata).getByText(labels.version)).toBeVisible();
        expect(
          within(metadata).getByText(`generation=0 sha256:${"a".repeat(64)}`),
        ).toBeVisible();
        expect(within(metadata).getByText(labels.versionSource)).toBeVisible();
        expect(
          within(metadata).getByText(
            "payload.claim_current_head.head_generation+head_content_hash",
          ),
        ).toBeVisible();
        expect(within(metadata).getByText(labels.audience)).toBeVisible();
        expect(within(metadata).getByText("public")).toBeVisible();
        expect(within(metadata).getByText(labels.suitability)).toBeVisible();
        expect(within(metadata).getByText("admissible")).toBeVisible();
        expect(within(metadata).getByText(labels.freshness)).toBeVisible();
        expect(within(metadata).getByText("current")).toBeVisible();
        expect(
          within(metadata).getByText(labels.actionPermission),
        ).toBeVisible();
        expect(
          within(metadata).getByText(labels.noActionPermission),
        ).toBeVisible();
        expect(within(metadata).getByText(labels.warnings)).toBeVisible();
        expect(within(metadata).getByText(labels.noWarnings)).toBeVisible();
        expect(within(metadata).getByText(labels.nextStep)).toBeVisible();
        expect(
          within(metadata).getByText(
            "Have an authorized person review this current export.",
          ),
        ).toBeVisible();
        expect(within(metadata).getByText(labels.authorityScope)).toBeVisible();
        expect(
          within(metadata).getByText("internal_export_assessment_only"),
        ).toBeVisible();

        const card = screen.getByTestId("decision-card-candidate");
        expect(within(card).getByText("APPROVE")).toBeVisible();
        expect(card).not.toHaveAttribute("data-decision-grade-presentation");
        expect(
          within(card).queryByText((_, node) =>
            Boolean(node?.hasAttribute("data-owner-decision-grade")),
          ),
        ).not.toBeInTheDocument();
        expect(within(card).getByText("APPROVE")).toHaveAttribute(
          "data-owner-verdict",
          "APPROVE",
        );
        expect(
          screen.queryByRole("group", { name: /Unknown decision grade/u }),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByText("decision_admissible"),
        ).not.toBeInTheDocument();
        expect(screen.queryByRole("button")).not.toBeInTheDocument();
      } finally {
        rendered.unmount();
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      }
    },
  );

  it("keeps an internal-looking verdict unknown on the historical decision-card surface", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const rendered = renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_card"
        payload={{
          confidence: "HIGH",
          issues: {},
          key_metrics: [],
          policy_summary: "Historical card",
          run_id: "historical-run",
          verdict: "APPROVE",
        }}
      />,
    );

    try {
      const card = await screen.findByTestId("decision-card-candidate");
      expect(card).toHaveAttribute(
        "data-decision-grade-presentation",
        "unrecognized",
      );
      expect(
        screen.getByRole("group", {
          name: "Unknown decision grade. From the decision grade field",
        }),
      ).toHaveAttribute("data-owner-decision-grade", "APPROVE");
      expect(screen.queryByText("decision_admissible")).not.toBeInTheDocument();
    } finally {
      rendered.unmount();
      window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    }
  });

  it.each([
    {
      locale: "en",
      losingCount: "Loser count",
      losingShare: "Loser share",
      shareLabel:
        "Modeled population shares; selected-row denominator unavailable.",
      unavailable: "Unavailable",
      winningCount: "Winner count",
      winningShare: "Winner share",
    },
    {
      locale: "uk",
      losingCount: "Кількість когорт із втратою",
      losingShare: "Частка населення в когортах із втратою",
      shareLabel:
        "Модельовані частки населення; знаменник вибраних рядків недоступний.",
      unavailable: "Недоступно",
      winningCount: "Кількість когорт із виграшем",
      winningShare: "Частка населення в когортах із виграшем",
    },
  ])(
    "keeps missing and measured distributional totals in the card and text alternative in $locale",
    async ({
      locale,
      losingCount,
      losingShare,
      shareLabel,
      unavailable,
      winningCount,
      winningShare,
    }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const kind = "scientist.decision_packet";
      const normalizePercentSpacing = (text: string) =>
        text.replace(/\s+%/g, "%");

      try {
        for (const { totals, counts, shares } of [
          {
            totals: {},
            counts: [unavailable, unavailable],
            shares: [unavailable, unavailable],
          },
          {
            totals: {
              winners_count: 0,
              losers_count: 0,
              winners_share: 0,
              losers_share: 0,
            },
            counts: ["0", "0"],
            shares: ["0%", "0%"],
          },
          {
            totals: { winners_count: 6, winners_share: 0.12 },
            counts: ["6", unavailable],
            shares: ["12%", unavailable],
          },
        ]) {
          const preview = {
            feedback: { verdict: "review" },
            run_id: "distributional-reader",
            distributional: {
              ...totals,
              breakdowns: [
                {
                  dimension_label: "Income groups",
                  primary_metric: "income_change_pct",
                  cohorts: [{ cohort_id: "q1", delta: 1 }],
                },
              ],
            },
          };

          const rendered = renderWithProviders(
            <>{renderArtifactViewer({ kind, preview, view: "default" })}</>,
          );
          expect(await screen.findByText(counts.join(" / "))).toBeVisible();
          expect(
            screen.getByText((text) => {
              const normalized =
                normalizePercentSpacing(text).toLocaleLowerCase(locale);
              const expected = normalizePercentSpacing(
                `${shareLabel} ${winningShare} ${shares[0]}. ${losingShare} ${shares[1]}.`,
              ).toLocaleLowerCase(locale);
              return normalized.includes(expected);
            }),
          ).toBeVisible();

          rendered.rerender(
            <>{renderArtifactViewer({ kind, preview, view: "reading" })}</>,
          );
          expect(
            await screen.findByText((text) =>
              text
                .toLocaleLowerCase(locale)
                .includes(
                  `${winningCount} ${counts[0]}. ${losingCount} ${counts[1]}.`.toLocaleLowerCase(
                    locale,
                  ),
                ),
            ),
          ).toBeVisible();
          expect(
            screen.getByText((text) =>
              normalizePercentSpacing(text)
                .toLocaleLowerCase(locale)
                .includes(
                  `${winningShare} ${shares[0]}. ${losingShare} ${shares[1]}.`.toLocaleLowerCase(
                    locale,
                  ),
                ),
            ),
          ).toBeVisible();
          rendered.unmount();
        }
      } finally {
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      }
    },
  );

  it("labels distributional shares with their selected-row denominator", async () => {
    const reportRef = `sha256:${"a".repeat(64)}`;
    const profileRef = `sha256:${"b".repeat(64)}`;
    const sourceRef = `sha256:${"c".repeat(64)}`;
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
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
              winners_cohort_ids: ["Q5"],
              losers_cohort_ids: ["Q1"],
              neutral_cohort_ids: [],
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
                    member_count: 5,
                    population_share: 0.5,
                    delta: -1,
                    is_vulnerable: true,
                    impact_direction: "negative",
                  },
                  {
                    cohort_id: "Q5",
                    cohort_label: "Q5",
                    member_count: 5,
                    population_share: 0.5,
                    delta: 1,
                    is_vulnerable: false,
                    impact_direction: "positive",
                  },
                ],
              },
            ],
          },
        }}
      />,
    );

    expect(
      await screen.findByText(/Shares among 10 selected modeled rows/),
    ).toBeVisible();
    expect(
      screen.getByText(
        /External target-population coverage is not established/,
      ),
    ).toBeVisible();
  });

  it.each([0.8, null])(
    "shows a reported interval with level %s even when simulation metrics are absent",
    (level) => {
      const artifactId = `sha256:${"a".repeat(64)}`;
      const profile = `sha256:${"b".repeat(64)}`;
      renderWithProviders(
        <DecisionCardView
          artifactKind="scientist.decision_packet"
          payload={{
            governance: { verdict: "review" },
            simulation_results: null,
            uncertainty: {
              intervals_by_metric: {
                causal_effect: {
                  confidence_level: level,
                  envelope_ref: {
                    artifact_id: artifactId,
                    manifest_profile_sha256: profile,
                  },
                  inference_method: "bootstrap",
                  interval_semantics: "confidence_interval",
                  lower: 1,
                  point: 2.5,
                  source: "causal",
                  upper: 4,
                },
              },
            },
          }}
        />,
      );

      const output = within(
        screen.getByRole("region", { name: "Reported intervals" }),
      );
      expect(output.getByText("Causal Effect")).toBeVisible();
      expect(
        output.getByText(/Confidence interval.*1.*4.*bootstrap.*causal/),
      ).toHaveTextContent(level === null ? "Level unknown" : "80%");
      expect(output.queryByText(/95%/)).toBeNull();
      const sourceLink = output.getByRole("link", { name: "Open artifact" });
      const sourceUrl = new URL(
        sourceLink.getAttribute("href") ?? "",
        "http://localhost",
      );
      expect(sourceUrl.pathname).toBe(`/artifacts/${artifactId}`);
      expect(sourceUrl.searchParams.get("manifest_profile_sha256")).toBe(
        profile,
      );
      expect(output.queryByText("+2.50")).toBeNull();
    },
  );

  it("does not offer an exact-source link when the interval has no selected profile", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          governance: { verdict: "review" },
          uncertainty: {
            intervals_by_metric: {
              causal_effect: {
                confidence_level: 0.8,
                envelope_ref: { artifact_id: `sha256:${"a".repeat(64)}` },
                interval_semantics: "confidence_interval",
                lower: 1,
                upper: 4,
              },
            },
          },
        }}
      />,
    );

    const output = within(
      screen.getByRole("region", { name: "Reported intervals" }),
    );
    expect(output.getByText("Causal Effect")).toBeVisible();
    expect(output.queryByRole("link")).toBeNull();
  });

  it("uses the selected Ukrainian locale for the interval-only section", () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
    try {
      renderWithProviders(
        <DecisionCardView
          artifactKind="scientist.decision_packet"
          payload={{
            governance: { verdict: "review" },
            uncertainty: {
              intervals_by_metric: {
                causal_effect: {
                  confidence_level: 0.8,
                  interval_semantics: "confidence_interval",
                  lower: 1,
                  upper: 4,
                },
              },
            },
          }}
        />,
      );
      expect(
        screen.getByRole("region", { name: "Зазначені інтервали" }),
      ).toBeVisible();
    } finally {
      window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    }
  });

  it("keeps an 80% interval distinct from a reported interval with unknown level", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          governance: { verdict: "review" },
          simulation_results: { budget: 0.4, employment: 0.5, trade: 0.6 },
          uncertainty_bounds: {
            budget_lower: 0.3,
            budget_upper: 0.5,
            budget_ci_level: 0.8,
            employment_lower: 0.4,
            employment_upper: 0.6,
            trade_lower: 0.5,
            trade_ci_level: 0.95,
          },
          uncertainty: {
            intervals_by_metric: {
              budget: {
                lower: 0.3,
                upper: 0.5,
                confidence_level: 0.8,
                interval_semantics: "confidence_interval",
                point: 0.4,
                propagation_method: "monte_carlo",
                source: "Budget envelope",
              },
            },
          },
        }}
      />,
    );

    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-level",
      "0.8",
    );
    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-bound-min-fraction",
      "2",
    );
    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-bound-max-fraction",
      "3",
    );
    expect(screen.getByText(/80%.*monte_carlo.*Budget envelope/)).toBeVisible();
    expect(screen.getByText(/0\.40.*0\.60.*Level unknown/)).toBeVisible();
    expect(screen.queryByText(/95%/)).toBeNull();
  });

  it("keeps the reported interval level separate from overall confidence", () => {
    renderWithProviders(
      <>
        {renderArtifactViewer({
          kind: "scientist.decision_card",
          preview: {
            confidence: "73%",
            key_metrics: [
              {
                ci_level: 0.8,
                ci_lower: 0.3,
                ci_upper: 0.5,
                interval_inference_method: "bootstrap",
                interval_semantics: "confidence_interval",
                interval_source: "Budget envelope",
                name: "Budget",
                value: 0.4,
              },
            ],
            policy_summary: "Budget estimate with reported uncertainty.",
            verdict: "review",
          },
          view: "default",
        })}
      </>,
    );

    expect(screen.getAllByText("Owner confidence: 73%").length).toBeGreaterThan(
      0,
    );
    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-level",
      "0.8",
    );
    expect(screen.getByText(/80%.*bootstrap.*Budget envelope/)).toBeVisible();
    expect(screen.queryByText(/95%/)).toBeNull();
  });

  it("shows the conditional model range as separate and not gate eligible", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_card"
        payload={{
          verdict: "REVIEW",
          confidence: "MEDIUM",
          policy_summary: "Conditional model range example",
          key_metrics: [
            {
              name: "GDP Change",
              metric_id: "gdp_change",
              value: 2.5,
              formatted: "+2.50",
              unit: "%",
              ci_lower: 2.1,
              ci_upper: 3.1,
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
        }}
      />,
    );

    expect(screen.getByTestId("conditional-model-sensitivity")).toHaveAttribute(
      "data-gate-eligible",
      "false",
    );
    expect(
      screen.getByText(
        /Conditional model mean-difference range: [-−]4\.00 to \+9\.00 %/,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/declared models only.*not gate eligible/),
    ).toBeVisible();
  });

  it("does not draw a reported interval when its upper bound is missing", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          governance: { verdict: "review" },
          simulation_results: { budget: 0.4 },
          uncertainty_bounds: { budget_lower: 0.3 },
          uncertainty: {
            intervals_by_metric: {
              budget: {
                confidence_level: 0.8,
                interval_semantics: "confidence_interval",
                lower: 0.3,
                source: "Budget envelope",
                upper: null,
              },
            },
          },
        }}
      />,
    );

    expect(screen.queryByTestId("decision-metric-uncertainty")).toBeNull();
    expect(
      screen.queryByRole("region", { name: "Reported intervals" }),
    ).toBeNull();
    expect(screen.queryByText(/Budget envelope/)).toBeNull();
  });

  it.each(["reconciled", "legacy_default"] as const)(
    "keeps the reported estimate and diagnostic limitation in the %s card",
    (status) => {
      const limitation =
        "Non-rejection cannot establish untreated potential-outcome parallel trends.";
      const kind = "scientist.decision_packet";
      const preview = {
        governance: { issues: [], verdict: "review" },
        run_id: "fg-65-card",
        causal: {
          status: "success",
          point_estimate: -1.9800560336114032e-14,
          diagnostics: [
            {
              test_name: "pre_trend_parallelism",
              passed: true,
              details: { identification_authority: false, limitation },
            },
          ],
        },
      };
      const payload = resolveArtifactPreviewPayload({
        kind,
        preview: { ...preview, causal: undefined },
        decision_packet_preview: {
          ...preview,
          causal_projection_status: status,
        },
      });

      renderWithProviders(
        <DecisionCardView artifactKind={kind} payload={payload} />,
      );

      const report = screen.getByRole("region", { name: "Causal report" });
      expect(within(report).getByText(limitation)).toBeVisible();
      expect(
        within(report).getByText(/Reported point estimate -0\.0000/),
      ).toBeVisible();
      expect(
        within(report).getByText(/Causal identification remains unestablished/),
      ).toBeVisible();
      expect(
        within(screen.getByTestId("decision-packet-print-target")).getByText(
          limitation,
        ),
      ).toBeVisible();
    },
  );

  it.each([
    { scope: "historical 3", point: 3, measured: false },
    { scope: "historical 7", point: 7, measured: false },
    { scope: "prospective grams", point: -993, measured: true },
  ])(
    "keeps the selected candidate basis in the card and alternate report for $scope",
    ({ point, measured }) => {
      const kind = "scientist.decision_packet";
      const limitation =
        "Non-rejection cannot establish untreated potential-outcome parallel trends.";
      const digest = (digit: string) => `sha256:${digit.repeat(64)}`;
      const causal = {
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
        point_estimate: point,
        method: "difference_in_differences",
        inference_method: "asymptotic",
        confidence_interval: [point - 2, point + 2],
        confidence_level: 0.95,
        n_treated: 8,
        n_control: 4,
        pre_periods: 6,
        post_periods: 6,
        diagnostics: [
          { details: { identification_authority: false, limitation } },
        ],
        measurement_status: measured ? "source_declared" : "not_established",
        outcome_representation: measured
          ? {
              representation_ref: {
                artifact_id: digest("7"),
                manifest_profile_sha256: digest("8"),
                kind: "catalog.variable_representation",
                media_type: "application/json",
              },
              semantic_definition_ref: {
                artifact_id: digest("9"),
                manifest_profile_sha256: digest("a"),
                kind: "catalog.variable_semantic_definition",
                media_type: "application/json",
              },
              unit_id: "g",
              scale_to_unit: "1",
              population_ref: "fixture.n06.panel_members",
              time_support: "period_average",
              temporal_granularity: "step",
              null_effect: -1000,
              null_rejected: false,
            }
          : null,
      };
      const payload = resolveArtifactPreviewPayload({
        kind,
        preview: null,
        decision_packet_preview: {
          causal,
          causal_projection_status: "reconciled",
        },
      });
      const result = renderWithProviders(
        <DecisionCardView artifactKind={kind} payload={payload} />,
      );
      const measurementLabels = measured
        ? [
            "Unit · g",
            "Reported source scale · 1",
            /statistical null effect.*-1,000/i,
            /fixture.n06.panel_members/,
          ]
        : [/outcome unit not established/i];
      const assertSelectedResult = () => {
        expect(screen.getByText(`Point estimate · ${point}`)).toBeVisible();
        expect(screen.getByText(limitation)).toBeVisible();
        for (const label of measurementLabels) {
          expect(screen.getByText(label)).toBeVisible();
        }
        expect(
          screen.getByText(/method.*difference in differences/i),
        ).toBeVisible();
        expect(screen.getByText(/inference.*asymptotic/i)).toBeVisible();
        expect(screen.getByText("Treated units · 8")).toBeVisible();
        expect(screen.getByText("Control units · 4")).toBeVisible();
        expect(screen.getByText("Pre-treatment periods · 6")).toBeVisible();
        expect(screen.getByText("Post-treatment periods · 6")).toBeVisible();
        expect(
          screen.getByText(new RegExp(`95%.*${point - 2} – ${point + 2}`)),
        ).toBeVisible();
        expect(screen.getByText(new RegExp(digest("2")))).toBeVisible();
        expect(screen.getByText(new RegExp(digest("6")))).toBeVisible();
        expect(
          screen.queryByRole("heading", { name: /recommendation/i }),
        ).toBeNull();
      };
      assertSelectedResult();

      result.rerender(
        <DecisionCardView
          artifactKind={kind}
          payload={payload}
          viewMode="reading"
        />,
      );
      assertSelectedResult();

      result.rerender(
        <DecisionCardView
          artifactKind={kind}
          payload={resolveArtifactPreviewPayload({
            kind,
            preview: null,
            decision_packet_preview: {
              causal: null,
              causal_projection_status: "not_established",
            },
          })}
        />,
      );
      expect(screen.queryByText(`Point estimate · ${point}`)).toBeNull();
      expect(screen.getByText("Point estimate unavailable")).toBeVisible();
    },
  );

  it.each(["no_sidecar", "unbound_sidecar", "refused_sidecar"] as const)(
    "does not supply unverified causal values from %s",
    (source) => {
      const kind = "scientist.decision_packet";
      const preview = {
        governance: { issues: [], verdict: "review" },
        run_id: "night-n11-redaction",
        causal: { status: "input_invalid", point_estimate: 0 },
      };
      const typed =
        source === "no_sidecar"
          ? undefined
          : {
              ...preview,
              causal_projection_status:
                source === "refused_sidecar" ? "not_established" : undefined,
            };
      const payload = resolveArtifactPreviewPayload({
        kind,
        preview,
        decision_packet_preview: typed,
      });

      renderWithProviders(
        <DecisionCardView artifactKind={kind} payload={payload} />,
      );

      expect(
        screen.queryByRole("region", { name: "Causal report" }),
      ).toBeNull();
      expect(
        screen.getByTestId("decision-packet-print-target"),
      ).not.toHaveTextContent(/Reported point estimate/);
    },
  );

  it("shows unavailable estimate and diagnostics without inventing a zero", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          governance: { issues: [], verdict: "review" },
          causal: {
            status: "input_invalid",
            status_reason: "DiD requires both treated and control groups",
          },
        }}
      />,
    );

    const report = screen.getByRole("region", { name: "Causal report" });
    expect(
      within(report).getByText("Point estimate unavailable"),
    ).toBeVisible();
    expect(
      within(report).getByText("Report diagnostics unavailable"),
    ).toBeVisible();
    expect(
      within(report).getByText("DiD requires both treated and control groups"),
    ).toBeVisible();
    expect(within(report).queryByText(/Reported point estimate/)).toBeNull();
    expect(within(report).getByTestId("time-semantics")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(
      within(report).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
  });

  it("marks a causal refusal without a decision card as temporally unestablished", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{ causal_projection_status: "not_established" }}
      />,
    );

    const report = screen.getByRole("region", { name: "Causal report" });
    expect(within(report).getByTestId("time-semantics")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(
      within(report).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
  });

  it("keeps candidate-only causal output visibly limited and temporally unestablished", () => {
    const digest = (digit: string) => `sha256:${digit.repeat(64)}`;
    const payload = {
      causal_projection_status: "reconciled",
      run_id: "run-candidate-only-time",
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
      },
    };

    renderWithProviders(
      <EpochSemanticsProvider value={unrelatedCurrentEpoch}>
        <>
          <ParentEpochStatusProbe />
          <DecisionCardView
            artifactKind="scientist.decision_packet"
            payload={payload}
          />
        </>
      </EpochSemanticsProvider>,
    );

    const printTarget = screen.getByTestId("decision-packet-print-target");
    expect(screen.getByTestId("parent-epoch-status")).toHaveTextContent(
      "current",
    );
    expect(printTarget).toHaveTextContent(
      "Descriptive candidate view only. It does not establish causal identification or publication authority.",
    );
    expect(within(printTarget).getAllByTestId("time-semantics")).toHaveLength(
      1,
    );
    expect(
      within(printTarget).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("not established");
    expect(
      within(printTarget).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
    expect(
      within(printTarget).getByTestId("time-semantics-epoch"),
    ).toHaveTextContent("Epoch not established");
  });

  it("keeps an explicit null estimate unestablished with exactly one time label", () => {
    renderWithProviders(
      <EpochSemanticsProvider value={unrelatedCurrentEpoch}>
        <>
          <ParentEpochStatusProbe />
          <DecisionCardView
            artifactKind="scientist.decision_packet"
            payload={{
              feedback: { issues: [], verdict: "review" },
              run_id: "run-null-causal-estimate",
              simulation_results: {},
              causal: {
                status: "input_invalid",
                status_reason: "Required groups are unavailable.",
                point_estimate: null,
              },
            }}
          />
        </>
      </EpochSemanticsProvider>,
    );

    const printTarget = screen.getByTestId("decision-packet-print-target");
    expect(screen.getByTestId("parent-epoch-status")).toHaveTextContent(
      "current",
    );
    expect(
      within(printTarget).getByText("Point estimate unavailable"),
    ).toBeVisible();
    expect(within(printTarget).getAllByTestId("time-semantics")).toHaveLength(
      1,
    );
    expect(
      within(printTarget).getAllByTestId("time-semantics-as-of"),
    ).toHaveLength(1);
    expect(
      within(printTarget).getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("not established");
    expect(
      within(printTarget).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent("Time not established");
    expect(
      within(printTarget).getByTestId("time-semantics-epoch"),
    ).toHaveTextContent("Epoch not established");
  });

  it("renders the producer identifiability member without inferring from warnings", () => {
    const view = renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          feedback: { issues: [], verdict: "review" },
          metric_significance: {
            gdp_change: {
              effect_size: {
                identifiability: "assumed",
                point: 0.12,
              },
            },
          },
          simulation_results: { gdp_change: 0.12 },
          uncertainty_bounds: {
            gdp_change_ci_level: 0.95,
            gdp_change_lower: 0.1,
            gdp_change_upper: 0.14,
          },
          uncertainty: {
            intervals_by_metric: {
              gdp_change: {
                lower: 0.1,
                upper: 0.14,
                confidence_level: 0.95,
                interval_semantics: "confidence_interval",
              },
            },
          },
        }}
      />,
    );

    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-identifiability",
      "assumed",
    );

    view.unmount();
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={{
          feedback: { issues: [], verdict: "review" },
          metric_significance: {
            gdp_change: {
              assumption_warnings: ["unverified extension"],
              effect_size: {
                identifiability: "novel_owner_extension",
                point: 0.12,
              },
            },
          },
          simulation_results: { gdp_change: 0.12 },
          uncertainty_bounds: {
            gdp_change_lower: 0.1,
            gdp_change_upper: 0.14,
          },
          uncertainty: {
            intervals_by_metric: {
              gdp_change: {
                lower: 0.1,
                upper: 0.14,
                confidence_level: 0.8,
                interval_semantics: "confidence_interval",
              },
            },
          },
        }}
      />,
    );
    expect(screen.getByTestId("decision-metric-uncertainty")).toHaveAttribute(
      "data-identifiability",
      "unknown",
    );
  });

  it("renders the typed HTE projection and all direct evidence refs on the default card", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={decisionPacketWithHTE(pointSummary())}
      />,
    );

    expect(screen.getByTestId("hte-outcome")).toHaveAttribute(
      "data-hte-outcome-kind",
      "point_estimate",
    );
    expect(screen.getByTestId("hte-outcome-point-value")).toHaveTextContent(
      "0.25",
    );
    expect(
      screen
        .getAllByRole("link")
        .find((link) => link.getAttribute("href")?.includes("ir.hte_outcome")),
    ).toHaveAttribute("href", expect.stringContaining("ir.hte_outcome"));
    expect(screen.getByTestId("hte-outcome")).toHaveTextContent(
      "Not established",
    );
  });

  it("renders the same typed HTE projection inside the reading and print target", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={decisionPacketWithHTE(pointSummary())}
        viewMode="reading"
      />,
    );

    expect(screen.getByTestId("hte-outcome")).toHaveAttribute(
      "data-hte-outcome-kind",
      "point_estimate",
    );
    expect(screen.getByTestId("hte-outcome-point-value")).toHaveTextContent(
      "0.25",
    );
    expect(
      screen
        .getAllByRole("link")
        .find((link) => link.getAttribute("href")?.includes("ir.hte_outcome")),
    ).toHaveAttribute("href", expect.stringContaining("ir.hte_outcome"));
    const printTarget = screen.getByTestId("decision-packet-print-target");
    expect(printTarget).toHaveAttribute(
      "id",
      "decision-packet-viewer-run-hte-route",
    );
    expect(within(printTarget).getByTestId("hte-outcome")).toBeVisible();
  });

  it.each(["default", "reading"] as const)(
    "keeps the selected packet's %s view clock unestablished despite a parent epoch",
    (viewMode) => {
      const producerTimestamp = "2026-11-29T10:15:00Z";
      const payload = {
        ...decisionPacketWithHTE(pointSummary()),
        generated_at: producerTimestamp,
      };
      const renderSelectedPacket = (withParentEpoch: boolean) => {
        const selectedPacket = (
          <>
            {withParentEpoch ? <ParentEpochStatusProbe /> : null}
            <DecisionCardView
              artifactKind="scientist.decision_packet"
              payload={payload}
              viewMode={viewMode}
            />
          </>
        );
        return withParentEpoch ? (
          <EpochSemanticsProvider value={unrelatedCurrentEpoch}>
            {selectedPacket}
          </EpochSemanticsProvider>
        ) : (
          selectedPacket
        );
      };

      const { rerender } = renderWithProviders(renderSelectedPacket(true));

      expect(screen.getByTestId("parent-epoch-status")).toHaveTextContent(
        "current",
      );
      const printTarget = screen.getByTestId("decision-packet-print-target");
      expect(printTarget).toHaveAttribute(
        "id",
        "decision-packet-viewer-run-hte-route",
      );
      const selectedHte = within(printTarget).getByTestId("hte-outcome");
      expect(selectedHte).toHaveAttribute(
        "data-hte-outcome-kind",
        "point_estimate",
      );
      expect(
        within(selectedHte).getByTestId("hte-outcome-point-value"),
      ).toHaveTextContent("0.25");
      expect(
        within(printTarget).getByTestId("time-semantics-epoch-status"),
      ).toHaveTextContent(/not established/i);
      expect(
        within(printTarget).getByTestId("time-semantics-as-of"),
      ).toHaveTextContent("Time not established");
      expect(
        within(printTarget).getByTestId("time-semantics-as-of"),
      ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
      expect(
        within(printTarget).getByTestId("time-semantics-epoch"),
      ).toHaveTextContent("Epoch not established");
      expect(
        within(printTarget).getByTestId("time-semantics-payload-as-of"),
      ).toHaveTextContent("unknown");
      expect(
        within(printTarget).getByTestId("time-semantics-validity"),
      ).toHaveTextContent("not established");
      expect(printTarget).toHaveTextContent(producerTimestamp);

      // Removing the enclosing run clock cannot change the selected artifact's
      // nonreceipt, and the producer timestamp remains a separate packet field.
      rerender(renderSelectedPacket(false));
      const printTargetWithoutParent = screen.getByTestId(
        "decision-packet-print-target",
      );
      expect(
        within(printTargetWithoutParent).getByTestId("time-semantics-epoch"),
      ).toHaveTextContent("Epoch not established");
      expect(
        within(printTargetWithoutParent).getByTestId(
          "time-semantics-payload-as-of",
        ),
      ).toHaveTextContent("unknown");
      expect(printTargetWithoutParent).toHaveTextContent(producerTimestamp);
      expect(
        screen.queryByTestId("parent-epoch-status"),
      ).not.toBeInTheDocument();
    },
  );

  it("does not interpret an HTE-shaped payload on a different artifact route", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.other_artifact"
        payload={decisionPacketWithHTE(pointSummary())}
      />,
    );

    expect(screen.queryByTestId("hte-outcome")).not.toBeInTheDocument();
    expect(screen.queryByTestId("hte-outcome-invalid")).not.toBeInTheDocument();
  });

  it("keeps a present malformed HTE summary visible as invalid on the reading and print route", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        payload={decisionPacketWithHTE(null)}
        viewMode="reading"
      />,
    );

    expect(screen.getByTestId("hte-outcome-invalid")).toBeInTheDocument();
    expect(screen.getByRole("article")).toBeInTheDocument();
  });

  it("carries the legacy limited sidecar through reading and print without a result link", () => {
    renderWithProviders(
      <DecisionCardView
        artifactKind="scientist.decision_packet"
        viewMode="reading"
        payload={{
          feedback: { issues: [], verdict: "review" },
          simulation_results: { gdp_change: 0.12 },
          run_id: "run-hte-legacy",
          hte: null,
          hte_projection_status: "legacy_limited",
          hte_legacy_limited: legacyLimitedProjection(),
        }}
      />,
    );

    const printTarget = screen.getByTestId("decision-packet-print-target");
    const outcomes = screen.getAllByTestId("hte-outcome");
    expect(outcomes).toHaveLength(1);
    expect(within(printTarget).getByTestId("hte-outcome")).toBe(outcomes[0]);
    for (const outcome of outcomes) {
      expect(outcome).toHaveAttribute(
        "data-hte-outcome-kind",
        "legacy_limited",
      );
      expect(outcome).toHaveTextContent("0.25");
      expect(within(outcome).queryByRole("link")).not.toBeInTheDocument();
    }
  });
});
