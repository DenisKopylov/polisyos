import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";

import { queryKeys } from "@/api/queryKeys";
import { AuthzProvider } from "@/app/authz/AuthzProvider";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";

const {
  readMock,
  observeMock,
  verifyMock,
  byKeyMock,
  byIdMock,
  launchPostMock,
} = vi.hoisted(() => ({
  readMock: vi.fn(),
  observeMock: vi.fn(),
  verifyMock: vi.fn(),
  byKeyMock: vi.fn(),
  byIdMock: vi.fn(),
  launchPostMock: vi.fn(),
}));

vi.mock("../controlPreAdmissionRecovery", () => ({
  controlPreAdmissionRecoveryRepository: {
    read: (...args: unknown[]) => readMock(...args),
    observe: (...args: unknown[]) => observeMock(...args),
    verifyAdmitted: (...args: unknown[]) => verifyMock(...args),
  },
}));
vi.mock("./useControlPreAdmissionAttemptStatus", () => ({
  fetchControlPreAdmissionAttemptByIdempotencyKey: (...args: unknown[]) =>
    byKeyMock(...args),
  fetchControlPreAdmissionAttemptStatus: (...args: unknown[]) =>
    byIdMock(...args),
}));

import { useControlPreAdmissionRecovery } from "./useControlPreAdmissionRecovery";

const scope = {
  tenantId: TEST_AUTH_ME_RESPONSE.tenant_id,
  cellId: TEST_AUTH_ME_RESPONSE.cell_id,
  userId: TEST_AUTH_ME_RESPONSE.user_id,
};
const firstControlActorRef = "sha256:" + "1".repeat(64);
const secondControlActorRef = "sha256:" + "2".repeat(64);
const firstRevision = "sha256:" + "a".repeat(64);
const secondRevision = "sha256:" + "b".repeat(64);
const attempt = {
  attempt_id: "a".repeat(32),
  status: "settled",
  run_id: "run-a",
  job_id: null,
  producer_event_ids: ["producer-event-a"],
};
const pendingRecord = {
  scopeKey: "c".repeat(64),
  scopeSha256: "c".repeat(64),
  bodySha256: "d".repeat(64),
  launchGenerationId: "00000000-0000-4000-8000-000000000001",
  idempotencyKey: "opaque-recovery-key",
  attemptId: null,
  status: null,
  runId: null,
  jobId: null,
  producerEventIds: [],
  lastSequence: 0,
  updatedAt: null,
  noAttemptReleaseState: "retained",
};
const admittedProgramParent = {
  ...pendingRecord,
  bodySha256: "e".repeat(64),
  launchGenerationId: "00000000-0000-4000-8000-000000000002",
  idempotencyKey: null,
  attemptId: "b".repeat(32),
  status: "admitted",
  runId: "run-parent",
  jobId: "job-parent",
  intentSha256: "f".repeat(64),
  lastSequence: 3,
  lastEventId: "parent-event-3",
  noAttemptReleaseState: "retained",
};
const admittedProgramParentResponse = {
  ...attempt,
  attempt_id: admittedProgramParent.attemptId,
  status: "admitted",
  run_id: admittedProgramParent.runId,
  job_id: admittedProgramParent.jobId,
  intent_sha256: admittedProgramParent.intentSha256,
  history: [
    { sequence: 1, event_id: "parent-event-1" },
    { sequence: 2, event_id: "parent-event-2" },
    { sequence: 3, event_id: admittedProgramParent.lastEventId },
  ],
};

function pendingProgramChoiceRecord() {
  return {
    ...pendingRecord,
    attemptId: null,
    status: null,
    noAttemptReleaseState: {
      pendingClaimIds: ["00000000-0000-4000-8000-000000000003"],
      programParent: admittedProgramParent,
    },
  };
}

function renderRecovery() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <AuthzProvider>{children}</AuthzProvider>
    </QueryClientProvider>
  );
  return {
    ...renderHook(() => useControlPreAdmissionRecovery(scope), { wrapper }),
    client,
  };
}

describe("useControlPreAdmissionRecovery", () => {
  let authSessionRevision: string | undefined;
  let controlActorRef: string | undefined;

  beforeEach(() => {
    authSessionRevision = firstRevision;
    controlActorRef = firstControlActorRef;
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          auth_session_revision: authSessionRevision,
          control_actor_ref: controlActorRef,
        }),
      ),
      http.post("*/api/v1/control/runs/nl", () => {
        launchPostMock();
        return HttpResponse.json({ status: "unexpected launch" });
      }),
    );
    readMock.mockReset();
    readMock.mockResolvedValue(pendingRecord);
    observeMock.mockReset();
    observeMock.mockImplementation(async (_scope, value) => ({
      ...pendingRecord,
      idempotencyKey: null,
      attemptId: value.attempt_id,
      status: value.status,
      runId: value.run_id,
      producerEventIds: value.producer_event_ids,
      lastSequence: 2,
    }));
    verifyMock.mockReset();
    verifyMock.mockResolvedValue(undefined);
    byKeyMock.mockReset();
    byIdMock.mockReset();
    launchPostMock.mockReset();
  });

  it("recovers the persisted launch status after remount without resending it", async () => {
    byKeyMock.mockResolvedValue(attempt);
    const { result } = renderRecovery();

    await waitFor(() =>
      expect(result.current.data?.attempt?.attempt_id).toBe(attempt.attempt_id),
    );
    expect(byKeyMock).toHaveBeenCalledWith("opaque-recovery-key");
    expect(byIdMock).not.toHaveBeenCalled();
    expect(observeMock).toHaveBeenCalledWith(
      { ...scope, controlActorRef: firstControlActorRef },
      attempt,
      pendingRecord,
    );
    expect(launchPostMock).not.toHaveBeenCalled();
    expect(result.current.data?.record.producerEventIds).toEqual([
      "producer-event-a",
    ]);
  });

  it("does not query a cleared no-attempt record", async () => {
    readMock.mockResolvedValue({ ...pendingRecord, idempotencyKey: null });
    const { result } = renderRecovery();
    await waitFor(() => expect(result.current.data).toBeNull());
    expect(byKeyMock).not.toHaveBeenCalled();
  });

  it("keeps a no-row lookup unresolved instead of clearing the request key", async () => {
    byKeyMock.mockResolvedValue(null);
    const { result } = renderRecovery();

    await waitFor(() =>
      expect(result.current.data?.record.idempotencyKey).toBe(
        "opaque-recovery-key",
      ),
    );
    expect(result.current.data?.attempt).toBeNull();
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("re-reads and verifies the admitted parent for an unresolved program-choice retry", async () => {
    const child = pendingProgramChoiceRecord();
    readMock.mockResolvedValueOnce(child).mockResolvedValueOnce(child);
    byKeyMock.mockResolvedValueOnce(null);
    byIdMock.mockResolvedValueOnce(admittedProgramParentResponse);
    const { result } = renderRecovery();

    await waitFor(() =>
      expect(result.current.data?.retryParent?.attempt_id).toBe(
        admittedProgramParent.attemptId,
      ),
    );
    expect(result.current.data?.attempt).toBeNull();
    expect(byKeyMock).toHaveBeenCalledWith(child.idempotencyKey);
    expect(byIdMock).toHaveBeenCalledWith(admittedProgramParent.attemptId);
    expect(verifyMock).toHaveBeenCalledWith(
      { ...scope, controlActorRef: firstControlActorRef },
      admittedProgramParentResponse,
      {
        attemptId: admittedProgramParent.attemptId,
        jobId: admittedProgramParent.jobId,
        runId: admittedProgramParent.runId,
      },
    );
    expect(readMock).toHaveBeenCalledTimes(2);
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("withholds the parent when its current history no longer matches", async () => {
    const child = pendingProgramChoiceRecord();
    readMock.mockResolvedValue(child);
    byKeyMock.mockResolvedValueOnce(null);
    byIdMock.mockResolvedValueOnce({
      ...admittedProgramParentResponse,
      history: [
        ...admittedProgramParentResponse.history.slice(0, -1),
        { sequence: 3, event_id: "replaced-parent-event" },
      ],
    });
    const { result } = renderRecovery();

    await waitFor(() => expect(result.current.data?.attempt).toBeNull());
    expect(result.current.data?.retryParent).toBeUndefined();
    expect(readMock).toHaveBeenCalledTimes(1);
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("withholds the parent when a newer child claim replaced the pending choice", async () => {
    const child = pendingProgramChoiceRecord();
    const replacement = {
      ...child,
      bodySha256: "9".repeat(64),
      launchGenerationId: "00000000-0000-4000-8000-000000000004",
      idempotencyKey: "replacement-child-key",
    };
    readMock.mockResolvedValueOnce(child).mockResolvedValueOnce(replacement);
    byKeyMock.mockResolvedValueOnce(null);
    byIdMock.mockResolvedValueOnce(admittedProgramParentResponse);
    const { result } = renderRecovery();

    await waitFor(() =>
      expect(result.current.data?.record.idempotencyKey).toBe(
        replacement.idempotencyKey,
      ),
    );
    expect(result.current.data?.retryParent).toBeUndefined();
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("withholds the parent when its current admission lookup is missing", async () => {
    const child = pendingProgramChoiceRecord();
    readMock.mockResolvedValue(child);
    byKeyMock.mockResolvedValueOnce(null);
    byIdMock.mockResolvedValueOnce(null);
    const { result } = renderRecovery();

    await waitFor(() => expect(result.current.data?.attempt).toBeNull());
    expect(result.current.data?.retryParent).toBeUndefined();
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("withholds a cached parent while a fresh parent check is denied", async () => {
    const child = pendingProgramChoiceRecord();
    readMock.mockResolvedValue(child);
    byKeyMock.mockResolvedValue(null);
    byIdMock.mockResolvedValue(admittedProgramParentResponse);
    const { result } = renderRecovery();
    await waitFor(() =>
      expect(result.current.data?.retryParent?.attempt_id).toBe(
        admittedProgramParent.attemptId,
      ),
    );

    verifyMock.mockRejectedValue({ status: 403, code: "forbidden" });
    await act(async () => {
      await result.current.refetch();
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({
      status: 403,
      code: "forbidden",
    });
    expect(result.current.data?.retryParent).toBeNull();
    expect(observeMock).not.toHaveBeenCalled();
  });

  it("discards a stale attempt and keeps reading the replacement launch", async () => {
    let finishLookup!: (value: typeof attempt) => void;
    byKeyMock.mockReturnValueOnce(
      new Promise<typeof attempt>((resolve) => {
        finishLookup = resolve;
      }),
    );
    const { result } = renderRecovery();
    await waitFor(() =>
      expect(byKeyMock).toHaveBeenCalledWith(pendingRecord.idempotencyKey),
    );
    const replacement = {
      ...pendingRecord,
      bodySha256: "e".repeat(64),
      launchGenerationId: "00000000-0000-4000-8000-000000000002",
      idempotencyKey: "new-recovery-key",
    };
    readMock.mockResolvedValue(replacement);
    observeMock.mockResolvedValueOnce(null);
    await act(async () => finishLookup(attempt));

    await waitFor(() =>
      expect(result.current.data).toEqual({
        record: replacement,
        attempt: null,
      }),
    );
    expect(observeMock).toHaveBeenCalledWith(
      { ...scope, controlActorRef: firstControlActorRef },
      attempt,
      pendingRecord,
    );
  });

  it("re-reads the same durable key after the verified credential revision changes", async () => {
    const changedAttempt = { ...attempt, attempt_id: "b".repeat(32) };
    let completeLookup!: (value: typeof changedAttempt) => void;
    const lookup = new Promise<typeof changedAttempt>((resolve) => {
      completeLookup = resolve;
    });
    byKeyMock.mockResolvedValueOnce(attempt).mockReturnValueOnce(lookup);
    const { client, result } = renderRecovery();
    await waitFor(() =>
      expect(result.current.data?.attempt?.attempt_id).toBe(attempt.attempt_id),
    );

    authSessionRevision = secondRevision;
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.authMe(),
        exact: true,
      });
    });
    await waitFor(() => expect(byKeyMock).toHaveBeenCalledTimes(2));
    expect(result.current.data?.attempt).toBeUndefined();
    await act(async () => completeLookup(changedAttempt));
    await waitFor(() =>
      expect(result.current.data?.attempt?.attempt_id).toBe(
        changedAttempt.attempt_id,
      ),
    );
    expect(byKeyMock.mock.calls).toEqual([
      ["opaque-recovery-key"],
      ["opaque-recovery-key"],
    ]);
    expect(readMock.mock.calls).toEqual([
      [{ ...scope, controlActorRef: firstControlActorRef }],
      [{ ...scope, controlActorRef: firstControlActorRef }],
    ]);

    byKeyMock.mockResolvedValueOnce(null);
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.controlPreAdmissionRecovery({
          ...scope,
          controlActorRef: firstControlActorRef,
        }),
      });
    });
    await waitFor(() => expect(result.current.data?.attempt).toBeNull());
    expect(byKeyMock).toHaveBeenCalledTimes(3);
  });

  it("does not read durable recovery data without a verified credential revision", async () => {
    authSessionRevision = undefined;
    byKeyMock.mockResolvedValue(attempt);
    const { client, result } = renderRecovery();
    await waitFor(() =>
      expect(client.getQueryData(queryKeys.authMe())).toBeDefined(),
    );

    await act(async () => {
      await result.current.refetch();
    });
    expect(result.current.data?.attempt).toBeUndefined();
    expect(readMock).not.toHaveBeenCalled();
    expect(byKeyMock).not.toHaveBeenCalled();
  });

  it("isolates same-person recovery records when the verified issuer changes", async () => {
    byKeyMock.mockResolvedValue(null);
    const beforeChange = renderRecovery();
    await waitFor(() => expect(beforeChange.result.current.data).toBeDefined());
    beforeChange.unmount();

    authSessionRevision = secondRevision;
    controlActorRef = secondControlActorRef;
    const afterChange = renderRecovery();
    await waitFor(() => expect(afterChange.result.current.data).toBeDefined());

    expect(readMock.mock.calls).toEqual(
      expect.arrayContaining([
        [{ ...scope, controlActorRef: firstControlActorRef }],
        [{ ...scope, controlActorRef: secondControlActorRef }],
      ]),
    );
    expect(launchPostMock).not.toHaveBeenCalled();
  });

  it("does not read issuer-bound recovery when the issuer proof is unavailable", async () => {
    controlActorRef = undefined;
    byKeyMock.mockResolvedValue(attempt);
    const { client, result } = renderRecovery();
    await waitFor(() =>
      expect(client.getQueryData(queryKeys.authMe())).toBeDefined(),
    );

    await act(async () => {
      await result.current.refetch();
    });
    expect(result.current.data?.attempt).toBeUndefined();
    expect(readMock).not.toHaveBeenCalled();
    expect(byKeyMock).not.toHaveBeenCalled();
    expect(launchPostMock).not.toHaveBeenCalled();
  });

  it("reconciles after an early empty lookup in a new query context", async () => {
    byKeyMock
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce(null)
      .mockResolvedValue(attempt);
    const beforeReload = renderRecovery();
    await waitFor(() =>
      expect(beforeReload.result.current.data?.attempt).toBeNull(),
    );
    beforeReload.unmount();

    const afterReload = renderRecovery();
    await waitFor(() =>
      expect(afterReload.result.current.data?.attempt).toBeNull(),
    );
    await waitFor(
      () =>
        expect(afterReload.result.current.data?.attempt?.run_id).toBe("run-a"),
      { timeout: 4_000 },
    );
    expect(readMock).toHaveBeenCalledTimes(3);
    expect(byKeyMock).toHaveBeenCalledTimes(3);
    expect(observeMock).toHaveBeenCalledTimes(1);
  });

  it("retries a temporary 503 read in the same tab without a new launch", async () => {
    byKeyMock
      .mockRejectedValueOnce({ status: 503, code: "temporary_unavailable" })
      .mockResolvedValue(attempt);
    const { result } = renderRecovery();

    await waitFor(
      () => expect(result.current.data?.attempt?.run_id).toBe("run-a"),
      { timeout: 3_000 },
    );
    expect(byKeyMock).toHaveBeenCalledTimes(2);
    expect(observeMock).toHaveBeenCalledTimes(1);
  });

  it("does not retry a confirmed read denial or attach a stale attempt", async () => {
    byKeyMock.mockRejectedValue({ status: 403, code: "forbidden" });
    const { result } = renderRecovery();

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(byKeyMock).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBeUndefined();
    expect(observeMock).not.toHaveBeenCalled();
  });
});
