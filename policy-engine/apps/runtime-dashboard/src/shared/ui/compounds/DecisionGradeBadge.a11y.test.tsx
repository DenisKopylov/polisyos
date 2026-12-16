import { screen, within } from "@testing-library/react";

import { expectNoA11yViolations } from "@/test/a11y";

import { DecisionGradeBadge } from "./DecisionGradeBadge";
import { presentDecisionGradeLabel } from "./decisionGradePresentation";

describe("DecisionGradeBadge accessibility", () => {
  it("keeps owner labels unknown and has no WCAG AA violations", async () => {
    await expectNoA11yViolations(
      <div>
        <DecisionGradeBadge
          presentation={presentDecisionGradeLabel("decision_admissible")}
        />
        <DecisionGradeBadge
          presentation={presentDecisionGradeLabel("Approved")}
        />
      </div>,
    );

    expect(screen.getByText("decision_admissible")).toBeVisible();
    const unknown = screen.getByRole("group", {
      name: "Unknown decision grade. From the decision grade field",
    });
    expect(unknown).toHaveAttribute(
      "data-decision-grade-presentation",
      "unrecognized",
    );
    expect(unknown).toHaveAttribute("data-owner-decision-grade", "Approved");
    expect(within(unknown).getByText("Unknown decision grade")).toBeVisible();
    expect(within(unknown).queryByText("Approved")).not.toBeInTheDocument();
  });
});
