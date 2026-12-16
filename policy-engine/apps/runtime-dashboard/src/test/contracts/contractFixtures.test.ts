import { compareRunsSchema } from "@/api/validators";

import {
  loadAllRuntimeContractFixtures,
  matchRuntimeContractFixture,
  matchesFixtureQuery,
} from "./runtimeContractFixtures";

describe("runtime contract fixtures", () => {
  it("parse every recorded fixture with the frontend runtime schemas", () => {
    for (const fixture of loadAllRuntimeContractFixtures()) {
      expect(() => fixture.schema.parse(fixture.payload)).not.toThrow();
    }
  });

  it("resolves comparison before run detail and keeps the ordered query and scope", async () => {
    const url = new URL("http://127.0.0.1/api/v1/runs/compare");
    const fixture = loadAllRuntimeContractFixtures().find(
      (item) => item.key === "compare-run",
    )!;
    const { run_a: first, run_b: second } = compareRunsSchema.parse(
      fixture.payload,
    ).comparison_frame;
    expect(first).not.toBe(second);
    expect(matchRuntimeContractFixture("GET", url.pathname)?.key).toBe(
      fixture.key,
    );
    expect(
      matchRuntimeContractFixture("GET", "/api/v1/runs/" + first)?.key,
    ).toBe("run-details");
    expect(
      matchRuntimeContractFixture(
        "GET",
        "/api/v1/runs/" + first + "/compare/" + second,
      ),
    ).toBeUndefined();
    expect(matchRuntimeContractFixture("POST", url.pathname)).toBeUndefined();
    if (typeof fixture.record !== "function")
      throw new Error("Missing comparison recorder");
    const request = fixture.record({
      runId: first,
      compareRunId: second,
      outputDir: "",
      promotionId: "",
    });
    const target = new URL(request.path, url);
    expect(target.pathname).toBe(url.pathname);
    expect(request.method).toBe("GET");
    expect(matchesFixtureQuery(fixture, target.searchParams)).toBe(true);
    const response = await fetch(target);
    expect(response.status).toBe(200);
    const responseBody: unknown = await response.json();
    expect(responseBody).toEqual(fixture.payload);
    const parsed = compareRunsSchema.parse(responseBody);
    expect(parsed.comparability.status).toBe("warning");
    expect(parsed.comparability.warnings).toContain(
      "measurement_period_not_established",
    );
    expect(parsed.comparison_frame.assumption_set).toContain(
      "core_run_workflow_finalization_not_established",
    );
    expect(
      parsed.deltas?.find((delta) => delta.metric_id === "policy_cost"),
    ).toMatchObject({
      a: { point: 100 },
      b: { point: 100 },
      delta_absolute: { point: 0 },
      lineage_delta: { source_changed: true },
    });

    for (const invalid of [
      { a: first },
      { a: first, b: first },
      { a: second, b: first },
      { a: first, b: second, branch: "different" },
    ]) {
      const params = new URLSearchParams(Object.entries(invalid));
      expect(matchesFixtureQuery(fixture, params)).toBe(false);
      expect((await fetch(url.href + "?" + params.toString())).status).toBe(
        404,
      );
    }
    const repeated = new URLSearchParams(target.search);
    repeated.append("b", first);
    expect(matchesFixtureQuery(fixture, repeated)).toBe(false);
  });

  it("retains the controlled Lex source-bound text-fallback fields", () => {
    const fixture = loadAllRuntimeContractFixtures().find(
      (item) => item.key === "lex-search",
    );
    expect(fixture).toBeDefined();
    const parsed = fixture!.schema.parse(fixture!.payload) as {
      query: string;
      results: unknown[];
      search_mode: "text" | "vector";
      total: number;
      vector_refusal_code: string | null;
    };
    expect(parsed.query).toBe("governance");
    expect(parsed.results).toEqual([]);
    expect(parsed.total).toBe(0);
    expect(parsed.search_mode).toBe("text");
    expect(parsed.vector_refusal_code).toBe("query_encoder_assets_unavailable");
  });

  it("retains selected manifest profiles in run evidence refs", () => {
    const fixture = loadAllRuntimeContractFixtures().find(
      (item) => item.key === "run-evidence-context",
    );
    expect(fixture).toBeDefined();
    const parsed = fixture!.schema.parse(fixture!.payload) as {
      context: {
        data_snapshot_ref?: { manifest_profile_sha256?: string | null } | null;
        data_view_request_ref?: {
          manifest_profile_sha256?: string | null;
        } | null;
      };
    };
    expect(parsed.context.data_snapshot_ref?.manifest_profile_sha256).toMatch(
      /^sha256:[0-9a-f]{64}$/,
    );
    expect(
      parsed.context.data_view_request_ref?.manifest_profile_sha256,
    ).toMatch(/^sha256:[0-9a-f]{64}$/);
  });
});
