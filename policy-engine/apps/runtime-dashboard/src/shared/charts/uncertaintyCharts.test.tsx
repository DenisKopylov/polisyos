import { screen, within } from "@testing-library/react";

import { FanChart } from "@/shared/charts/FanChart";
import { QuantileDotplot } from "@/shared/charts/QuantileDotplot";
import { UncertaintyBand } from "@/shared/charts/UncertaintyBand";
import { renderWithProviders } from "@/test/render";

describe("uncertainty charts", () => {
  it("renders scalar uncertainty bands through the shared wrapper", () => {
    renderWithProviders(
      <UncertaintyBand
        estimate={0.23}
        bands={[{ lower: 0.09, upper: 0.37, level: 0.95 }]}
        label="GDP effect"
        unit="%"
      />,
    );

    expect(screen.getAllByRole("img")[0]).toHaveAccessibleName(
      /point estimate 0\.230/i,
    );
    expect(screen.getAllByText("GDP effect").length).toBeGreaterThan(0);
  });

  it("keeps a wrapped unit and separate labels for all scalar confidence bands", () => {
    const unit =
      "percentage points of participating households with sustained access";
    renderWithProviders(
      <UncertaintyBand
        estimate={0.23}
        bands={[
          { lower: 0.09, upper: 0.37, level: 0.95 },
          { lower: 0.11, upper: 0.34, level: 0.8 },
        ]}
        label="Coverage"
        unit={unit}
      />,
    );

    const chart = screen.getByRole("img");
    expect(chart).toHaveAccessibleName(
      `Coverage (${unit}). Point estimate 0.230. Confidence interval at 95% ranges from 0.09 to 0.37.`,
    );
    expect(within(chart).getAllByText(unit)).toHaveLength(1);
    expect(
      within(chart).queryByText(unit, { selector: "svg text" }),
    ).toBeNull();
    const levels = within(chart).getAllByRole("term");
    const intervals = within(chart).getAllByRole("definition");
    expect(levels.map((level) => level.textContent)).toEqual([
      "95% CI",
      "80% CI",
    ]);
    expect(intervals).toHaveLength(2);
    expect(intervals[0]).toHaveTextContent(/0\.09.*0\.37/);
    expect(intervals[1]).toHaveTextContent(/0\.11.*0\.34/);
  });

  it("renders a fan chart with an as-of marker", () => {
    renderWithProviders(
      <FanChart
        label="Employment rate forecast"
        asOfIndex={1}
        data={[
          { x: "Now", p10: 51, p25: 52, p50: 53, p75: 54, p90: 55 },
          { x: "+6m", p10: 50, p25: 51, p50: 53, p75: 55, p90: 56 },
          { x: "+12m", p10: 49, p25: 51, p50: 54, p75: 56, p90: 58 },
        ]}
      />,
    );

    expect(screen.getByText("Employment rate forecast")).toBeInTheDocument();
    expect(screen.getByText("AS OF")).toBeInTheDocument();
  });

  it("renders dotplot labels from sampled outcomes", () => {
    renderWithProviders(
      <QuantileDotplot
        label="VAT multiplier distribution"
        samples={[0.09, 0.11, 0.14, 0.18, 0.22, 0.23, 0.24, 0.25, 0.29, 0.37]}
      />,
    );

    expect(screen.getByRole("img")).toHaveAccessibleName(
      /vat multiplier distribution/i,
    );
    expect(screen.getByText(/p50/i)).toBeInTheDocument();
  });
});
