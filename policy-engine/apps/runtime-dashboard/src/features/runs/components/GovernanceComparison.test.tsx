import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { GovernanceComparison } from "./GovernanceComparison";

describe("GovernanceComparison", () => {
  it("presents both owner grades neutrally without reviving local statuses", () => {
    renderWithProviders(
      <GovernanceComparison
        items={[
          {
            baseDecisionGrade: "novel_owner_grade",
            label: "Eligibility review",
            passId: "eligibility",
            targetDecisionGrade: "review_required",
          },
        ]}
      />,
    );

    expect(screen.getAllByText("Unknown decision grade")).toHaveLength(2);
    expect(screen.getAllByText("From the decision grade field")).toHaveLength(
      2,
    );
    const badges = screen.getAllByText("Unknown decision grade");
    const groups = screen.getAllByRole("group", {
      name: /Unknown decision grade/u,
    });
    for (const [index, rawValue] of [
      "novel_owner_grade",
      "review_required",
    ].entries()) {
      const group = groups[index];
      expect(group).toHaveAttribute(
        "data-decision-grade-presentation",
        "unrecognized",
      );
      expect(group).toHaveAttribute("data-owner-decision-grade", rawValue);
      expect(badges[index]).toHaveAttribute("data-kind", "neutral");
    }
  });

  it("exposes the three-column comparison with table semantics", () => {
    renderWithProviders(
      <GovernanceComparison
        items={[
          {
            baseDecisionGrade: "one",
            label: "Eligibility review",
            passId: "eligibility",
            targetDecisionGrade: "two",
          },
        ]}
      />,
    );

    expect(screen.getByRole("table")).toBeVisible();
    expect(screen.getAllByRole("columnheader")).toHaveLength(3);
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getAllByRole("cell")).toHaveLength(3);
  });
});
