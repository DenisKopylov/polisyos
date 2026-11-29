import { screen } from "@testing-library/react";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";

import {
  createCausalDraftIdentificationDisplay,
  type CausalEdgeData,
  type CausalNodeData,
} from "../types";
import { EdgeDetailPanel } from "../panels/EdgeDetailPanel";
import { CausalGraphCanvas } from "./CausalGraphCanvas";
import { TransportOverlay } from "./TransportOverlay";

function edge(id: string, transportable?: boolean): CausalEdgeData {
  return {
    id,
    source: `${id}-source`,
    target: `${id}-target`,
    status: createCausalDraftIdentificationDisplay("identified"),
    ...(transportable === undefined ? {} : { transportable }),
  };
}

function mainEdgeOpacity(container: HTMLElement, id: string): string | null {
  return (
    container
      .querySelector(
        `[data-edge-id="${id}"] path[stroke]:not([stroke="transparent"])`,
      )
      ?.getAttribute("opacity") ?? null
  );
}

function nodeOpacity(container: HTMLElement, id: string): string | null {
  return (
    container
      .querySelector(`[data-node-id="${id}"] path`)
      ?.getAttribute("opacity") ?? null
  );
}

describe("causal transport status consumers", () => {
  beforeEach(() => window.localStorage.setItem(LOCALE_STORAGE_KEY, "en"));
  afterEach(() => window.localStorage.removeItem(LOCALE_STORAGE_KEY));

  it("counts absent transport evidence separately from an explicit negative", () => {
    renderWithProviders(
      <TransportOverlay
        edges={[edge("yes", true), edge("no", false), edge("unset")]}
      />,
    );

    expect(screen.getByText("Non-transportable: 1")).toBeInTheDocument();
    expect(screen.getByText("Unknown: 1")).toBeInTheDocument();
    expect(screen.getByText("yes-source -> yes-target")).toBeInTheDocument();
    expect(
      screen.queryByText("unset-source -> unset-target"),
    ).not.toBeInTheDocument();
  });

  it.each([
    [undefined, "Unknown"],
    [false, "Not transportable"],
    [true, "Transportable across contexts"],
  ] as const)(
    "shows the supplied edge transport state %s",
    (transportable, expected) => {
      renderWithProviders(
        <EdgeDetailPanel
          edge={edge("selected", transportable)}
          onClose={vi.fn()}
        />,
      );
      expect(screen.getByText(expected)).toBeInTheDocument();
    },
  );

  it("dims only edges and nodes with an explicit negative transport result", () => {
    const edges = [edge("yes", true), edge("no", false), edge("unset")];
    const nodes: CausalNodeData[] = edges.flatMap((item) => [
      { id: item.source, kind: "treatment", label: item.source },
      { id: item.target, kind: "outcome", label: item.target },
    ]);
    const { container } = renderWithProviders(
      <CausalGraphCanvas
        edges={edges}
        nodes={nodes}
        initialOverlay="transport"
        showControls={false}
      />,
    );

    expect(mainEdgeOpacity(container, "yes")).toBe("0.7");
    expect(mainEdgeOpacity(container, "unset")).toBe("0.7");
    expect(mainEdgeOpacity(container, "no")).toBe("0.2");
    expect(nodeOpacity(container, "yes-source")).toBe("1");
    expect(nodeOpacity(container, "unset-source")).toBe("1");
    expect(nodeOpacity(container, "no-source")).toBe("0.4");
  });
});
