function jsonResponse(body: unknown, init?: ResponseInit) {
  return new Response(JSON.stringify(body), {
    headers: {
      "content-type": "application/json",
    },
    status: 200,
    ...init,
  });
}

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<Value>((finish, fail) => {
    resolve = finish;
    reject = fail;
  });
  return { promise, resolve, reject };
}

describe("auth session", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.stubEnv("VITE_AUTH_REFRESH_URL", "/api/v1/auth/refresh");
    window.__RUNTIME_DASHBOARD_TEST__ = true;
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("deduplicates concurrent refresh attempts", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ access_token: "token-123" }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const {
      readAuthSessionCredentialGeneration,
      readAuthSessionState,
      refreshAuthSession,
    } = await import("@/app/auth/authSession");
    const credentialGenerationBefore = readAuthSessionCredentialGeneration();

    const [first, second] = await Promise.all([
      refreshAuthSession({ reason: "manual" }),
      refreshAuthSession({ reason: "manual" }),
    ]);

    expect(first).toBe("token-123");
    expect(second).toBe("token-123");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(readAuthSessionState()).toMatchObject({
      accessToken: "token-123",
      status: "authenticated",
    });
    expect(readAuthSessionCredentialGeneration()).toBe(
      credentialGenerationBefore + 1,
    );
  });

  it("replays one failed request after a successful refresh", async () => {
    const fetchMock = vi
      .fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(
        jsonResponse({ access_token: "token-456" }, { status: 200 }),
      )
      .mockResolvedValueOnce(jsonResponse({ ok: true }, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const { authAwareRuntimeFetch } = await import("@/app/auth/authSession");
    const response = await authAwareRuntimeFetch(
      new Request("https://dashboard.example/api/v1/runs", {
        method: "GET",
      }),
    );

    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(3);

    const replayRequest = fetchMock.mock.calls[2]?.[0] as Request;
    expect(replayRequest.headers.get("authorization")).toBe("Bearer token-456");
    expect(replayRequest.headers.get("x-runtime-dashboard-replay")).toBe("1");
  });

  it.each(["clear", "replace"] as const)(
    "never publishes a late refresh after session %s",
    async (change) => {
      const reply = deferred<Response>();
      const fetchMock = vi.fn(() => reply.promise);
      vi.stubGlobal("fetch", fetchMock);
      const {
        clearAuthSession,
        readAuthSessionState,
        refreshAuthSession,
        setAuthAccessToken,
        subscribeAuthSession,
      } = await import("@/app/auth/authSession");

      setAuthAccessToken("session-a");
      const observed = vi.fn();
      const unsubscribe = subscribeAuthSession(observed);
      const refreshing = refreshAuthSession({ reason: "manual" });
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      if (change === "clear") {
        clearAuthSession("signed_out");
      } else {
        setAuthAccessToken("session-b");
      }
      const selected = readAuthSessionState();
      observed.mockClear();
      reply.resolve(jsonResponse({ access_token: "late-session-a" }));

      await expect(refreshing).resolves.toBeNull();
      expect(readAuthSessionState()).toEqual(selected);
      expect(observed).not.toHaveBeenCalled();
      unsubscribe();
    },
  );

  it("allows a current refresh while a superseded refresh rejects", async () => {
    const oldReply = deferred<Response>();
    const newReply = deferred<Response>();
    const fetchMock = vi
      .fn<() => Promise<Response>>()
      .mockReturnValueOnce(oldReply.promise)
      .mockReturnValueOnce(newReply.promise);
    vi.stubGlobal("fetch", fetchMock);
    const { readAuthSessionState, refreshAuthSession, setAuthAccessToken } =
      await import("@/app/auth/authSession");

    setAuthAccessToken("session-a");
    const oldRefresh = refreshAuthSession({ reason: "manual" });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    setAuthAccessToken("session-b");
    const currentRefresh = refreshAuthSession({ reason: "manual" });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    oldReply.reject(new TypeError("old transport rejection"));

    await expect(oldRefresh).resolves.toBeNull();
    const joined = refreshAuthSession({ reason: "manual" });
    newReply.resolve(jsonResponse({ access_token: "refreshed-session-b" }));
    await expect(Promise.all([currentRefresh, joined])).resolves.toEqual([
      "refreshed-session-b",
      "refreshed-session-b",
    ]);
    expect(readAuthSessionState()).toMatchObject({
      accessToken: "refreshed-session-b",
      status: "authenticated",
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each(["transport rejection", "malformed JSON"] as const)(
    "settles the current refresh on %s rather than leaving an old token",
    async (failure) => {
      const fetchMock = vi.fn<() => Promise<Response>>();
      if (failure === "transport rejection") {
        fetchMock.mockRejectedValueOnce(new TypeError("refresh unreachable"));
      } else {
        fetchMock.mockResolvedValueOnce(
          new Response("{", {
            headers: { "content-type": "application/json" },
          }),
        );
      }
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ access_token: "recovered" }),
      );
      vi.stubGlobal("fetch", fetchMock);
      const {
        readAuthSessionCredentialGeneration,
        readAuthSessionState,
        refreshAuthSession,
        setAuthAccessToken,
      } = await import("@/app/auth/authSession");

      setAuthAccessToken("stale-bearer");
      const beforeFailure = readAuthSessionCredentialGeneration();
      await expect(refreshAuthSession({ reason: "manual" })).rejects.toThrow();
      expect(readAuthSessionCredentialGeneration()).toBe(beforeFailure + 1);
      expect(readAuthSessionState()).toMatchObject({
        accessToken: null,
        lastError: "refresh_request_failed",
        status: "expired",
      });
      await expect(refreshAuthSession({ reason: "manual" })).resolves.toBe(
        "recovered",
      );
    },
  );

  it("does not refresh, replay, or emit an incident for a superseded request", async () => {
    const oldReply = deferred<Response>();
    const fetchMock = vi
      .fn<() => Promise<Response>>()
      .mockReturnValueOnce(oldReply.promise)
      .mockResolvedValueOnce(
        jsonResponse({ access_token: "replacement-token" }),
      )
      .mockResolvedValueOnce(jsonResponse({ runs: [] }));
    vi.stubEnv("VITE_RUNTIME_API_URL", "https://dashboard.example");
    vi.stubGlobal("fetch", fetchMock);
    const { runtimeApiClient } = await import("@/api/client");
    const { subscribeRuntimeApiEvents } =
      await import("@/api/runtimeApiEvents");
    const { setAuthAccessToken } = await import("@/app/auth/authSession");
    const incident = vi.fn();
    const unsubscribe = subscribeRuntimeApiEvents(incident);

    setAuthAccessToken("session-a");
    const oldRequest = runtimeApiClient.GET("/api/v1/runs");
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    setAuthAccessToken("session-b");
    oldReply.resolve(new Response(null, { status: 401 }));

    await expect(oldRequest).rejects.toMatchObject({
      name: "AuthSessionChangedError",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(incident).not.toHaveBeenCalled();
    unsubscribe();
  });

  it.each(["401 response", "transport rejection"] as const)(
    "refuses a replay %s delivered after the selected session changes",
    async (outcome) => {
      const {
        authAwareRuntimeFetch,
        readAuthSessionState,
        setAuthAccessToken,
      } = await import("@/app/auth/authSession");
      const fetchMock = vi
        .fn<(input: RequestInfo | URL) => Promise<Response>>()
        .mockResolvedValueOnce(new Response(null, { status: 401 }))
        .mockResolvedValueOnce(jsonResponse({ access_token: "refreshed-a" }))
        .mockImplementationOnce(() => {
          queueMicrotask(() => {
            queueMicrotask(() => setAuthAccessToken("session-b"));
          });
          return outcome === "401 response"
            ? Promise.resolve(new Response(null, { status: 401 }))
            : Promise.reject(new TypeError("old replay transport failure"));
        });
      vi.stubGlobal("fetch", fetchMock);
      setAuthAccessToken("session-a");

      await expect(
        authAwareRuntimeFetch(
          new Request("https://dashboard.example/api/v1/runs"),
        ),
      ).rejects.toMatchObject({ name: "AuthSessionChangedError" });
      expect(readAuthSessionState()).toMatchObject({
        accessToken: "session-b",
        status: "authenticated",
      });
      expect(fetchMock).toHaveBeenCalledTimes(3);
    },
  );
});
