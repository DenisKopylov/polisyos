import { act, renderHook, waitFor } from "@testing-library/react";
import type { RunAuthorityProjection } from "@polisyos/runtime-api-client";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { queryKeys } from "@/api/queryKeys";
import { useRunAuthorityValues } from "@/api/hooks/useRunAuthorityValues";
import { TEST_AUTH_ME, TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { createAppRenderHarness } from "@/test/render";

const RUN_ID = "run-authority-currentness";
const ENDPOINT = "*/api/v1/runs/:runId/authority-values";
const AUTH_ENDPOINT = "*/api/v1/auth/me";

const refusal: RunAuthorityProjection["values"][number] = {
  owner_surface: null,
  reason: "The producer has no current refusal basis.",
  refusal_code: "no_runtime_producer",
  retired_from: "test-fixture",
  state: "refused",
  surface: "readiness",
  value_id: "readiness.slow_review",
};

function projection(
  runId: string,
  values: RunAuthorityProjection["values"] = [refusal],
  extras: Partial<RunAuthorityProjection> = {},
): RunAuthorityProjection {
  return {
    inventory_version: "ds16-c05.1",
    retirement_commit: "fixture-commit",
    run_id: runId,
    values,
    ...extras,
  };
}

function artifactRef(char: string, kind: string) {
  return {
    artifact_id: `sha256:${char.repeat(64)}`,
    kind,
    media_type: "application/json",
    manifest_profile_sha256: `sha256:${char.repeat(64)}`,
  };
}

const sensitivityDiagnostic = {
  authority_purpose: "diagnostic_candidate_only",
  base_sensitivity_ref: artifactRef("a", "ir.sensitivity_result"),
  causal_completion_ref: artifactRef("b", "core.run_invocation_attempt"),
  diagnostic_completion_ref: artifactRef("c", "core.run_invocation_attempt"),
  e_value: 3.2,
  effect_scale: "risk_ratio",
  estimand_ref: artifactRef("d", "ir.estimand_ast"),
  method_evidence_ref: artifactRef("e", "scientist.method_evidence"),
  method_fqn: "causal.treatment_effects.tmle@1.0.0",
  method_result_ref: artifactRef(
    "f",
    "scientist.method_result.causal.treatment_effects",
  ),
  observation_ref: artifactRef("1", "ir.observational_data"),
  predicate_status: "recomputed",
  profile: "selected_binary_tmle_risk_ratio.v1",
  result_ref: artifactRef("2", "ir.sensitivity_result"),
  risk_ratio: 1.9,
  schema_version: "polisyos.runtime.run_sensitivity_diagnostic_projection.v1",
} satisfies NonNullable<RunAuthorityProjection["sensitivity_diagnostic"]>;

describe("useRunAuthorityValues currentness", () => {
  it("withholds values when the endpoint answers for a different run", async () => {
    let requestCount = 0;
    server.use(
      http.get(ENDPOINT, ({ params }) => {
        requestCount += 1;
        const responseRunId =
          requestCount === 1 ? String(params.runId) : "another-run";
        return HttpResponse.json(projection(responseRunId));
      }),
    );

    const { queryClient, baseWrapper } = createAppRenderHarness();
    const { result } = renderHook(
      () => useRunAuthorityValues(RUN_ID, "readiness"),
      { wrapper: baseWrapper },
    );

    await waitFor(() =>
      expect(result.current.values).toEqual([
        expect.objectContaining({
          valueId: "readiness.slow_review",
          state: "refused",
        }),
      ]),
    );

    await act(async () => {
      await queryClient.refetchQueries({
        queryKey: ["runs", RUN_ID, "authority-values"],
      });
    });

    expect(requestCount).toBe(2);
    await waitFor(() => {
      const cachedQuery = queryClient
        .getQueryCache()
        .findAll({ queryKey: ["runs", RUN_ID, "authority-values"] })
        .find((query) => query.state.data !== undefined);
      expect(cachedQuery?.state.data).toMatchObject({
        run_id: "another-run",
      });
      expect(result.current.values).toEqual([]);
    });
  });

  it("hides cached values during a failed refetch", async () => {
    let requestCount = 0;
    let releaseFailure!: () => void;
    const pendingFailure = new Promise<void>((resolve) => {
      releaseFailure = resolve;
    });
    server.use(
      http.get(ENDPOINT, async ({ params }) => {
        requestCount += 1;
        if (requestCount === 1) {
          return HttpResponse.json(projection(String(params.runId)));
        }
        await pendingFailure;
        return HttpResponse.json(
          { detail: "Authority projection is unavailable." },
          { status: 503 },
        );
      }),
    );

    const { queryClient, baseWrapper } = createAppRenderHarness();
    const { result } = renderHook(
      () => useRunAuthorityValues(RUN_ID, "readiness"),
      { wrapper: baseWrapper },
    );
    await waitFor(() => expect(result.current.values).toHaveLength(1));

    const refetch = queryClient.refetchQueries({
      queryKey: ["runs", RUN_ID, "authority-values"],
    });
    try {
      await waitFor(() => expect(requestCount).toBe(2));
      await waitFor(() => {
        const cachedQuery = queryClient
          .getQueryCache()
          .findAll({ queryKey: ["runs", RUN_ID, "authority-values"] })
          .find((query) => query.state.data !== undefined);
        expect(cachedQuery?.state.fetchStatus).toBe("fetching");
      });
      await waitFor(() => expect(result.current.values).toEqual([]));
    } finally {
      releaseFailure();
      await act(async () => {
        await refetch;
      });
    }

    const cachedQuery = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["runs", RUN_ID, "authority-values"] })
      .find((query) => query.state.data !== undefined);
    expect(cachedQuery?.state.status).toBe("error");
    expect(cachedQuery?.state.data).toMatchObject({ run_id: RUN_ID });
    expect(result.current.values).toEqual([]);
  });

  it("preserves no-cell values but withholds scientific details", async () => {
    server.use(
      http.get(AUTH_ENDPOINT, () =>
        HttpResponse.json({ ...TEST_AUTH_ME_RESPONSE, cell_id: null }),
      ),
      http.get(ENDPOINT, ({ params }) =>
        HttpResponse.json(
          projection(
            String(params.runId),
            [
              {
                ...refusal,
                surface: "scientific",
                value_id: "scientific.stress_ranking",
              },
            ],
            { sensitivity_diagnostic: sensitivityDiagnostic },
          ),
        ),
      ),
    );

    const { queryClient, baseWrapper } = createAppRenderHarness();
    queryClient.setQueryData(queryKeys.authMe(), {
      ...TEST_AUTH_ME,
      cell_id: null,
    });
    const { result } = renderHook(
      () => useRunAuthorityValues(RUN_ID, "scientific"),
      { wrapper: baseWrapper },
    );

    await waitFor(() => expect(result.current.values).toHaveLength(1));
    expect(result.current.values[0]?.valueId).toBe("scientific.stress_ranking");
    expect(result.current.sensitivityDiagnostics).toEqual([]);
    expect(result.current.stressScenarios).toEqual([]);
  });
});
