import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TemporalCursorProvider } from "@/app/providers/TemporalCursorProvider";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { renderWithProviders } from "@/test/render";
import {
  mockRuntimeGetSuccess,
  mockRuntimePostSuccess,
} from "@/test/runtimeApi";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { TrustInspector } from "@/shared/ui/trust-view";
import {
  lineageBatchFixture,
  profileBoundLineageGraphFixture,
  profileTrustMetadataFixture,
  type LineageBatchMetaFixture,
  type LineageTrustMetadataFixture,
} from "@/test/fixtures/profileLineageBatch";
import {
  boundLineageQueryKey,
  profileBindingAdmissionQueryKey,
} from "@/shared/ui/quantity/useLineageBatch";
import type {
  LineageBatchSelector,
  LineageGraphView,
  SelectedArtifactRef,
  TemporalRef,
} from "@/shared/ui/quantity/quantity.types";

import { RunOverviewProfileLineage } from "./RunOverviewProfileLineage";

const runId = "run-profile-admission-integration";
const artifactId = `sha256:${"a".repeat(64)}`;
const selectedArtifactRef: SelectedArtifactRef = {
  artifact_id: artifactId,
  kind: "core.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};
const temporalScope = {
  valid_at: "2026-04-15T12:00:00Z",
  tx_at: "2026-04-15T12:05:00Z",
  branch: "main",
  snapshot_id: null,
  scenario_id: null,
} satisfies TemporalRef;
const selectionUrl = `/runs/${runId}/overview?${new URLSearchParams({
  trust: "expanded",
  valid_at: temporalScope.valid_at,
  tx_at: temporalScope.tx_at,
  branch: temporalScope.branch,
})}`;
const meta: LineageBatchMetaFixture = {
  generated_at: "2026-04-15T12:05:00Z",
  request_id: "run-profile-admission-integration-lineage",
  source_kinds: ["core_run"],
};
const declaredTrustMetadata: LineageTrustMetadataFixture =
  profileTrustMetadataFixture({
    temporalScope,
    hash: "sha256:lineage-proof",
    verifiedBy: "canonical-profile-reader",
    verifiedAt: "2026-04-15T12:00:00Z",
  });
const lineageId = `artifact:${artifactId}`;
const selector: LineageBatchSelector = {
  lineageId,
  selectedArtifactRef,
  artifactRefProvenance: "reader_materialized",
  sourceRunId: runId,
};

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("run overview profile lineage admission", () => {
  it("downloads the exact admitted profile and withholds export after its withdrawal", async () => {
    const user = userEvent.setup();
    const getSpy = mockRuntimeGetSuccess(fabricDecisionDataPayload());
    const postSpy = mockRuntimePostSuccess(batchResponse("verified"));
    const objectUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:fg12-audit");
    const save = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    const { queryClient } = renderSelectedOverview();
    const row = await screen.findByTestId("overview-decision-quantity");
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    const quantity = within(row).getByTestId("quantity");
    await user.tab();
    expect(quantity).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("verified");
    await user.keyboard("d");
    const deepDive = await screen.findByRole("dialog", {
      name: "Provenance deep dive",
    });

    await user.click(
      within(deepDive).getByRole("button", { name: "Export JSON" }),
    );

    expect(save).toHaveBeenCalledTimes(1);
    expect(objectUrl).toHaveBeenCalledTimes(1);
    const blob = objectUrl.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    if (!(blob instanceof Blob)) throw new Error("Expected a JSON download");
    expect(blob.type).toBe("application/json;charset=utf-8");
    const exported = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(new Error(reader.error?.message ?? "Failed to read audit JSON"));
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blob);
    });
    expect(JSON.parse(exported)).toEqual({
      lineage_id: lineageId,
      selected_artifact_ref: selectedArtifactRef,
      source_run_id: runId,
      artifact_ref_provenance: "reader_materialized",
      temporal_scope: temporalScope,
      profile_binding_status: "verified",
      reported_source_status: "pending",
      reported_source_freshness: "unknown",
      lineage_verification: declaredTrustMetadata,
      estimate_disputed: null,
      verification_scope: "selected_runtime_lineage",
      external_edition_verification: "not_established",
    });
    expect(
      within(deepDive).queryByRole("link", { name: /openlineage|prov/i }),
    ).toBeNull();
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(deepDive).toBeVisible();

    postSpy.mockResolvedValueOnce(
      runtimePostSuccess(mismatchedBatchResponse("profile")),
    );
    await queryClient.refetchQueries({ queryKey: ["quantity-lineage-batch"] });

    await waitFor(() =>
      expect(row).toHaveAttribute(
        "data-profile-binding-status",
        "not_established",
      ),
    );
    expect(deepDive).not.toBeInTheDocument();
    await user.click(within(row).getByTestId("quantity"));
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("Profile binding not established");
    await user.keyboard("d");
    const unavailableDialog = await screen.findByRole("dialog", {
      name: "Provenance deep dive",
    });
    expect(within(unavailableDialog).getByRole("status")).toHaveTextContent(
      "Unavailable",
    );
    expect(
      within(unavailableDialog).queryByRole("button", { name: "Export JSON" }),
    ).toBeNull();
    expect(
      within(unavailableDialog).queryByRole("link", {
        name: /openlineage|prov/i,
      }),
    ).toBeNull();
    expect(objectUrl).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledTimes(2);
    expect(
      getSpy.mock.calls.some(
        ([path]: readonly unknown[]) =>
          typeof path === "string" && path.startsWith("/api/v1/lineage/"),
      ),
    ).toBe(false);
  });

  it("uses one exact Inspector subject from both profile quantity openers", async () => {
    const user = userEvent.setup();
    mockRuntimeGetSuccess(fabricDecisionDataPayload());
    const postSpy = mockRuntimePostSuccess(batchResponse("verified"));
    const { queryClient } = renderSelectedOverview();
    const row = await screen.findByTestId("overview-decision-quantity");
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    const quantity = within(row).getByTestId("quantity");
    expect(quantity).toHaveAttribute("data-lineage-status", "pending");
    expect(quantity).toHaveAttribute("data-profile-binding-status", "verified");
    await user.click(quantity);
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("verified");
    expect(
      await screen.findByTestId("trust-verification-status"),
    ).toHaveTextContent("verified");
    expect(
      queryClient.getQueryData(
        boundLineageQueryKey(selector, runId, temporalScope),
      ),
    ).toMatchObject({ profileBindingGeneration: 1 });

    const statusButton = within(
      screen.getByRole("group", {
        name: "Evidence details",
      }),
    ).getByRole("button", { name: "Unknown" });
    await user.click(statusButton);
    expect(
      await screen.findByTestId("trust-inspector-profile-context"),
    ).toBeVisible();
    expect(
      within(
        screen.getByRole("dialog", { name: "Evidence details" }),
      ).getByLabelText("Unknown", { exact: true }),
    ).toBeVisible();
    expect(
      screen.getByTestId("trust-inspector-selected-artifact-ref"),
    ).toHaveTextContent(selectedArtifactRef.manifest_profile_sha256);
    expect(
      screen.getByTestId("trust-inspector-profile-lineage"),
    ).toHaveTextContent(lineageId);
    expect(
      screen.getByTestId("trust-inspector-profile-origin"),
    ).toHaveTextContent("reader_materialized");
    expect(screen.getByTestId("trust-inspector-source-run")).toHaveTextContent(
      runId,
    );
    expect(
      screen.getByTestId("trust-inspector-profile-time"),
    ).toHaveTextContent(JSON.stringify(temporalScope));
    expect(
      screen.getByTestId("trust-inspector-follow-on-generic"),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Close" }));
    const hashButton = screen.getByRole("button", { name: /sha256:/i });
    await user.click(hashButton);
    expect(
      await screen.findByTestId("trust-inspector-profile-context"),
    ).toBeVisible();
    expect(
      screen.getByTestId("trust-inspector-selected-artifact-ref"),
    ).toHaveTextContent(selectedArtifactRef.manifest_profile_sha256);
    expect(
      screen.getByTestId("trust-inspector-profile-lineage"),
    ).toHaveTextContent(lineageId);
    expect(
      screen.getByTestId("trust-inspector-profile-origin"),
    ).toHaveTextContent("reader_materialized");
    expect(screen.getByTestId("trust-inspector-source-run")).toHaveTextContent(
      runId,
    );
    expect(
      screen.getByTestId("trust-inspector-profile-time"),
    ).toHaveTextContent(JSON.stringify(temporalScope));
    expect(
      screen.getByTestId("trust-inspector-follow-on-generic"),
    ).toBeVisible();
    expect(postSpy).toHaveBeenCalledTimes(1);
  });

  it("links the selected quantity to each exact source profile while both are available", async () => {
    const sourceV1: SelectedArtifactRef = {
      artifact_id: `sha256:${"d".repeat(64)}`,
      kind: "fabric.data_snapshot",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"e".repeat(64)}`,
    };
    const sourceV2 = {
      ...sourceV1,
      manifest_profile_sha256: `sha256:${"f".repeat(64)}`,
    };
    const nodes = [sourceV1, sourceV2].map((ref, index) => ({
      id: ref.artifact_id,
      kind: ref.kind,
      label: `Source V${index + 1}`,
      media_type: ref.media_type,
      manifest_profile_sha256: ref.manifest_profile_sha256,
    }));
    const response = batchResponse("verified", [
      ...nodes,
      {
        id: `sha256:${"0".repeat(64)}`,
        kind: "fabric.data_snapshot",
        label: "Source without an exact profile",
      },
    ]);
    const user = userEvent.setup();
    mockRuntimeGetSuccess(fabricDecisionDataPayload());
    mockRuntimePostSuccess(response);
    renderSelectedOverview();

    const row = await screen.findByTestId("overview-decision-quantity");
    expect(row).toHaveTextContent("120");
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    await user.click(within(row).getByTestId("quantity"));
    await user.keyboard("d");
    const dialog = await screen.findByRole("dialog", {
      name: "Provenance deep dive",
    });

    for (const [label, ref] of [
      ["Source V1", sourceV1],
      ["Source V2", sourceV2],
    ] as const) {
      const link = within(dialog).getByRole("link", {
        name: new RegExp(label),
      });
      const href = new URL(link.getAttribute("href")!, window.location.origin);
      expect(href.pathname).toBe(`/artifacts/${ref.artifact_id}`);
      expect(href.searchParams.get("artifactRefKey")).toBe(
        evidenceArtifactRefKey(ref),
      );
      expect(link).toHaveTextContent(ref.manifest_profile_sha256);
    }
    expect(
      within(dialog).queryByRole("link", { name: /without an exact profile/ }),
    ).toBeNull();
    expect(
      within(dialog).getByText("Exact source link unavailable"),
    ).toBeVisible();
    const selectedSource = within(dialog).getByRole("link", {
      name: /Source V1/,
    });
    await user.click(selectedSource);
    expect(screen.getByTestId("mounted-location")).toHaveTextContent(
      selectedSource.getAttribute("href")!,
    );
  });

  it("restores trust only after matching profile revalidation and rejects mismatched tuple responses", async () => {
    const user = userEvent.setup();
    mockRuntimeGetSuccess(fabricDecisionDataPayload());
    const postSpy = mockRuntimePostSuccess(batchResponse("verified"));
    const { queryClient } = renderSelectedOverview();
    const row = await screen.findByTestId("overview-decision-quantity");
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    const quantity = within(row).getByTestId("quantity");
    expect(quantity).toHaveAttribute("data-lineage-status", "pending");
    expect(quantity).toHaveAttribute("data-profile-binding-status", "verified");
    const boundKey = boundLineageQueryKey(selector, runId, temporalScope);
    const cachedState = queryClient.getQueryState(boundKey);
    expect(cachedState?.dataUpdatedAt).toBeGreaterThan(0);
    expect(Date.now() - (cachedState?.dataUpdatedAt ?? 0)).toBeLessThan(30_000);

    postSpy.mockResolvedValueOnce({
      data: undefined,
      error: { message: "profile revalidation failed" },
      response: new Response('{"detail":"profile revalidation failed"}', {
        headers: { "Content-Type": "application/json" },
        status: 503,
      }),
    } as never);
    await queryClient.refetchQueries({
      queryKey: ["quantity-lineage-batch"],
    });

    await waitFor(() =>
      expect(row).toHaveAttribute(
        "data-profile-binding-status",
        "not_established",
      ),
    );
    expect(
      queryClient.getQueryData(
        profileBindingAdmissionQueryKey(selector, runId, temporalScope),
      ),
    ).toEqual({ generation: 2, outcome: "rejected" });
    expect(queryClient.getQueryData(boundKey)).toMatchObject({
      profileBindingGeneration: 1,
    });
    expect(screen.getByText("120")).toBeVisible();
    const quantityAfterRejection = within(row).getByTestId("quantity");
    expect(quantityAfterRejection).toHaveAttribute(
      "data-lineage-status",
      "pending",
    );
    expect(quantityAfterRejection).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    expect(quantityAfterRejection).toBeVisible();
    expect(within(row).getAllByRole("button")).toHaveLength(1);
    expect(
      within(row).queryByRole("button", { name: /sha256:/ }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("trust-inspector-subject-id")).toBeNull();

    await user.click(within(row).getByTestId("quantity"));
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("Profile binding not established");
    expect(screen.getByText("120")).toBeVisible();
    expect(screen.queryByTestId("trust-verification-status")).toBeNull();
    expect(screen.queryByTestId("trust-inspector-subject-id")).toBeNull();
    expect(postSpy).toHaveBeenCalledTimes(2);

    const recoveredResponse = batchResponse("verified");
    postSpy.mockResolvedValueOnce(runtimePostSuccess(recoveredResponse));
    await queryClient.refetchQueries({
      queryKey: ["quantity-lineage-batch"],
    });

    const admissionKey = profileBindingAdmissionQueryKey(
      selector,
      runId,
      temporalScope,
    );
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    expect(queryClient.getQueryData(admissionKey)).toMatchObject({
      generation: 3,
      outcome: "admitted",
      graph: { profileBindingGeneration: 3 },
    });
    expect(queryClient.getQueryData(boundKey)).toMatchObject({
      profileBindingGeneration: 3,
      lineage: {
        selected_artifact_ref: selectedArtifactRef,
        artifact_ref_provenance: "reader_materialized",
        source_run_id: runId,
      },
    });
    expect(
      await screen.findByTestId("trust-verification-status"),
    ).toHaveTextContent("verified");

    const quantityAfterAdmission = within(row).getByTestId("quantity");
    expect(quantityAfterAdmission).toHaveAttribute(
      "data-lineage-status",
      "pending",
    );
    expect(quantityAfterAdmission).toHaveAttribute(
      "data-profile-binding-status",
      "verified",
    );
    const statusButton = within(
      screen.getByRole("group", {
        name: "Evidence details",
      }),
    ).getByRole("button", { name: "Unknown" });
    await user.click(statusButton);
    expect(
      await screen.findByTestId("trust-inspector-profile-context"),
    ).toBeVisible();
    expect(
      within(
        screen.getByRole("dialog", { name: "Evidence details" }),
      ).getByLabelText("Unknown", { exact: true }),
    ).toBeVisible();
    expect(
      screen.getByTestId("trust-inspector-selected-artifact-ref"),
    ).toHaveTextContent(selectedArtifactRef.manifest_profile_sha256);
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

    for (const [index, mismatch] of (
      ["profile", "run", "origin", "time"] as const
    ).entries()) {
      const mismatchedResponse = mismatchedBatchResponse(mismatch);
      postSpy.mockResolvedValueOnce(runtimePostSuccess(mismatchedResponse));
      await queryClient.refetchQueries({
        queryKey: ["quantity-lineage-batch"],
      });

      const generation = index + 4;
      await waitFor(() => {
        expect(queryClient.getQueryData(admissionKey)).toMatchObject({
          generation,
          outcome: "rejected",
        });
        expect(row).toHaveAttribute(
          "data-profile-binding-status",
          "not_established",
        );
      });
      expect(queryClient.getQueryData(boundKey)).toMatchObject({
        profileBindingGeneration: 3,
      });
      const quantityAfterMismatch = within(row).getByTestId("quantity");
      expect(quantityAfterMismatch).toHaveAttribute(
        "data-lineage-status",
        "pending",
      );
      expect(quantityAfterMismatch).toHaveAttribute(
        "data-profile-binding-status",
        "not_established",
      );
      expect(quantityAfterMismatch).toBeVisible();
      expect(within(row).getAllByRole("button")).toHaveLength(1);
      expect(
        within(row).queryByRole("button", { name: /sha256:/ }),
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId("trust-inspector-subject-id")).toBeNull();
      expect(screen.queryByTestId("trust-verification-status")).toBeNull();
      expect(postSpy).toHaveBeenCalledTimes(generation);
    }
  });
});

function renderSelectedOverview() {
  window.history.replaceState(null, "", selectionUrl);
  return renderWithProviders(
    <TemporalCursorProvider>
      <WorkspaceBoundary workspaceKey="runsDecisions">
        <RunOverviewProfileLineage runId={runId} />
      </WorkspaceBoundary>
      <TrustInspector />
      <MountedLocation />
    </TemporalCursorProvider>,
    { initialEntries: [selectionUrl] },
  );
}

function MountedLocation() {
  const { pathname, search } = useLocation();
  return (
    <span hidden data-testid="mounted-location">
      {pathname + search}
    </span>
  );
}

function fabricDecisionDataPayload() {
  return {
    meta: {
      generated_at: "2026-04-15T12:05:00Z",
      request_id: "run-profile-admission-integration",
      source_kinds: ["core_run"],
    },
    run_id: runId,
    source_kind: "core_run",
    temporal_scope: temporalScope,
    decision_data: [
      {
        id: "fabric_decision_data:decision_cost",
        kind: "quantity",
        value: {
          label: "Decision cost",
          metric_id: "decision_cost",
          point: 120,
          unit: { code: "[USD]", display: "USD", system: "ucum" },
        },
        source_contract: { id: "worldbank.wdi.generic", version: "1.1.0" },
        quality: { status: "passed", score: 1 },
        lineage: {
          id: lineageId,
          status: "pending",
          hash: "sha256:quantity-lineage",
          artifact_ref: selectedArtifactRef,
          artifact_ref_provenance: "reader_materialized",
          source_run_id: runId,
        },
        access: {
          classification: "public",
          pii_tier: "none",
          redaction: "none",
          tenant_scope: "shared_public",
        },
        time: temporalScope,
        replay: {
          status: "replayable",
          manifest_ref: `cas://${artifactId}`,
        },
        gaps: [],
        metadata: { quantity_class: "decision" },
      },
    ],
  };
}

function runtimePostSuccess(data: unknown) {
  return {
    data,
    error: undefined,
    response: new Response(JSON.stringify(data) ?? "null", {
      headers: { "Content-Type": "application/json" },
      status: 200,
    }),
  } as never;
}

function mismatchedBatchResponse(
  mismatch: "profile" | "run" | "origin" | "time",
) {
  const response = batchResponse("verified");
  const lineage = response.lineages[0];
  if (!lineage) {
    throw new Error("The profile admission fixture must contain one lineage");
  }
  const mismatchedLineage = { ...lineage };
  if (mismatch === "profile") {
    mismatchedLineage.selected_artifact_ref = {
      ...selectedArtifactRef,
      manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
    };
  } else if (mismatch === "run") {
    mismatchedLineage.source_run_id = "run-profile-admission-sibling";
  } else if (mismatch === "origin") {
    mismatchedLineage.artifact_ref_provenance = "run_output_ref";
  } else {
    const trustMetadata = lineage.trust_metadata;
    if (trustMetadata == null) {
      throw new Error(
        "The verified profile fixture must include trust metadata",
      );
    }
    mismatchedLineage.trust_metadata = {
      ...trustMetadata,
      temporal_scope: { ...temporalScope, branch: "other-branch" },
    };
  }
  return { ...response, lineages: [mismatchedLineage] };
}

function batchResponse(
  status: LineageGraphView["status"],
  nodes: NonNullable<LineageGraphView["nodes"]> = [],
) {
  const lineage = profileBoundLineageGraphFixture({
    lineageId,
    status,
    freshness: "current",
    hash: "sha256:lineage-proof",
    compactSummary: [],
    metadata: {},
    nodes,
    edges: [],
    selectedArtifactRef,
    artifactRefProvenance: "reader_materialized",
    sourceRunId: runId,
    trustMetadata: declaredTrustMetadata,
  });
  return lineageBatchFixture({
    meta,
    responseTemporalScope: temporalScope,
    lineages: [lineage],
    requestedLineageIds: [selector.lineageId],
  });
}
