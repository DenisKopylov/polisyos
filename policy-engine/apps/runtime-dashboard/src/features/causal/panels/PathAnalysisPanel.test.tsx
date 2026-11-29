import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { PathAnalysisPanel } from "./PathAnalysisPanel";

describe("PathAnalysisPanel", () => {
  it("shows graph structure without implying a method-owned effect decomposition", () => {
    renderWithProviders(
      <PathAnalysisPanel
        nodes={[
          { id: "u", kind: "confounder", label: "U" },
          { id: "x", kind: "treatment", label: "X" },
          { id: "z", kind: "instrument", label: "Z" },
          { id: "y", kind: "outcome", label: "Y" },
        ]}
        onClose={vi.fn()}
        paths={[
          {
            edgeIds: ["u-x"],
            id: "edge:u-x",
            label: "U -> X",
            nodeIds: ["u", "x"],
            type: "directed_edge",
          },
          {
            edgeIds: ["x-z", "z-y"],
            id: "chain2:x-z:z-y",
            label: "X -> Z -> Y",
            nodeIds: ["x", "z", "y"],
            type: "two_edge_directed_chain",
          },
        ]}
      />,
    );

    expect(
      screen.getByText(
        "Structural graph paths only. No selected method-owned effect decomposition is available.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Directed edge")).toBeInTheDocument();
    expect(screen.getByText("Two-edge directed chain")).toBeInTheDocument();
    expect(screen.queryByText("Effect decomposition")).not.toBeInTheDocument();
    expect(screen.queryByText("0.0000")).not.toBeInTheDocument();
    expect(screen.queryByText("Unknown")).not.toBeInTheDocument();
  });
});
