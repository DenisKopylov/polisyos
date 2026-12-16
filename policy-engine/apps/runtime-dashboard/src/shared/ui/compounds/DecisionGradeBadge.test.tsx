import { screen, within } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";

import { DecisionCard } from "./DecisionCard";
import { DecisionGradeBadge } from "./DecisionGradeBadge";
import { ExplainabilityCard } from "./ExplainabilityCard";
import { presentDecisionGradeLabel } from "./decisionGradePresentation";

describe("DecisionGradeBadge", () => {
  it("shows the same sourced unknown state in both decision cards", () => {
    renderWithProviders(
      <>
        <DecisionCard title="Decision" verdict=" decision_admissible " />
        <ExplainabilityCard
          verdict={{
            confidence: untracedDecisionQuantity({
              metricId: "decision-grade-label-test",
              point: 0.75,
            }),
            decisionGrade: "decision_admissible\t",
          }}
        />
      </>,
    );

    const groups = screen.getAllByRole("group", {
      name: "Unknown decision grade. From the decision grade field",
    });
    expect(groups).toHaveLength(2);
    expect(screen.getAllByText("Unknown decision grade")).toHaveLength(2);
    expect(screen.getAllByText("From the decision grade field")).toHaveLength(
      2,
    );

    for (const group of groups) {
      expect(group).toHaveAttribute(
        "data-decision-grade-presentation",
        "unrecognized",
      );
      expect(group).toHaveAttribute("data-owner-decision-grade");
      expect(group).not.toHaveTextContent("decision_admissible");
    }
  });

  it("retains exact raw input only in the diagnostic attribute", () => {
    renderWithProviders(
      <DecisionGradeBadge
        presentation={presentDecisionGradeLabel("\tdecision_admissible\n")}
      />,
    );

    const group = screen.getByRole("group", {
      name: "Unknown decision grade. From the decision grade field",
    });
    expect(group).toHaveAttribute(
      "data-owner-decision-grade",
      "\tdecision_admissible\n",
    );
    expect(within(group).getByText("Unknown decision grade")).toBeVisible();
    expect(group).not.toHaveTextContent("decision_admissible");
  });

  it("keeps canonical values visible without adding an unknown-source label", () => {
    renderWithProviders(
      <DecisionGradeBadge
        presentation={presentDecisionGradeLabel("decision_admissible")}
      />,
    );

    expect(screen.getByText("decision_admissible")).toBeVisible();
    expect(
      screen.queryByText("From the decision grade field"),
    ).not.toBeInTheDocument();
  });
});
