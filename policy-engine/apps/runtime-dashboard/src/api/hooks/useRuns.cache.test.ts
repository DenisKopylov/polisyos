import { runtimeApiClient } from "@/api/client";

import { fetchRuns } from "./useRuns";

function apiResponse(data: unknown) {
  return {
    data,
    error: undefined,
    response: new Response(JSON.stringify(data), { status: 200 }),
  } as never;
}

describe("fetchRuns request cache policy", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("bypasses the browser HTTP cache for run-list pages", async () => {
    const response = {
      meta: {
        generated_at: "2026-12-28T00:00:00Z",
        request_id: "request-runs",
        source_kinds: ["core_run"],
      },
      page: { limit: 50, count: 0, total: 0 },
      runs: [],
    };
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(apiResponse(response));

    await expect(fetchRuns({})).resolves.toMatchObject({ runs: [] });
    expect(getSpy).toHaveBeenCalledWith(
      "/api/v1/runs",
      expect.objectContaining({ cache: "no-store" }),
    );
  });
});
