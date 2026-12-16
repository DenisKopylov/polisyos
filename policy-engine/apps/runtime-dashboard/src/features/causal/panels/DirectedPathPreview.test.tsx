import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { DirectedPathPreview } from "./DirectedPathPreview";

describe("DirectedPathPreview", () => {
  it("shows graph structure without implying a method-owned effect decomposition", () => {
    const onPathSelect = vi.fn();
    renderWithProviders(
      <DirectedPathPreview
        nodes={[
          { id: "u", kind: "confounder", label: "U" },
          { id: "x", kind: "treatment", label: "X" },
          { id: "z", kind: "instrument", label: "Z" },
          { id: "y", kind: "outcome", label: "Y" },
        ]}
        onClose={vi.fn()}
        onPathSelect={onPathSelect}
        selectedPathId="chain2:x-z:z-y"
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
      screen.getByRole("heading", {
        name: "Directed edges and two-edge chains",
      }),
    ).toBeInTheDocument();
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

    const selectedChain = screen.getByRole("button", {
      name: /Two-edge directed chain/,
    });
    const edge = screen.getByRole("button", { name: /Directed edge/ });
    expect(selectedChain).toHaveAttribute("aria-pressed", "true");
    expect(edge).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(edge);
    expect(onPathSelect).toHaveBeenCalledWith("edge:u-x");
    fireEvent.click(selectedChain);
    expect(onPathSelect).toHaveBeenCalledWith(null);
  });
});
