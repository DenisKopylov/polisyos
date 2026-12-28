import { renderHook, waitFor } from "@testing-library/react";

import { queryKeys } from "@/api/queryKeys";
import { runtimeApiClient } from "@/api/client";
import { createQueryHookHarness } from "@/test/queryHook";

import { useCompareCandidates, useCompareRuns } from "./useCompareRuns";
import { policyDiffFixture } from "@/features/runs/compare/fixtures";

const runId = "run-current";

function payload({
  candidateId,
  cursor,
  nextCursor,
}: {
  candidateId: string;
  cursor: string | null;
  nextCursor: string | null;
}) {
  return {
    meta: {
      generated_at: "2026-12-28T00:00:00Z",
      request_id: `request-${candidateId}`,
      source_kinds: ["core_run"],
    },
    run_id: runId,
    ranking_scope: "page",
    candidates: [
      {
        run_id: candidateId,
        relation: "recommended",
        comparability: { status: "compatible" },
      },
    ],
    page: {
      limit: 100,
      cursor,
      next_cursor: nextCursor,
      count: 1,
      total: 2,
    },
  };
}

function apiResponse(data: unknown) {
  return {
    data,
    error: undefined,
    response: new Response(JSON.stringify(data), { status: 200 }),
  } as never;
}

describe("useCompareCandidates", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("binds the requested cursor in the query key and fetches one page at a time", async () => {
    const firstPage = payload({
      candidateId: "run-first",
      cursor: null,
      nextCursor: "opaque-page-two",
    });
    const secondPage = payload({
      candidateId: "run-second",
      cursor: "opaque-page-two",
      nextCursor: null,
    });
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(apiResponse(firstPage))
      .mockResolvedValueOnce(apiResponse(secondPage));
    const { wrapper } = createQueryHookHarness();
    const view = renderHook(
      ({ cursor }: { cursor: string | null }) =>
        useCompareCandidates(runId, {
          cursor,
          authorizationScopeKey: "verified-user-a",
        }),
      { wrapper, initialProps: { cursor: null as string | null } },
    );

    await waitFor(() =>
      expect(view.result.current.data?.candidates[0]?.run_id).toBe("run-first"),
    );
    expect(getSpy).toHaveBeenNthCalledWith(
      1,
      "/api/v1/runs/{run_id}/compare-candidates",
      {
        params: {
          path: { run_id: runId },
          query: { limit: 100 },
        },
        cache: "no-store",
      },
    );

    view.rerender({ cursor: "opaque-page-two" });
    await waitFor(() =>
      expect(view.result.current.data?.candidates[0]?.run_id).toBe(
        "run-second",
      ),
    );
    expect(view.result.current.data?.candidates).toHaveLength(1);
    expect(getSpy).toHaveBeenNthCalledWith(
      2,
      "/api/v1/runs/{run_id}/compare-candidates",
      {
        params: {
          path: { run_id: runId },
          query: { limit: 100, cursor: "opaque-page-two" },
        },
        cache: "no-store",
      },
    );
  });

  it("uses no-store for run comparison requests", async () => {
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(apiResponse(policyDiffFixture));
    const { wrapper } = createQueryHookHarness();
    const view = renderHook(() => useCompareRuns("run-a", "run-b"), {
      wrapper,
    });

    await waitFor(() =>
      expect(view.result.current.data?.status).toBe("computed"),
    );
    expect(getSpy).toHaveBeenCalledWith("/api/v1/runs/compare", {
      params: { query: { a: "run-a", b: "run-b" } },
      cache: "no-store",
    });
  });

  it("rejects page metadata that claims rows the response does not contain", async () => {
    const invalidPage = {
      ...payload({
        candidateId: "run-first",
        cursor: null,
        nextCursor: null,
      }),
      page: {
        limit: 100,
        cursor: null,
        next_cursor: null,
        count: 2,
        total: 2,
      },
    };
    vi.spyOn(runtimeApiClient, "GET").mockResolvedValueOnce(
      apiResponse(invalidPage),
    );
    const { wrapper } = createQueryHookHarness();
    const view = renderHook(() => useCompareCandidates(runId), { wrapper });

    await waitFor(() => expect(view.result.current.isError).toBe(true));
    expect(view.result.current.data).toBeUndefined();
  });

  it("keeps cursor and authorization changes in separate cache entries", () => {
    const first = queryKeys.runCompareCandidates(
      runId,
      null,
      "opaque-page-one",
      "verified-user-a",
    );
    const secondCursor = queryKeys.runCompareCandidates(
      runId,
      null,
      "opaque-page-two",
      "verified-user-a",
    );
    const otherUser = queryKeys.runCompareCandidates(
      runId,
      null,
      "opaque-page-one",
      "verified-user-b",
    );

    expect(first).not.toEqual(secondCursor);
    expect(first).not.toEqual(otherUser);
  });
});
