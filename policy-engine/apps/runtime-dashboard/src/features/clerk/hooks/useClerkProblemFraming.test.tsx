import { act, renderHook } from "@testing-library/react";

import type { components } from "@/api/types";
import type { FramingSelectionPointer } from "../state/useChatStore";

const { getMock, postMock, useAuthzMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  useAuthzMock: vi.fn(),
}));

vi.mock("@/api/client", () => ({
  runtimeApiClient: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
}));

vi.mock("@/api/http", () => ({
  createRuntimeApiError: (
    _response: unknown,
    _error: unknown,
    message: string,
  ) => new Error(message),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthz: () => useAuthzMock(),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    locale: "en",
    t: (key: string) => key,
  }),
}));

import { useClerkProblemFraming } from "./useClerkProblemFraming";
import {
  hydrateChatStoreForIdentity,
  useChatStore,
} from "../state/useChatStore";

type Readback = components["schemas"]["ProblemFramingReadback"];
type CaseContext = NonNullable<
  Readback["revision"]["submission"]["case_context"]
>;
type AnswerRecord = components["schemas"]["FramingAnswerRecord-Output"];

const QUESTION = "Raise the rate by five percentage points.";
const CASE_ID = "opaque-request-1";
const PROFILE_HASH = `sha256:${"a".repeat(64)}`;
const EVIDENCE_PROFILE_HASH = `sha256:${"d".repeat(64)}`;
const LIVE_EVIDENCE_REF = {
  artifact_id: "compiler-evidence-1",
  kind: "runtime.framing.compiler.evidence.v1",
  manifest_profile_sha256: EVIDENCE_PROFILE_HASH,
  media_type: "application/json",
} as const;
const RELATIVE_SCOPE = `sha256:${"b".repeat(64)}`;
const POINTS_SCOPE = `sha256:${"c".repeat(64)}`;

function artifactRef(revision: string) {
  return {
    artifact_id: revision,
    kind: "polisyos.problem_framing.revision.v2",
    manifest_profile_sha256: PROFILE_HASH,
    media_type: "application/json",
  } as const;
}

function makeAnswer(
  revisionRef: ReturnType<typeof artifactRef>,
  action: "select" | "decline" = "select",
  optionId: string | null = "percentage_point_change",
  frameId = "percentage_point_change",
  frameScopeRef = POINTS_SCOPE,
): AnswerRecord {
  return {
    actor_subject: "principal-a",
    answered_at: "2026-12-15T12:00:00Z",
    answer: {
      action,
      case_id: CASE_ID,
      frame_id: frameId,
      frame_scope_ref: frameScopeRef,
      option_id: optionId,
      previous_revision_ref: revisionRef,
      unknown_id: "percent_interpretation",
    },
  };
}

function makeReadback(
  revision = "revision-1",
  answers: AnswerRecord[] = [],
  question = QUESTION,
  caseId = CASE_ID,
  originalQuestion = question,
  includeQuestionUnknown = true,
  caseContextOverrides: Partial<CaseContext> = {},
): Readback {
  const scopeUnknown = {
    affected_scope_ids: [],
    allow_refusal: true,
    hard: true,
    next_work: "Choose the interpretation.",
    options: [
      {
        action_effect: "The target changes by five relative percent.",
        label: "Relative change",
        option_id: "relative_percent_change",
      },
      {
        action_effect: "The target changes by five percentage points.",
        label: "Percentage points",
        option_id: "percentage_point_change",
      },
    ],
    question: "Does the change mean relative percent or percentage points?",
    resolution_kind: "user_choice",
    unknown_id: "percent_interpretation",
  };
  const frames = [
    {
      frame_id: "relative_percent_change",
      unknowns: includeQuestionUnknown ? [scopeUnknown] : [],
    },
    {
      frame_id: "percentage_point_change",
      unknowns: includeQuestionUnknown ? [scopeUnknown] : [],
    },
  ];
  return {
    frame_scope_refs: {
      relative_percent_change: RELATIVE_SCOPE,
      percentage_point_change: POINTS_SCOPE,
    },
    revision: {
      actor_subject: "principal-a",
      cell_id: "cell-a",
      change: revision === "revision-1" ? "initial" : "same_scope",
      created_at: "2026-12-15T12:00:00Z",
      original_language: "en",
      original_question: originalQuestion,
      revision_number: revision === "revision-1" ? 1 : 2,
      rule_version: "polisyos.problem_framing.explicit_scope.v2",
      schema_version: "polisyos.problem_framing.revision.v2",
      submission: {
        ...(revision !== "revision-1"
          ? { previous_revision_ref: artifactRef("revision-1") }
          : {}),
        case_context: {
          answers,
          billing_status: "unrun",
          case_id: caseId,
          compiler_input_sha256: PROFILE_HASH,
          compiler_model: "policyos-framing-local-v1",
          producer_kind: "local_simulation",
          question_sha256: PROFILE_HASH,
          schema_version: "polisyos.problem_framing.case.v2",
          status: "candidate_unverified",
          targets: [],
          ...caseContextOverrides,
        },
        frames,
        language: "en",
        question,
      },
      tenant_id: "tenant-a",
    },
    revision_ref: artifactRef(revision),
  } as unknown as Readback;
}

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  const promise = new Promise<Value>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

describe("useClerkProblemFraming", () => {
  beforeEach(() => {
    let requestNumber = 0;
    vi.stubGlobal("crypto", {
      randomUUID: () => `opaque-request-${++requestNumber}`,
    });
    getMock.mockReset();
    postMock.mockReset();
    useAuthzMock.mockReset();
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "principal-a",
      },
    });
    hydrateChatStoreForIdentity(null);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("binds a manual option answer to the exact predecessor revision and frame scope", async () => {
    const initial = makeReadback();
    const answered = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1")),
    ]);
    postMock
      .mockResolvedValueOnce({ data: initial, response: { ok: true } })
      .mockResolvedValueOnce({ data: answered, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    await act(async () =>
      result.current.answer(
        "percent_interpretation",
        "select",
        "percentage_point_change",
      ),
    );

    expect(postMock).toHaveBeenCalledTimes(2);
    expect(postMock.mock.calls[1]?.[0]).toBe(
      "/api/v1/control/runs/nl/framing/answer",
    );
    expect(postMock.mock.calls[1]?.[1]).toMatchObject({
      body: {
        action: "select",
        case_id: CASE_ID,
        frame_id: "percentage_point_change",
        frame_scope_ref: POINTS_SCOPE,
        option_id: "percentage_point_change",
        previous_revision_ref: artifactRef("revision-1"),
        unknown_id: "percent_interpretation",
      },
      params: {
        header: { "Idempotency-Key": "opaque-request-3" },
      },
    });
    expect(result.current.acceptedSelection).toEqual({
      caseId: CASE_ID,
      frameId: "percentage_point_change",
      frameScopeRef: POINTS_SCOPE,
      revisionRef: artifactRef("revision-2"),
    });
  });

  it("records the live candidate disclosure after the exact gateway choice", async () => {
    const gatewayContext = {
      billing_status: "unconfirmed",
      compiler_live_evidence_ref: LIVE_EVIDENCE_REF,
      producer_kind: "gateway",
      schema_version: "polisyos.problem_framing.case.v3",
    } as const;
    postMock
      .mockResolvedValueOnce({
        data: makeReadback(
          "revision-1",
          [],
          QUESTION,
          CASE_ID,
          QUESTION,
          true,
          gatewayContext,
        ),
        response: { ok: true },
      })
      .mockResolvedValueOnce({
        data: makeReadback(
          "revision-2",
          [makeAnswer(artifactRef("revision-1"))],
          QUESTION,
          CASE_ID,
          QUESTION,
          true,
          {
            ...gatewayContext,
            answers: [makeAnswer(artifactRef("revision-1"))],
          },
        ),
        response: { ok: true },
      });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    await act(async () =>
      result.current.answer(
        "percent_interpretation",
        "select",
        "percentage_point_change",
      ),
    );

    const selectionMessage = useChatStore
      .getState()
      .messages.find((message) => message.framingSelection);
    expect(selectionMessage?.content).toContain(
      "clerk.framing.gatewayCandidateAndCost",
    );
    expect(selectionMessage?.content).not.toContain(
      "clerk.framing.candidateAndCost",
    );
  });

  it("refuses an answer for a different case even with the same text", async () => {
    const data = makeReadback("revision-1", [], QUESTION, "another-case");
    postMock.mockResolvedValueOnce({ data, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));

    expect(result.current.error).toBe("clerk.framing.proposalMismatch");
    expect(result.current.acceptedSelection).toBeNull();
    expect(result.current.canReplay).toBe(false);
  });

  it("ignores a superseded proposal reply after the draft changes", async () => {
    const pending = deferred<{
      data: Readback;
      response: { ok: boolean };
    }>();
    postMock.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useClerkProblemFraming());

    let proposal!: Promise<void>;
    act(() => {
      proposal = result.current.propose(QUESTION);
    });
    const signal = (postMock.mock.calls[0]?.[1] as { signal: AbortSignal })
      .signal;
    act(() => result.current.invalidateDraft("A revised question."));
    expect(signal.aborted).toBe(true);

    await act(async () => {
      pending.resolve({ data: makeReadback(), response: { ok: true } });
      await proposal;
    });

    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
  });

  it("preserves the immutable original and confirms the current edited submission", async () => {
    const revisedQuestion = "Raise the rate by five points for rural clinics.";
    postMock
      .mockResolvedValueOnce({ data: makeReadback(), response: { ok: true } })
      .mockResolvedValueOnce({
        data: makeReadback(
          "revision-2",
          [],
          revisedQuestion,
          CASE_ID,
          QUESTION,
          false,
        ),
        response: { ok: true },
      });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    act(() => result.current.beginRevision());
    act(() => result.current.invalidateDraft(revisedQuestion));
    await act(async () => result.current.propose(revisedQuestion));

    expect(postMock).toHaveBeenCalledTimes(2);
    expect(postMock.mock.calls[1]?.[1]).toMatchObject({
      body: {
        case_id: CASE_ID,
        language: "en",
        previous_revision_ref: artifactRef("revision-1"),
        question: revisedQuestion,
      },
    });
    expect(result.current.previousReadback?.revision.revision_number).toBe(1);
    expect(result.current.readback?.revision.revision_number).toBe(2);
    expect(result.current.readback?.revision.original_question).toBe(QUESTION);
    expect(result.current.readback?.revision.submission.question).toBe(
      revisedQuestion,
    );
    expect(result.current.question).toBe(revisedQuestion);

    act(() => result.current.selectFrame("percentage_point_change"));
    act(() => result.current.confirmFrame("percentage_point_change"));
    expect(result.current.acceptedSelection).toEqual({
      caseId: CASE_ID,
      frameId: "percentage_point_change",
      frameScopeRef: POINTS_SCOPE,
      revisionRef: artifactRef("revision-2"),
    });
  });

  it("rejects a revision response that echoes stale submitted question text", async () => {
    const revisedQuestion = "Raise the rate by five points for rural clinics.";
    postMock
      .mockResolvedValueOnce({ data: makeReadback(), response: { ok: true } })
      .mockResolvedValueOnce({
        data: makeReadback("revision-2", [], QUESTION, CASE_ID, QUESTION),
        response: { ok: true },
      });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    act(() => result.current.beginRevision());
    act(() => result.current.invalidateDraft(revisedQuestion));
    await act(async () => result.current.propose(revisedQuestion));

    expect(postMock).toHaveBeenCalledTimes(2);
    expect(result.current.error).toBe("clerk.framing.proposalMismatch");
    expect(result.current.previousReadback?.revision.revision_number).toBe(1);
    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
  });

  it("offers an exact idempotent replay after a lost response and makes no hidden retry", async () => {
    postMock
      .mockRejectedValueOnce(new TypeError("response was lost"))
      .mockResolvedValueOnce({
        data: makeReadback(),
        response: { ok: true },
      });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    expect(postMock).toHaveBeenCalledTimes(1);
    expect(result.current.canReplay).toBe(true);

    const firstCall = postMock.mock.calls[0];
    await act(async () => result.current.replayExact());

    expect(postMock).toHaveBeenCalledTimes(2);
    expect(postMock.mock.calls[1]?.[1]).toMatchObject({
      body: firstCall?.[1].body,
      params: {
        header: {
          "Idempotency-Key": (
            firstCall?.[1] as {
              params: { header: { "Idempotency-Key": string } };
            }
          ).params.header["Idempotency-Key"],
        },
      },
    });
    expect(result.current.readback).not.toBeNull();
    expect(result.current.canReplay).toBe(false);
  });

  it("rejects a readback that records a different frame scope than the submitted answer", async () => {
    const initial = makeReadback();
    const mismatched = makeReadback("revision-2", [
      makeAnswer(
        artifactRef("revision-1"),
        "select",
        "percentage_point_change",
        "relative_percent_change",
        RELATIVE_SCOPE,
      ),
    ]);
    postMock
      .mockResolvedValueOnce({ data: initial, response: { ok: true } })
      .mockResolvedValueOnce({ data: mismatched, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    await act(async () =>
      result.current.answer(
        "percent_interpretation",
        "select",
        "percentage_point_change",
      ),
    );

    expect(result.current.error).toBe("clerk.framing.answerMismatch");
    expect(result.current.acceptedSelection).toBeNull();
    expect(result.current.canReplay).toBe(false);
  });

  it("does not make a hidden retry after a server failure", async () => {
    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: "invalid proposal" },
      response: { ok: false },
    });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(result.current.error).toBe("Framing proposal could not be created");
    expect(result.current.canReplay).toBe(false);
  });

  it("offers the exact same answer body and key after a lost response", async () => {
    const initial = makeReadback();
    const answered = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1")),
    ]);
    postMock
      .mockResolvedValueOnce({ data: initial, response: { ok: true } })
      .mockRejectedValueOnce(new TypeError("response was lost"))
      .mockResolvedValueOnce({ data: answered, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    await act(async () =>
      result.current.answer(
        "percent_interpretation",
        "select",
        "percentage_point_change",
      ),
    );
    expect(postMock).toHaveBeenCalledTimes(2);
    expect(result.current.canReplay).toBe(true);
    const answerCall = postMock.mock.calls[1];

    await act(async () => result.current.replayExact());

    expect(postMock).toHaveBeenCalledTimes(3);
    expect(postMock.mock.calls[2]?.[1]).toMatchObject({
      body: answerCall?.[1].body,
      params: {
        header: {
          "Idempotency-Key": (
            answerCall?.[1] as {
              params: { header: { "Idempotency-Key": string } };
            }
          ).params.header["Idempotency-Key"],
        },
      },
    });
    expect(result.current.canReplay).toBe(false);
    expect(result.current.acceptedSelection?.frameScopeRef).toBe(POINTS_SCOPE);
  });

  it("leaves an explicit decline without an accepted launch selection", async () => {
    const initial = makeReadback();
    const declined = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1"), "decline", null),
    ]);
    postMock
      .mockResolvedValueOnce({ data: initial, response: { ok: true } })
      .mockResolvedValueOnce({ data: declined, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.propose(QUESTION));
    act(() => result.current.selectFrame("percentage_point_change"));
    await act(async () =>
      result.current.answer("percent_interpretation", "decline"),
    );

    expect(result.current.declined).toBe(true);
    expect(result.current.acceptedSelection).toBeNull();
    expect(
      result.current.readback?.revision.submission.case_context?.answers,
    ).toEqual([
      expect.objectContaining({
        answer: expect.objectContaining({ action: "decline" }),
      }),
    ]);
  });

  it("does not confirm a frame using an answer recorded for a different scope", async () => {
    const readback = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1")),
    ]);
    const pointer: FramingSelectionPointer = {
      caseId: CASE_ID,
      frameId: "relative_percent_change",
      frameScopeRef: RELATIVE_SCOPE,
      revisionRef: artifactRef("revision-2"),
    };
    getMock.mockResolvedValueOnce({ data: readback, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.restore(pointer));
    act(() => result.current.confirmFrame(pointer.frameId));

    expect(result.current.acceptedSelection).toBeNull();
    expect(result.current.readback).toEqual(readback);
  });

  it("rejects a saved history pointer whose artifact belongs to another actor", async () => {
    const readback = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1")),
    ]);
    readback.revision.actor_subject = "different-principal";
    const pointer: FramingSelectionPointer = {
      caseId: CASE_ID,
      frameId: "percentage_point_change",
      frameScopeRef: POINTS_SCOPE,
      revisionRef: artifactRef("revision-2"),
    };
    getMock.mockResolvedValueOnce({ data: readback, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.restore(pointer));

    expect(result.current.error).toBe("clerk.framing.savedReferenceMismatch");
    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
  });

  it("reloads the exact saved revision and scope before requiring fresh confirmation", async () => {
    const readback = makeReadback("revision-2", [
      makeAnswer(artifactRef("revision-1")),
    ]);
    const pointer: FramingSelectionPointer = {
      caseId: CASE_ID,
      frameId: "percentage_point_change",
      frameScopeRef: POINTS_SCOPE,
      revisionRef: artifactRef("revision-2"),
    };
    getMock.mockResolvedValueOnce({ data: readback, response: { ok: true } });
    const { result } = renderHook(() => useClerkProblemFraming());

    await act(async () => result.current.restore(pointer));

    expect(getMock).toHaveBeenCalledWith(
      "/api/v1/control/runs/nl/framing/{revision_id}",
      expect.objectContaining({
        params: {
          path: { revision_id: "revision-2" },
          query: { manifest_profile_sha256: PROFILE_HASH },
        },
      }),
    );
    expect(result.current.acceptedSelection).toBeNull();

    act(() => result.current.confirmFrame(pointer.frameId));
    expect(result.current.acceptedSelection).toEqual(pointer);
  });

  it("ignores a saved revision read that finishes after the framing screen changes", async () => {
    const pending = deferred<{
      data: Readback;
      response: { ok: boolean };
    }>();
    getMock.mockReturnValueOnce(pending.promise);
    const pointer: FramingSelectionPointer = {
      caseId: CASE_ID,
      frameId: "percentage_point_change",
      frameScopeRef: POINTS_SCOPE,
      revisionRef: artifactRef("revision-2"),
    };
    const { result } = renderHook(() => useClerkProblemFraming());

    let restore!: Promise<void>;
    act(() => {
      restore = result.current.restore(pointer);
    });
    const signal = (getMock.mock.calls[0]?.[1] as { signal: AbortSignal })
      .signal;
    expect(result.current.status).toBe("loading");

    act(() => result.current.invalidateDraft("A revised question."));
    expect(signal.aborted).toBe(true);

    await act(async () => {
      pending.resolve({
        data: makeReadback("revision-2"),
        response: { ok: true },
      });
      await restore;
    });

    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
    expect(result.current.status).toBe("idle");
  });
});
