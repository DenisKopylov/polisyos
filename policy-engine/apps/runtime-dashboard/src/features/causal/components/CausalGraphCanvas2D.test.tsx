import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { createCausalDraftIdentificationDisplay } from "../types";
import { CausalGraphCanvas2D } from "./CausalGraphCanvas2D";

describe("CausalGraphCanvas2D", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    [0, "Empty causal graph."],
    [1, "Causal graph drawing with 1 node. Use the node list to select it."],
  ] as const)(
    "names a drawing of %i nodes without offering unavailable navigation",
    (count, name) => {
      vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
      const nodes = [
        { id: "policy", kind: "treatment" as const, label: "Living wage" },
      ].slice(0, count);
      renderWithProviders(<CausalGraphCanvas2D nodes={nodes} edges={[]} />);
      expect(screen.getByRole("img", { name })).toBeInTheDocument();
      expect(screen.queryAllByText("Select a node")).toHaveLength(count);
    },
  );

  it("keeps unknown edge styling distinct from bounds-only styling", () => {
    const lineDashes: number[][] = [];
    const context = new Proxy(
      {},
      {
        get(_target, property) {
          if (property === "setLineDash") {
            return (dash: number[]) => {
              if (dash.length > 0) lineDashes.push([...dash]);
            };
          }
          return () => undefined;
        },
        set() {
          return true;
        },
      },
    ) as unknown as CanvasRenderingContext2D;
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
      context as never,
    );

    renderWithProviders(
      <CausalGraphCanvas2D
        nodes={[
          { id: "policy", kind: "treatment", label: "Living wage" },
          { id: "outcome", kind: "outcome", label: "Employment" },
        ]}
        edges={[
          {
            id: "bounded",
            source: "policy",
            target: "outcome",
            status: createCausalDraftIdentificationDisplay("bounds_only"),
          },
          {
            id: "unknown",
            source: "policy",
            target: "outcome",
            status: createCausalDraftIdentificationDisplay("unknown"),
          },
        ]}
      />,
    );

    expect(lineDashes).toContainEqual([3, 3]);
    expect(lineDashes).toContainEqual([1, 4]);
  });

  it("provides a named drawing and keyboard-accessible node selection", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const onNodeSelect = vi.fn();
    renderWithProviders(
      <CausalGraphCanvas2D
        edges={[]}
        nodes={[
          { id: "policy", kind: "treatment", label: "Living wage" },
          { id: "employment", kind: "outcome", label: "Employment" },
        ]}
        onNodeSelect={onNodeSelect}
      />,
    );

    expect(
      screen.getByRole("img", {
        name: "Causal graph drawing with 2 nodes. Use the node list to select a node.",
      }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("Select a node"));
    const button = screen.getByRole("button", {
      name: "Select Living wage (policy)",
    });
    expect(button).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(onNodeSelect).toHaveBeenCalledWith("policy");
  });
});
