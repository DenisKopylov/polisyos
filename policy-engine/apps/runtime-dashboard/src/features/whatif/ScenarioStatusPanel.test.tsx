import { render, screen, within } from "@testing-library/react";
import { vi } from "vitest";

import { ScenarioStatusPanel } from "./ScenarioStatusPanel";

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
}));

const draftScenario = {
  known_limitations: ["coverage is incomplete"],
  stale_reasons: ["input evidence is stale"],
  status: "draft" as const,
};

describe("ScenarioStatusPanel", () => {
  it("keeps inventory availability separate from API status and validation findings", () => {
    render(
      <ScenarioStatusPanel
        inventoryState={{ kind: "empty" }}
        scenario={draftScenario}
      />,
    );

    const inventory = screen.getByRole("region", {
      name: "shared.ui.counterfactual.scenarioInventory",
    });
    expect(inventory).toHaveTextContent(
      "shared.ui.counterfactual.noScenarioSupport",
    );

    const validation = screen.getByRole("region", {
      name: "shared.ui.counterfactual.validation",
    });
    expect(
      within(validation).getByText("shared.ui.counterfactual.status.draft"),
    ).toHaveAttribute("data-raw-value", "draft");
    expect(validation).toHaveTextContent(
      "shared.ui.counterfactual.staleReasons",
    );
    expect(validation).toHaveTextContent(
      "shared.ui.counterfactual.knownLimitations",
    );
    expect(validation).not.toHaveTextContent(
      "shared.ui.counterfactual.noScenarioSupport",
    );
    expect(validation).not.toHaveTextContent(
      "shared.ui.counterfactual.validationReady",
    );
  });

  it("does not infer validation readiness from empty local issue arrays", () => {
    render(
      <ScenarioStatusPanel
        inventoryState={{ kind: "available" }}
        scenario={{
          ...draftScenario,
          known_limitations: [],
          stale_reasons: [],
        }}
      />,
    );

    const validation = screen.getByRole("region", {
      name: "shared.ui.counterfactual.validation",
    });
    expect(
      within(validation).queryByText(
        "shared.ui.counterfactual.validationReady",
      ),
    ).not.toBeInTheDocument();
    expect(
      within(validation).getByText("shared.ui.counterfactual.status.draft"),
    ).toHaveAttribute("data-raw-value", "draft");
  });

  it("reports a fetch error separately from unavailable validation details", () => {
    render(
      <ScenarioStatusPanel
        inventoryState={{ kind: "error" }}
        scenario={null}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "shared.ui.counterfactual.scenarioLoadError",
    );
    expect(
      screen.getByText("shared.ui.counterfactual.validationUnavailable"),
    ).toBeVisible();
  });

  it("shows pending inventory without treating it as empty", () => {
    render(
      <ScenarioStatusPanel
        inventoryState={{ kind: "pending" }}
        scenario={null}
      />,
    );

    expect(
      screen.getByText("shared.ui.counterfactual.loadingScenarios"),
    ).toBeVisible();
    expect(
      screen.queryByText("shared.ui.counterfactual.noScenarioSupport"),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
