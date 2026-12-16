import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useState } from "react";

import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { EdgeDetailPanel } from "../panels/EdgeDetailPanel";
import { NodeDetailPanel } from "../panels/NodeDetailPanel";
import {
  createCausalDraftIdentificationDisplay,
  type CausalEdgeData,
  type CausalNodeData,
  type GraphInteractionState,
} from "../types";
import { CausalGraphSvg } from "./CausalGraphSvg";

const nodes: CausalNodeData[] = [
  { id: "policy", kind: "treatment", label: "Living wage" },
  { id: "employment", kind: "outcome", label: "Employment" },
  { id: "prices", kind: "outcome", label: "Prices" },
];

const edges: CausalEdgeData[] = [
  {
    id: "policy-employment",
    source: "policy",
    target: "employment",
    status: createCausalDraftIdentificationDisplay("identified"),
    estimate: 0.25,
  },
  {
    id: "policy-prices",
    source: "policy",
    target: "prices",
    status: createCausalDraftIdentificationDisplay("bounds_only"),
  },
  {
    id: "orphan-edge",
    source: "missing-node",
    target: "prices",
    status: createCausalDraftIdentificationDisplay("unidentified"),
  },
];

type MountedCausalGraphProps = {
  initialInteraction?: GraphInteractionState;
  onNodeSelect?: (id: string | null) => void;
};

function MountedCausalGraph({
  initialInteraction,
  onNodeSelect,
}: MountedCausalGraphProps) {
  const [interaction, setInteraction] = useState<GraphInteractionState>(
    () =>
      initialInteraction ?? {
        selectedNodeId: null,
        selectedEdgeId: null,
        hoveredNodeId: null,
        hoveredEdgeId: null,
        focusedNodeId: null,
      },
  );
  const selectedEdge = edges.find(
    (edge) => edge.id === interaction.selectedEdgeId,
  );
  const selectedNode = nodes.find(
    (node) => node.id === interaction.selectedNodeId,
  );
  return (
    <>
      <CausalGraphSvg
        nodes={nodes}
        edges={edges}
        interaction={interaction}
        onInteractionChange={setInteraction}
        onEdgeSelect={() => undefined}
        onNodeSelect={onNodeSelect}
        showControls={false}
      />
      {selectedNode ? (
        <NodeDetailPanel
          edges={edges}
          node={selectedNode}
          onClose={() =>
            setInteraction((previous) => ({
              ...previous,
              selectedNodeId: null,
            }))
          }
        />
      ) : null}
      {selectedEdge ? (
        <EdgeDetailPanel
          edge={selectedEdge}
          onClose={() =>
            setInteraction((previous) => ({
              ...previous,
              selectedEdgeId: null,
            }))
          }
        />
      ) : null}
    </>
  );
}

function renderCausalGraph(props: MountedCausalGraphProps = {}) {
  renderWithProviders(
    <WorkspaceBoundary workspaceKey="runsDecisions">
      <MountedCausalGraph {...props} />
    </WorkspaceBoundary>,
  );
}

function expectActiveNode(tree: HTMLElement, nodeId: string): void {
  const activeDescendantId = tree.getAttribute("aria-activedescendant");
  if (!activeDescendantId) {
    throw new Error("The focused node is missing from aria-activedescendant.");
  }
  const activeNode = within(tree)
    .getAllByRole("treeitem")
    .find((item) => item.id === activeDescendantId);
  expect(activeNode).toHaveAttribute("role", "treeitem");
  expect(activeNode).toHaveAttribute("data-node-id", nodeId);
}

describe("CausalGraphSvg edge access", () => {
  beforeEach(() => window.localStorage.setItem(LOCALE_STORAGE_KEY, "en"));
  afterEach(() => window.localStorage.removeItem(LOCALE_STORAGE_KEY));

  it("opens the same concrete edge detail by pointer and keyboard using visible names and source status", async () => {
    const user = userEvent.setup();
    const authRequested = vi.fn();
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    renderCausalGraph();
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(
        screen.queryByTestId("causal-edge-controls"),
      ).not.toBeInTheDocument();
    } finally {
      finishAuthRead();
    }
    const edgeShape = await screen.findByRole("treeitem", {
      name: "Edge from policy to employment, identified, effect 0.250",
    });
    fireEvent.click(edgeShape);
    expect(screen.getByText("policy -> employment")).toBeInTheDocument();
    expect(screen.getByText("+0.2500")).toBeInTheDocument();

    fireEvent.click(edgeShape);
    expect(screen.queryByText("+0.2500")).not.toBeInTheDocument();

    const edgeButton = screen.getByRole("button", {
      name: "Living wage → Employment, identified, policy-employment",
    });
    edgeButton.focus();
    await user.keyboard("{Enter}");
    expect(edgeButton).toHaveFocus();
    expect(edgeButton).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("policy -> employment")).toBeInTheDocument();
    expect(screen.getByText("+0.2500")).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Living wage → Prices, bounds_only, policy-prices",
      }),
    ).toHaveAttribute("aria-pressed", "false");

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(edgeButton).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByText("+0.2500")).not.toBeInTheDocument();

    edgeButton.focus();
    await user.keyboard("{Enter}");
    expect(edgeButton).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("+0.2500")).toBeInTheDocument();

    await user.keyboard("{Enter}");
    expect(edgeButton).toHaveFocus();
    expect(edgeButton).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByText("+0.2500")).not.toBeInTheDocument();
  });

  it("moves the active descendant with arrows and routes Enter to node details", async () => {
    const user = userEvent.setup();
    const onNodeSelect = vi.fn();
    renderCausalGraph({ onNodeSelect });

    const tree = await screen.findByRole("tree");
    tree.focus();
    await user.keyboard("{ArrowDown}");
    expectActiveNode(tree, "policy");
    await user.keyboard("{ArrowDown}");
    expectActiveNode(tree, "employment");
    await user.keyboard("{Enter}");

    expect(onNodeSelect).toHaveBeenCalledWith("employment");
    expect(
      screen.getByRole("heading", { name: "Employment" }),
    ).toBeInTheDocument();
  });

  it("ignores a focused node removed from the rendered graph", async () => {
    const user = userEvent.setup();
    const onNodeSelect = vi.fn();
    renderCausalGraph({
      initialInteraction: {
        selectedNodeId: null,
        selectedEdgeId: null,
        hoveredNodeId: null,
        hoveredEdgeId: null,
        focusedNodeId: "removed-node",
      },
      onNodeSelect,
    });

    const tree = await screen.findByRole("tree");
    tree.focus();
    expect(tree).not.toHaveAttribute("aria-activedescendant");
    await user.keyboard("{Enter}");
    expect(onNodeSelect).not.toHaveBeenCalled();

    await user.keyboard("{ArrowLeft}");
    expectActiveNode(tree, "prices");
    await user.keyboard("{Enter}");
    expect(onNodeSelect).toHaveBeenCalledWith("prices");
    expect(screen.getByRole("heading", { name: "Prices" })).toBeInTheDocument();
  });

  it("does not offer a keyboard control for an edge missing a visible endpoint", async () => {
    renderCausalGraph();

    await screen.findByTestId("causal-edge-controls");
    expect(screen.getAllByTestId("causal-edge-controls")).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: /orphan-edge/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("missing-node -> prices"),
    ).not.toBeInTheDocument();
  });
  it.each([1, 2, 5])(
    "names an SVG graph with %i nodes and its edge count",
    (count) => {
      const graphNodes = Array.from({ length: count }, (_, index) => ({
        id: "node-" + String(index),
        kind: "treatment" as const,
        label: "Node " + String(index),
      }));
      renderWithProviders(
        <CausalGraphSvg nodes={graphNodes} edges={[]} showControls={false} />,
      );

      expect(
        screen.getByRole("tree", {
          name: "Causal graph. Nodes: " + String(count) + "; edges: 0.",
        }),
      ).toBeInTheDocument();
    },
  );
});
