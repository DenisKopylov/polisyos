import type { PropsWithChildren } from "react";
import { Suspense } from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { QueryClient } from "@tanstack/react-query";
import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";

import { authMeAuthorityKey, queryKeys } from "@/api/queryKeys";
import { subscribeRuntimeApiEvents } from "@/api/runtimeApiEvents";
import { setAuthAccessToken } from "@/app/auth/authSession";
import { TEST_AUTH_ME } from "@/test/fixtures/authMe";
import { createTestQueryClient } from "@/test/queryClient";

const { authAwareRuntimeFetchMock } = vi.hoisted(() => ({
  authAwareRuntimeFetchMock: vi.fn(),
}));

vi.mock("@/api/url", () => ({
  buildRuntimeApiUrl: vi.fn(
    (pathname: string) => `http://localhost${pathname}`,
  ),
}));

vi.mock("@/app/auth/authSession", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/app/auth/authSession")>()),
  authAwareRuntimeFetch: (...args: unknown[]) =>
    authAwareRuntimeFetchMock(...args),
}));

import {
  authMeQueryOptions,
  readAuthMeCredentialGeneration,
  useAuthMe,
  useSuspenseAuthMe,
} from "@/api/hooks/useAuthMe";

const TEST_SUPPORT_AUTH_SOURCES = [
  "src/api/hooks/useAuthMe.test.tsx",
  "src/test/render.tsx",
  "src/features/platform/routes/PlatformHealthPage.stories.tsx",
];

const productionFallbackImport =
  /import\s+(?:type\s+)?\{[^}]*\bFALLBACK_AUTH_ME\b[^}]*\}\s+from\s+["']@\/api\/hooks\/useAuthMe["']/;
const testOnlyFixtureImport =
  /import\s+\{\s*TEST_AUTH_ME\s*\}\s+from\s+["']@\/test\/fixtures\/authMe["']/;

function assertNoProductionFallbackImport(source: string): void {
  expect(source).not.toMatch(productionFallbackImport);
}

function createWrapper({
  client = createTestQueryClient(),
  suspense = false,
}: {
  client?: QueryClient;
  suspense?: boolean;
} = {}) {
  function Wrapper({ children }: PropsWithChildren) {
    const content = suspense ? (
      <Suspense fallback={<div>loading</div>}>{children}</Suspense>
    ) : (
      children
    );
    return <QueryClientProvider client={client}>{content}</QueryClientProvider>;
  }

  return Wrapper;
}

function jsonResponse(body: unknown, init?: ResponseInit) {
  return new Response(JSON.stringify(body), {
    headers: {
      "content-type": "application/json",
    },
    status: 200,
    ...init,
  });
}

describe("useAuthMe", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    authAwareRuntimeFetchMock.mockReset();
  });

  it("test_support_never_imports_production_fallback_identity", () => {
    for (const sourcePath of TEST_SUPPORT_AUTH_SOURCES) {
      const source = readFileSync(resolve(process.cwd(), sourcePath), "utf8");
      assertNoProductionFallbackImport(source);
      expect(source).toMatch(testOnlyFixtureImport);
    }

    const fallbackName = ["FALLBACK", "AUTH", "ME"].join("_");
    expect(() =>
      assertNoProductionFallbackImport(
        `import { ${fallbackName} } from "@/api/hooks/useAuthMe";`,
      ),
    ).toThrow();
  });

  it("exposes a refetched identity query without a placeholder grant", () => {
    const options = authMeQueryOptions();

    expect(options.queryKey).toEqual(queryKeys.authMe());
    expect(options.placeholderData).toBeUndefined();
    expect(options.retry).toBe(false);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe("always");
  });

  it("loads the auth principal through the query function and regular hook", async () => {
    authAwareRuntimeFetchMock.mockResolvedValue(
      jsonResponse({
        ...TEST_AUTH_ME,
        display_name: "Trace Analyst",
        organization_authority: {
          membership_revision: 2,
          source_revision: 3,
          membership_source: "https://identity.example.test",
          group_ids: ["group/reviewers"],
          action_status: {
            "runs.launch": "organization_appointment_verified",
          },
          appointments: [
            {
              appointment_id: "appointment-a",
              revision: 1,
              subject: TEST_AUTH_ME.user_id,
              issuer: "policy-board",
              tenant_id: TEST_AUTH_ME.tenant_id,
              cell_id: TEST_AUTH_ME.cell_id,
              document_sha256: "a".repeat(64),
              selected_fragment: "Do not expose this source excerpt.",
              source_id: "appointment-document",
              effective_at: "2026-01-01T00:00:00Z",
              expires_at: "2099-01-01T00:00:00Z",
              recorded_at: "2026-01-01T00:00:00Z",
              reason: "Current role appointment",
              verifier: "independent-reviewer",
              status: "verified",
              actions: [
                {
                  permission: "runs.launch",
                  effect: "allow",
                  resource_kind: "control_job",
                  resource_id: "urn:polisyos:control-job:current",
                  status: "allowed",
                  reason: "organization_appointment_verified",
                },
              ],
            },
          ],
        },
      }),
    );

    const options = authMeQueryOptions();
    const queryFn = options.queryFn;
    expect(queryFn).toBeDefined();
    const payload = await queryFn!({
      client: createTestQueryClient(),
    } as never);
    expect(payload.display_name).toBe("Trace Analyst");
    expect(payload.organization_authority).toMatchObject({
      membership_revision: 2,
      source_revision: 3,
      membership_source: "https://identity.example.test",
      group_ids: ["group/reviewers"],
      action_status: {
        "runs.launch": "organization_appointment_verified",
      },
      appointments: [
        {
          appointment_id: "appointment-a",
          status: "verified",
          actions: [
            {
              permission: "runs.launch",
              effect: "allow",
              resource_kind: "control_job",
              resource_id: "urn:polisyos:control-job:current",
              status: "allowed",
            },
          ],
        },
      ],
    });
    expect(payload.organization_authority?.appointments[0]).not.toHaveProperty(
      "selected_fragment",
    );
    expect(readAuthMeCredentialGeneration(payload)).not.toBeNull();
    expect(authAwareRuntimeFetchMock).toHaveBeenCalledWith(expect.any(Request));

    const client = createTestQueryClient();
    client.setQueryData(options.queryKey, payload);
    const view = renderHook(() => useAuthMe(), {
      wrapper: createWrapper({ client }),
    });

    expect(view.result.current.data?.display_name).toBe("Trace Analyst");
  });

  it("partitions verified replies by tenant, actor, and server revision", async () => {
    const firstRevision = "sha256:" + "a".repeat(64);
    const secondRevision = "sha256:" + "b".repeat(64);
    const firstPayload = {
      ...TEST_AUTH_ME,
      auth_session_revision: firstRevision,
    };
    const client = createTestQueryClient();
    const scope = {
      tenantId: firstPayload.tenant_id,
      cellId: firstPayload.cell_id ?? null,
      userId: firstPayload.user_id,
      revision: firstRevision,
    };
    const originalKey = authMeAuthorityKey(scope);
    expect(originalKey).not.toEqual(queryKeys.authMe());
    expect(originalKey).not.toEqual(
      authMeAuthorityKey({ ...scope, tenantId: "other-tenant" }),
    );
    expect(originalKey).not.toEqual(
      authMeAuthorityKey({ ...scope, userId: "other-actor" }),
    );
    expect(originalKey).not.toEqual(
      authMeAuthorityKey({ ...scope, cellId: "other-cell" }),
    );
    expect(originalKey).not.toEqual(
      authMeAuthorityKey({ ...scope, revision: secondRevision }),
    );

    setAuthAccessToken("cache-session-with-revision");
    try {
      authAwareRuntimeFetchMock.mockImplementation(async () =>
        jsonResponse(firstPayload),
      );
      const view = renderHook(() => useAuthMe(true), {
        wrapper: createWrapper({ client }),
      });
      await waitFor(() =>
        expect(view.result.current.data?.auth_session_revision).toBe(
          firstRevision,
        ),
      );
      client.setQueryData(
        queryKeys.runEvidenceContext("core-a"),
        "previous scope",
      );
      client.setQueryData(queryKeys.run("core-a"), "previous graph");
      const observedBefore = view.result.current.data;
      expect(client.getQueryData(originalKey)).toBe(observedBefore);

      authAwareRuntimeFetchMock.mockImplementation(async () =>
        jsonResponse({
          ...firstPayload,
          auth_session_revision: secondRevision,
          permissions: ["runs.view"],
        }),
      );
      await act(async () => {
        await client.refetchQueries({
          exact: true,
          queryKey: queryKeys.authMe(),
        });
      });
      await waitFor(() =>
        expect(view.result.current.data?.permissions).toEqual(["runs.view"]),
      );
      const currentKey = authMeAuthorityKey({
        ...scope,
        revision: secondRevision,
      });
      expect(client.getQueryData(currentKey)).toBe(view.result.current.data);
      expect(client.getQueryData(originalKey)).toBeUndefined();

      expect(
        client.getQueryData(queryKeys.runEvidenceContext("core-a")),
      ).toBeUndefined();
      expect(client.getQueryData(queryKeys.run("core-a"))).toBeUndefined();
      const observedCurrent = view.result.current.data;
      act(() => client.setQueryData(queryKeys.authMe(), observedBefore));
      await waitFor(() => expect(view.result.current.data).toBeUndefined());

      const anotherScope = {
        tenantId: "other-tenant",
        cellId: "other-cell",
        userId: "other-actor",
      };
      authAwareRuntimeFetchMock.mockImplementation(async () =>
        jsonResponse({
          ...firstPayload,
          tenant_id: anotherScope.tenantId,
          cell_id: anotherScope.cellId,
          user_id: anotherScope.userId,
          auth_session_revision: secondRevision,
          permissions: ["runs.view"],
        }),
      );
      act(() => setAuthAccessToken("cache-tenant-switch"));
      await waitFor(() =>
        expect(view.result.current.data?.user_id).toBe(anotherScope.userId),
      );
      expect(
        client.getQueryData(
          authMeAuthorityKey({ ...anotherScope, revision: secondRevision }),
        ),
      ).toBe(view.result.current.data);
      expect(client.getQueryData(currentKey)).toBeUndefined();

      act(() => client.setQueryData(queryKeys.authMe(), observedCurrent));
      await waitFor(() => expect(view.result.current.data).toBeUndefined());
      view.unmount();
    } finally {
      setAuthAccessToken(null);
    }
  });

  it("withdraws run observations before the next session can read a direct Core address", async () => {
    const client = createTestQueryClient();
    const actor = {
      ...TEST_AUTH_ME,
      auth_session_revision: "sha256:" + "a".repeat(64),
    };
    authAwareRuntimeFetchMock.mockImplementation(async () =>
      jsonResponse(actor),
    );
    setAuthAccessToken("test-session-1");
    const view = renderHook(() => useAuthMe(true), {
      wrapper: createWrapper({ client }),
    });
    try {
      await waitFor(() =>
        expect(view.result.current.data?.user_id).toBe(actor.user_id),
      );
      const keys = [
        queryKeys.run("core-a"),
        queryKeys.runEvidenceContext("core-a"),
        queryKeys.runTimeline("core-a"),
        queryKeys.runPaper("core-a", ""),
        queryKeys.runsRoot(),
        ["runs", "core-a", "authority-values", 1],
      ];
      const marker = ["ui", "layout"] as const;
      client.setQueryData(marker, "compact");
      for (const key of keys) client.setQueryData(key, "previous observation");
      // A fresh observation of the same grant does not drop a working view.
      await act(async () => {
        await client.refetchQueries({
          queryKey: queryKeys.authMe(),
          exact: true,
        });
      });
      expect(keys.map((key) => client.getQueryData(key))).toEqual(
        keys.map(() => "previous observation"),
      );
      const lateKey = queryKeys.runAgents("core-a");
      let releaseLate!: (value: string) => void;
      const lateReply = new Promise<string>((resolveReply) => {
        releaseLate = resolveReply;
      });
      const oldRead = client
        .fetchQuery({ queryKey: lateKey, queryFn: () => lateReply })
        .catch(() => undefined);
      let release!: (response: Response) => void;
      const next = new Promise<Response>((resolveResponse) => {
        release = resolveResponse;
      });
      authAwareRuntimeFetchMock.mockReturnValueOnce(next);
      act(() => setAuthAccessToken("test-session-2"));
      await waitFor(() =>
        expect(authAwareRuntimeFetchMock).toHaveBeenCalledTimes(3),
      );
      expect(view.result.current.data).toBeUndefined();
      expect(keys.map((key) => client.getQueryData(key))).toEqual(
        keys.map(() => undefined),
      );
      expect(client.getQueryData(marker)).toBe("compact");
      release(jsonResponse(actor));
      await waitFor(() =>
        expect(view.result.current.data?.user_id).toBe(actor.user_id),
      );
      expect(client.getQueryData(queryKeys.run("core-a"))).toBeUndefined();
      client.setQueryData(lateKey, "next session");
      releaseLate("late old answer");
      await oldRead;
      expect(client.getQueryData(lateKey)).toBe("next session");
    } finally {
      view.unmount();
      client.clear();
      setAuthAccessToken(null);
    }
  });

  it("keeps only the shared base graph during a same-session change of review rights", async () => {
    const client = createTestQueryClient();
    const base = queryKeys.run("core-a");
    const privateReads = [
      queryKeys.runTimeline("core-a"),
      [...base, "retainedFabricInputScope", { userId: "a" }],
      queryKeys.runsRoot(),
    ];
    const reader = { ...TEST_AUTH_ME, permissions: ["runs.view"] };
    setAuthAccessToken("same-session");
    try {
      for (const actor of [
        TEST_AUTH_ME,
        reader,
        { ...reader, permissions: [] },
      ]) {
        authAwareRuntimeFetchMock.mockResolvedValueOnce(jsonResponse(actor));
        await client.fetchQuery(authMeQueryOptions());
        const visible = client.getQueryData(base);
        const ordinaryOnly = actor === reader;
        expect(visible).toBe(ordinaryOnly ? "graph" : undefined);
        expect(privateReads.map((key) => client.getQueryData(key))).toEqual(
          privateReads.map(() => undefined),
        );
        client.setQueryData(base, "graph");
        for (const key of privateReads) client.setQueryData(key, "scope-bound");
        client.removeQueries({ queryKey: queryKeys.authMe(), exact: true });
      }
    } finally {
      client.clear();
      setAuthAccessToken(null);
    }
  });

  it("withdraws reads when an appointment removes effective access despite identical raw permissions", async () => {
    const client = createTestQueryClient();
    const base = queryKeys.run("core-a");
    const evidence = queryKeys.runEvidenceContext("core-a");
    const withheld = {
      ...TEST_AUTH_ME,
      organization_authority: {
        membership_revision: 1,
        source_revision: 2,
        membership_source: null,
        group_ids: [],
        action_status: { "runs.view": "organization_appointment_revoked" },
        appointments: [],
      },
    };
    setAuthAccessToken("appointment-session");
    try {
      authAwareRuntimeFetchMock.mockResolvedValueOnce(
        jsonResponse(TEST_AUTH_ME),
      );
      await client.fetchQuery(authMeQueryOptions());
      client.setQueryData(base, "previous graph");
      client.setQueryData(evidence, "previous evidence");
      authAwareRuntimeFetchMock.mockResolvedValueOnce(jsonResponse(withheld));
      await client.fetchQuery(authMeQueryOptions());
      expect(client.getQueryData(base)).toBeUndefined();
      expect(client.getQueryData(evidence)).toBeUndefined();
      authAwareRuntimeFetchMock.mockResolvedValueOnce(
        jsonResponse(TEST_AUTH_ME),
      );
      await client.fetchQuery(authMeQueryOptions());
      expect(client.getQueryData(evidence)).toBeUndefined();
    } finally {
      client.clear();
      setAuthAccessToken(null);
    }
  });

  it("withholds unobserved or superseded identity from suspense", async () => {
    const client = createTestQueryClient();
    let reply!: (response: Response) => void;
    authAwareRuntimeFetchMock.mockReturnValue(
      new Promise<Response>((resolveResponse) => {
        reply = resolveResponse;
      }),
    );
    setAuthAccessToken("suspense-session");
    try {
      client.setQueryData(queryKeys.authMe(), TEST_AUTH_ME);
      const view = renderHook(() => useSuspenseAuthMe(), {
        wrapper: createWrapper({ client, suspense: true }),
      });
      expect(view.result.current.data).toBeUndefined();

      await act(async () => reply(jsonResponse(TEST_AUTH_ME)));
      await waitFor(() =>
        expect(view.result.current.data?.user_id).toBe(TEST_AUTH_ME.user_id),
      );

      act(() => setAuthAccessToken("suspense-next-session"));
      expect(view.result.current.data).toBeUndefined();
      view.unmount();
    } finally {
      setAuthAccessToken(null);
    }
  });

  it("surfaces api errors from the auth query function", async () => {
    authAwareRuntimeFetchMock.mockResolvedValue(
      new Response("denied", { status: 403 }),
    );

    const queryFn = authMeQueryOptions().queryFn;
    expect(queryFn).toBeDefined();
    await expect(
      queryFn!({ client: createTestQueryClient() } as never),
    ).rejects.toThrow("Failed to load auth principal");
  });

  it("rejects a 401 identity response", async () => {
    authAwareRuntimeFetchMock.mockResolvedValue(
      jsonResponse({ detail: "unauthorized" }, { status: 401 }),
    );

    const queryFn = authMeQueryOptions().queryFn;
    expect(queryFn).toBeDefined();
    await expect(
      queryFn!({ client: createTestQueryClient() } as never),
    ).rejects.toThrow("status=401");
  });

  it("rejects malformed identity JSON before it can become authority", async () => {
    authAwareRuntimeFetchMock.mockResolvedValue(
      jsonResponse({
        meta: TEST_AUTH_ME.meta,
        user_id: 42,
        tenant_id: "tenant-a",
      }),
    );

    const queryFn = authMeQueryOptions().queryFn;
    expect(queryFn).toBeDefined();
    await expect(
      queryFn!({ client: createTestQueryClient() } as never),
    ).rejects.toThrow();
  });

  it.each(["principal", "401", "body error"] as const)(
    "refuses a superseded %s whose response body arrives after relogin",
    async (outcome) => {
      setAuthAccessToken("session-a");
      const observedIncident = vi.fn();
      const unsubscribe = subscribeRuntimeApiEvents(observedIncident);
      try {
        let stream!: ReadableStreamDefaultController<Uint8Array>;
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            stream = controller;
          },
        });
        authAwareRuntimeFetchMock.mockResolvedValueOnce(
          new Response(body, {
            headers: { "content-type": "application/json" },
            status: outcome === "401" ? 401 : 200,
          }),
        );

        const queryFn = authMeQueryOptions().queryFn!;
        const pending = queryFn({ client: createTestQueryClient() } as never);
        await vi.waitFor(() => expect(body.locked).toBe(true));
        setAuthAccessToken("session-b");
        if (outcome === "body error") {
          stream.error(new TypeError("old body disconnected"));
        } else {
          const payload =
            outcome === "401" ? { detail: "old unauthorized" } : TEST_AUTH_ME;
          stream.enqueue(new TextEncoder().encode(JSON.stringify(payload)));
          stream.close();
        }

        await expect(pending).rejects.toMatchObject({
          name: "AuthSessionChangedError",
        });
        expect(observedIncident).not.toHaveBeenCalled();
      } finally {
        unsubscribe();
        setAuthAccessToken(null);
      }
    },
  );
});
