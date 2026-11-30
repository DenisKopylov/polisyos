import { screen, within } from "@testing-library/react";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { ChartDataTable } from "@/shared/charts/accessibility";
import { renderWithProviders } from "@/test/render";

import { RunComparisonVisual } from "./RunComparisonVisual";

describe("RunComparisonVisual chart accessibility", () => {
  it.each([
    {
      chartName: "Delta overview. 2 bars. Highest value 0.800 for GDP change.",
      locale: "en",
      title: "Delta overview",
      rowLabel: "Label",
      valueLabel: "Value",
      formattedValue: "0.800",
    },
    {
      chartName:
        "Огляд дельти. 2 стовпчики. Найбільше значення 0,800 має GDP change.",
      locale: "uk",
      title: "Огляд дельти",
      rowLabel: "Позначка",
      valueLabel: "Значення",
      formattedValue: "0,800",
    },
  ])(
    "keeps the mounted chart name and accessible table aligned in $locale",
    ({ chartName, locale, title, rowLabel, valueLabel, formattedValue }) => {
      const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      try {
        renderWithProviders(
          <RunComparisonVisual
            baseRunId="run-base"
            targetRunId="run-target"
            metrics={[
              {
                key: "gdp",
                label: "GDP change",
                base: 0.1,
                target: 0.9,
              },
              {
                key: "employment",
                label: "Employment",
                base: 0.2,
                target: 0.3,
              },
            ]}
          />,
        );

        const chart = screen.getByRole("img", { name: chartName });
        const table = screen.getByRole("table", { name: title });
        expect(chart).not.toContainElement(table);
        expect(
          screen.getByText(title, { selector: "figcaption" }),
        ).toBeVisible();
        expect(
          within(table).getByRole("columnheader", { name: rowLabel }),
        ).toBeVisible();
        expect(
          within(table).getByRole("columnheader", { name: valueLabel }),
        ).toBeVisible();
        expect(
          within(table).getByRole("row", {
            name: `GDP change ${formattedValue}`,
          }),
        ).toBeVisible();
      } finally {
        if (previousLocale === null) {
          window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        } else {
          window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
        }
      }
    },
  );

  it("renders missing table cells as unavailable while preserving explicit zero", () => {
    const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    try {
      renderWithProviders(
        <ChartDataTable
          caption="Availability"
          columns={["Value"]}
          rows={[
            { label: "Missing", values: { Value: "-" } },
            { label: "Observed zero", values: { Value: "0.000" } },
          ]}
        />,
      );

      const table = screen.getByRole("table", { name: "Availability" });
      expect(
        within(table).getByRole("cell", { name: "Unavailable" }),
      ).toBeVisible();
      expect(within(table).getByRole("cell", { name: "0.000" })).toBeVisible();
    } finally {
      if (previousLocale === null) {
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      } else {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
      }
    }
  });
});
