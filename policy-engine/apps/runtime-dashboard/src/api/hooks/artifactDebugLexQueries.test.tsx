import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { useArtifactLineage } from "@/api/hooks/useArtifactLineage";
import { useArtifactManifest } from "@/api/hooks/useArtifactManifest";
import {
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import { useArtifactSchema } from "@/api/hooks/useArtifactSchema";
import { useCacheStatus } from "@/api/hooks/useCacheStatus";
import {
  governanceDebugQueryOptions,
  useGovernanceDebug,
} from "@/api/hooks/useGovernanceDebug";
import { useLexGraphStats } from "@/api/hooks/useLexGraphStats";
import { useLexPipelineStatus } from "@/api/hooks/useLexPipelineStatus";
import { useNodeDebug } from "@/api/hooks/useNodeDebug";
import { useRunLineage } from "@/api/hooks/useRunLineage";
import { useRunTimeline } from "@/api/hooks/useRunTimeline";
import { queryKeys } from "@/api/queryKeys";
import {
  createQueryHookHarness,
  createQueryHookWrapper,
} from "@/test/queryHook";
import { createAppRenderHarness } from "@/test/render";
import { mockRuntimeGetSuccess } from "@/test/runtimeApi";

const runId = "R_core_api_001";
const artifactId = "artifact-001";
const nodeAlias = "plan_builder";
const pipelineId = "pipeline-001";
const meta = {
  generated_at: "2026-03-09T10:00:00Z",
  request_id: "req-2",
  source_kinds: ["core_run"],
};

const artifactManifestPayload = {
  artifact: {
    artifact_id: artifactId,
    byte_size: 128,
    created_at: "2026-03-09T10:00:00Z",
    integrity_sha256: "abc123",
    kind: "json",
    media_type: "application/json",
  },
  meta,
};

const artifactContentPayload = {
  artifact: {
    artifact_id: artifactId,
    kind: "json",
    max_bytes: 512,
    media_type: "application/json",
    mode: "json",
    preview: {
      verdict: "ok",
    },
    size_bytes: 256,
    truncated: false,
  },
  meta,
};

const artifactSchemaPayload = {
  meta,
  schema: {
    artifact_id: artifactId,
    kind: "json",
    media_type: "application/json",
  },
};

const lineagePayload = {
  lineage: {
    is_complete: true,
    root_artifact_refs: [
      {
        artifact_id: artifactId,
        kind: "json",
        media_type: "application/json",
        manifest_profile_sha256: null,
      },
    ],
    total_edges: 0,
    total_nodes: 0,
    total_size_bytes: 0,
  },
  meta,
};

const runLineagePayload = {
  lineage: lineagePayload.lineage,
  meta,
  run_id: runId,
};

const runTimelinePayload = {
  meta,
  timeline: {
    run_id: runId,
    source_kind: "core_run",
    summary: {
      run_id: runId,
      total_events: 0,
    },
  },
};

const governanceDebugPayload = {
  debug: {
    run_id: runId,
    source_kind: "core_run",
  },
  meta,
};

const nodeDebugPayload = {
  debug: {
    alias: nodeAlias,
    record: {
      alias: nodeAlias,
      duration_ms: 0,
      status: "ok",
    },
    run_id: runId,
    source_kind: "core_run",
  },
  meta,
};

const lexGraphStatsPayload = {
  nodes_total: 42,
  output_dir: "data/lex",
};

const lexPipelineStatusPayload = {
  pipeline_id: pipelineId,
  state: "running",
};

function useArtifactManifestHook() {
  return useArtifactManifest(artifactId);
}

function useArtifactContentHook() {
  return useArtifactContent(artifactId, { maxBytes: 512 });
}

function useArtifactSchemaHook() {
  return useArtifactSchema(artifactId);
}

function useArtifactLineageHook() {
  return useArtifactLineage(artifactId);
}

function useCacheStatusHook() {
  return useCacheStatus();
}

function useRunTimelineHook() {
  return useRunTimeline(runId);
}

function useRunLineageHook() {
  return useRunLineage(runId);
}

function useGovernanceDebugHook() {
  return useGovernanceDebug(runId);
}

function useNodeDebugHook() {
  return useNodeDebug(runId, nodeAlias);
}

function useLexGraphStatsHook() {
  return useLexGraphStats("data/lex");
}

function useLexPipelineStatusHook() {
  return useLexPipelineStatus(pipelineId);
}

describe("artifact, debug, and lex query hooks", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("keeps artifact reads disabled without a verified auth scope", () => {
    const getSpy = mockRuntimeGetSuccess(artifactManifestPayload);
    const harness = createQueryHookHarness();
    const { result, unmount } = renderHook(() => useArtifactManifestHook(), {
      wrapper: harness.wrapper,
    });

    expect(result.current.isPending).toBe(true);
    expect(result.current.fetchStatus).toBe("idle");
    expect(getSpy).not.toHaveBeenCalled();
    unmount();
  });

  it("loads artifact and cache resources through typed query keys", async () => {
    const scenarios = [
      {
        endpoint: "/api/v1/artifacts/{artifact_id}",
        hook: useArtifactManifestHook,
        payload: artifactManifestPayload,
        queryKey: queryKeys.artifactManifest(artifactId),
      },
      {
        endpoint: "/api/v1/artifacts/{artifact_id}/content",
        hook: useArtifactContentHook,
        payload: artifactContentPayload,
        expectedData: {
          ...artifactContentPayload,
          artifact: {
            ...artifactContentPayload.artifact,
            canon_read_status: "not_evaluated",
          },
        },
        queryKey: queryKeys.artifactContent(artifactId, 512),
      },
      {
        endpoint: "/api/v1/artifacts/{artifact_id}/schema",
        hook: useArtifactSchemaHook,
        payload: artifactSchemaPayload,
        expectedData: {
          ...artifactSchemaPayload,
          schema: {
            ...artifactSchemaPayload.schema,
            canon_read_status: "not_evaluated",
            top_level_keys: [],
          },
        },
        queryKey: queryKeys.artifactSchema(artifactId),
      },
      {
        endpoint: "/api/v1/control/data/cache",
        hook: useCacheStatusHook,
        payload: {
          cache_entries: 3,
          hit_rate: 0.8,
        },
        queryKey: queryKeys.cacheStatus(),
      },
    ] as const;

    for (const scenario of scenarios) {
      const getSpy = mockRuntimeGetSuccess(scenario.payload);
      const { result, unmount } = renderHook(() => scenario.hook(), {
        wrapper: createAppRenderHarness().baseWrapper,
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(getSpy.mock.calls[0]?.[0]).toBe(scenario.endpoint);
      expect(result.current.data).toEqual(
        "expectedData" in scenario ? scenario.expectedData : scenario.payload,
      );
      expect(scenario.queryKey).toBeTruthy();
      unmount();
      vi.restoreAllMocks();
    }
  });

  it("sends the selected profile through manifest/content requests and cache identity", async () => {
    const profile = `sha256:${"a".repeat(64)}`;
    const siblingProfile = `sha256:${"b".repeat(64)}`;
    expect(queryKeys.artifactManifest(artifactId, profile)).not.toEqual(
      queryKeys.artifactManifest(artifactId, siblingProfile),
    );
    expect(queryKeys.artifactContent(artifactId, 512, profile)).not.toEqual(
      queryKeys.artifactContent(artifactId, 512, siblingProfile),
    );

    const manifestSpy = mockRuntimeGetSuccess({
      ...artifactManifestPayload,
      artifact: {
        ...artifactManifestPayload.artifact,
        manifest_profile_sha256: profile,
      },
    });
    const manifest = renderHook(
      () => useArtifactManifest(artifactId, { manifestProfileSha256: profile }),
      { wrapper: createAppRenderHarness().baseWrapper },
    );
    await waitFor(() => expect(manifest.result.current.isSuccess).toBe(true));
    expect(manifestSpy).toHaveBeenCalledWith(
      "/api/v1/artifacts/{artifact_id}",
      {
        params: {
          query: { manifest_profile_sha256: profile },
          path: { artifact_id: artifactId },
        },
      },
    );
    manifest.unmount();
    vi.restoreAllMocks();

    const contentSpy = mockRuntimeGetSuccess({
      ...artifactContentPayload,
      artifact: {
        ...artifactContentPayload.artifact,
        manifest_profile_sha256: profile,
      },
    });
    const content = renderHook(
      () =>
        useArtifactContent(artifactId, {
          maxBytes: 512,
          manifestProfileSha256: profile,
        }),
      { wrapper: createAppRenderHarness().baseWrapper },
    );
    await waitFor(() => expect(content.result.current.isSuccess).toBe(true));
    expect(contentSpy).toHaveBeenCalledWith(
      "/api/v1/artifacts/{artifact_id}/content",
      expect.objectContaining({
        params: {
          query: {
            max_bytes: 512,
            manifest_profile_sha256: profile,
          },
          path: { artifact_id: artifactId },
        },
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("keys and validates artifact reads by the full typed ref", async () => {
    const ref = {
      artifact_id: artifactId,
      kind: "json",
      media_type: "application/json",
      manifest_profile_sha256: null,
    };
    const wrongKind = { ...ref, kind: "other.json" };
    const wrongMedia = { ...ref, media_type: "text/plain" };
    expect(queryKeys.artifactManifest(ref)).not.toEqual(
      queryKeys.artifactManifest(wrongKind),
    );
    expect(queryKeys.artifactContent(ref, 512)).not.toEqual(
      queryKeys.artifactContent(wrongMedia, 512),
    );

    for (const wrongRef of [wrongKind, wrongMedia]) {
      const payload = {
        ...artifactContentPayload,
        artifact: {
          ...artifactContentPayload.artifact,
          kind: wrongRef.kind,
          media_type: wrongRef.media_type,
        },
      };
      mockRuntimeGetSuccess(payload);
      const result = renderHook(
        () => useArtifactContent(ref, { maxBytes: 512 }),
        { wrapper: createAppRenderHarness().baseWrapper },
      );
      await waitFor(() => expect(result.result.current.isError).toBe(true));
      expect(result.result.current.error?.message).toContain(
        "does not match the selected ref",
      );
      result.unmount();
      vi.restoreAllMocks();
    }
  });

  it("keeps same-byte artifact content cache entries separate by selected profile", async () => {
    const profileA = `sha256:${"a".repeat(64)}`;
    const profileB = `sha256:${"b".repeat(64)}`;
    const refA = {
      artifact_id: artifactId,
      kind: "json",
      media_type: "application/json",
      manifest_profile_sha256: profileA,
    };
    const refB = { ...refA, manifest_profile_sha256: profileB };
    const contentForProfile = (profile: string, verdict: string) => ({
      ...artifactContentPayload,
      artifact: {
        ...artifactContentPayload.artifact,
        manifest_profile_sha256: profile,
        preview: { verdict },
      },
    });
    const responseA = contentForProfile(profileA, "profile-a");
    const responseB = contentForProfile(profileB, "profile-b");
    const getSpy = mockRuntimeGetSuccess(responseA);
    getSpy
      .mockResolvedValueOnce({
        data: responseA,
        error: undefined,
        response: new Response("{}", { status: 200 }),
      } as never)
      .mockResolvedValueOnce({
        data: responseB,
        error: undefined,
        response: new Response("{}", { status: 200 }),
      } as never);
    const harness = createAppRenderHarness();
    const { result } = renderHook(
      () => ({
        owner: useArtifactReadScope(),
        profileA: useArtifactContent(refA, { maxBytes: 512 }),
        profileB: useArtifactContent(refB, { maxBytes: 512 }),
      }),
      { wrapper: harness.baseWrapper },
    );

    await waitFor(() => {
      expect(result.current.profileA.isSuccess).toBe(true);
      expect(result.current.profileB.isSuccess).toBe(true);
    });
    const owner = result.current.owner;
    expect(owner).not.toBeNull();
    for (const ref of [refA, refB]) {
      const prefix = queryKeys.artifactContent(ref, 512);
      expect(
        harness.queryClient.getQueryData(scopedArtifactReadKey(prefix, null)),
      ).toBeUndefined();
      expect(harness.queryClient.getQueryData(prefix)).toBeUndefined();
    }
    const profileAEntries = harness.queryClient.getQueryCache().findAll({
      queryKey: scopedArtifactReadKey(
        queryKeys.artifactContent(refA, 512),
        owner,
      ),
      exact: true,
    });
    const profileBEntries = harness.queryClient.getQueryCache().findAll({
      queryKey: scopedArtifactReadKey(
        queryKeys.artifactContent(refB, 512),
        owner,
      ),
      exact: true,
    });
    expect(profileAEntries).toHaveLength(1);
    expect(profileAEntries[0]?.state.data).toMatchObject({
      artifact: {
        manifest_profile_sha256: profileA,
        preview: { verdict: "profile-a" },
      },
    });
    expect(profileBEntries).toHaveLength(1);
    expect(profileBEntries[0]?.state.data).toMatchObject({
      artifact: {
        manifest_profile_sha256: profileB,
        preview: { verdict: "profile-b" },
      },
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(getSpy).toHaveBeenNthCalledWith(
      1,
      "/api/v1/artifacts/{artifact_id}/content",
      expect.objectContaining({
        params: expect.objectContaining({
          path: { artifact_id: artifactId },
          query: expect.objectContaining({
            max_bytes: 512,
            manifest_profile_sha256: profileA,
          }),
        }),
      }),
    );
    expect(getSpy).toHaveBeenNthCalledWith(
      2,
      "/api/v1/artifacts/{artifact_id}/content",
      expect.objectContaining({
        params: expect.objectContaining({
          path: { artifact_id: artifactId },
          query: expect.objectContaining({
            max_bytes: 512,
            manifest_profile_sha256: profileB,
          }),
        }),
      }),
    );
  });

  it("does not treat a missing profile declaration as the selected profile", async () => {
    const profile = `sha256:${"c".repeat(64)}`;
    const ref = {
      artifact_id: artifactId,
      kind: "json",
      media_type: "application/json",
      manifest_profile_sha256: profile,
    };
    mockRuntimeGetSuccess(artifactContentPayload);
    const { result } = renderHook(
      () => useArtifactContent(ref, { maxBytes: 512 }),
      { wrapper: createAppRenderHarness().baseWrapper },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toContain(
      "does not match the selected ref",
    );
  });

  it("normalizes lineage, timeline, governance, and node debug payloads", async () => {
    const scenarios = [
      {
        endpoint: "/api/v1/artifacts/{artifact_id}/lineage",
        hook: useArtifactLineageHook,
        payload: lineagePayload,
        assertData: (data: {
          lineage: {
            corrupted_artifact_ids: unknown[];
            edges: unknown[];
            missing_artifact_ids: unknown[];
            nodes: unknown[];
            root_artifact_ids: unknown[];
          };
        }) => {
          expect(data.lineage.nodes).toEqual([]);
          expect(data.lineage.edges).toEqual([]);
          expect(data.lineage.root_artifact_ids).toEqual([]);
          expect(data.lineage.missing_artifact_ids).toEqual([]);
          expect(data.lineage.corrupted_artifact_ids).toEqual([]);
        },
      },
      {
        endpoint: "/api/v1/runs/{run_id}/timeline",
        hook: useRunTimelineHook,
        payload: runTimelinePayload,
        assertData: (data: {
          timeline: { events: unknown[]; notes: unknown[] };
        }) => {
          expect(data.timeline.events).toEqual([]);
          expect(data.timeline.notes).toEqual([]);
        },
      },
      {
        endpoint: "/api/v1/runs/{run_id}/lineage",
        hook: useRunLineageHook,
        payload: runLineagePayload,
        assertData: (data: {
          lineage: {
            corrupted_artifact_ids: unknown[];
            edges: unknown[];
            missing_artifact_ids: unknown[];
            nodes: unknown[];
            root_artifact_ids: unknown[];
          };
        }) => {
          expect(data.lineage.nodes).toEqual([]);
          expect(data.lineage.edges).toEqual([]);
          expect(data.lineage.root_artifact_ids).toEqual([]);
          expect(data.lineage.missing_artifact_ids).toEqual([]);
          expect(data.lineage.corrupted_artifact_ids).toEqual([]);
        },
      },
      {
        endpoint: "/api/v1/debug/runs/{run_id}/governance",
        hook: useGovernanceDebugHook,
        payload: governanceDebugPayload,
        assertData: (data: {
          debug: {
            fallback_from_decision_packet: boolean;
            issues: unknown[];
            notes: unknown[];
          };
        }) => {
          expect(data.debug.issues).toEqual([]);
          expect(data.debug.notes).toEqual([]);
          expect(data.debug.fallback_from_decision_packet).toBe(false);
        },
      },
      {
        endpoint: "/api/v1/debug/runs/{run_id}/nodes/{alias}",
        hook: useNodeDebugHook,
        payload: nodeDebugPayload,
        assertData: (data: {
          debug: {
            cache_bypasses: number;
            cache_hits: number;
            cache_stores: number;
            notes: unknown[];
            timeline_events: unknown[];
          };
        }) => {
          expect(data.debug.timeline_events).toEqual([]);
          expect(data.debug.notes).toEqual([]);
          expect(data.debug.cache_hits).toBe(0);
          expect(data.debug.cache_stores).toBe(0);
          expect(data.debug.cache_bypasses).toBe(0);
        },
      },
    ] as const;

    for (const scenario of scenarios) {
      const getSpy = mockRuntimeGetSuccess(scenario.payload);
      const { result, unmount } = renderHook(() => scenario.hook(), {
        wrapper: createAppRenderHarness().baseWrapper,
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(getSpy.mock.calls[0]?.[0]).toBe(scenario.endpoint);
      scenario.assertData(result.current.data as never);

      unmount();
      vi.restoreAllMocks();
    }
  });

  it("does not cache a run-lineage response for a different run", async () => {
    const harness = createQueryHookHarness();
    mockRuntimeGetSuccess({
      ...runLineagePayload,
      run_id: "R_core_api_foreign",
    });
    const { result } = renderHook(() => useRunLineage(runId), {
      wrapper: harness.wrapper,
    });

    await waitFor(() => {
      expect(result.current.isError).toBe(true);
    });

    expect(result.current.error?.message).toContain(
      "does not match the requested run ID",
    );
    expect(
      harness.queryClient.getQueryData(queryKeys.runLineage(runId, null)),
    ).toBeUndefined();
  });

  it("loads lex graph and pipeline status with the expected polling keys", async () => {
    const graphSpy = mockRuntimeGetSuccess(lexGraphStatsPayload);
    const view = renderHook(() => useLexGraphStatsHook(), {
      wrapper: createQueryHookWrapper(),
    });

    await waitFor(() => {
      expect(view.result.current.data).toEqual(lexGraphStatsPayload);
    });

    expect(graphSpy).toHaveBeenCalledWith("/api/v1/control/lex/graph/stats", {
      params: {
        query: {
          output_dir: "data/lex",
        },
      },
    });

    vi.restoreAllMocks();

    {
      const pipelineSpy = mockRuntimeGetSuccess(lexPipelineStatusPayload);
      const view = renderHook(() => useLexPipelineStatusHook(), {
        wrapper: createQueryHookWrapper(),
      });

      await waitFor(() => {
        expect(view.result.current.data).toEqual(lexPipelineStatusPayload);
      });

      expect(pipelineSpy).toHaveBeenCalledWith(
        "/api/v1/control/lex/status/{pipeline_id}",
        {
          params: {
            path: {
              pipeline_id: pipelineId,
            },
          },
        },
      );
    }
    expect(queryKeys.lexGraphStats("data/lex")).toEqual([
      "lex",
      "graph",
      "stats",
      "data/lex",
    ]);
    expect(queryKeys.lexPipelineStatus(pipelineId)).toEqual([
      "lex",
      "pipeline",
      pipelineId,
    ]);
    expect(governanceDebugQueryOptions(runId).queryKey).toEqual(
      queryKeys.runGovernanceDebug(runId),
    );
  });
});
