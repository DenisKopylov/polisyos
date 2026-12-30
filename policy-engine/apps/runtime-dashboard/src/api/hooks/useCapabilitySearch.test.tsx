import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  capabilitySearchQueryOptions,
  createCapabilitySearchRequest,
  type CapabilitySearchRequest,
  fetchCapabilitySearch,
  useCapabilitySearch,
} from "@/api/hooks/useCapabilitySearch";
import { runtimeApiClient } from "@/api/client";
import { RuntimeApiRequestError } from "@/api/http";
import {
  AuthSessionChangedError,
  readAuthSessionCredentialGeneration,
  readAuthSessionGeneration,
  setAuthAccessToken,
} from "@/app/auth/authSession";
import { capabilityDiscoveryResponseSchema } from "@/api/validators";
import { API_BASE_URL } from "@/shared/lib/constants";
import { queryKeys } from "@/api/queryKeys";
import { createQueryHookHarness } from "@/test/queryHook";

const request: CapabilitySearchRequest = {
  audience: "REVIEWER",
  resource_kinds: ["legal_norm"],
  search: {
    allowed_modes: ["lexical"],
    authority_purpose: "capability_discovery",
    construct_refs: [],
    intent: "capability_discovery",
    query_text: "housing",
    request_id: "capability-search-test",
    required_layers: [],
    rule_version: "policyos.test.v1",
    schema_version: "policyos.core.contracts.search.v1",
  },
};

function sessionScope(baseUrl = API_BASE_URL) {
  return {
    baseUrl,
    credentialGeneration: readAuthSessionCredentialGeneration(),
    generation: readAuthSessionGeneration(),
  };
}

const response = {
  audience: "REVIEWER",
  authority_purpose: "capability_discovery",
  frontier: {
    actual_cutoff: null,
    candidates: [],
    completeness_status: "complete_no_match",
    corpus_kind: "fixture",
    corpus_path: "fixture://capabilities",
    corpus_ref: "fixture-capabilities",
    corpus_snapshot_hash: "snapshot",
    evaluated_count: 1,
    incompleteness_reasons: [],
    index_version_refs: ["epoch-42"],
    indexes_used: ["owner-index"],
    no_hit_frontier: ["housing"],
    query_expansion_traces: [],
    rejected_candidates: [],
    replay_command: "replay capability-search-test",
    replay_expected_output_hash: "output-hash",
    replay_key: "replay-key",
    request_ref: "request-ref",
    requested_count: 10,
    returned_count: 0,
    schema_version: "policyos.core.contracts.search.v1",
  },
  meta: {
    generated_at: "2026-08-26T00:00:00Z",
    request_id: "capability-search-test",
    source_kinds: ["core_run"],
  },
  provenance_refs: ["owner-index"],
  request,
  request_digest: "request-digest",
  results: [],
  rule_version: "policyos.test.v1",
  schema_version: "policyos.capability_discovery.v1",
  time: {
    freshness: "current",
    observed_at: "2026-08-26T00:00:00Z",
    valid_from: "2026-08-26T00:00:00Z",
    valid_until: null,
  },
};

function responseWithCapabilityPostures(
  discoveryFields: Record<string, unknown> = {},
  executionFields: Record<string, unknown> = {},
): unknown {
  const time = {
    freshness: "current",
    observed_at: "2026-08-26T00:00:00Z",
    valid_from: "2026-08-26T00:00:00Z",
    valid_until: null,
  };
  return {
    ...response,
    results: [
      {
        authoritative_for: ["candidate discovery"],
        authority_purpose: "capability_discovery",
        authority_result: {
          authority_purpose: "capability_discovery",
          producer_ref: "runtime:authority",
          provenance_refs: ["provenance:authority"],
          reason_codes: ["bridge_missing"],
          state: "bridge_missing",
          time,
        },
        capability_ref: "capability:fixture",
        content_digest: "sha256:fixture",
        description: "Fixture capability",
        discovery_result: {
          producer_ref: "runtime:discovery",
          provenance_refs: ["provenance:discovery"],
          reason_codes: [],
          state: "discoverable",
          time,
          ...discoveryFields,
        },
        execution_result: {
          producer_ref: "runtime:execution",
          provenance_refs: ["provenance:execution"],
          reason_codes: ["not_established"],
          state: "not_established",
          time,
          ...executionFields,
        },
        label: "Fixture capability",
        may_not_use_for: [],
        provenance_refs: ["provenance:capability"],
        resource_kind: "legal_norm",
        rule_version: "policyos.test.v1",
        schema_version: "policyos.capability_discovery.v1",
        time,
      },
    ],
  };
}

describe("capability discovery posture response validation", () => {
  it("accepts absent, nullable, and valid provider digests", () => {
    const validDigest = `sha256:${"a".repeat(64)}`;

    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures(),
      ).success,
    ).toBe(true);
    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures(
          { provider_result_digest: null },
          { discovery_provider_result_digest: null },
        ),
      ).success,
    ).toBe(true);
    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures(
          { provider_result_digest: validDigest },
          { discovery_provider_result_digest: validDigest },
        ),
      ).success,
    ).toBe(true);
  });

  it("rejects malformed and cross-posture provider digest fields", () => {
    const invalidDigest = "sha256:invalid";

    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures({
          provider_result_digest: invalidDigest,
        }),
      ).success,
    ).toBe(false);
    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures(
          {},
          { discovery_provider_result_digest: invalidDigest },
        ),
      ).success,
    ).toBe(false);
    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures({
          discovery_provider_result_digest: `sha256:${"a".repeat(64)}`,
        }),
      ).success,
    ).toBe(false);
    expect(
      capabilityDiscoveryResponseSchema.safeParse(
        responseWithCapabilityPostures(
          {},
          {
            provider_result_digest: `sha256:${"a".repeat(64)}`,
          },
        ),
      ).success,
    ).toBe(false);
  });
});

describe("capability time semantics response validation", () => {
  function parseTime(time: Record<string, unknown>) {
    return capabilityDiscoveryResponseSchema.safeParse({
      ...response,
      time: { ...response.time, ...time },
    });
  }

  it("requires explicit instants and accepts a nullable open end", () => {
    expect(
      parseTime({
        observed_at: "2026-08-26T02:00:00+02:00",
        valid_from: "2026-08-26T00:00:00Z",
        valid_until: null,
      }).success,
    ).toBe(true);
    expect(parseTime({ observed_at: "2026-08-26T00:00:00" }).success).toBe(
      false,
    );
    expect(parseTime({ valid_from: "2026-08-26T00:00:00" }).success).toBe(
      false,
    );
    expect(parseTime({ valid_until: "2026-08-27T00:00:00" }).success).toBe(
      false,
    );
  });

  it("requires valid_until to follow valid_from at retained precision", () => {
    expect(
      parseTime({
        valid_from: "2026-08-26T02:01+02:00",
        valid_until: "2026-08-26T00:00Z",
      }).success,
    ).toBe(false);
    expect(
      parseTime({
        valid_from: "2026-08-26T00:00:00.000001Z",
        valid_until: "2026-08-26T00:00:00.000002Z",
      }).success,
    ).toBe(true);
    expect(
      parseTime({
        valid_from: "2026-08-26T00:00:00.000001Z",
        valid_until: "2026-08-26T00:00:00.000001Z",
      }).success,
    ).toBe(false);
    expect(
      parseTime({
        valid_from: "2026-08-26T00:00:00.000002Z",
        valid_until: "2026-08-26T00:00:00.000001Z",
      }).success,
    ).toBe(false);
  });
});

describe("capability search hook", () => {
  afterEach(() => {
    setAuthAccessToken(null);
    vi.restoreAllMocks();
  });

  it("does not amplify rate limited discovery requests", () => {
    const options = capabilitySearchQueryOptions(request);
    const retry = options.retry;
    expect(typeof retry).toBe("function");
    if (typeof retry !== "function") throw new Error("retry predicate missing");

    expect(
      retry(0, new RuntimeApiRequestError(null, 429, "Rate limited")),
    ).toBe(false);
    expect(retry(0, new RuntimeApiRequestError(null, 503, "Unavailable"))).toBe(
      true,
    );
    expect(retry(1, new RuntimeApiRequestError(null, 503, "Unavailable"))).toBe(
      false,
    );
  });

  it("does not retry a 429 through the mounted discovery hook", async () => {
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockRejectedValue(new RuntimeApiRequestError(null, 429, "Rate limited"));
    const { wrapper } = createQueryHookHarness();
    const { result } = renderHook(() => useCapabilitySearch(request), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ status: 429 });
    expect(postSpy).toHaveBeenCalledTimes(1);
  });

  it("refuses an old query before it can send a request under new credentials", async () => {
    const { queryClient } = createQueryHookHarness();
    const options = capabilitySearchQueryOptions(request);
    const post = vi
      .spyOn(runtimeApiClient, "POST")
      .mockRejectedValue(
        new RuntimeApiRequestError(null, 429, "Unexpected request"),
      );
    try {
      setAuthAccessToken("new-reader-before-dispatch");
      await expect(queryClient.fetchQuery(options)).rejects.toBeInstanceOf(
        AuthSessionChangedError,
      );
      expect(post).not.toHaveBeenCalled();
    } finally {
      setAuthAccessToken(null);
    }
  });

  it("discards a capability response if the credential changes while its body is read", async () => {
    let releaseBody: (() => void) | undefined;
    let bodyStarted: (() => void) | undefined;
    const started = new Promise<void>((resolve) => {
      bodyStarted = resolve;
    });
    const payload = JSON.stringify(response);
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (_path, options) => {
        const captured = await (
          options as { fetch: (request: Request) => Promise<Response> }
        ).fetch(
          new Request("http://runtime.test/api/v1/control/capabilities/search"),
        );
        return {
          data: response,
          error: undefined,
          response: captured,
        } as never;
      });
    try {
      const pending = fetchCapabilitySearch(
        request,
        async () =>
          new Response(
            new ReadableStream<Uint8Array>({
              async start(controller) {
                bodyStarted?.();
                await new Promise<void>((resolve) => {
                  releaseBody = resolve;
                });
                controller.enqueue(new TextEncoder().encode(payload));
                controller.close();
              },
            }),
            { headers: { "Content-Type": "application/json" }, status: 200 },
          ),
      );
      await started;
      setAuthAccessToken("next-credential-generation");
      releaseBody?.();
      await expect(pending).rejects.toBeInstanceOf(AuthSessionChangedError);
      expect(postSpy).toHaveBeenCalledTimes(1);
    } finally {
      setAuthAccessToken(null);
    }
  });

  it("uses an explicit empty query for generic owner-index enumeration", () => {
    const matchAll = createCapabilitySearchRequest("", "match-all");

    expect(matchAll.search.query_text).toBe("*");
    expect(matchAll.search.construct_refs).toEqual(["*"]);
    expect(matchAll.search.budget).toEqual({ match_all: true });
  });

  it("can defer an unopened search surface without changing its generic key", () => {
    const options = capabilitySearchQueryOptions(request, undefined, false);
    expect(options.enabled).toBe(false);
    expect(options.queryKey).toEqual(
      queryKeys.capabilitySearch(request, null, sessionScope()),
    );
  });

  it("uses the generic POST endpoint and captures exact bytes plus the server epoch", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify(response), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      ),
    );
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (_path, options) => {
        const captured = await (
          options as { fetch: (request: Request) => Promise<Response> }
        ).fetch(
          new Request("http://runtime.test/api/v1/control/capabilities/search"),
        );
        return {
          data: response,
          error: undefined,
          response: captured,
        } as never;
      });
    const { queryClient, wrapper } = createQueryHookHarness();
    const { result } = renderHook(() => useCapabilitySearch(request), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(postSpy).toHaveBeenCalledWith(
      "/api/v1/control/capabilities/search",
      {
        baseUrl: API_BASE_URL,
        body: request,
        fetch: expect.any(Function),
        parseAs: "json",
      },
    );
    expect(result.current.data?.rawBytes).toBeInstanceOf(Uint8Array);
    expect(result.current.data?.serverEpoch).toBe('["epoch-42"]');
    expect(
      queryClient.getQueryData(
        queryKeys.capabilitySearch(request, null, sessionScope()),
      ),
    ).toMatchObject({ response });
  });

  it("keeps the mounted key stable until revalidation on the next mount", async () => {
    const uniqueRequest: CapabilitySearchRequest = {
      ...request,
      resource_kinds: ["method"],
      search: { ...request.search, query_text: "epoch-transition-probe" },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ ...response, request: uniqueRequest }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      ),
    );
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (_path, options) => {
        const callOptions = options as {
          body: CapabilitySearchRequest;
          fetch: (request: Request) => Promise<Response>;
        };
        const callResponse = {
          ...response,
          request: callOptions.body,
          frontier: {
            ...response.frontier,
            index_version_refs: [
              callOptions.body.search.query_text === "changed-query"
                ? "epoch-changed"
                : "epoch-42",
            ],
          },
        };
        const captured = await callOptions.fetch(
          new Request("http://runtime.test/api/v1/control/capabilities/search"),
        );
        return {
          data: callResponse,
          error: undefined,
          response: captured,
        } as never;
      });
    const { wrapper } = createQueryHookHarness();
    const { result, unmount, rerender } = renderHook(
      ({ currentRequest }: { currentRequest: CapabilitySearchRequest }) =>
        useCapabilitySearch(currentRequest),
      { initialProps: { currentRequest: uniqueRequest }, wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(postSpy).toHaveBeenCalledTimes(1);
    unmount();
    const remounted = renderHook(
      ({ currentRequest }: { currentRequest: CapabilitySearchRequest }) =>
        useCapabilitySearch(currentRequest),
      { initialProps: { currentRequest: uniqueRequest }, wrapper },
    );
    await waitFor(() => expect(remounted.result.current.isSuccess).toBe(true));
    expect(postSpy).toHaveBeenCalledTimes(2);
    expect(remounted.result.current.data?.serverEpoch).toBe('["epoch-42"]');
    const changedRequest = {
      ...uniqueRequest,
      search: { ...uniqueRequest.search, query_text: "changed-query" },
    };
    remounted.rerender({ currentRequest: changedRequest });
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(3));
    expect(postSpy.mock.calls[2]?.[1]).toMatchObject({
      body: { search: { query_text: "changed-query" } },
    });
    await waitFor(() =>
      expect(
        remounted.result.current.data?.response.request.search.query_text,
      ).toBe("changed-query"),
    );
    expect(remounted.result.current.data?.serverEpoch).toBe(
      '["epoch-changed"]',
    );
  });

  it("clears visible results when session or backend scope changes", async () => {
    const scopedRequest: CapabilitySearchRequest = {
      ...request,
      resource_kinds: ["source"],
      search: { ...request.search, query_text: "scope-transition-probe" },
    };
    const queryBodies: CapabilitySearchRequest[] = [];
    let releaseResponse: (() => void) | undefined;
    let requestStarted: (() => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify(response), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      ),
    );
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (_path, options) => {
        const callOptions = options as {
          body: CapabilitySearchRequest;
          fetch: (request: Request) => Promise<Response>;
        };
        queryBodies.push(callOptions.body);
        if (queryBodies.length > 1) {
          requestStarted?.();
          requestStarted = undefined;
          await new Promise<void>((resolve) => {
            releaseResponse = resolve;
          });
        }
        const captured = await callOptions.fetch(
          new Request("http://runtime.test/api/v1/control/capabilities/search"),
        );
        return {
          data: response,
          error: undefined,
          response: captured,
        } as never;
      });
    const { wrapper } = createQueryHookHarness();
    const mounted = renderHook(
      ({ url }: { url: string }) => useCapabilitySearch(scopedRequest, url),
      { initialProps: { url: "http://scope-one.test" }, wrapper },
    );
    await waitFor(() => expect(mounted.result.current.isSuccess).toBe(true));
    expect(mounted.result.current.data?.response).toEqual(response);

    const sessionRequestStarted = new Promise<void>((resolve) => {
      requestStarted = resolve;
    });
    setAuthAccessToken("capability-session-two");
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(2));
    await sessionRequestStarted;
    expect(mounted.result.current.data).toBeUndefined();
    releaseResponse?.();
    await waitFor(() => expect(mounted.result.current.isSuccess).toBe(true));

    const backendRequestStarted = new Promise<void>((resolve) => {
      requestStarted = resolve;
    });
    mounted.rerender({ url: "http://scope-two.test" });
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(3));
    await backendRequestStarted;
    expect(mounted.result.current.data).toBeUndefined();
    releaseResponse?.();
    await waitFor(() => expect(mounted.result.current.isSuccess).toBe(true));
    expect(queryBodies).toHaveLength(3);
    expect(
      queryBodies.every(
        (body) => body.search.query_text === scopedRequest.search.query_text,
      ),
    ).toBe(true);
    setAuthAccessToken(null);
  });

  it("revalidates a cached partition and advances the key across every server epoch", async () => {
    const firstResponse = {
      ...response,
      frontier: { ...response.frontier, index_version_refs: ["epoch-1"] },
    };
    const secondResponse = {
      ...response,
      frontier: {
        ...response.frontier,
        index_version_refs: ["epoch-2", "agent-epoch-7"],
      },
    };
    const payloads = [firstResponse, secondResponse];
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(
          new Response(JSON.stringify(firstResponse), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        )
        .mockResolvedValueOnce(
          new Response(JSON.stringify(secondResponse), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        ),
    );
    const postSpy = vi
      .spyOn(runtimeApiClient, "POST")
      .mockImplementation(async (_path, options) => {
        const payload = payloads.shift();
        if (!payload) {
          throw new TypeError("unexpected capability search fetch");
        }
        const captured = await (
          options as { fetch: (request: Request) => Promise<Response> }
        ).fetch(
          new Request("http://runtime.test/api/v1/control/capabilities/search"),
        );
        return {
          data: payload,
          error: undefined,
          response: captured,
        } as never;
      });
    const { queryClient } = createQueryHookHarness();

    const first = await queryClient.fetchQuery(
      capabilitySearchQueryOptions(request),
    );
    const secondOptions = capabilitySearchQueryOptions(request);
    const second = await queryClient.fetchQuery(secondOptions);

    expect(postSpy).toHaveBeenCalledTimes(2);
    expect(first.serverEpoch).toBe('["epoch-1"]');
    expect(secondOptions.queryKey).toEqual(
      queryKeys.capabilitySearch(request, '["epoch-1"]', sessionScope()),
    );
    expect(second.serverEpoch).toBe('["agent-epoch-7","epoch-2"]');
    expect(capabilitySearchQueryOptions(request).queryKey).toEqual(
      queryKeys.capabilitySearch(
        request,
        '["agent-epoch-7","epoch-2"]',
        sessionScope(),
      ),
    );
  });

  it("rejects a malformed discovery response before it reaches consumers", async () => {
    vi.spyOn(runtimeApiClient, "POST").mockResolvedValue({
      data: { ...response, schema_version: "wrong" },
      error: undefined,
      response: new Response(JSON.stringify(response), { status: 200 }),
    } as never);

    await expect(fetchCapabilitySearch(request)).rejects.toThrow();
  });
});
