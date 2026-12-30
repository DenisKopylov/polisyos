import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "@/test/render";
import {
  lineageBatchFixture,
  lineageGraphFixture,
  profileBoundLineageGraphFixture,
  profileTrustMetadataFixture,
  type LineageBatchMetaFixture,
  type LineageTrustMetadataFixture,
} from "@/test/fixtures/profileLineageBatch";
import { TrustInspector } from "@/shared/ui/trust-view";
import { projectSelectedArtifactRef } from "@/shared/ui/quantity/selected-artifact-ref";
import {
  boundLineageQueryKey,
  profileBindingAdmissionQueryKey,
} from "@/shared/ui/quantity/useLineageBatch";
import type {
  LineageBatchResponsePayload,
  LineageGraphView,
  QuantityValue,
  SelectedArtifactRef,
  TemporalRef,
} from "@/shared/ui/quantity/quantity.types";

const mocks = vi.hoisted(() => ({
  useRunFabricDecisionData: vi.fn(),
  useLineageBatch: vi.fn(),
}));

vi.mock("@/api/hooks/useRunFabricDecisionData", () => ({
  useRunFabricDecisionData: mocks.useRunFabricDecisionData,
}));
vi.mock("@/shared/ui/quantity/useLineageBatch", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("@/shared/ui/quantity/useLineageBatch")
    >();
  return { ...actual, useLineageBatch: mocks.useLineageBatch };
});

import { RunOverviewProfileLineage } from "./RunOverviewProfileLineage";

const runId = "run-profile-lineage";
const temporalScope: TemporalRef = {
  valid_at: "2026-04-15T12:00:00Z",
  tx_at: "2026-04-15T12:05:00Z",
  branch: "main",
  snapshot_id: null,
  scenario_id: null,
};
const artifactId = `sha256:${"a".repeat(64)}`;
const selectedRef: SelectedArtifactRef = {
  artifact_id: artifactId,
  kind: "core.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};
const quantity = {
  label: "Decision cost",
  metric_id: "decision_cost",
  point: 120,
  unit: { code: "[USD]", display: "USD", system: "ucum" },
  quantity_class: "decision",
  lineage: {
    id: `artifact:${artifactId}`,
    status: "pending",
    freshness: "unknown",
    artifact_ref: selectedRef,
    artifact_ref_provenance: "reader_materialized",
    source_run_id: runId,
    trust_metadata: null,
  },
} as unknown as QuantityValue;

const verifiedBy = "CanonicalProfileReader@1";
const trustScope = { ...temporalScope };
const meta: LineageBatchMetaFixture = {
  generated_at: "2026-04-15T12:05:00Z",
  request_id: "run-profile-lineage-test",
  source_kinds: ["core_run"],
};
const declaredTrustMetadata: LineageTrustMetadataFixture =
  profileTrustMetadataFixture({
    temporalScope: trustScope,
    hash: "sha256:selected-profile-lineage-fixture",
    verifiedBy,
    verifiedAt: "2026-04-15T12:00:00Z",
  });

afterEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("RunOverviewProfileLineage", () => {
  it("feeds exact run/profile/time lineage into the displayed quantity and TrustInspector", async () => {
    const user = userEvent.setup();
    const graph = profileGraph(selectedRef, "verified", declaredTrustMetadata);
    configureQueries(graph);
    window.history.replaceState(
      null,
      "",
      `/runs/${runId}/overview?trust=expanded`,
    );

    const { queryClient } = renderWithProviders(
      <>
        <RunOverviewProfileLineage runId={runId} />
        <TrustInspector />
      </>,
    );
    seedBoundAdmission(queryClient, graph);

    const quantityRow = await screen.findByTestId("overview-decision-quantity");
    expect(quantityRow).toBeVisible();
    expect(quantityRow).toHaveAttribute(
      "data-profile-binding-status",
      "verified",
    );
    const quantityTrigger = within(quantityRow).getByTestId("quantity");
    expect(quantityTrigger).toHaveAttribute("data-lineage-status", "pending");
    expect(quantityTrigger).toHaveAttribute(
      "data-profile-binding-status",
      "verified",
    );
    await user.tab();
    const focusedQuantity = screen.getByTestId("quantity");
    expect(focusedQuantity).toHaveFocus();
    expect(focusedQuantity).toHaveAccessibleName(
      /pending provenance available/i,
    );
    await user.click(focusedQuantity);
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("verified");
    expect(
      await screen.findByTestId("trust-verification-status"),
    ).toHaveTextContent("verified");
    const statusButton = within(
      screen.getByRole("group", {
        name: "Evidence details",
      }),
    ).getByRole("button", { name: "Unknown" });
    await user.click(statusButton);
    expect(await screen.findByRole("dialog")).toHaveTextContent(verifiedBy);
    expect(
      within(screen.getByRole("dialog")).getByLabelText("Unknown", {
        exact: true,
      }),
    ).toBeVisible();
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "selected-profile-reader",
    );
    expect(screen.getByTestId("trust-inspector-subject-id")).toHaveTextContent(
      `artifact:${artifactId}`,
    );
    expect(
      screen.getByTestId("trust-inspector-profile-lineage"),
    ).toHaveTextContent(`artifact:${artifactId}`);
    expect(
      screen.getByTestId("trust-inspector-selected-artifact-ref"),
    ).toHaveTextContent(selectedRef.manifest_profile_sha256);
    expect(
      screen.getByTestId("trust-inspector-profile-origin"),
    ).toHaveTextContent("reader_materialized");
    expect(screen.getByTestId("trust-inspector-source-run")).toHaveTextContent(
      runId,
    );
    expect(
      screen.getByTestId("trust-inspector-profile-time"),
    ).toHaveTextContent(JSON.stringify(temporalScope));

    await user.click(screen.getByRole("button", { name: "Close" }));
    const hashButton = screen.getByRole("button", { name: /sha256:/i });
    await user.click(hashButton);
    expect(await screen.findByRole("dialog")).toHaveTextContent(verifiedBy);
    expect(
      screen.getByTestId("trust-inspector-selected-artifact-ref"),
    ).toHaveTextContent(selectedRef.manifest_profile_sha256);
    expect(
      screen.getByTestId("trust-inspector-profile-origin"),
    ).toHaveTextContent("reader_materialized");
    expect(screen.getByTestId("trust-inspector-source-run")).toHaveTextContent(
      runId,
    );
    expect(
      screen.getByTestId("trust-inspector-profile-time"),
    ).toHaveTextContent(JSON.stringify(temporalScope));

    expect(mocks.useLineageBatch).toHaveBeenCalledWith(
      [
        {
          lineageId: `artifact:${artifactId}`,
          selectedArtifactRef: selectedRef,
          artifactRefProvenance: "reader_materialized",
          sourceRunId: runId,
        },
      ],
      { enabled: true, runId, temporalScope },
    );
  });

  it("shows selected data time without inferring a decision date or merging tx time", async () => {
    const selectedScope: TemporalRef = {
      ...temporalScope,
      valid_at: null,
      tx_at: "2026-04-15T12:17:00Z",
    };
    configureQueries(
      profileGraph(selectedRef, "verified", declaredTrustMetadata),
      selectedScope,
    );

    renderWithProviders(<RunOverviewProfileLineage runId={runId} />);

    const visibleScope = await screen.findByTestId(
      "overview-decision-temporal-scope",
    );
    expect(visibleScope).toHaveTextContent("Selected temporal scope");
    expect(visibleScope).toHaveTextContent(
      "valid Unknown; known 2026-04-15T12:17:00Z",
    );
    expect(visibleScope).not.toHaveTextContent("Policy valid at");
    expect(visibleScope).not.toHaveTextContent("2026-04-15T12:00:00Z");
    expect(mocks.useLineageBatch).toHaveBeenCalledWith(
      expect.any(Array),
      expect.objectContaining({ temporalScope: selectedScope }),
    );
  });

  it("suppresses cached bound trust when the current batch query is rejected", async () => {
    configureQueries(profileGraph(selectedRef, "verified"));
    mocks.useLineageBatch.mockReturnValue({
      data: batchResponse(
        profileGraph(selectedRef, "verified"),
        quantity.lineage.id,
      ),
      error: new Error("profile binding refused"),
      isError: true,
      isLoading: false,
    });
    window.history.replaceState(
      null,
      "",
      `/runs/${runId}/overview?trust=expanded`,
    );

    renderWithProviders(
      <>
        <RunOverviewProfileLineage runId={runId} />
        <TrustInspector />
      </>,
    );

    const quantityRow = await screen.findByTestId("overview-decision-quantity");
    expect(quantityRow).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    const quantityTrigger = within(quantityRow).getByTestId("quantity");
    expect(quantityTrigger).toHaveAttribute("data-lineage-status", "pending");
    expect(quantityTrigger).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    expect(quantityTrigger).toBeVisible();
    expect(within(quantityRow).getAllByRole("button")).toHaveLength(1);
    expect(
      within(quantityRow).queryByRole("button", { name: /sha256:/ }),
    ).not.toBeInTheDocument();
  });

  it("shows a visible primary-envelope error instead of dropping a malformed profile as absent", async () => {
    mocks.useRunFabricDecisionData.mockReturnValue({
      data: undefined,
      error: new Error("invalid selected profile"),
      isError: true,
      isLoading: false,
    });
    mocks.useLineageBatch.mockReturnValue({
      data: undefined,
      isError: false,
      isLoading: false,
    });

    renderWithProviders(<RunOverviewProfileLineage runId={runId} />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Decision quantities could not be loaded.",
    );
    expect(
      screen.queryByTestId("overview-decision-quantity"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("profile-binding-status")).toBeNull();
  });

  it("keeps source lineage status separate when the profile binding is not established", async () => {
    const user = userEvent.setup();
    const unprofiledQuantity = {
      ...quantity,
      lineage: {
        ...quantity.lineage,
        status: "verified",
        artifact_ref: null,
        artifact_ref_provenance: null,
        source_run_id: runId,
        trust_metadata: {
          verification_status: "verified",
          freshness: "current",
          dispute_status: "none",
          verified_by: "embedded-but-unbound",
          temporal_scope: trustScope,
        },
      },
      uncertainty: { disputed: true, identifiability: "unknown" },
    } as unknown as QuantityValue;
    mocks.useRunFabricDecisionData.mockReturnValue({
      data: {
        run_id: runId,
        temporal_scope: temporalScope,
        quantities: [unprofiledQuantity],
      },
      isError: false,
      isLoading: false,
    });
    mocks.useLineageBatch.mockReturnValue({
      data: batchResponse(
        unestablishedGraph(unprofiledQuantity.lineage.id),
        unprofiledQuantity.lineage.id,
      ),
      isError: false,
      isLoading: false,
    });
    window.history.replaceState(
      null,
      "",
      `/runs/${runId}/overview?trust=expanded`,
    );

    renderWithProviders(
      <>
        <RunOverviewProfileLineage runId={runId} />
        <TrustInspector />
      </>,
    );

    const quantityRow = await screen.findByTestId("overview-decision-quantity");
    expect(quantityRow).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    const quantityTrigger = within(quantityRow).getByTestId("quantity");
    expect(quantityTrigger).toHaveAttribute("data-lineage-status", "verified");
    expect(quantityTrigger).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    expect(quantityTrigger).toBeVisible();
    expect(screen.getByTestId("profile-binding-status")).toHaveTextContent(
      "Profile binding not established",
    );
    await user.tab();
    const focusedQuantity = screen.getByTestId("quantity");
    expect(focusedQuantity).toHaveFocus();
    expect(focusedQuantity).toHaveAccessibleName(
      "Decision cost 120 USD, source reports provenance as verified, Profile binding not established, Freshness Unknown, estimate disputed",
    );
    expect(within(quantityRow).getAllByRole("button")).toHaveLength(1);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("keeps quantity values visible but withholds trust when the batch returns a sibling profile", async () => {
    const siblingRef = {
      ...selectedRef,
      manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
    };
    configureQueries(profileGraph(siblingRef, "verified"));
    window.history.replaceState(
      null,
      "",
      `/runs/${runId}/overview?trust=expanded`,
    );

    renderWithProviders(
      <>
        <RunOverviewProfileLineage runId={runId} />
        <TrustInspector />
      </>,
    );

    const quantityRow = await screen.findByTestId("overview-decision-quantity");
    expect(quantityRow).toBeVisible();
    expect(quantityRow).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    const quantityTrigger = within(quantityRow).getByTestId("quantity");
    expect(quantityTrigger).toHaveAttribute("data-lineage-status", "pending");
    expect(quantityTrigger).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    expect(quantityTrigger).toBeVisible();
    expect(screen.getByTestId("profile-binding-status")).toHaveTextContent(
      "Profile binding not established",
    );
    expect(quantityTrigger).toHaveAccessibleName(
      /source reports provenance as pending, Profile binding not established/i,
    );
    expect(within(quantityRow).getAllByRole("button")).toHaveLength(1);
    expect(
      within(quantityRow).queryByRole("button", { name: /sha256:/ }),
    ).not.toBeInTheDocument();
    expect(
      within(screen.getByTestId("overview-decision-quantities")).getByRole(
        "status",
      ),
    ).toHaveTextContent(
      "Profile binding is not established; quantity values remain visible.",
    );
  });
});

function configureQueries(
  graph: LineageGraphView,
  selectedScope: TemporalRef = temporalScope,
) {
  mocks.useRunFabricDecisionData.mockReturnValue({
    data: {
      run_id: runId,
      temporal_scope: selectedScope,
      quantities: [quantity],
    },
    isError: false,
    isLoading: false,
  });
  mocks.useLineageBatch.mockReturnValue({
    data: batchResponse(graph, quantity.lineage.id, selectedScope),
    isError: false,
    isLoading: false,
  });
}

function profileGraph(
  ref: SelectedArtifactRef,
  status: LineageGraphView["status"],
  trustMetadata?: LineageGraphView["trust_metadata"],
): LineageGraphView {
  return profileBoundLineageGraphFixture({
    lineageId: `artifact:${artifactId}`,
    status,
    freshness: "current",
    selectedArtifactRef: ref,
    artifactRefProvenance: "reader_materialized",
    sourceRunId: runId,
    ...(trustMetadata === undefined ? {} : { trustMetadata }),
  });
}

function batchResponse(
  graph: LineageGraphView,
  requestedLineageId: string,
  selectedScope: TemporalRef = temporalScope,
): LineageBatchResponsePayload {
  return lineageBatchFixture({
    meta,
    responseTemporalScope: selectedScope,
    lineages: [graph],
    requestedLineageIds: [requestedLineageId],
  });
}

function seedBoundAdmission(
  queryClient: ReturnType<typeof renderWithProviders>["queryClient"],
  graph: LineageGraphView,
) {
  const selectedRef = projectSelectedArtifactRef(graph.selected_artifact_ref);
  if (
    selectedRef.status !== "candidate" ||
    graph.profile_binding_status !== "verified" ||
    graph.artifact_ref_provenance == null ||
    graph.source_run_id !== runId
  ) {
    throw new Error(
      "Cannot seed profile admission without an exact typed binding",
    );
  }
  const selector = {
    lineageId: graph.id,
    selectedArtifactRef: selectedRef.selectedArtifactRef,
    artifactRefProvenance: graph.artifact_ref_provenance,
    sourceRunId: graph.source_run_id,
  };
  const generation = 1;
  queryClient.setQueryData(
    profileBindingAdmissionQueryKey(selector, runId, temporalScope),
    {
      generation,
      outcome: "admitted",
      graph: {
        lineage: graph,
        temporal_scope: temporalScope,
        profileBindingGeneration: generation,
      },
    },
  );
  queryClient.setQueryData(
    boundLineageQueryKey(selector, runId, temporalScope),
    {
      lineage: graph,
      temporal_scope: temporalScope,
      profileBindingGeneration: generation,
    },
  );
}

function unestablishedGraph(lineageId: string): LineageGraphView {
  return lineageGraphFixture({
    lineageId,
    status: "verified",
    freshness: "current",
    selectedArtifactRef: null,
    profileBindingStatus: "not_established",
    artifactRefProvenance: null,
    sourceRunId: null,
    trustMetadata: null,
  });
}
