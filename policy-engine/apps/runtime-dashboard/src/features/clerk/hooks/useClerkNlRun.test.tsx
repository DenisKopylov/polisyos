import { act, renderHook } from "@testing-library/react";

import type { RunLaunchResponse } from "@/api/hooks/useLaunchNlRun";
import type { RealtimeSubscriptionHandlers } from "@/app/realtime/types";
import type { FramingSelectionPointer } from "../state/useChatStore";

const {
  buildNaturalLanguageLaunchRequestMock,
  closeMock,
  launchMutationMock,
  profileOverride,
  subscribeMock,
  useAuthzMock,
  useLaunchNlRunMock,
} = vi.hoisted(() => ({
  buildNaturalLanguageLaunchRequestMock: vi.fn(() => ({
    nl_request: "question",
  })),
  closeMock: vi.fn(),
  launchMutationMock: vi.fn(),
  profileOverride: { current: {} as Record<string, unknown> },
  subscribeMock: vi.fn(),
  useAuthzMock: vi.fn(),
  useLaunchNlRunMock: vi.fn(),
}));

vi.mock("@/api/hooks/useLaunchNlRun", () => ({
  useLaunchNlRun: (...args: unknown[]) => useLaunchNlRunMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthz: () => useAuthzMock(),
}));

vi.mock("@/api/hooks/useLlmProfiles", () => ({
  useLlmProfiles: () => ({
    data: {
      profiles: [
        {
          base_url: "https://api.openai.test/v1",
          description: "Test model",
          display_name: "Test model",
          enabled: true,
          model_id: "model-1",
          profile_id: "clerk_primary",
          provider: "openai",
          ...profileOverride.current,
        },
      ],
    },
    isLoading: false,
  }),
}));

vi.mock("@/app/realtime/sseTransport", () => ({
  getSseRealtimeTransport: () => ({ subscribe: subscribeMock }),
}));

vi.mock("@/features/composer", async () => {
  const { modelProfileRecipientEndpoint, resolveLaunchProfiles } =
    await vi.importActual<typeof import("@/features/composer")>(
      "@/features/composer",
    );
  return {
    buildNaturalLanguageLaunchRequest: buildNaturalLanguageLaunchRequestMock,
    modelProfileRecipientEndpoint,
    resolveLaunchProfiles,
  };
});

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ locale: "en", t: (key: string) => key }),
}));

vi.mock("../domain/clerkDefaults", () => ({
  buildClerkFormDefaults: (profileId: string | null) => ({
    selectedLlmModels: profileId ? [profileId] : [],
  }),
}));

import { useClerkNlRun } from "./useClerkNlRun";
import {
  hydrateChatStoreForIdentity,
  useChatStore,
} from "../state/useChatStore";

const identity = { tenantId: "tenant-a", userId: "principal-a" };
const finishedAt = "2026-11-30T10:00:00Z";

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<Value>((finish, fail) => {
    resolve = finish;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function accepted(runId: string): RunLaunchResponse {
  return {
    effective_execution_profile: "dev",
    job_id: `job-${runId}`,
    message: "accepted",
    meta: { request_id: `request-${runId}` },
    run_id: runId,
    status: "accepted",
  };
}

function streamHandlers(index: number): RealtimeSubscriptionHandlers {
  return subscribeMock.mock.calls[index]?.[1] as RealtimeSubscriptionHandlers;
}

function deliver(
  handlers: RealtimeSubscriptionHandlers,
  runId: string,
  update: { status: string; finished_at?: string },
) {
  handlers.onMessage?.(
    new MessageEvent("snapshot", {
      data: JSON.stringify({ run_id: runId, cursor: finishedAt, ...update }),
    }),
  );
}

function beginSubmit(
  result: { current: ReturnType<typeof useClerkNlRun> },
  question: string,
) {
  let submission!: Promise<boolean>;
  act(() => result.current.setSelectedProfileId("clerk_primary"));
  act(() => {
    submission = result.current.submit(question);
  });
  return submission;
}

function resetStore() {
  useChatStore.setState({
    activeSessionId: null,
    currentRunId: null,
    isStreaming: false,
    streamInterruption: null,
    messages: [],
    sessions: [],
  });
}

describe("useClerkNlRun", () => {
  it("passes the server-returned principal scope to the shared recovery owner", () => {
    const { result } = renderHook(() => useClerkNlRun());

    expect(useLaunchNlRunMock).toHaveBeenCalledWith({
      tenantId: "tenant-a",
      cellId: "cell-a",
      userId: "principal-a",
    });
    expect(result.current.recovery).toEqual({ data: null, error: null });
  });

  it("refuses a chat request until an explicit profile is selected", async () => {
    const { result } = renderHook(() => useClerkNlRun());

    await act(async () => result.current.submit("Question without a route"));

    expect(launchMutationMock).not.toHaveBeenCalled();
    expect(useChatStore.getState().messages).toContainEqual(
      expect.objectContaining({
        content: "clerk.modelProfileRequired",
      }),
    );
  });

  it.each([
    { base_url: "https://changed.example/v2" },
    { model_id: "different-model" },
    { output_cost_per_mtoken_usd: 8 },
    { enabled: false },
  ])("discards consent after a profile is rebound (%j)", async (patch) => {
    const { result, rerender } = renderHook(() => useClerkNlRun());
    act(() => result.current.setSelectedProfileId("clerk_primary"));
    expect(result.current.selectedProfileId).toBe("clerk_primary");
    profileOverride.current = patch;
    rerender();
    expect(result.current.selectedProfile).toBeNull();
    profileOverride.current = {};
    rerender();
    await act(async () =>
      result.current.submit("Previously confirmed question"),
    );
    expect(launchMutationMock).not.toHaveBeenCalled();
  });

  it("drops the selected route when the same conversation is opened by another principal", async () => {
    const { result, rerender } = renderHook(() => useClerkNlRun());
    act(() => result.current.setSelectedProfileId("clerk_primary"));
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-b",
        user_id: "principal-a",
      },
    });
    rerender();
    await act(async () => result.current.submit("Recovered question"));
    expect(launchMutationMock).not.toHaveBeenCalled();
  });

  it("binds Clerk's launch request to the exact selected profile ID", async () => {
    launchMutationMock.mockResolvedValue(accepted("profile-bound-run"));
    const { result } = renderHook(() => useClerkNlRun());

    await beginSubmit(result, "Question with a chosen route");

    expect(buildNaturalLanguageLaunchRequestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        nlRequest: "Question with a chosen route",
        selectedLlmModels: ["clerk_primary"],
      }),
      expect.objectContaining({
        llmProfiles: [
          expect.objectContaining({
            profile_id: "clerk_primary",
            model_id: "model-1",
          }),
        ],
      }),
    );
  });

  it("passes only the exact framing revision and scope refs through the existing Composer request", async () => {
    launchMutationMock.mockResolvedValue(accepted("framed-run"));
    const { result } = renderHook(() => useClerkNlRun());
    act(() => result.current.setSelectedProfileId("clerk_primary"));
    const selection: FramingSelectionPointer = {
      caseId: "case-framing-1",
      frameId: "percentage_point_change",
      frameScopeRef: `sha256:${"b".repeat(64)}`,
      revisionRef: {
        artifact_id: "sha256:revision-2",
        kind: "polisyos.problem_framing.revision.v2",
        manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
        media_type: "application/json",
      },
    };

    let acceptedLaunch = false;
    await act(async () => {
      acceptedLaunch = await result.current.submit(
        "Increase by five points",
        undefined,
        selection,
      );
    });

    expect(acceptedLaunch).toBe(true);
    expect(buildNaturalLanguageLaunchRequestMock).toHaveBeenCalledWith(
      expect.objectContaining({ nlRequest: "Increase by five points" }),
      expect.any(Object),
    );
    expect(launchMutationMock).toHaveBeenCalledWith(
      expect.objectContaining({
        context: {
          policy_problem_framing: {
            revision_ref: selection.revisionRef,
            frame_id: selection.frameId,
            frame_scope_ref: selection.frameScopeRef,
          },
        },
      }),
    );
    expect(launchMutationMock.mock.calls[0]?.[0].context).not.toHaveProperty(
      "case_context",
    );
  });

  beforeEach(() => {
    profileOverride.current = {};
    localStorage.clear();
    hydrateChatStoreForIdentity(identity);
    buildNaturalLanguageLaunchRequestMock.mockClear();
    closeMock.mockReset();
    launchMutationMock.mockReset();
    useAuthzMock.mockReset();
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "principal-a",
      },
    });
    useLaunchNlRunMock.mockReset();
    useLaunchNlRunMock.mockReturnValue({
      isPending: false,
      mutateAsync: launchMutationMock,
      recovery: { data: null, error: null },
    });
    subscribeMock.mockReset();
    subscribeMock.mockReturnValue({ close: closeMock });
  });

  it("launch acceptance rejection and transport failure never fabricate run lifecycle", async () => {
    launchMutationMock
      .mockResolvedValueOnce({
        job_id: "job-accepted",
        message: "accepted",
        run_id: "run-accepted",
        status: "accepted",
      })
      .mockResolvedValueOnce({
        job_id: "job-rejected",
        message: "rejected",
        run_id: "run-rejected",
        status: "rejected",
      })
      .mockRejectedValueOnce(new Error("transport unavailable"));
    const { result } = renderHook(() => useClerkNlRun());

    await beginSubmit(result, "accepted question");
    expect(useChatStore.getState().messages.at(-1)).toMatchObject({
      runId: "run-accepted",
    });
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runStatus",
    );

    resetStore();
    await beginSubmit(result, "rejected question");
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runStatus",
    );

    resetStore();
    await beginSubmit(result, "failed question");
    expect(useChatStore.getState().messages.at(-1)).toMatchObject({
      error: "transport unavailable",
    });
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runStatus",
    );
  });

  it("retains an accepted run when opening its stream throws", async () => {
    launchMutationMock.mockResolvedValue(accepted("accepted-run"));
    subscribeMock.mockImplementationOnce(() => {
      throw new Error("stream unavailable");
    });
    const { result } = renderHook(() => useClerkNlRun());

    await expect(beginSubmit(result, "accepted question")).resolves.toBe(true);
    expect(useChatStore.getState()).toMatchObject({
      currentRunId: "accepted-run",
      isStreaming: true,
      streamInterruption: "disconnected",
    });
    await act(async () => {
      expect(await result.current.submit("replacement before stopping")).toBe(
        false,
      );
    });
    expect(launchMutationMock).toHaveBeenCalledTimes(1);
    act(() => result.current.stopTracking());
    expect(useChatStore.getState()).toMatchObject({
      currentRunId: null,
      isStreaming: false,
      streamInterruption: null,
    });
    expect(useChatStore.getState().messages.at(-1)).toMatchObject({
      runId: "accepted-run",
    });
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runFinishedAt",
    );
  });

  it("novel SSE status cannot finish without finished_at", async () => {
    launchMutationMock.mockResolvedValue({
      job_id: "job-stream",
      message: "accepted",
      run_id: "run-stream",
      status: "accepted",
    });
    const { result } = renderHook(() => useClerkNlRun());

    await beginSubmit(result, "stream question");
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runStatus",
    );

    act(() =>
      deliver(streamHandlers(0), "run-stream", { status: "completed_future" }),
    );

    expect(useChatStore.getState().messages.at(-1)).toMatchObject({
      runStatus: "completed_future",
    });
    expect(useChatStore.getState().isStreaming).toBe(true);
    expect(useChatStore.getState().currentRunId).toBe("run-stream");
    expect(closeMock).not.toHaveBeenCalled();
  });

  it("does not persist or finish from whitespace-only finished_at", async () => {
    launchMutationMock.mockResolvedValue({
      job_id: "job-stream",
      message: "accepted",
      run_id: "run-stream",
      status: "accepted",
    });
    const { result } = renderHook(() => useClerkNlRun());

    await beginSubmit(result, "stream question");
    act(() => {
      deliver(streamHandlers(0), "run-stream", {
        finished_at: "   ",
        status: "completed_future",
      });
    });

    expect(useChatStore.getState().messages.at(-1)).toMatchObject({
      runStatus: "completed_future",
    });
    expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
      "runFinishedAt",
    );
    expect(useChatStore.getState().isStreaming).toBe(true);
    expect(useChatStore.getState().currentRunId).toBe("run-stream");
    expect(closeMock).not.toHaveBeenCalled();
  });

  it.each(["accepted", "rejected", "transport error"] as const)(
    "ignores a superseded %s launch after reset and a new pending launch",
    async (outcome) => {
      const oldReply = deferred<RunLaunchResponse>();
      const newReply = deferred<RunLaunchResponse>();
      launchMutationMock
        .mockReturnValueOnce(oldReply.promise)
        .mockReturnValueOnce(newReply.promise);
      const { result } = renderHook(() => useClerkNlRun());
      const oldLaunch = beginSubmit(result, "old question");
      act(() => useChatStore.getState().newSession());
      const newLaunch = beginSubmit(result, "new question");
      expect(useChatStore.getState().messages[0]?.content).toBe("new question");

      await act(async () => {
        if (outcome === "transport error") {
          oldReply.reject(new Error("old transport failure"));
        } else {
          oldReply.resolve({ ...accepted("old-run"), status: outcome });
        }
        await oldLaunch;
      });
      expect(subscribeMock).not.toHaveBeenCalled();
      expect(useChatStore.getState()).toMatchObject({
        currentRunId: null,
        isStreaming: true,
      });
      expect(useChatStore.getState().messages.at(-1)).not.toHaveProperty(
        "error",
      );

      await act(async () => {
        newReply.resolve(accepted("new-run"));
        await newLaunch;
      });
      expect(useChatStore.getState().currentRunId).toBe("new-run");
      expect(useChatStore.getState().isStreaming).toBe(true);
      expect(subscribeMock).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["new", "same"] as const)(
    "ignores old SSE terminal and errors during a replacement launch in the %s conversation",
    async (conversation) => {
      const replacement = deferred<RunLaunchResponse>();
      const closeOld = vi.fn();
      const closeNew = vi.fn();
      launchMutationMock
        .mockResolvedValueOnce(accepted("old-run"))
        .mockReturnValueOnce(replacement.promise);
      subscribeMock
        .mockReturnValueOnce({ close: closeOld })
        .mockReturnValueOnce({ close: closeNew });
      const { result } = renderHook(() => useClerkNlRun());

      await beginSubmit(result, "old question");
      const oldStream = streamHandlers(0);
      act(() => {
        if (conversation === "new") {
          useChatStore.getState().newSession();
        } else {
          oldStream.onError?.(new Event("error"));
        }
      });
      if (conversation === "same") {
        act(() => result.current.stopTracking());
      }
      const newLaunch = beginSubmit(result, "new question");
      act(() => {
        oldStream.onError?.(new Event("error"));
        deliver(oldStream, "old-run", {
          status: "completed",
          finished_at: finishedAt,
        });
      });
      expect(closeOld).toHaveBeenCalledTimes(1);
      expect(useChatStore.getState()).toMatchObject({
        currentRunId: null,
        isStreaming: true,
      });

      await act(async () => {
        replacement.resolve(accepted("new-run"));
        await newLaunch;
      });
      act(() => {
        deliver(oldStream, "old-run", {
          status: "completed",
          finished_at: finishedAt,
        });
      });
      expect(closeNew).not.toHaveBeenCalled();
      expect(useChatStore.getState().currentRunId).toBe("new-run");

      const newStream = streamHandlers(1);
      act(() => newStream.onError?.(new Event("error")));
      expect(useChatStore.getState()).toMatchObject({
        isStreaming: true,
        streamInterruption: "disconnected",
      });
      expect(useChatStore.getState().currentRunId).toBe("new-run");
      act(() => newStream.onOpen?.(new Event("open")));
      expect(useChatStore.getState()).toMatchObject({
        isStreaming: true,
        streamInterruption: "awaiting_snapshot",
      });
      act(() => {
        deliver(newStream, "new-run", {
          status: "completed",
          finished_at: finishedAt,
        });
      });
      expect(useChatStore.getState()).toMatchObject({
        currentRunId: null,
        isStreaming: false,
      });
      expect(useChatStore.getState().messages.at(-1)).toMatchObject({
        runFinishedAt: finishedAt,
        runId: "new-run",
        runStatus: "completed",
      });
      expect(closeNew).toHaveBeenCalledTimes(1);
      act(() => hydrateChatStoreForIdentity(identity));
      expect(useChatStore.getState().currentRunId).toBeNull();
    },
  );

  it("releases a live subscription only after a history change actually lands", async () => {
    useChatStore.getState().addUserMessage("saved question");
    const saved = useChatStore.getState().saveSession();
    launchMutationMock.mockResolvedValue(accepted("current-run"));
    const { result } = renderHook(() => useClerkNlRun());
    await beginSubmit(result, "active question");
    const currentStream = streamHandlers(0);

    const persistence = vi.spyOn(Storage.prototype, "setItem");
    persistence.mockImplementation(() => {
      throw new Error("storage write failed");
    });
    try {
      act(() => {
        useChatStore.getState().newSession();
        useChatStore.getState().deleteSession(saved);
      });
      expect(useChatStore.getState().currentRunId).toBe("current-run");
      expect(closeMock).not.toHaveBeenCalled();
      act(() => deliver(currentStream, "current-run", { status: "running" }));
      expect(useChatStore.getState().messages.at(-1)?.runStatus).toBe(
        "running",
      );
    } finally {
      persistence.mockRestore();
    }

    act(() => useChatStore.getState().loadSession(saved));
    expect(closeMock).toHaveBeenCalledTimes(1);
    expect(result.current.selectedProfile).toBeNull();
    act(() =>
      deliver(currentStream, "current-run", {
        status: "failed",
        finished_at: finishedAt,
      }),
    );
    expect(useChatStore.getState()).toMatchObject({
      currentRunId: null,
      isStreaming: false,
      messages: [expect.objectContaining({ content: "saved question" })],
    });
  });

  it("releases live streams on unmount and does not attach streams for a late launch", async () => {
    const reply = deferred<RunLaunchResponse>();
    launchMutationMock
      .mockResolvedValueOnce(accepted("stream-before-unmount"))
      .mockReturnValueOnce(reply.promise);
    const live = renderHook(() => useClerkNlRun());
    await beginSubmit(live.result, "active question");
    const handlers = streamHandlers(0);
    live.unmount();
    const beforeOldEvent = useChatStore.getState();
    act(() =>
      deliver(handlers, "stream-before-unmount", {
        status: "completed",
        finished_at: finishedAt,
      }),
    );
    expect(closeMock).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState()).toBe(beforeOldEvent);

    resetStore();
    const pending = renderHook(() => useClerkNlRun());
    const launch = beginSubmit(pending.result, "pending before unmount");
    pending.unmount();
    const beforeOldLaunch = useChatStore.getState();
    await act(async () => {
      reply.resolve(accepted("result-after-unmount"));
      await launch;
    });
    expect(subscribeMock).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState()).toBe(beforeOldLaunch);
  });
});
