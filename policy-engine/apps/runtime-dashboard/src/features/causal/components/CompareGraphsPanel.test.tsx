import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { createCausalDraftIdentificationDisplay } from "../types";
import { CompareGraphsPanel } from "./CompareGraphsPanel";

vi.mock("./CausalGraphSvg", () => ({
  CausalGraphSvg: () => <div data-testid="causal-graph-canvas" />,
}));

function graph(
  id: string,
  label: string,
  nodes: Array<{
    id: string;
    label: string;
    kind: "treatment" | "outcome" | "confounder" | "mediator";
    meta?: Record<string, string>;
  }>,
  edges: Array<{
    id: string;
    source: string;
    target: string;
    status: ReturnType<typeof createCausalDraftIdentificationDisplay>;
    estimate?: number;
    meta?: Record<string, string>;
  }>,
) {
  return { id, label, nodes, edges };
}

function openDiffView(): void {
  fireEvent.click(screen.getByRole("button", { name: "Diff view" }));
}

describe("CompareGraphsPanel", () => {
  it("reports same-ID node role and edge endpoint changes", () => {
    const status = createCausalDraftIdentificationDisplay("candidate");
    const graphA = graph(
      "a",
      "A",
      [
        { id: "x", label: "X", kind: "confounder" },
        { id: "y", label: "Y", kind: "outcome" },
      ],
      [{ id: "edge-1", source: "x", target: "y", status, estimate: 1 }],
    );
    const graphB = graph(
      "b",
      "B",
      [
        { id: "x", label: "X", kind: "mediator" },
        { id: "y", label: "Y", kind: "outcome" },
      ],
      [{ id: "edge-1", source: "y", target: "x", status, estimate: 1 }],
    );

    renderWithProviders(<CompareGraphsPanel graphA={graphA} graphB={graphB} />);
    openDiffView();

    expect(screen.getByText('"confounder"')).toBeInTheDocument();
    expect(screen.getByText('"mediator"')).toBeInTheDocument();
    expect(screen.getByText(/source:/)).toBeInTheDocument();
    expect(screen.getByText(/target:/)).toBeInTheDocument();
    expect(screen.getByText("3 fields changed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Diff view" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      screen.getByRole("button", { name: "Side by side" }),
    ).toHaveAttribute("aria-pressed", "false");
  });

  it("ignores nested object key order and reports an empty graph set separately", () => {
    const status = createCausalDraftIdentificationDisplay("candidate");
    const graphA = graph(
      "a",
      "A",
      [
        {
          id: "x",
          label: "X",
          kind: "confounder",
          meta: { left: "1", right: "2" },
        },
      ],
      [
        {
          id: "edge-1",
          source: "x",
          target: "x",
          status,
          meta: { first: "a", second: "b" },
        },
      ],
    );
    const graphB = graph(
      "b",
      "B",
      [
        {
          id: "x",
          label: "X",
          kind: "confounder",
          meta: { right: "2", left: "1" },
        },
      ],
      [
        {
          id: "edge-1",
          source: "x",
          target: "x",
          status: createCausalDraftIdentificationDisplay("candidate"),
          meta: { second: "b", first: "a" },
        },
      ],
    );

    const view = renderWithProviders(
      <CompareGraphsPanel graphA={graphA} graphB={graphB} />,
    );
    openDiffView();
    expect(screen.getByText("Graphs are identical.")).toBeInTheDocument();
    view.unmount();

    renderWithProviders(
      <CompareGraphsPanel
        graphA={graph("empty-a", "Empty A", [], [])}
        graphB={graph("empty-b", "Empty B", [], [])}
      />,
    );
    openDiffView();
    expect(screen.getByText("0 nodes, 0 edges")).toBeInTheDocument();
  });
});
