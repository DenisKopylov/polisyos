import { screen } from "@testing-library/react";

import MetricsPanel from "@/features/artifacts/components/simulation/MetricsPanel";
import type { SimulationMetric } from "@/shared/lib/domain/simulation";
import { renderWithProviders } from "@/test/render";

describe("MetricsPanel", () => {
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
});
