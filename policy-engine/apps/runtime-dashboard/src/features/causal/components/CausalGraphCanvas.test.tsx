import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useState } from "react";

import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { EdgeDetailPanel } from "../panels/EdgeDetailPanel";
import {
  createCausalDraftIdentificationDisplay,
  type CausalEdgeData,
  type CausalNodeData,
  type GraphInteractionState,
} from "../types";
import { CausalGraphCanvas } from "./CausalGraphCanvas";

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

function MountedCausalGraph() {
  const [interaction, setInteraction] = useState<GraphInteractionState>({
    selectedNodeId: null,
    selectedEdgeId: null,
    hoveredNodeId: null,
    hoveredEdgeId: null,
    focusedNodeId: null,
  });
  const selectedEdge = edges.find(
    (edge) => edge.id === interaction.selectedEdgeId,
  );
  return (
    <>
      <CausalGraphCanvas
        nodes={nodes}
        edges={edges}
        interaction={interaction}
        onInteractionChange={setInteraction}
        onEdgeSelect={() => undefined}
        showControls={false}
      />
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

function renderCausalGraph() {
  renderWithProviders(
    <WorkspaceBoundary workspaceKey="runsDecisions">
      <MountedCausalGraph />
    </WorkspaceBoundary>,
  );
}

describe("CausalGraphCanvas edge access", () => {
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
});
