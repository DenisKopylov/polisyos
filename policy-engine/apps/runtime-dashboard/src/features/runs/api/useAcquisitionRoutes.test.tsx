import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";

import { queryKeys } from "@/api/queryKeys";

import {
  acquisitionAuthorityQueryPolicy,
  acquisitionGrowthQueryOptions,
  acquisitionRouteQueryOptions,
  acquisitionRoutesQueryOptions,
  narrowAcquisitionRouteCollection,
  useAcquisitionGrowth,
  useAcquisitionRoutes,
  type AcquisitionGrowthRequest,
  type AcquisitionRoutesClient,
} from "./useAcquisitionRoutes";

function packetFixture() {
  return {
    absence_reason: null,
    as_of: "2026-08-27T12:00:00Z",
    authoritative_for: ["acquisition_gap_shape"],
    availability: "available",
    export_replay_contract: "policyos.runtime.export_replay_binding.v1",
    freshness: {
      basis: "request_observation",
      observed_at: "2026-08-27T12:00:00Z",
      source_as_of: null,
      state: "observed",
    },
    intended_audience: "REVIEWER",
    may_not_use_for: ["current_acquisition_authority"],
    packet_schema_version: "policyos.runtime.governed_projection_packet.v1",
    payload: {
      backlog: [],
      carrier_liveness: {
        connector_id: "worldbank.wdi",
        execution_tier: "transport_ready",
      },
      n13b_history: {
        admission: "not_reached",
        attempt_count: 5,
        epoch_qualification: {
          appointment_state: "unappointed",
          appointment_would_establish:
            "authority to qualify native semantic production, append its history head and permit overlay activation",
          appointment_would_not_establish: [
            "gap shape",
            "passport validity",
            "positive delta",
            "re-entry",
          ],
          authority_owner_ref: null,
          authority_role: "semantic epoch policy-admission qualifier",
          code: "policy_admission_missing",
          epoch_state: "pending_epoch_activation",
          status: "not_established",
        },
        execution_phase: "terminal",
        overlay_epoch_count: 0,
        quarantine: "raw_terminal",
        quarantine_count: 2,
        raw_response_count: 2,
        reentry: "deeper_terminal",
        response_admitted_count: 0,
        terminal_count: 5,
        world_growth: "no_growth",
      },
      schema_version: "policyos.runtime.acquisition_growth_projection.v2",
      structural_routes: [],
      summary: {
        actual_network_call_count: 18,
        backlog_count: 0,
        family_scorecard_count: 12,
        metric_resolution_count: 124,
        selected_record_count: 144,
        structural_route_count: 0,
      },
    },
    projection_hash: "sha256:projection",
    projection_id: "acquisition-growth",
    projection_rule_version: "policyos.runtime.governed_projection.v1",
    replay_address: "/api/v1/exports/governed-projections/acquisition-growth",
    source: {
      artifact_content_hash: "sha256:source",
      declared_content_hash: null,
      related_artifact_bindings: [],
      relative_path: "acquisition-growth:N13a+N13b",
      validation: {
        bound_artifact_content_hash: "sha256:source",
        bound_dependency_aggregate_identity: "sha256:dependencies",
        bound_dependency_count: 6,
        issue_codes: [],
        semantic_projection_hash: "sha256:semantic",
        semantic_projection_hash_rule_version: "v1",
        status: "passed",
        validator_id:
          "governed_projection_validation_worker:validate_acquisition_growth",
        validator_version: "policyos.runtime.acquisition_growth_projection.v1",
      },
    },
    source_dependency_hash: "sha256:dependencies",
    source_rule_version: "GY-plan-rev18+3.5.12-D1-D6",
    source_schema_version: "policyos.runtime.acquisition_growth_projection.v1",
    stable_address: "/api/v1/exports/governed-projections/acquisition-growth",
  };
}

function establishedRow(
  variableId: string,
  rank: number,
  routeDemand: number,
  bindingConfidence: number,
) {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_count: 1,
    binding_confidence: bindingConfidence,
    classification_basis: "independently_reconciled",
    gap_class: "data_gap",
    gap_kind: "connector_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: Number((bindingConfidence * routeDemand).toFixed(12)),
    route_demand: routeDemand,
    score_status: "established",
    score_unavailable_reason: null,
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

function unboundRow(variableId: string, rank: number) {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_count: 0,
    binding_confidence: null,
    classification_basis: "not_established",
    gap_class: "not_established",
    gap_kind: "binding_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: null,
    route_demand: 1,
    score_status: "not_established",
    score_unavailable_reason: "no_binding",
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

function packetWithBacklog(backlog: unknown[]) {
  const packet = packetFixture();
  return {
    ...packet,
    payload: {
      ...packet.payload,
      backlog,
      summary: { ...packet.payload.summary, backlog_count: backlog.length },
    },
  };
}

function unmatchedBatchV2PacketFixture() {
  const packet = packetFixture();
  const sourceHash = `sha256:${"a".repeat(64)}`;
  return {
    ...packet,
    absence_reason: "owner validation did not run: unmatched_batch_database",
    availability: "invalid_source",
    freshness: {
      ...packet.freshness,
      source_as_of: packet.as_of,
      state: "invalid_source",
    },
    payload: null,
    projection_hash: null,
    replay_address: null,
    source: {
      ...packet.source,
      artifact_content_hash: sourceHash,
      validation: {
        ...packet.source.validation,
        bound_artifact_content_hash: sourceHash,
        bound_dependency_aggregate_identity: `sha256:${"b".repeat(64)}`,
        issue_codes: ["unmatched_batch_database"],
        semantic_projection_hash: null,
        semantic_projection_hash_rule_version: null,
        status: "not_run",
        validator_id:
          "polisyos.runtime.http.services.governed_projection_validation_worker:validate_acquisition_growth",
        validator_version: "policyos.runtime.acquisition_growth_projection.v2",
      },
    },
    source_dependency_hash: null,
  };
}

function legacyV1PacketFixture(rejectedV2 = unmatchedBatchV2PacketFixture()) {
  const packet = packetFixture();
  const sourceHash = rejectedV2.source.artifact_content_hash;
  const row = {
    authority_boundary: "ranking_only_not_voi",
    binding_confidence: 0.75,
    classification_basis: "independently_reconciled",
    gap_class: "data_gap",
    rank: 4,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: 2.25,
    route_demand: 3,
    variable_id: "legacy.variable",
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
  return {
    ...packet,
    as_of: rejectedV2.as_of,
    freshness: {
      ...packet.freshness,
      source_as_of: rejectedV2.as_of,
    },
    payload: {
      ...packet.payload,
      backlog: [row],
      schema_version: "policyos.runtime.acquisition_growth_projection.v1",
      summary: { ...packet.payload.summary, backlog_count: 1 },
    },
    source: {
      ...packet.source,
      artifact_content_hash: sourceHash,
      relative_path: rejectedV2.source.relative_path,
      validation: {
        ...packet.source.validation,
        bound_artifact_content_hash: sourceHash,
        status: "passed",
        validator_id:
          "polisyos.runtime.http.services.governed_projection_validation_worker:validate_acquisition_growth",
        validator_version: "policyos.runtime.acquisition_growth_projection.v1",
      },
    },
    source_schema_version: rejectedV2.source_schema_version,
    source_rule_version: rejectedV2.source_rule_version,
  };
}

function clientWithGrowthResponses(
  ...packets: unknown[]
): AcquisitionRoutesClient {
  let responseIndex = 0;
  return {
    getAcquisitionGrowth: vi.fn(async (_request: AcquisitionGrowthRequest) => {
      const packet = packets[responseIndex++];
      return {
        httpStatus: 200,
        packet,
        rawPacketBytes: new TextEncoder().encode(
          JSON.stringify(packet) ?? "undefined",
        ),
      };
    }),
    getAcquisitionRoute: async () => {
      throw new Error("not used");
    },
    listAcquisitionRoutes: async () => {
      throw new Error("not used");
    },
  };
}

function clientFixture(
  packet: unknown = packetFixture(),
): AcquisitionRoutesClient {
  return {
    getAcquisitionGrowth: vi.fn(async (_request: AcquisitionGrowthRequest) => ({
      httpStatus: 200,
      packet,
      rawPacketBytes: new TextEncoder().encode("wire-growth-packet"),
    })),
    getAcquisitionRoute: async () => {
      throw new Error("not used");
    },
    listAcquisitionRoutes: async () => {
      throw new Error("not used");
    },
  };
}

describe("acquisition route governed reads", () => {
  it("captures the strict v2 packet and uses a versioned no-authority-cache key", async () => {
    const client = clientFixture();
    const query = acquisitionGrowthQueryOptions(client);
    const result = await query.queryFn();

    expect(query.queryKey).toEqual([
      ...queryKeys.acquisitionGrowth(),
      { payloadSchemaVersion: "v2" },
    ]);
    expect(result.kind).toBe("typed_v2");
    if (result.kind !== "typed_v2") throw new Error("expected typed v2 result");
    expect(new TextDecoder().decode(result.rawPacketBytesV2)).toBe(
      "wire-growth-packet",
    );
    expect(result.packet.projection_id).toBe("acquisition-growth");
    expect(result.payload.schema_version).toBe(
      "policyos.runtime.acquisition_growth_projection.v2",
    );
    expect(client.getAcquisitionGrowth).toHaveBeenCalledExactlyOnceWith({
      payloadSchemaVersion: "v2",
    });
    expect(acquisitionAuthorityQueryPolicy()).toEqual({
      kind: "never_cache_authority",
    });
  });

  it("rejects a v1 response when the dashboard requires the typed v2 projection", async () => {
    const packet = packetFixture();
    const v1Packet = {
      ...packet,
      payload: {
        ...packet.payload,
        schema_version: "policyos.runtime.acquisition_growth_projection.v1",
      },
    };

    await expect(
      acquisitionGrowthQueryOptions(clientFixture(v1Packet)).queryFn(),
    ).rejects.toThrow();
  });

  it("keeps the legacy v1 ranking descriptive after the exact v2 batch refusal", async () => {
    const rejectedV2 = unmatchedBatchV2PacketFixture();
    const legacyV1 = legacyV1PacketFixture(rejectedV2);
    const client = clientWithGrowthResponses(rejectedV2, legacyV1);

    const result = await acquisitionGrowthQueryOptions(client).queryFn();

    expect(result.kind).toBe("legacy_v1_descriptive_only");
    if (result.kind !== "legacy_v1_descriptive_only") {
      throw new Error("expected legacy descriptive result");
    }
    expect(result.fallbackReason).toBe("unmatched_batch_database");
    expect(result.payload.schema_version).toBe(
      "policyos.runtime.acquisition_growth_projection.v1",
    );
    expect(result.payload.backlog).toEqual([
      expect.objectContaining({
        authority_boundary: "ranking_only_not_voi",
        binding_confidence: null,
        rank: 4,
        ranking_score: null,
        score_status: "not_established",
        score_unavailable_reason: "legacy_v1_unmatched_batch_database",
        source_version: "legacy_v1_descriptive_only",
        variable_id: "legacy.variable",
      }),
    ]);
    expect(result.payload.backlog[0]).not.toHaveProperty("binding_count");
    expect(result.payload.backlog[0]).not.toHaveProperty("gap_kind");
    expect(result.packet.payload.backlog[0].ranking_score).toBeNull();
    expect(result.packet.payload.backlog[0].binding_confidence).toBeNull();
    expect(new TextDecoder().decode(result.legacyV1RawPacketBytes)).toBe(
      JSON.stringify(legacyV1),
    );
    expect(new TextDecoder().decode(result.rejectedV2RawPacketBytes)).toBe(
      JSON.stringify(rejectedV2),
    );
    expect(result.rejectedV2Packet.availability).toBe("invalid_source");
    expect(client.getAcquisitionGrowth).toHaveBeenNthCalledWith(1, {
      payloadSchemaVersion: "v2",
    });
    expect(client.getAcquisitionGrowth).toHaveBeenNthCalledWith(2, {
      artifactContentHash: rejectedV2.source.artifact_content_hash,
      payloadSchemaVersion: "v1",
      sourceAsOf: rejectedV2.as_of,
    });
  });

  it.each([
    [
      "a different failed validation code",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        source: {
          ...packet.source,
          validation: {
            ...packet.source.validation,
            issue_codes: ["owner_validator_dependency_missing_catalog"],
            status: "failed",
          },
        },
      }),
    ],
    [
      "a mixed batch and dependency failure",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        source: {
          ...packet.source,
          validation: {
            ...packet.source.validation,
            issue_codes: [
              "unmatched_batch_database",
              "owner_validator_dependency_missing_catalog",
            ],
          },
        },
      }),
    ],
    [
      "a failed rather than not-run batch validation",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        source: {
          ...packet.source,
          validation: { ...packet.source.validation, status: "failed" },
        },
      }),
    ],
    [
      "a different validator version",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        source: {
          ...packet.source,
          validation: {
            ...packet.source.validation,
            validator_version:
              "policyos.runtime.acquisition_growth_projection.v1",
          },
        },
      }),
    ],
    [
      "a missing bound source hash",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        source: {
          ...packet.source,
          validation: {
            ...packet.source.validation,
            bound_artifact_content_hash: "sha256:unbound",
          },
        },
      }),
    ],
    [
      "a different source observation time",
      (packet: ReturnType<typeof unmatchedBatchV2PacketFixture>) => ({
        ...packet,
        freshness: {
          ...packet.freshness,
          source_as_of: "2026-08-28T12:00:00Z",
        },
      }),
    ],
  ])("does not read v1 after %s", async (_case, mutate) => {
    const invalid = mutate(unmatchedBatchV2PacketFixture());
    const client = clientWithGrowthResponses(invalid);

    await expect(
      acquisitionGrowthQueryOptions(client).queryFn(),
    ).rejects.toThrow();

    expect(client.getAcquisitionGrowth).toHaveBeenCalledExactlyOnceWith({
      payloadSchemaVersion: "v2",
    });
  });

  it("does not use the legacy branch unless the exact v2 refusal was HTTP 200", async () => {
    const invalid = unmatchedBatchV2PacketFixture();
    const base = clientFixture(invalid);
    const client: AcquisitionRoutesClient = {
      ...base,
      getAcquisitionGrowth: vi.fn(
        async (_request: AcquisitionGrowthRequest) => ({
          httpStatus: 201,
          packet: invalid,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(invalid)),
        }),
      ),
    };

    await expect(
      acquisitionGrowthQueryOptions(client).queryFn(),
    ).rejects.toThrow(/status was not 200/iu);
    expect(client.getAcquisitionGrowth).toHaveBeenCalledExactlyOnceWith({
      payloadSchemaVersion: "v2",
    });
  });

  it("refuses a v1 response whose pinned source identity differs from v2", async () => {
    const rejectedV2 = unmatchedBatchV2PacketFixture();
    const legacyV1 = legacyV1PacketFixture(rejectedV2);
    const mismatchedV1 = {
      ...legacyV1,
      source: {
        ...legacyV1.source,
        artifact_content_hash: `sha256:${"c".repeat(64)}`,
      },
    };
    const client = clientWithGrowthResponses(rejectedV2, mismatchedV1);

    await expect(
      acquisitionGrowthQueryOptions(client).queryFn(),
    ).rejects.toThrow(/source identity mismatch/iu);
    expect(client.getAcquisitionGrowth).toHaveBeenNthCalledWith(2, {
      artifactContentHash: rejectedV2.source.artifact_content_hash,
      payloadSchemaVersion: "v1",
      sourceAsOf: rejectedV2.as_of,
    });
  });

  it.each([
    [
      "a null unavailable score with an explicit no-binding reason",
      [unboundRow("unbound", 1)],
    ],
    [
      "an established measured zero",
      [establishedRow("measured.zero", 1, 1, 0)],
    ],
    [
      "positive equal-score rows with their source ranks",
      [
        establishedRow("rank.two", 2, 1, 0.5),
        establishedRow("rank.one", 1, 1, 0.5),
      ],
    ],
  ])("accepts %s without coercing score state", async (_case, backlog) => {
    const result = await acquisitionGrowthQueryOptions(
      clientFixture(packetWithBacklog(backlog)),
    ).queryFn();

    expect(result.payload.backlog).toEqual(backlog);
    expect(result.payload.backlog.map((row) => row.rank)).toEqual(
      backlog.map((row) => row.rank),
    );
  });

  it.each([
    [
      "a zero score on an unestablished row",
      { ...unboundRow("unbound", 1), ranking_score: 0 },
    ],
    [
      "a null score on an established row",
      { ...establishedRow("bound", 1, 1, 0.25), ranking_score: null },
    ],
    [
      "a binding gap with positive support",
      { ...unboundRow("unbound", 1), binding_count: 1 },
    ],
    [
      "a confidence value outside the reported scale",
      {
        ...establishedRow("bound", 1, 1, 1),
        binding_confidence: 1.1,
        ranking_score: 1.1,
      },
    ],
    [
      "a score above route demand",
      {
        ...establishedRow("bound", 1, 1, 1),
        ranking_score: 1.1,
      },
    ],
    [
      "a non-finite score",
      { ...establishedRow("bound", 1, 1, 0.25), ranking_score: Number.NaN },
    ],
  ])("rejects %s at the typed ingress", async (_case, row) => {
    await expect(
      acquisitionGrowthQueryOptions(
        clientFixture(packetWithBacklog([row])),
      ).queryFn(),
    ).rejects.toThrow();
  });

  it("mounts through the governed wrapper without retaining authority", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { gcTime: Infinity, retry: false } },
    });
    const legacyPacket = {
      packet: {
        payload: {
          schema_version: "policyos.runtime.acquisition_growth_projection.v1",
        },
      },
    };
    queryClient.setQueryData(queryKeys.acquisitionGrowth(), legacyPacket);
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const client = clientFixture();
    const { result } = renderHook(() => useAcquisitionGrowth(client), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.packet.projection_id).toBe(
      "acquisition-growth",
    );
    expect(result.current.data?.payload.schema_version).toBe(
      "policyos.runtime.acquisition_growth_projection.v2",
    );
    expect(client.getAcquisitionGrowth).toHaveBeenCalledOnce();
    expect(queryClient.getQueryData(queryKeys.acquisitionGrowth())).toBe(
      legacyPacket,
    );
    const entry = queryClient.getQueryCache().find({
      queryKey: [
        ...queryKeys.acquisitionGrowth(),
        { payloadSchemaVersion: "v2" },
      ],
    });
    expect(entry).toBeDefined();
    expect(entry?.options.gcTime).toBe(0);
    expect(
      (entry?.options as Readonly<{ staleTime?: number }> | undefined)
        ?.staleTime,
    ).toBe(0);
  });

  it("rejects a route list cross-bound to another run", () => {
    expect(() =>
      narrowAcquisitionRouteCollection("run-a", {
        packet: { routes: [], run_id: "run-b" },
        rawPacketBytes: new TextEncoder().encode("wire"),
      }),
    ).toThrow(/run mismatch/iu);
  });

  it("keeps a previous authority scope's acquisition reads out of a mounted collection", async () => {
    const oldScope = "old-actor";
    const currentScope = "current-actor";
    const runId = "run-a";
    const routeId = "route-a";
    const currentCapture = {
      packet: { routes: [], run_id: runId },
      rawPacketBytes: new Uint8Array([2]),
    };
    const client = {
      ...clientFixture(),
      listAcquisitionRoutes: vi.fn(async () => currentCapture),
    };
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const oldCapture = {
      ...currentCapture,
      rawPacketBytes: new Uint8Array([1]),
    };
    queryClient.setQueryData(
      acquisitionRoutesQueryOptions(runId, client, oldScope).queryKey,
      oldCapture,
    );
    const oldDetail = acquisitionRouteQueryOptions(
      runId,
      routeId,
      client,
      oldScope,
    ).queryKey;
    const currentDetail = acquisitionRouteQueryOptions(
      runId,
      routeId,
      client,
      currentScope,
    ).queryKey;
    expect(currentDetail).not.toEqual(oldDetail);

    const { result } = renderHook(
      () => useAcquisitionRoutes(runId, client, currentScope),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={queryClient}>
            {children}
          </QueryClientProvider>
        ),
      },
    );
    expect(result.current.data).toBeUndefined();
    await waitFor(() => expect(result.current.isFetchedAfterMount).toBe(true));
    expect(result.current.data).toEqual(currentCapture);
    expect(client.listAcquisitionRoutes).toHaveBeenCalledExactlyOnceWith(runId);
  });
});
