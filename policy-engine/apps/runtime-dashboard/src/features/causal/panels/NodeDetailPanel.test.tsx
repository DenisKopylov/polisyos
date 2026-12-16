import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { NodeDetailPanel } from "./NodeDetailPanel";

describe("NodeDetailPanel", () => {
  it("renders absent producer data availability as unknown", () => {
    renderWithProviders(
      <NodeDetailPanel
        edges={[]}
        node={{ id: "outcome", kind: "outcome", label: "Outcome" }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("Data available")).not.toBeInTheDocument();
  });

  it("renders a signed point estimate without treating it as confidence", () => {
    renderWithProviders(
      <NodeDetailPanel
        edges={[]}
        node={{
          id: "outcome",
          kind: "outcome",
          label: "Outcome",
          estimate: -2.5,
        }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("causal-node-effect-estimate")).toHaveTextContent(
      "-2.5000",
    );
    expect(screen.queryByRole("meter")).not.toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("draws only the reported node interval and level", () => {
    renderWithProviders(
      <NodeDetailPanel
        edges={[]}
        node={{
          ci: { lower: -0.4, upper: 0.8, level: 0.8 },
          estimate: 0.2,
          id: "outcome",
          kind: "outcome",
          label: "Outcome",
        }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByRole("img", { name: /80%/ })).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: /95%|50%/ }),
    ).not.toBeInTheDocument();
  });
});
