import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import SimulationResultsViewer from "./SimulationResultsViewer";

describe("SimulationResultsViewer", () => {
  it("shows an explicit heuristic interval, source and method without calling it a 95% confidence interval", () => {
    renderWithProviders(
      <SimulationResultsViewer
        artifactKind="ir.uncertainty_envelope"
        preview={{
          point_estimate: 0.4,
          confidence_interval: [0.2, 0.5],
          interval_semantics: "heuristic_range",
          source: "range study",
          propagation_method: "monte_carlo",
        }}
      />,
    );

    expect(screen.getByText(/Heuristic range.*0\.2.*0\.5/)).toBeVisible();
    expect(screen.getByText("range study")).toBeVisible();
    expect(screen.getByText("monte_carlo", { selector: "p" })).toBeVisible();
    expect(
      screen.queryByRole("img", { name: /95% confidence interval/i }),
    ).toBeNull();
  });
});
