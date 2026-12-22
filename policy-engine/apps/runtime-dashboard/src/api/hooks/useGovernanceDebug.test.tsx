import { Suspense, type PropsWithChildren } from "react";
import {
  act,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { scopedArtifactReadKey } from "@/api/hooks/useArtifactReadScope";
import {
  useGovernanceDebug,
  useSuspenseGovernanceDebug,
} from "@/api/hooks/useGovernanceDebug";
import { runtimeApiClient } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { TEST_AUTH_ME } from "@/test/fixtures/authMe";
import {
  createAppRenderHarness,
  renderWithProviders,
  waitForObservedAuthMe,
} from "@/test/render";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import {
  readAuthSessionCredentialGeneration,
  readAuthSessionGeneration,
  setAuthAccessToken,
} from "@/app/auth/authSession";

const RUN_ID = "R_governance_reader_001";
const REVISION = `sha256:${"a".repeat(64)}`;
const REVISION_B = `sha256:${"c".repeat(64)}`;
const WRONG_REVISION = `sha256:${"b".repeat(64)}`;
const META = {
  generated_at: "2026-12-17T00:00:00Z",
  request_id: "governance-reader-test",
  source_kinds: ["core_run"],
};

function debugPayload(notes?: string[]) {
  return {
    debug: {
      run_id: RUN_ID,
      source_kind: "core_run",
      ...(notes === undefined ? {} : { notes }),
    },
    meta: META,
  };
}

function jsonResponse(body: unknown, status = 200, headers: HeadersInit = {}) {
  const responseHeaders = new Headers(headers);
  responseHeaders.set("content-type", "application/json");
  return new Response(JSON.stringify(body), {
    headers: responseHeaders,
    status,
  });
}

function apiSuccess(
  notes: string[] | undefined,
  revision = REVISION,
  cell = "cell-a",
) {
  const data = debugPayload(notes);
  return {
    data,
    error: undefined,
    response: jsonResponse(data, 200, {
      "X-PolicyOS-Reader-Revision": revision,
      "X-PolicyOS-Reader-Cell": cell,
    }),
  } as never;
}

function apiFailure(status: number) {
  const problem = {
    code: "governance_debug_forbidden",
    detail: "Governance debug is unavailable to this reader",
    status,
  };
  return {
    data: undefined,
    error: problem,
    response: jsonResponse(problem, status),
  } as never;
}

function stubAuthMe(identity: typeof TEST_AUTH_ME) {
  const fetchMock = vi.fn(async () => jsonResponse(identity));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function currentIdentity(revision = REVISION) {
  return { ...TEST_AUTH_ME, auth_session_revision: revision };
}

function expectedOwner(identity: ReturnType<typeof currentIdentity>) {
  return {
    authSessionRevision: identity.auth_session_revision,
    cellId: identity.cell_id ?? "",
    credentialGeneration: readAuthSessionCredentialGeneration(),
    generation: readAuthSessionGeneration(),
    mfaVerified: identity.mfa_verified,
    permissions: [...identity.permissions].sort(),
    principalType: identity.principal_type,
    roles: [...identity.roles].sort(),
    tenantId: identity.tenant_id,
    userId: identity.user_id,
  };
}

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  const promise = new Promise<Value>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

afterEach(() => {
  setAuthAccessToken(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("governance debug reader binding", () => {
  it("keeps the verified workspace mounted until its owner revalidates the reader", async () => {
    setAuthAccessToken("governance-workspace-token");
    const identity = currentIdentity();
    const recheck = deferred<Response>();
    const fetchMe = stubAuthMe(identity)
      .mockImplementationOnce(async () => jsonResponse(identity))
      .mockImplementation(() => recheck.promise);
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValue(apiSuccess(["bound workspace summary"]));

    function Probe() {
      const query = useSuspenseGovernanceDebug(RUN_ID);
      return <output>{query.data.debug.notes?.[0]}</output>;
    }
    const view = renderWithProviders(
      <WorkspaceBoundary workspaceKey="runsDecisions">
        <Probe />
      </WorkspaceBoundary>,
      { initialEntries: [`/runs/${RUN_ID}/overview`] },
    );
    try {
      expect(
        await screen.findByText("bound workspace summary"),
      ).toBeInTheDocument();
      await waitForObservedAuthMe(view.queryClient);
      expect(fetchMe).toHaveBeenCalledTimes(1);
      const verifiedReads = getSpy.mock.calls.length;
      expect(verifiedReads).toBeGreaterThan(0);

      act(() => {
        void view.queryClient.invalidateQueries({
          queryKey: queryKeys.authMe(),
          exact: true,
        });
      });
      await waitFor(() => expect(fetchMe).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(screen.queryByText("bound workspace summary")).toBeNull(),
      );
      expect(getSpy).toHaveBeenCalledTimes(verifiedReads);
      await act(async () => {
        recheck.resolve(jsonResponse(identity));
      });
      expect(
        await screen.findByText("bound workspace summary"),
      ).toBeInTheDocument();
      await waitForObservedAuthMe(view.queryClient);
      expect(fetchMe).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      recheck.resolve(jsonResponse(identity));
    }
  });

  it("requires exact server reader headers and partitions the cache by verified authority", async () => {
    setAuthAccessToken("governance-reader-token");
    const identity = currentIdentity();
    stubAuthMe(identity);
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValue(apiSuccess(["verified summary"]));
    const harness = createAppRenderHarness();
    const view = renderHook(() => useGovernanceDebug(RUN_ID), {
      wrapper: harness.baseWrapper,
    });

    await waitFor(() =>
      expect(view.result.current.data?.debug.notes).toEqual([
        "verified summary",
      ]),
    );
    await waitForObservedAuthMe(harness.queryClient);

    const owner = expectedOwner(identity);
    const queryKey = scopedArtifactReadKey(
      queryKeys.runGovernanceDebug(RUN_ID),
      owner,
    );
    expect(getSpy.mock.calls[0]?.[0]).toBe(
      "/api/v1/debug/runs/{run_id}/governance",
    );
    expect(harness.queryClient.getQueryData(queryKey)).toMatchObject({
      debug: {
        issues: [],
        notes: ["verified summary"],
        fallback_from_decision_packet: false,
      },
    });
    expect(
      harness.queryClient.getQueryCache().findAll({
        queryKey: queryKeys.runGovernanceDebug(RUN_ID),
      }),
    ).toHaveLength(1);
    view.unmount();
  });

  it("does not request a legacy identity that has no server authority revision", async () => {
    setAuthAccessToken("legacy-reader-token");
    stubAuthMe(TEST_AUTH_ME);
    const getSpy = vi.spyOn(runtimeApiClient, "GET");
    const harness = createAppRenderHarness();
    const view = renderHook(() => useGovernanceDebug(RUN_ID), {
      wrapper: harness.baseWrapper,
    });

    await waitForObservedAuthMe(harness.queryClient);
    await waitFor(() => expect(view.result.current.fetchStatus).toBe("idle"));

    expect(getSpy).not.toHaveBeenCalled();
    expect(view.result.current.data).toBeUndefined();
    view.unmount();
  });

  it("does not display an unbound cached value while suspense loads a verified reader", async () => {
    setAuthAccessToken("governance-suspense-token");
    const identity = currentIdentity();
    stubAuthMe(identity);
    const harness = createAppRenderHarness();
    harness.queryClient.setQueryData(
      queryKeys.runGovernanceDebug(RUN_ID),
      debugPayload(["unbound stale summary"]),
    );
    const pending = deferred<never>();
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockReturnValue(pending.promise as never);

    function Probe() {
      const query = useSuspenseGovernanceDebug(RUN_ID);
      return <output>{query.data.debug.notes?.[0]}</output>;
    }
    function Wrapper({ children }: PropsWithChildren) {
      return (
        <harness.baseWrapper>
          <Suspense fallback={<output>loading reader</output>}>
            {children}
          </Suspense>
        </harness.baseWrapper>
      );
    }

    const view = render(<Probe />, { wrapper: Wrapper });
    expect(screen.getByText("loading reader")).toBeInTheDocument();
    expect(screen.queryByText("unbound stale summary")).toBeNull();
    await waitFor(() => expect(getSpy).toHaveBeenCalledTimes(1));

    await act(async () => {
      pending.resolve(apiSuccess(["current reader summary"]) as never);
    });
    expect(
      await screen.findByText("current reader summary"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        harness.queryClient.getQueryData(queryKeys.runGovernanceDebug(RUN_ID)),
      ).toBeUndefined(),
    );
    view.unmount();
  });

  it("withdraws the previous summary after an authorization refusal", async () => {
    setAuthAccessToken("governance-revoked-token");
    stubAuthMe(currentIdentity());
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(apiSuccess(["previously authorized summary"]))
      .mockImplementation(async () => apiFailure(403));
    const harness = createAppRenderHarness();
    const view = renderHook(() => useGovernanceDebug(RUN_ID), {
      wrapper: harness.baseWrapper,
    });

    await waitFor(() =>
      expect(view.result.current.data?.debug.notes).toEqual([
        "previously authorized summary",
      ]),
    );
    await act(async () => {
      await harness.queryClient.invalidateQueries({
        queryKey: queryKeys.runGovernanceDebug(RUN_ID),
        refetchType: "active",
      });
    });
    await waitFor(() => expect(getSpy).toHaveBeenCalledTimes(2));
    await waitFor(() => {
      const entries = harness.queryClient
        .getQueryCache()
        .findAll({ queryKey: queryKeys.runGovernanceDebug(RUN_ID) });
      expect(entries.every((entry) => entry.state.data === undefined)).toBe(
        true,
      );
    });
    expect(view.result.current.data).toBeUndefined();
    view.unmount();
  });

  it("normalizes absent issues, notes, and fallback status after the bound read", async () => {
    setAuthAccessToken("governance-defaults-token");
    stubAuthMe(currentIdentity());
    vi.spyOn(runtimeApiClient, "GET").mockResolvedValue(apiSuccess(undefined));
    const harness = createAppRenderHarness();
    const view = renderHook(() => useGovernanceDebug(RUN_ID), {
      wrapper: harness.baseWrapper,
    });

    await waitFor(() => expect(view.result.current.isSuccess).toBe(true));
    expect(view.result.current.data?.debug.issues).toEqual([]);
    expect(view.result.current.data?.debug.notes).toEqual([]);
    expect(view.result.current.data?.debug.fallback_from_decision_packet).toBe(
      false,
    );
    view.unmount();
  });

  it("withdraws reader A before the live hook loads reader B", async () => {
    setAuthAccessToken("governance-reader-a-token");
    const identityA = currentIdentity();
    const identityB = {
      ...TEST_AUTH_ME,
      auth_session_revision: REVISION_B,
      cell_id: "cell-b",
      tenant_id: "tenant-b",
      user_id: "reader-b",
    };
    const identityBReply = deferred<Response>();
    const authMeFetch = vi
      .fn<() => Promise<Response>>()
      .mockResolvedValueOnce(jsonResponse(identityA))
      .mockReturnValueOnce(identityBReply.promise)
      .mockResolvedValue(jsonResponse(identityB));
    vi.stubGlobal("fetch", authMeFetch);
    const getSpy = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(
        apiSuccess(["reader A summary"], REVISION, "cell-a"),
      )
      .mockImplementation(async () =>
        apiSuccess(["reader B summary"], REVISION_B, "cell-b"),
      );
    const harness = createAppRenderHarness();
    const view = renderHook(() => useGovernanceDebug(RUN_ID), {
      wrapper: harness.baseWrapper,
    });

    await waitFor(() =>
      expect(view.result.current.data?.debug.notes).toEqual([
        "reader A summary",
      ]),
    );
    const ownerA = expectedOwner(identityA);
    const queryKeyA = scopedArtifactReadKey(
      queryKeys.runGovernanceDebug(RUN_ID),
      ownerA,
    );
    expect(harness.queryClient.getQueryData(queryKeyA)).toBeDefined();

    act(() => setAuthAccessToken("governance-reader-b-token"));
    await waitFor(() => expect(authMeFetch).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(view.result.current.data).toBeUndefined());
    await waitFor(() =>
      expect(harness.queryClient.getQueryData(queryKeyA)).toBeUndefined(),
    );

    await act(async () => {
      identityBReply.resolve(jsonResponse(identityB));
    });
    await waitFor(() =>
      expect(view.result.current.data?.debug.notes).toEqual([
        "reader B summary",
      ]),
    );

    const ownerB = expectedOwner(identityB);
    const queryKeyB = scopedArtifactReadKey(
      queryKeys.runGovernanceDebug(RUN_ID),
      ownerB,
    );
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(harness.queryClient.getQueryData(queryKeyB)).toMatchObject({
      debug: { notes: ["reader B summary"] },
    });
    expect(harness.queryClient.getQueryData(queryKeyA)).toBeUndefined();
    view.unmount();
  });

  it.each([
    { name: "revision", revision: WRONG_REVISION, cell: "cell-a" },
    { name: "exact cell", revision: REVISION, cell: "cell-other" },
  ])(
    "rejects a summary with a mismatched $name",
    async ({ revision, cell }) => {
      setAuthAccessToken("governance-mismatch-token");
      stubAuthMe(currentIdentity());
      const getSpy = vi
        .spyOn(runtimeApiClient, "GET")
        .mockImplementation(async () =>
          apiSuccess(["mismatched summary"], revision, cell),
        );
      const harness = createAppRenderHarness();
      const view = renderHook(() => useGovernanceDebug(RUN_ID), {
        wrapper: harness.baseWrapper,
      });

      await waitFor(() => expect(getSpy).toHaveBeenCalled());
      await waitFor(() => {
        const entries = harness.queryClient
          .getQueryCache()
          .findAll({ queryKey: queryKeys.runGovernanceDebug(RUN_ID) });
        expect(entries.every((entry) => entry.state.data === undefined)).toBe(
          true,
        );
      });
      expect(view.result.current.data).toBeUndefined();
      view.unmount();
    },
  );
});
