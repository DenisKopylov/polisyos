import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderWithProviders, waitForObservedAuthMe } from "@/test/render";

import { ProvenanceDeepDiveDialog } from "./ProvenanceDeepDiveDialog";
import type {
  LineageGraphView,
  ProfileBindingContext,
  QuantityValue,
} from "./quantity.types";

const quantity: QuantityValue = {
  point: 0.23,
  unit: { code: "1", system: "ucum", display: "ratio" },
  metric_id: "effect_size",
  lineage: {
    id: "artifact:sha256:fixture",
    status: "verified",
    freshness: "current",
  },
  quantity_class: "decision",
  label: "Effect size",
};

const lineage: LineageGraphView = {
  id: "artifact:sha256:fixture",
  status: "verified",
  freshness: "current",
  hash: "sha256:abc",
  compact_summary: [],
  nodes: [
    {
      id: "artifact:sha256:source",
      kind: "dataset",
      label: "QES 2024 Q3",
      timestamp: "2026-04-15T12:00:00Z",
    },
  ],
  edges: [],
  exports: {
    openlineage: "/api/v1/lineage/artifact:sha256:fixture/export/openlineage",
    prov: "/api/v1/lineage/artifact:sha256:fixture/export/prov",
  },
};

afterEach(() => vi.restoreAllMocks());

describe("ProvenanceDeepDiveDialog", () => {
  it("renders full graph, raw source links, and temporal export links", () => {
    renderWithProviders(
      <ProvenanceDeepDiveDialog
        open
        onOpenChange={() => undefined}
        quantity={quantity}
        lineage={lineage}
        temporalScope={{ valid_at: "2026-04-15T12:00:00Z" }}
      />,
    );

    expect(screen.getByText("Provenance deep dive")).toBeInTheDocument();
    expect(screen.getAllByText("QES 2024 Q3")).toHaveLength(2);
    expect(screen.getByRole("link", { name: /QES 2024 Q3/i })).toHaveAttribute(
      "href",
      "/artifacts/sha256:source",
    );
    expect(screen.getByText("Not selected (legacy profile)")).toBeVisible();
    expect(screen.getByRole("link", { name: /OpenLineage/i })).toHaveAttribute(
      "href",
      "/api/v1/lineage/artifact:sha256:fixture/export/openlineage?valid_at=2026-04-15T12%3A00%3A00.000Z",
    );
  });

  it.each([
    ["2026-04-15T12:00:00.123456+05:30", "2026-04-15T12:00:00.123456+05:30"],
    ["2026-04-15T12:00:00", "Unknown"],
    ["2026-02-30T12:00:00Z", "Unknown"],
    [undefined, "Unknown"],
  ] as const)(
    "keeps the reported node time separate from validity for %s",
    (timestamp, display) => {
      renderWithProviders(
        <ProvenanceDeepDiveDialog
          open
          onOpenChange={() => undefined}
          quantity={quantity}
          lineage={{
            ...lineage,
            nodes: [
              {
                id: "measurement",
                kind: "report",
                label: "Model estimate",
                timestamp,
              },
            ],
          }}
          temporalScope={{ valid_at: "2026-04-16T00:00:00Z" }}
        />,
      );
      expect(screen.getByText("Reported node time")).toBeVisible();
      const row = screen.getByRole("group", { name: "Model estimate" });
      expect(row).toHaveTextContent(display);
      expect(row).not.toHaveTextContent("2026-04-16");
    },
  );

  it("withholds a cached raw source link when its required profile is withdrawn", () => {
    const source = {
      id: `sha256:${"a".repeat(64)}`,
      kind: "fabric.data_snapshot",
      label: "Cached input",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
    };
    renderWithProviders(
      <ProvenanceDeepDiveDialog
        open
        onOpenChange={() => undefined}
        quantity={quantity}
        lineage={{ ...lineage, nodes: [source] }}
        profileBindingStatus="not_established"
      />,
    );

    expect(screen.getAllByText("Cached input")).toHaveLength(2);
    expect(screen.getByText("Exact source link unavailable")).toBeVisible();
    expect(screen.queryByRole("link", { name: /Cached input/ })).toBeNull();
  });

  it.each([false, true])(
    "keeps estimate dispute %s separate from lineage disputes",
    async (disputed) => {
      const user = userEvent.setup();
      const objectUrl = vi
        .spyOn(URL, "createObjectURL")
        .mockReturnValue("blob:fg12-dispute");
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
        () => undefined,
      );
      const artifactId = `sha256:${"a".repeat(64)}`;
      const binding: ProfileBindingContext = {
        status: "verified",
        lineageId: `artifact:${artifactId}`,
        selectedArtifactRef: {
          artifact_id: artifactId,
          kind: "scientist.decision_packet",
          media_type: "application/json",
          manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
        },
        origin: "run_output_ref",
        sourceRunId: "run-explicit-estimate-dispute",
        temporalScope: null,
        admissionGeneration: 1,
      };
      const verification = {
        verification_status: "disputed",
        dispute_status: "disputed",
        freshness: "stale",
        verification_method: "lineage_hash_match",
        temporal_scope: null,
      } satisfies NonNullable<QuantityValue["lineage"]["trust_metadata"]>;
      const { queryClient } = renderWithProviders(
        <ProvenanceDeepDiveDialog
          open
          onOpenChange={() => undefined}
          quantity={{
            ...quantity,
            lineage: {
              ...quantity.lineage,
              id: binding.lineageId,
              artifact_ref: binding.selectedArtifactRef,
              source_run_id: binding.sourceRunId,
              artifact_ref_provenance: binding.origin,
              trust_metadata: verification,
            },
            profile_binding_status: "verified",
            profile_binding_context: binding,
            uncertainty: { disputed, identifiability: "unknown" },
          }}
          lineage={{
            ...lineage,
            id: binding.lineageId,
            status: "disputed",
            freshness: verification.freshness,
            selected_artifact_ref: binding.selectedArtifactRef,
            artifact_ref_provenance: binding.origin,
            source_run_id: binding.sourceRunId,
            profile_binding_status: "verified",
            trust_metadata: verification,
          }}
          profileBindingContext={binding}
          profileBindingStatus="verified"
        />,
      );
      await waitForObservedAuthMe(queryClient);
      await user.click(screen.getByRole("button", { name: "Export JSON" }));

      expect(objectUrl).toHaveBeenCalledTimes(1);
      const blob = objectUrl.mock.calls[0]?.[0];
      if (!(blob instanceof Blob)) throw new Error("Expected a JSON download");
      const exported = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onerror = () =>
          reject(
            new Error(reader.error?.message ?? "Failed to read audit JSON"),
          );
        reader.onload = () => resolve(String(reader.result));
        reader.readAsText(blob);
      });
      expect(JSON.parse(exported)).toMatchObject({
        reported_source_status: "verified",
        lineage_verification: verification,
        estimate_disputed: disputed,
      });
    },
  );
});
