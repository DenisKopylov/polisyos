import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { runtimeApiClient } from "@/api/client";
import {
  type IndexStatsResponse,
  useDataIndexStats,
} from "@/api/hooks/useDataIndexStats";
import {
  useApprovePromotionCandidate,
  useRejectPromotionCandidate,
} from "@/api/hooks/usePromotionDecision";
import { queryKeys } from "@/api/queryKeys";
import { createQueryHookHarness } from "@/test/queryHook";
import {
  mockRuntimeGetSuccess,
  mockRuntimePostFailure,
  mockRuntimePostSuccess,
} from "@/test/runtimeApi";

function createMeta(): IndexStatsResponse["meta"] {
  return {
    generated_at: "2026-03-10T10:00:00Z",
    request_id: "req-promotion",
    source_kinds: ["core_run"],
  };
}

function createPromotionCandidates() {
  return {
    meta: createMeta(),
    candidates: [
      {
        connector_id: "bigquery",
        dataset_id: "macro",
        metric_id: "inflation",
        promotion_id: "promotion-1",
        status: "pending",
      },
    ],
  };
}

function createIndexStats(
  docsAdded: number,
  lastUpdated: string | null,
): IndexStatsResponse {
  return {
    meta: createMeta(),
    stats: {
      docs_added_last_run: docsAdded,
      index_docs_total: docsAdded,
      index_size_bytes: docsAdded * 64,
      indexed_sources: docsAdded > 0 ? 1 : 0,
      last_updated: lastUpdated,
    },
  };
}

describe("promotion decision hooks", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("optimistically approves a promotion and reads index stats after success", async () => {
    const { queryClient, wrapper } = createQueryHookHarness();
    queryClient.setQueryData(
      queryKeys.dataPromotionCandidates(),
      createPromotionCandidates(),
    );
    const indexKey = queryKeys.dataIndexStats();
    queryClient.setQueryData(indexKey, createIndexStats(0, null));
    const observedStats = createIndexStats(0, "2026-03-10T10:00:00Z");
    const getSpy = mockRuntimeGetSuccess(observedStats);
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const postSpy = mockRuntimePostSuccess({
      meta: createMeta(),
      message: "Promotion candidate approved and source bindings updated.",
      promotion_id: "promotion-1",
      status: "approved",
    });

    const view = renderHook(
      () => {
        useDataIndexStats();
        return useApprovePromotionCandidate();
      },
      { wrapper },
    );
    await act(async () => {
      await view.result.current.mutateAsync({
        promotionId: "promotion-1",
        reason: "Reusable signal",
      });
    });

    expect(postSpy).toHaveBeenCalledWith(
      "/api/v1/control/data/promotion/{promotion_id}/approve",
      {
        body: {
          reason: "Reusable signal",
        },
        params: {
          path: {
            promotion_id: "promotion-1",
          },
        },
      },
    );
    expect(
      queryClient.getQueryData(queryKeys.dataPromotionCandidates()),
    ).toMatchObject({
      candidates: [{ promotion_id: "promotion-1", status: "approved" }],
    });
    await waitFor(() =>
      expect(queryClient.getQueryData(indexKey)).toEqual(observedStats),
    );
    expect(getSpy).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/control/data/index/stats",
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: queryKeys.dataPromotionCandidates(),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: queryKeys.dataIndexStats(),
    });
  });

  it("updates and invalidates run evidence context when the decision is tied to a run", async () => {
    const { queryClient, wrapper } = createQueryHookHarness();
    queryClient.setQueryData(queryKeys.runEvidenceContext("run-1"), {
      context: {
        promotion_candidates: [
          {
            connector_id: "bigquery",
            dataset_id: "macro",
            metric_id: "inflation",
            promotion_id: "promotion-1",
            status: "pending",
          },
        ],
        run_id: "run-1",
        source_kind: "core_run",
      },
      meta: createMeta(),
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    mockRuntimePostSuccess({
      meta: createMeta(),
      message: "Promotion candidate approved and source bindings updated.",
      promotion_id: "promotion-1",
      status: "approved",
    });

    const view = renderHook(() => useApprovePromotionCandidate(), { wrapper });
    await act(async () => {
      await view.result.current.mutateAsync({
        promotionId: "promotion-1",
        runId: "run-1",
      });
    });

    expect(
      queryClient.getQueryData(queryKeys.runEvidenceContext("run-1")),
    ).toMatchObject({
      context: {
        promotion_candidates: [
          { promotion_id: "promotion-1", status: "approved" },
        ],
      },
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: queryKeys.runEvidenceContext("run-1"),
    });
  });

  it.each([
    {
      action: "approve",
      pendingStatus: "approved",
      useDecision: useApprovePromotionCandidate,
    },
    {
      action: "reject",
      pendingStatus: "rejected",
      useDecision: useRejectPromotionCandidate,
    },
  ])(
    "keeps concurrent index reads when the $action request fails",
    async ({ action, pendingStatus, useDecision }) => {
      const { queryClient, wrapper } = createQueryHookHarness();
      const candidatesKey = queryKeys.dataPromotionCandidates();
      const evidenceKey = queryKeys.runEvidenceContext("run-1");
      const indexKey = queryKeys.dataIndexStats();
      const initialCandidates = createPromotionCandidates();
      const initialEvidence = {
        meta: createMeta(),
        context: {
          promotion_candidates: initialCandidates.candidates,
          run_id: "run-1",
          source_kind: "core_run",
        },
      };
      const initialStats = createIndexStats(0, null);
      const observedStats = createIndexStats(2, "2026-03-10T10:00:00Z");
      queryClient.setQueryData(candidatesKey, initialCandidates);
      queryClient.setQueryData(evidenceKey, initialEvidence);
      queryClient.setQueryData(indexKey, initialStats);
      const cancelSpy = vi.spyOn(queryClient, "cancelQueries");
      const getSpy = mockRuntimeGetSuccess(observedStats);
      let finishDecision!: () => void;
      const pendingDecision = new Promise<void>((resolve) => {
        finishDecision = resolve;
      });
      const postSpy = vi
        .spyOn(runtimeApiClient, "POST")
        .mockImplementation(async () => {
          await pendingDecision;
          return {
            data: undefined,
            error: {
              code: "promotion_failed",
              detail: "Decision failed",
              status: 500,
            },
            response: new Response(null, { status: 500 }),
          } as never;
        });

      const view = renderHook(
        () => ({ decision: useDecision(), index: useDataIndexStats() }),
        { wrapper },
      );
      act(() => {
        view.result.current.decision.mutate({
          promotionId: "promotion-1",
          runId: "run-1",
        });
      });
      try {
        await waitFor(() =>
          expect(postSpy).toHaveBeenCalledExactlyOnceWith(
            `/api/v1/control/data/promotion/{promotion_id}/${action}`,
            {
              body: { reason: null },
              params: { path: { promotion_id: "promotion-1" } },
            },
          ),
        );
        expect(queryClient.getQueryData(candidatesKey)).toMatchObject({
          candidates: [{ promotion_id: "promotion-1", status: pendingStatus }],
        });
        expect(queryClient.getQueryData(evidenceKey)).toMatchObject({
          context: {
            promotion_candidates: [
              { promotion_id: "promotion-1", status: pendingStatus },
            ],
          },
        });
        expect.soft(queryClient.getQueryData(indexKey)).toEqual(initialStats);
        expect.soft(cancelSpy).not.toHaveBeenCalledWith({ queryKey: indexKey });

        await act(async () => {
          await view.result.current.index.refetch();
        });
        expect(getSpy).toHaveBeenCalledExactlyOnceWith(
          "/api/v1/control/data/index/stats",
        );
        expect(queryClient.getQueryData(indexKey)).toEqual(observedStats);
      } finally {
        finishDecision();
      }

      await waitFor(() =>
        expect(view.result.current.decision.error).toMatchObject({
          code: "promotion_failed",
        }),
      );
      expect(queryClient.getQueryData(candidatesKey)).toEqual(
        initialCandidates,
      );
      expect(queryClient.getQueryData(evidenceKey)).toEqual(initialEvidence);
      expect(queryClient.getQueryData(indexKey)).toEqual(observedStats);
    },
  );

  it("optimistically rejects a promotion and restores candidates on error", async () => {
    const { queryClient, wrapper } = createQueryHookHarness();
    const initialCandidates = createPromotionCandidates();
    queryClient.setQueryData(
      queryKeys.dataPromotionCandidates(),
      initialCandidates,
    );
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const postSpy = mockRuntimePostSuccess({
      meta: createMeta(),
      message: "Promotion candidate rejected and left in staging.",
      promotion_id: "promotion-1",
      status: "rejected",
    });

    const view = renderHook(() => useRejectPromotionCandidate(), { wrapper });
    await act(async () => {
      await view.result.current.mutateAsync({
        promotionId: "promotion-1",
        reason: "Insufficient confidence",
      });
    });

    expect(postSpy).toHaveBeenCalledWith(
      "/api/v1/control/data/promotion/{promotion_id}/reject",
      {
        body: {
          reason: "Insufficient confidence",
        },
        params: {
          path: {
            promotion_id: "promotion-1",
          },
        },
      },
    );
    expect(
      queryClient.getQueryData(queryKeys.dataPromotionCandidates()),
    ).toMatchObject({
      candidates: [{ promotion_id: "promotion-1", status: "rejected" }],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: queryKeys.dataPromotionCandidates(),
    });

    vi.restoreAllMocks();

    mockRuntimePostFailure(500, {
      code: "promotion_failed",
      detail: "Reject failed",
      status: 500,
    });
    queryClient.setQueryData(
      queryKeys.dataPromotionCandidates(),
      initialCandidates,
    );
    {
      const view = renderHook(() => useRejectPromotionCandidate(), {
        wrapper,
      });

      await act(async () => {
        await expect(
          view.result.current.mutateAsync({
            promotionId: "promotion-1",
          }),
        ).rejects.toMatchObject({
          code: "promotion_failed",
        });
      });
    }

    expect(
      queryClient.getQueryData(queryKeys.dataPromotionCandidates()),
    ).toEqual(initialCandidates);
  });
});
