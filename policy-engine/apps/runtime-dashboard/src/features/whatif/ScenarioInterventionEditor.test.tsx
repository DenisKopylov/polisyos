import { fireEvent, render, screen, within } from "@testing-library/react";
import { vi } from "vitest";

import { counterfactualMetricsSchema } from "@/api/validators";
import metricsFixture from "@/test/contracts/fixtures/counterfactual-metrics.json";

import { ScenarioInterventionEditor } from "./ScenarioInterventionEditor";
import { ScenarioInterventionValues } from "./ScenarioInterventionValues";

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
}));

const fixture = counterfactualMetricsSchema.parse(metricsFixture);
const firstIntervention = fixture.scenario.interventions[0];
if (!firstIntervention) {
  throw new Error("counterfactual fixture must contain an intervention");
}

describe("ScenarioInterventionValues", () => {
  it("shows a missing baseline as unavailable text without inventing zero or an editor", () => {
    const intervention = {
      ...firstIntervention,
      baseline_value: null,
      value: { ...firstIntervention.value, point: 95 },
    };
    render(<ScenarioInterventionValues intervention={intervention} />);

    const values = screen.getByRole("group", {
      name: intervention.value.label ?? intervention.field,
    });
    expect(within(values).getByTestId("baseline-value")).toHaveTextContent(
      "shared.ui.counterfactual.baselineValueUnavailable",
    );
    expect(within(values).getByTestId("scenario-value")).toHaveTextContent(
      "95",
    );
    expect(within(values).queryByRole("slider")).not.toBeInTheDocument();
    expect(within(values).queryByRole("spinbutton")).not.toBeInTheDocument();
  });
});

describe("ScenarioInterventionEditor", () => {
  it("does not expose an editable control when either required point is missing", () => {
    render(
      <ScenarioInterventionEditor
        intervention={{ ...firstIntervention, baseline_value: null }}
        onScenarioValueChange={vi.fn()}
      />,
    );

    expect(screen.queryByRole("slider")).not.toBeInTheDocument();
    expect(screen.getByTestId("baseline-value")).toHaveTextContent(
      "shared.ui.counterfactual.baselineValueUnavailable",
    );
  });

  it("passes the selected scenario point through its required callback", () => {
    const onScenarioValueChange = vi.fn();
    const intervention = {
      ...firstIntervention,
      baseline_value: { ...firstIntervention.value, point: 100 },
      value: { ...firstIntervention.value, point: 95 },
    };
    render(
      <ScenarioInterventionEditor
        intervention={intervention}
        onScenarioValueChange={onScenarioValueChange}
      />,
    );

    fireEvent.change(
      screen.getByRole("slider", {
        name: "shared.ui.counterfactual.scenarioValue",
      }),
      { target: { value: "110" } },
    );
    expect(onScenarioValueChange).toHaveBeenCalledExactlyOnceWith(110);
  });
});
