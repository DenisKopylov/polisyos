import {
  act,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { queryKeys } from "@/api/queryKeys";
import { TemporalCursorProvider } from "@/app/providers/TemporalCursorProvider";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { fromApiTemporalScope } from "@/shared/lib/domain/temporal";
import { RunOverviewProfileLineage } from "@/features/runs/routes/tabs/RunOverviewProfileLineage";
import {
  boundLineageQueryKey,
  profileBindingAdmissionQueryKey,
  profileBindingIdentityKey,
} from "@/shared/ui/quantity/useLineageBatch";
import type {
  LineageBatchSelector,
  LineageGraphView,
  SelectedArtifactRef,
  TemporalRef,
} from "@/shared/ui/quantity/quantity.types";
import { createQueryHookWrapper } from "@/test/queryHook";
import { createTestQueryClient } from "@/test/queryClient";
import { renderWithProviders } from "@/test/render";
import {
  lineageBatchFixture,
  lineageGraphFixture,
  profileBoundLineageGraphFixture,
  profileTrustMetadataFixture,
  type LineageBatchMetaFixture,
  type LineageTrustMetadataFixture,
} from "@/test/fixtures/profileLineageBatch";
import {
  mockRuntimeGetSuccess,
  mockRuntimePostSuccess,
} from "@/test/runtimeApi";

import {
  runFabricDecisionDataQueryOptions,
  useRunFabricDecisionData,
} from "./useRunFabricDecisionData";

const runId = "R_core_api_001";
const artifactId =
  "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const selectedArtifactRef: SelectedArtifactRef = {
  artifact_id: artifactId,
  kind: "core.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256:
    "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
};
const siblingArtifactRef: SelectedArtifactRef = {
  ...selectedArtifactRef,
  manifest_profile_sha256:
    "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
};
const selector: LineageBatchSelector = {
  lineageId: `artifact:${artifactId}`,
  selectedArtifactRef,
  artifactRefProvenance: "reader_materialized",
  sourceRunId: runId,
};
const meta: LineageBatchMetaFixture = {
  generated_at: "2026-02-11T12:05:00.000Z",
  request_id: "req_fixture",
  source_kinds: ["core_run"],
};
const temporalScope: TemporalRef = {
  valid_at: "2026-02-11T12:00:00.000Z",
  tx_at: "2026-02-11T12:01:00.000Z",
  branch: "main",
  snapshot_id: "snapshot-a",
  scenario_id: "scenario-a",
};
const declaredTrustMetadata: LineageTrustMetadataFixture =
  profileTrustMetadataFixture({
    temporalScope,
    hash: "sha256:abc",
    verifiedBy: "selected-profile-reader-fixture",
    verifiedAt: "2026-02-11T12:02:00.000Z",
  });
const payload = {
  meta,
  run_id: runId,
  source_kind: "core_run",
  temporal_scope: temporalScope,
  decision_data: [
    {
      id: "fabric_decision_data:policy_cost",
      kind: "quantity",
      value: {
        label: "Policy cost",
        metric_id: "policy_cost",
        point: 100,
        unit: { code: "[USD]", display: "USD", system: "ucum" },
      },
      source_contract: { id: "worldbank.wdi.generic", version: "1.1.0" },
      quality: { status: "passed", score: 1 },
      lineage: {
        id: selector.lineageId,
        status: "verified",
        hash: "sha256:abc",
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

const requestUrl =
  "/runs/R_core_api_001?trust=expanded&valid_at=2026-02-11T12%3A00%3A00.000Z&tx_at=2026-02-11T12%3A01%3A00.000Z&branch=main&snapshot_id=snapshot-a&scenario_id=scenario-a";
const scopedLineageBatchCall = [
  "/api/v1/lineage/batch",
  {
    body: {
      lineage_ids: [selector.lineageId],
      selected_artifact_refs: [selectedArtifactRef],
      run_id: runId,
    },
    params: { query: temporalScope },
  },
] as const;
const fabricDecisionDataCall = [
  "/api/v1/runs/{run_id}/fabric-decision-data",
  { params: { path: { run_id: runId }, query: temporalScope } },
] as const;

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("useRunFabricDecisionData", () => {
  it("loads unscoped Fabric envelopes without minting trust authority", async () => {
    const getSpy = mockRuntimeGetSuccess({ ...payload, temporal_scope: null });
    const { result } = renderHook(() => useRunFabricDecisionData(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      if (result.current.error) {
        throw result.current.error;
      }
      expect(result.current.isSuccess).toBe(true);
    });

    expect(result.current.data?.decision_data).toHaveLength(1);
    expect(result.current.data?.quantities[0]?.metric_id).toBe("policy_cost");
    expect(result.current.data?.quantities[0]?.lineage.status).toBe("verified");
    expect(result.current.data?.quantities[0]?.lineage.artifact_ref).toEqual(
      selectedArtifactRef,
    );
    expect(
      result.current.data?.quantities[0]?.lineage.artifact_ref_provenance,
    ).toBe("reader_materialized");
    expect(result.current.data?.quantities[0]?.lineage.source_run_id).toBe(
      runId,
    );
    expect(
      result.current.data?.quantities[0]?.lineage.trust_metadata,
    ).toBeUndefined();
    expect(getSpy).toHaveBeenCalledWith(
      "/api/v1/runs/{run_id}/fabric-decision-data",
      {
        params: {
          path: { run_id: runId },
          query: {},
        },
      },
    );
  });

  it("rejects a malformed present profile as a visible primary-envelope error", async () => {
    const row = payload.decision_data[0];
    const malformedPayload = {
      ...payload,
      temporal_scope: null,
      decision_data: [
        {
          ...row,
          lineage: {
            ...row.lineage,
            artifact_ref: {
              ...selectedArtifactRef,
              manifest_profile_sha256: "malformed-profile",
            },
          },
        },
      ],
    };
    mockRuntimeGetSuccess(malformedPayload);
    const { result } = renderHook(() => useRunFabricDecisionData(runId), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error).toBeInstanceOf(Error);
  });

  it("withholds a different Fabric scope before issuing the lineage request", async () => {
    const differentScope = { ...temporalScope, branch: "other" };
    const getSpy = mockRuntimeGetSuccess({
      ...payload,
      temporal_scope: differentScope,
    });
    const postSpy = mockRuntimePostSuccess({
      ...batchPayload(
        profileGraph({
          status: "verified",
          trustMetadata: profileTrustMetadataFixture({
            temporalScope: differentScope,
            hash: "sha256:abc",
            verifiedBy: "selected-profile-reader-fixture",
            verifiedAt: "2026-02-11T12:02:00.000Z",
          }),
        }),
        selector.lineageId,
      ),
      temporal_scope: differentScope,
    });

    const { queryClient } = renderRunOverview();
    const fabricKey = queryKeys.runFabricDecisionData(
      runId,
      fromApiTemporalScope(temporalScope),
    );
    await waitFor(() =>
      expect(queryClient.getQueryState(fabricKey)?.fetchStatus).toBe("idle"),
    );
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
    expect({
      quantityVisible: Boolean(
        screen.queryByTestId("overview-decision-quantity"),
      ),
      lineageRequests: postSpy.mock.calls,
    }).toEqual({ quantityVisible: false, lineageRequests: [] });
    expect(screen.getByRole("alert")).toBeVisible();
    expect(queryClient.getQueryData(fabricKey)).toBeUndefined();
    expect(
      queryClient.getQueryData(
        boundLineageQueryKey(selector, runId, differentScope),
      ),
    ).toBeUndefined();
  });

  it.each([
    ["valid time", temporalScope, { ...temporalScope, valid_at: null }],
    [
      "transaction time",
      temporalScope,
      { ...temporalScope, tx_at: temporalScope.valid_at },
    ],
    [
      "snapshot",
      temporalScope,
      { ...temporalScope, snapshot_id: "snapshot-b" },
    ],
    [
      "scenario",
      temporalScope,
      { ...temporalScope, scenario_id: "scenario-b" },
    ],
    ["absent envelope", temporalScope, undefined],
    ["null envelope", temporalScope, null],
    ["invented scope", null, temporalScope],
    [
      "unrequested branch",
      { scenario_id: "scenario-a" },
      { branch: "main", scenario_id: "scenario-a" },
    ],
    [
      "clock on branch only",
      { branch: "main" },
      { branch: "main", tx_at: temporalScope.tx_at },
    ],
    [
      "precision loss",
      temporalScope,
      { ...temporalScope, valid_at: "2026-02-11T12:00:00.000001Z" },
    ],
    [
      "malformed time",
      temporalScope,
      { ...temporalScope, valid_at: "2026-02-11 12:00:00Z" },
    ],
  ] satisfies Array<
    [string, TemporalRef | null, TemporalRef | null | undefined]
  >)(
    "refuses an incompatible primary scope for %s",
    async (_label, requestedScope, response) => {
      mockRuntimeGetSuccess({ ...payload, temporal_scope: response });
      await expect(
        createTestQueryClient().fetchQuery(
          runFabricDecisionDataQueryOptions(
            runId,
            fromApiTemporalScope(requestedScope),
          ),
        ),
      ).rejects.toThrow(
        "Fabric decision data temporal scope differs from its request",
      );
    },
  );

  it.each([
    [{ branch: "main" }, { branch: "main", valid_at: null, tx_at: null }],
    [
      { snapshot_id: "snapshot-a" },
      {
        snapshot_id: "snapshot-a",
        valid_at: temporalScope.valid_at,
        tx_at: temporalScope.tx_at,
      },
    ],
    [
      { tx_at: temporalScope.tx_at },
      {
        tx_at: "2026-02-11T13:01:00.000000+01:00",
        valid_at: temporalScope.valid_at,
      },
    ],
  ] satisfies Array<[TemporalRef, TemporalRef]>)(
    "admits the Runtime response for the selected partial scope %j",
    async (requested, response) => {
      mockRuntimeGetSuccess({ ...payload, temporal_scope: response });
      await expect(
        createTestQueryClient().fetchQuery(
          runFabricDecisionDataQueryOptions(
            runId,
            fromApiTemporalScope(requested),
          ),
        ),
      ).resolves.toMatchObject({ temporal_scope: response });
    },
  );

  it("binds lineage to the admitted effective scope for a validity-only cursor", async () => {
    const requested = { valid_at: temporalScope.valid_at, branch: "main" };
    const resolvedScope = {
      ...requested,
      tx_at: temporalScope.tx_at,
      snapshot_id: null,
      scenario_id: null,
    };
    const getSpy = mockRuntimeGetSuccess({
      ...payload,
      temporal_scope: resolvedScope,
    });
    const postSpy = mockRuntimePostSuccess({
      ...batchPayload(
        profileGraph({
          status: "verified",
          trustMetadata: profileTrustMetadataFixture({
            temporalScope: resolvedScope,
            hash: "sha256:abc",
            verifiedBy: "selected-profile-reader-fixture",
            verifiedAt: "2026-02-11T12:02:00.000Z",
          }),
        }),
        selector.lineageId,
      ),
      temporal_scope: resolvedScope,
    });

    const validAt = encodeURIComponent(temporalScope.valid_at ?? "");
    renderRunOverview(`/runs/${runId}?valid_at=${validAt}&branch=main`);
    const row = await screen.findByTestId("overview-decision-quantity");
    await waitFor(() =>
      expect(row).toHaveAttribute("data-profile-binding-status", "verified"),
    );
    expect(getSpy).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/runs/{run_id}/fabric-decision-data",
      { params: { path: { run_id: runId }, query: requested } },
    );
    expect(postSpy).toHaveBeenCalledExactlyOnceWith("/api/v1/lineage/batch", {
      body: scopedLineageBatchCall[1].body,
      params: {
        query: {
          ...requested,
          tx_at: resolvedScope.tx_at,
          snapshot_id: undefined,
          scenario_id: undefined,
        },
      },
    });
    expect(row).toHaveAttribute(
      "data-profile-temporal-scope",
      JSON.stringify({
        valid_at: resolvedScope.valid_at,
        tx_at: resolvedScope.tx_at,
        branch: resolvedScope.branch,
        snapshot_id: null,
        scenario_id: null,
      }),
    );
  });

  it("withholds the previously verified quantity when a new cursor receives the old scope", async () => {
    const getSpy = mockRuntimeGetSuccess(payload);
    const postSpy = mockRuntimePostSuccess(
      batchPayload(
        profileGraph({
          status: "verified",
          trustMetadata: declaredTrustMetadata,
        }),
        selector.lineageId,
      ),
    );

    const { queryClient } = renderRunOverview();
    await waitFor(() =>
      expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
        "data-profile-binding-status",
        "verified",
      ),
    );

    const newScope = { ...temporalScope, branch: "selected-next" };
    act(() => {
      window.history.replaceState(
        null,
        "",
        requestUrl.replace("branch=main", "branch=selected-next"),
      );
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(await screen.findByRole("alert")).toBeVisible();
    expect(
      screen.queryByTestId("overview-decision-quantity"),
    ).not.toBeInTheDocument();
    expect(getSpy.mock.calls).toEqual([
      fabricDecisionDataCall,
      [
        "/api/v1/runs/{run_id}/fabric-decision-data",
        { params: { path: { run_id: runId }, query: newScope } },
      ],
    ]);
    expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
    expect(
      queryClient.getQueryData(
        queryKeys.runFabricDecisionData(runId, fromApiTemporalScope(newScope)),
      ),
    ).toBeUndefined();
  });

  it("retires active lineage when a same-cursor refresh returns a different scope", async () => {
    const getSpy = mockRuntimeGetSuccess(payload);
    const postSpy = mockRuntimePostSuccess(
      batchPayload(
        profileGraph({
          status: "verified",
          trustMetadata: declaredTrustMetadata,
        }),
        selector.lineageId,
      ),
    );
    const { queryClient } = renderRunOverview();
    await waitFor(() =>
      expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
        "data-profile-binding-status",
        "verified",
      ),
    );
    const fabricKey = queryKeys.runFabricDecisionData(
      runId,
      fromApiTemporalScope(temporalScope),
    );
    getSpy.mockResolvedValueOnce({
      data: {
        ...payload,
        temporal_scope: { ...temporalScope, branch: "other" },
      },
      error: undefined,
      response: new Response(null, { status: 200 }),
    } as never);
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: fabricKey });
    });

    expect(await screen.findByRole("alert")).toBeVisible();
    expect(
      screen.queryByTestId("overview-decision-quantity"),
    ).not.toBeInTheDocument();
    expect(queryClient.getQueryData(fabricKey)).toMatchObject({
      temporal_scope: temporalScope,
    });
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["quantity-lineage-batch"],
      });
    });
    expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
  });

  it("joins displayed Fabric quantity to its exact run/profile/time batch graph", async () => {
    const user = userEvent.setup();
    const getSpy = mockRuntimeGetSuccess(payload);
    const postSpy = mockRuntimePostSuccess(
      batchPayload(
        profileGraph({
          status: "verified",
          trustMetadata: declaredTrustMetadata,
        }),
        selector.lineageId,
      ),
    );

    const { queryClient } = renderRunOverview();
    await waitFor(() =>
      expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
        "data-profile-binding-status",
        "verified",
      ),
    );
    const row = screen.getByTestId("overview-decision-quantity");
    expect(row).toHaveAttribute(
      "data-selected-artifact-profile",
      selectedArtifactRef.manifest_profile_sha256,
    );
    expect(row).toHaveAttribute("data-source-run-id", runId);
    expect(row).toHaveAttribute("data-profile-origin", "reader_materialized");
    expect(row).toHaveAttribute(
      "data-profile-temporal-scope",
      JSON.stringify(temporalScope),
    );
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
    expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
    expect(
      queryClient.getQueryData(
        boundLineageQueryKey(selector, runId, temporalScope),
      ),
    ).toMatchObject({
      lineage: {
        id: selector.lineageId,
        selected_artifact_ref: selectedArtifactRef,
        artifact_ref_provenance: "reader_materialized",
        source_run_id: runId,
      },
      temporal_scope: temporalScope,
    });

    const quantity = within(row).getByTestId("quantity");
    expect(quantity).toHaveAttribute("data-lineage-status", "verified");
    expect(quantity).toHaveAttribute("data-profile-binding-status", "verified");
    await user.click(quantity);
    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("verified");
    expect(
      await screen.findByTestId("trust-verification-status"),
    ).toHaveTextContent("verified");
    expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);

    const foreign = batchPayload(
      profileGraph({
        status: "verified",
        selectedArtifactRef: siblingArtifactRef,
        trustMetadata: declaredTrustMetadata,
      }),
      selector.lineageId,
    );
    postSpy.mockResolvedValueOnce({
      data: foreign,
      error: undefined,
      response: new Response(JSON.stringify(foreign), {
        headers: { "Content-Type": "application/json" },
      }),
    } as never);
    const boundQueryKey = boundLineageQueryKey(selector, runId, temporalScope);
    await act(async () => {
      await queryClient.refetchQueries({
        queryKey: boundQueryKey,
        exact: true,
      });
    });
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
    expect(postSpy.mock.calls).toEqual([
      scopedLineageBatchCall,
      scopedLineageBatchCall,
    ]);
    expect(queryClient.getQueryState(boundQueryKey)).toMatchObject({
      status: "error",
      error: {
        message:
          "Lineage batch response contains an unrequested or unbound item",
      },
    });
    expect(
      queryClient.getQueryData(
        profileBindingAdmissionQueryKey(selector, runId, temporalScope),
      ),
    ).toMatchObject({ outcome: "rejected", generation: 2 });
    await waitFor(() =>
      expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
        "data-profile-binding-status",
        "not_established",
      ),
    );
    expect(
      screen.getByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("Profile binding not established");
    expect(
      screen.queryByTestId("trust-verification-status"),
    ).not.toBeInTheDocument();
  });

  it("does not cache a batch graph for a different lineage ID", async () => {
    const getSpy = mockRuntimeGetSuccess(payload);
    const postSpy = mockRuntimePostSuccess(
      batchPayload(
        profileGraph({ status: "verified", id: "lin_foreign" }),
        selector.lineageId,
      ),
    );

    const { queryClient } = renderRunOverview();

    await expectSelectedProfileRefusal(queryClient, postSpy);
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
  });

  it("does not cache trust for a same-ID graph carrying a sibling profile", async () => {
    const getSpy = mockRuntimeGetSuccess(payload);
    const siblingGraph = profileGraph({
      status: "verified",
      selectedArtifactRef: siblingArtifactRef,
    });
    const postSpy = mockRuntimePostSuccess(
      batchPayload(siblingGraph, selector.lineageId),
    );

    const { queryClient } = renderRunOverview();

    await expectSelectedProfileRefusal(queryClient, postSpy);
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
  });

  it("does not cache a profile-bound trust grade when the response omits its declaration", async () => {
    const getSpy = mockRuntimeGetSuccess(payload);
    const undeclaredGraph = lineageGraphFixture({
      lineageId: selector.lineageId,
      status: "verified",
      freshness: "current",
      selectedArtifactRef: null,
      profileBindingStatus: "not_established",
      artifactRefProvenance: null,
      sourceRunId: null,
      trustMetadata: null,
    });
    const postSpy = mockRuntimePostSuccess(
      batchPayload(undeclaredGraph, selector.lineageId),
    );

    const { queryClient } = renderRunOverview();

    await expectSelectedProfileRefusal(queryClient, postSpy);
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
  });

  it("keeps trust absent when the exact profile response has no verification metadata", async () => {
    const user = userEvent.setup();
    const getSpy = mockRuntimeGetSuccess(payload);
    const postSpy = mockRuntimePostSuccess(
      batchPayload(profileGraph({ status: "verified" }), selector.lineageId),
    );

    renderRunOverview();
    await waitFor(() =>
      expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
        "data-profile-binding-status",
        "verified",
      ),
    );
    const row = screen.getByTestId("overview-decision-quantity");
    const quantity = within(row).getByTestId("quantity");
    expect(quantity).toHaveAttribute("data-lineage-status", "verified");
    expect(quantity).toHaveAttribute("data-profile-binding-status", "verified");
    await user.click(quantity);

    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("verified");
    expect(
      screen.queryByTestId("trust-verification-status"),
    ).not.toBeInTheDocument();
    expect(getSpy.mock.calls).toEqual([fabricDecisionDataCall]);
    expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
  });

  it("uses all temporal dimensions in the Fabric decision data cache key", () => {
    const temporal = {
      validAt: temporalScope.valid_at,
      txAt: temporalScope.tx_at,
      branch: temporalScope.branch,
      snapshotId: temporalScope.snapshot_id,
      scenarioId: temporalScope.scenario_id,
    };
    const siblingTemporal = { ...temporal, branch: "other-branch" };

    expect(runFabricDecisionDataQueryOptions(runId, temporal).queryKey).toEqual(
      queryKeys.runFabricDecisionData(runId, temporal),
    );
    expect(
      runFabricDecisionDataQueryOptions(runId, temporal).queryKey,
    ).not.toEqual(
      runFabricDecisionDataQueryOptions(runId, siblingTemporal).queryKey,
    );
  });
});

function renderRunOverview(url = requestUrl) {
  window.history.replaceState(null, "", url);
  return renderWithProviders(
    <TemporalCursorProvider>
      <WorkspaceBoundary workspaceKey="runsDecisions">
        <RunOverviewProfileLineage runId={runId} />
      </WorkspaceBoundary>
    </TemporalCursorProvider>,
    { initialEntries: [url] },
  );
}

async function expectSelectedProfileRefusal(
  queryClient: QueryClient,
  postSpy: ReturnType<typeof mockRuntimePostSuccess>,
) {
  const batchQueryKey = [
    "quantity-lineage-batch",
    [profileBindingIdentityKey(selector, runId, temporalScope)],
  ] as const;
  const admissionKey = profileBindingAdmissionQueryKey(
    selector,
    runId,
    temporalScope,
  );
  const boundQueryKey = boundLineageQueryKey(selector, runId, temporalScope);
  await waitFor(() => {
    expect(queryClient.getQueryState(batchQueryKey)?.status).toBe("error");
  });
  expect(queryClient.getQueryState(batchQueryKey)?.error).toMatchObject({
    message: "Lineage batch response contains an unrequested or unbound item",
  });
  expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
  expect(queryClient.getQueryData(admissionKey)).toMatchObject({
    outcome: "rejected",
    generation: 1,
  });
  expect(queryClient.getQueryData(boundQueryKey)).toBeUndefined();

  await waitFor(() =>
    expect(screen.getByTestId("overview-decision-quantity")).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    ),
  );
  const row = screen.getByTestId("overview-decision-quantity");
  const quantity = within(row).getByTestId("quantity");
  expect(quantity).toHaveAttribute("data-lineage-status", "verified");
  expect(quantity).toHaveAttribute(
    "data-profile-binding-status",
    "not_established",
  );
  const user = userEvent.setup();
  await user.click(quantity);
  expect(
    await screen.findByTestId("popover-profile-binding-status"),
  ).toHaveTextContent("Profile binding not established");
  expect(
    screen.queryByTestId("trust-verification-status"),
  ).not.toBeInTheDocument();
  expect(postSpy.mock.calls).toEqual([scopedLineageBatchCall]);
  expect(queryClient.getQueryData(admissionKey)).toMatchObject({
    outcome: "rejected",
    generation: 1,
  });
  expect(queryClient.getQueryData(boundQueryKey)).toBeUndefined();
}

function profileGraph(options: {
  status: LineageGraphView["status"];
  id?: string;
  selectedArtifactRef?: SelectedArtifactRef;
  trustMetadata?: LineageGraphView["trust_metadata"];
}): LineageGraphView {
  return profileBoundLineageGraphFixture({
    lineageId: options.id ?? selector.lineageId,
    status: options.status,
    freshness: "current",
    selectedArtifactRef: options.selectedArtifactRef ?? selectedArtifactRef,
    artifactRefProvenance: "reader_materialized",
    sourceRunId: runId,
    ...(options.trustMetadata === undefined
      ? {}
      : { trustMetadata: options.trustMetadata }),
  });
}

function batchPayload(graph: LineageGraphView, requestedLineageId: string) {
  return lineageBatchFixture({
    meta,
    responseTemporalScope: temporalScope,
    lineages: [graph],
    requestedLineageIds: [requestedLineageId],
  });
}
