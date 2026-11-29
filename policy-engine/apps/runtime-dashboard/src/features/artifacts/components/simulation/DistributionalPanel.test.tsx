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
      ).toHaveLength(2);

      view.rerender(
        <DistributionalPanel distributional={distributional(0, 0, 0, 0)} />,
      );
      expect(screen.getByText("0 / 0")).toBeVisible();
      expect(screen.getByText(/0\s*% \/ 0\s*%/)).toBeVisible();

      view.rerender(
        <DistributionalPanel
          distributional={distributional(6, 0.12, null, null)}
        />,
      );
      expect(screen.getByText(`6 / ${unknown}`)).toBeVisible();
      expect(
        screen.getByText(new RegExp(`12\\s*% / ${unknown}`)),
      ).toBeVisible();
    },
  );
});
