import { screen } from "@testing-library/react";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { normalizeSimulationPayload } from "@/shared/lib/domain/simulation";
import { renderWithProviders } from "@/test/render";

import DistributionalPanel from "./DistributionalPanel";

describe("DistributionalPanel", () => {
  afterEach(() => window.localStorage.removeItem(LOCALE_STORAGE_KEY));

  it.each([
    { locale: "en", unknown: "Unavailable" },
    { locale: "uk", unknown: "Недоступно" },
  ] as const)(
    "distinguishes all four missing fields, four zeros and partial totals in $locale",
    ({ locale, unknown }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      function distributional(
        winners: number | null,
        share: number | null,
        losers: number | null,
        losingShare: number | null,
      ) {
        return normalizeSimulationPayload("ir.distributional_report", {
          winners_count: winners,
          winners_share: share,
          losers_count: losers,
          losers_share: losingShare,
          breakdowns: [
            {
              dimension_label: "Group",
              cohorts: [{ cohort_id: "g1", delta: 1 }],
            },
          ],
        })!.distributional;
      }
      const view = renderWithProviders(
        <DistributionalPanel
          distributional={distributional(null, null, null, null)}
        />,
      );
      expect(screen.getByText(`${unknown} / ${unknown}`)).toBeVisible();
      expect(
        screen.getAllByText(new RegExp(`${unknown} / ${unknown}`)),
      ).toHaveLength(1);

      view.rerender(
        <DistributionalPanel distributional={distributional(0, 0, 0, 0)} />,
      );
      expect(screen.getByText("0 / 0")).toBeVisible();
      expect(
        screen.getByText((text) => (text.match(/0\s*%/g) ?? []).length >= 2),
      ).toBeVisible();

      view.rerender(
        <DistributionalPanel
          distributional={distributional(6, 0.12, null, null)}
        />,
      );
      expect(screen.getByText(`6 / ${unknown}`)).toBeVisible();
      expect(
        screen.getByText(
          (text) => text.includes("12%") && text.includes(unknown),
        ),
      ).toBeVisible();
    },
  );

  it("does not mark an unbound raw breakdown as selected modeled rows", () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const payload = {
      winners_count: 3,
      losers_count: 2,
      neutral_count: 5,
      winners_share: 0.3,
      losers_share: 0.2,
      outcome_basis: {
        kind: "modeled_cohort_partition",
        dimension: "income_group",
        metric_id: "income_change_pct",
        denominator_count: "10",
        denominator_scope: "selected_modeled_agent_rows",
        population_coverage_status: "not_established",
      },
      breakdowns: [
        {
          dimension: "income_group",
          dimension_label: "Income groups",
          primary_metric: "income_change_pct",
          cohorts: [
            {
              cohort_id: "lower",
              cohort_label: "Lower half",
              delta: -1,
              population_share: 0.5,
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
              delta: 1,
              population_share: 0.5,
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
    )!.distributional;
    const view = renderWithProviders(
      <DistributionalPanel distributional={normalized} />,
    );

    expect(
      screen.getByText(
        /Modeled population shares; selected-row denominator unavailable/,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Lower half: modeled share 50%; selected-row denominator unavailable.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        /External target-population coverage is not established/,
      ),
    ).toBeVisible();

    const stale = structuredClone(payload);
    stale.breakdowns[0].cohorts[1].metadata[
      "policyos.distributional.modeled_cohort_denominator.v1"
    ].member_count = 4;
    const staleModel = normalizeSimulationPayload(
      "ir.distributional_report",
      stale,
    )!.distributional;
    view.rerender(<DistributionalPanel distributional={staleModel} />);
    expect(
      screen.getByText(
        /Modeled population shares; selected-row denominator unavailable/,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Lower half: modeled share 50%; selected-row denominator unavailable.",
      ),
    ).toBeVisible();
  });
});
