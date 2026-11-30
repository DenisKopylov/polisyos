import { screen } from "@testing-library/react";
import { beforeEach } from "vitest";

import MetricsPanel from "@/features/artifacts/components/simulation/MetricsPanel";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { normalizeSimulationPayload } from "@/shared/lib/domain/simulation";
import type { SimulationMetric } from "@/shared/lib/domain/simulation";
import { renderWithProviders } from "@/test/render";

describe("MetricsPanel", () => {
  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  it("retains the numeric bounds of an unknown interval without a confidence-band label", () => {
    const metric: SimulationMetric = {
      ciLevel: null,
      ciLower: 0.2,
      ciUpper: 0.5,
      formatted: "+0.40",
      key: "observed",
      label: "Observed",
      unit: "",
      value: 0.4,
    };

    renderWithProviders(
      <MetricsPanel
        metricComparisons={[]}
        metricValidationFamilyAdjustment={null}
        metrics={[metric]}
        showUncertainty
        timeSeries={[]}
      />,
    );

    expect(screen.getByText(/0\.2.*0\.5.*Level unknown/)).toBeVisible();
    expect(
      screen.queryByRole("img", { name: /95% confidence interval/i }),
    ).toBeNull();
  });

  it("renders metric quantity without local severity metadata", () => {
    const metric: SimulationMetric = {
      assumptionWarnings: [],
      ciLevel: null,
      ciLower: null,
      ciUpper: null,
      formatted: "+67.00",
      key: "observed",
      label: "Observed",
      unit: "%",
      value: 67,
    };

    const view = renderWithProviders(
      <MetricsPanel
        metricComparisons={[]}
        metricValidationFamilyAdjustment={null}
        metrics={[metric]}
        showUncertainty={false}
        timeSeries={[]}
      />,
    );

    expect(screen.getByText("+67.00 %")).toBeInTheDocument();
    expect(view.baseElement.innerHTML).not.toMatch(
      /data-(interaction-purpose|severity|intent)=/u,
    );
  });

  it.each([
    { locale: "en", tiny: "0.00003", zero: "0.0000", ordinary: "0.0100" },
    { locale: "uk", tiny: "0,00003", zero: "0,0000", ordinary: "0,0100" },
  ] as const)(
    "preserves small p-values separately from zero in $locale",
    ({ locale, tiny, zero, ordinary }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const model = normalizeSimulationPayload("foundry.metrics", {
        metric_significance: {
          applied_nodes: {
            p_value: 0.00003,
            significant: false,
            test_label: "Tiny p-value",
          },
          avg_income: {
            p_adj: 0.00003,
            significant: false,
            test_label: "Tiny adjusted p-value",
          },
          gdp_change: {
            p_value: 0,
            significant: false,
            test_label: "Exact zero",
          },
          gov_balance: {
            p_value: 0.01,
            significant: false,
            test_label: "Ordinary p-value",
          },
          inflation_change: {
            significant: false,
            test_label: "Missing p-value",
          },
        },
        values: {
          applied_nodes: 1,
          avg_income: 2,
          gdp_change: 3,
          gov_balance: 4,
          inflation_change: 5,
        },
      });
      if (!model) {
        throw new Error("metrics payload should produce a simulation model");
      }

      renderWithProviders(
        <MetricsPanel
          metricComparisons={[]}
          metricValidationFamilyAdjustment={null}
          metrics={model.metrics}
          showUncertainty={false}
          timeSeries={[]}
        />,
      );

      expect(screen.getByText(/Tiny p-value/u)).toHaveTextContent(`p=${tiny}`);
      expect(screen.getByText(/Tiny adjusted p-value/u)).toHaveTextContent(
        `p_adj=${tiny}`,
      );
      expect(screen.getByText(/Exact zero/u)).toHaveTextContent(`p=${zero}`);
      expect(screen.getByText(/Ordinary p-value/u)).toHaveTextContent(
        `p=${ordinary}`,
      );
      const missingPValue = screen.getByText(/Missing p-value/u);
      expect(missingPValue).not.toHaveTextContent(/p(?:_adj)?=/u);
      expect(missingPValue).not.toHaveTextContent(zero);
    },
  );
});
