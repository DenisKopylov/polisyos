import { screen } from "@testing-library/react";

import { UncertaintyBand } from "@/shared/charts/UncertaintyBand";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";

describe("UncertaintyBand", () => {
  it.each([
    {
      accessibleName:
        "GDP effect (%). Point estimate 0.230. Confidence interval at 80% ranges from 0.09 to 0.37.",
      locale: "en",
      levelLabel: "80% CI",
      scalarLabel: "scalar",
      estimate: "0.230",
      lower: "0.09",
      upper: "0.37",
    },
    {
      accessibleName:
        "Смуга невизначеності (%). Точкова оцінка 0,230. Довірчий інтервал рівня 80% охоплює значення від\u00a00,09 до\u00a00,37.",
      locale: "uk",
      levelLabel: "80% ДІ",
      scalarLabel: "скалярне значення",
      estimate: "0,230",
      lower: "0,09",
      upper: "0,37",
    },
  ])(
    "describes the actual scalar level, unit and visible precision in $locale",
    ({
      accessibleName,
      locale,
      levelLabel,
      scalarLabel,
      estimate,
      lower,
      upper,
    }) => {
      const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      try {
        renderWithProviders(
          <UncertaintyBand
            estimate={0.23}
            bands={[{ lower: 0.09, upper: 0.37, level: 0.8 }]}
            label={locale === "en" ? "GDP effect" : undefined}
            unit=" %"
          />,
        );

        const chart = screen.getByRole("img");
        expect(chart).toHaveAccessibleName(accessibleName);
        expect(screen.getAllByRole("img")).toHaveLength(1);
        expect(screen.getByText(estimate)).toBeVisible();
        expect(screen.getByText(lower)).toBeVisible();
        expect(screen.getByText(upper)).toBeVisible();
        expect(screen.getByText("%")).toBeVisible();
        expect(screen.getByText(levelLabel)).toBeVisible();
        expect(screen.getByText(scalarLabel)).toBeVisible();
        expect(chart).not.toHaveAccessibleName(/95%/);
      } finally {
        if (previousLocale === null) {
          window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        } else {
          window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
        }
      }
    },
  );

  it("renders requested series bands and disputed state", () => {
    renderWithProviders(
      <UncertaintyBand
        label="Employment outlook"
        disputed
        data={[
          {
            x: "Q1",
            y: 10,
            ci80Lower: 8,
            ci80Upper: 12,
            ci95Lower: 7,
            ci95Upper: 13,
          },
          {
            x: "Q2",
            y: 11,
            ci80Lower: 9,
            ci80Upper: 13,
            ci95Lower: 8,
            ci95Upper: 14,
          },
        ]}
        lower={0.1}
        upper={0.9}
      />,
    );

    expect(screen.getByText("Employment outlook")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /disputed/i }),
    ).toBeInTheDocument();
    expect(screen.getByText("80% band")).toBeInTheDocument();
  });
});
