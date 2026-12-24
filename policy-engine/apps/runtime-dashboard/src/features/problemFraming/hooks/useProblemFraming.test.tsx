import { act, renderHook } from "@testing-library/react";

import type { components } from "@/api/types";
import { useProblemFraming } from "./useProblemFraming";
import type { ProblemFramingSelectionPointer } from "../types";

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

type Readback = components["schemas"]["ProblemFramingReadback"];
type CaseContext = NonNullable<
  Readback["revision"]["submission"]["case_context"]
>;
type AnswerRecord = components["schemas"]["FramingAnswerRecord-Output"];

const QUESTION = "Raise the rate by five percentage points.";
const CASE_ID = "opaque-request-1";
const HASH_A = "sha256:" + "a".repeat(64);
const HASH_B = "sha256:" + "b".repeat(64);
const LIVE_REF = {
  artifact_id: "compiler-evidence-1",
  kind: "runtime.framing.compiler.evidence.v1",
  manifest_profile_sha256: HASH_B,
  media_type: "application/json",
} as const;
const POINT_SCOPE = "sha256:" + "c".repeat(64);
const REVISION_REF = (revision: string) => ({
  artifact_id: revision,
  kind: "polisyos.problem_framing.revision.v2",
  manifest_profile_sha256: HASH_A,
  media_type: "application/json",
});

function makeContext(overrides: Partial<CaseContext> = {}): CaseContext {
  return {
    answers: [],
    billing_status: "unrun",
    case_id: CASE_ID,
    compiler_input_sha256: HASH_A,
    compiler_model: "policyos-framing-local-v1",
    producer_kind: "local_simulation",
    question_sha256: HASH_A,
    schema_version: "polisyos.problem_framing.case.v2",
    status: "candidate_unverified",
    targets: [],
    ...overrides,
  } as CaseContext;
}

function makeAnswer(): AnswerRecord {
  return {
    actor_subject: "principal-a",
    answered_at: "2026-12-15T12:00:00Z",
    answer: {
      action: "select",
      case_id: CASE_ID,
      frame_id: "percentage_point_change",
      frame_scope_ref: POINT_SCOPE,
      option_id: "percentage_point_change",
      previous_revision_ref: REVISION_REF("revision-1"),
      unknown_id: "percent_interpretation",
    },
  };
}

function makeReadback({
  context = makeContext(),
  revisionId = "revision-1",
  includeUnknown = true,
}: {
  context?: CaseContext;
  revisionId?: string;
  includeUnknown?: boolean;
} = {}): Readback {
  const unknown = {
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
      unknowns: includeUnknown ? [unknown] : [],
    },
    {
      frame_id: "percentage_point_change",
      unknowns: includeUnknown ? [unknown] : [],
    },
  ];
  return {
    frame_scope_refs: {
      relative_percent_change: HASH_A,
      percentage_point_change: POINT_SCOPE,
    },
    revision: {
      actor_subject: "principal-a",
      cell_id: "cell-a",
      change: revisionId === "revision-1" ? "initial" : "same_scope",
      created_at: "2026-12-15T12:00:00Z",
      original_language: "en",
      original_question: QUESTION,
      revision_number: revisionId === "revision-1" ? 1 : 2,
      rule_version: "polisyos.problem_framing.explicit_scope.v2",
      schema_version: "polisyos.problem_framing.revision.v2",
      submission: {
        ...(revisionId !== "revision-1"
          ? { previous_revision_ref: REVISION_REF("revision-1") }
          : {}),
        case_context: context,
        frames,
        language: "en",
        question: QUESTION,
      },
      tenant_id: "tenant-a",
    },
    revision_ref: REVISION_REF(revisionId),
  } as unknown as Readback;
}

function liveContext(overrides: Partial<CaseContext> = {}): CaseContext {
  return makeContext({
    billing_status: "unconfirmed",
    compiler_live_evidence_ref: LIVE_REF,
    compiler_model: "deepseek-framing",
    producer_kind: "gateway",
    schema_version: "polisyos.problem_framing.case.v3",
    ...overrides,
  });
}

function selectPointer(): ProblemFramingSelectionPointer {
  return {
    caseId: CASE_ID,
    frameId: "percentage_point_change",
    frameScopeRef: POINT_SCOPE,
    revisionRef: REVISION_REF("revision-1"),
  };
}

describe("useProblemFraming live case consumer", () => {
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
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    "polisyos.problem_framing.case.v1",
    "polisyos.problem_framing.case.v2",
  ] as const)(
    "keeps the %s local-only case readable",
    async (schemaVersion) => {
      postMock.mockResolvedValueOnce({
        data: makeReadback({
          context: makeContext({ schema_version: schemaVersion }),
        }),
        response: { ok: true },
      });
      const { result } = renderHook(() => useProblemFraming());

      await act(async () => result.current.propose(QUESTION));

      expect(result.current.status).toBe("ready");
      expect(
        result.current.readback?.revision.submission.case_context,
      ).toMatchObject({
        producer_kind: "local_simulation",
        billing_status: "unrun",
        schema_version: schemaVersion,
      });
      expect(result.current.acceptedSelection).toBeNull();
    },
  );

  it("accepts a v3 gateway candidate only with unconfirmed billing and its exact selected evidence ref", async () => {
    postMock.mockResolvedValueOnce({
      data: makeReadback({ context: liveContext() }),
      response: { ok: true },
    });
    const { result } = renderHook(() => useProblemFraming());

    await act(async () => result.current.propose(QUESTION));

    expect(result.current.status).toBe("ready");
    expect(
      result.current.readback?.revision.submission.case_context,
    ).toMatchObject({
      schema_version: "polisyos.problem_framing.case.v3",
      producer_kind: "gateway",
      billing_status: "unconfirmed",
      compiler_live_evidence_ref: LIVE_REF,
      status: "candidate_unverified",
    });
    expect(result.current.acceptedSelection).toBeNull();
  });

  it.each([
    [
      "v3 gateway without a selected evidence ref",
      liveContext({ compiler_live_evidence_ref: null }),
    ],
    [
      "v3 gateway with the wrong evidence kind",
      liveContext({
        compiler_live_evidence_ref: { ...LIVE_REF, kind: "wrong.kind" },
      }),
    ],
    [
      "v3 gateway with the wrong evidence media type",
      liveContext({
        compiler_live_evidence_ref: { ...LIVE_REF, media_type: "text/plain" },
      }),
    ],
    [
      "v3 gateway with an unprofiled evidence ref",
      liveContext({
        compiler_live_evidence_ref: {
          artifact_id: LIVE_REF.artifact_id,
          kind: LIVE_REF.kind,
          media_type: LIVE_REF.media_type,
          manifest_profile_sha256: null,
        },
      }),
    ],
    [
      "v3 gateway with invalid unconfirmed billing semantics",
      liveContext({ billing_status: "unrun" }),
    ],
    [
      "v1 gateway with unconfirmed billing",
      makeContext({
        schema_version: "polisyos.problem_framing.case.v1",
        producer_kind: "gateway",
        billing_status: "unconfirmed",
        compiler_live_evidence_ref: LIVE_REF,
      }),
    ],
    [
      "v2 local candidate with a live evidence ref",
      makeContext({ compiler_live_evidence_ref: LIVE_REF }),
    ],
    [
      "v3 local candidate",
      makeContext({
        schema_version: "polisyos.problem_framing.case.v3",
        producer_kind: "local_simulation",
        billing_status: "unrun",
      }),
    ],
  ])("refuses %s", async (_description, context) => {
    postMock.mockResolvedValueOnce({
      data: makeReadback({ context }),
      response: { ok: true },
    });
    const { result } = renderHook(() => useProblemFraming());

    await act(async () => result.current.propose(QUESTION));

    expect(result.current.error).toBe("clerk.framing.proposalMismatch");
    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
  });

  it("restores a live case only from its exact revision manifest and keeps fresh confirmation required", async () => {
    getMock.mockResolvedValueOnce({
      data: makeReadback({ context: liveContext(), includeUnknown: false }),
      response: { ok: true },
    });
    const { result } = renderHook(() => useProblemFraming());

    await act(async () => result.current.restore(selectPointer()));

    expect(getMock).toHaveBeenCalledWith(
      "/api/v1/control/runs/nl/framing/{revision_id}",
      expect.objectContaining({
        params: {
          path: { revision_id: "revision-1" },
          query: { manifest_profile_sha256: HASH_A },
        },
      }),
    );
    expect(result.current.status).toBe("ready");
    expect(result.current.acceptedSelection).toBeNull();

    act(() => result.current.confirmFrame("percentage_point_change"));
    expect(result.current.acceptedSelection).toEqual(selectPointer());
  });

  it("refuses a restored v3 case whose live evidence ref lacks the manifest profile", async () => {
    getMock.mockResolvedValueOnce({
      data: makeReadback({
        context: liveContext({
          compiler_live_evidence_ref: {
            artifact_id: LIVE_REF.artifact_id,
            kind: LIVE_REF.kind,
            media_type: LIVE_REF.media_type,
          },
        }),
      }),
      response: { ok: true },
    });
    const { result } = renderHook(() => useProblemFraming());

    await act(async () => result.current.restore(selectPointer()));

    expect(result.current.error).toBe("clerk.framing.savedReferenceMismatch");
    expect(result.current.readback).toBeNull();
    expect(result.current.acceptedSelection).toBeNull();
  });

  it("preserves the exact gateway evidence ref and manifest across an answer revision", async () => {
    const answer = makeAnswer();
    const answeredContext = liveContext({ answers: [answer] });
    postMock
      .mockResolvedValueOnce({
        data: makeReadback({ context: liveContext() }),
        response: { ok: true },
      })
      .mockResolvedValueOnce({
        data: makeReadback({
          context: answeredContext,
          revisionId: "revision-2",
        }),
        response: { ok: true },
      });
    const onSelectionAccepted = vi.fn();
    const { result } = renderHook(() =>
      useProblemFraming({ onSelectionAccepted }),
    );

    await act(async () => result.current.propose(QUESTION));
    await act(async () =>
      result.current.answer(
        "percent_interpretation",
        "select",
        "percentage_point_change",
      ),
    );

    expect(result.current.acceptedSelection?.revisionRef).toEqual(
      REVISION_REF("revision-2"),
    );
    expect(
      result.current.readback?.revision.submission.case_context
        ?.compiler_live_evidence_ref,
    ).toEqual(LIVE_REF);
    expect(onSelectionAccepted).toHaveBeenCalledWith(
      expect.objectContaining({ revisionRef: REVISION_REF("revision-2") }),
      expect.anything(),
    );
  });

  it("rejects an answer revision that substitutes the live evidence manifest", async () => {
    const answer = makeAnswer();
    postMock
      .mockResolvedValueOnce({
        data: makeReadback({ context: liveContext() }),
        response: { ok: true },
      })
      .mockResolvedValueOnce({
        data: makeReadback({
          context: liveContext({
            answers: [answer],
            compiler_live_evidence_ref: {
              ...LIVE_REF,
              manifest_profile_sha256: HASH_A,
            },
          }),
          revisionId: "revision-2",
        }),
        response: { ok: true },
      });
    const { result } = renderHook(() => useProblemFraming());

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
});
