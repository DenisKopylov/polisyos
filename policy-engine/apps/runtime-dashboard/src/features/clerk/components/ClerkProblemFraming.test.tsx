import { fireEvent, render, screen } from "@testing-library/react";

import type { components } from "@/api/types";
import type { FramingSelectionPointer } from "../state/useChatStore";

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ t: (key: string) => key }),
}));

vi.mock("@/shared/ui/authored-text", () => ({
  AuthoredText: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
}));

import { ClerkProblemFraming } from "./ClerkProblemFraming";

type Readback = components["schemas"]["ProblemFramingReadback"];
type AnswerRecord = components["schemas"]["FramingAnswerRecord-Output"];

const caseId = "framing-case-1";
const pointScope = "sha256:" + "b".repeat(64);
const relativeScope = "sha256:" + "c".repeat(64);
const question = "Raise the rate by five percentage points.";
const revisionRef = {
  artifact_id: "revision-2",
  kind: "polisyos.problem_framing.revision.v2",
  manifest_profile_sha256: "sha256:" + "a".repeat(64),
  media_type: "application/json",
} as const;
const selection: FramingSelectionPointer = {
  caseId,
  frameId: "percentage_point_change",
  frameScopeRef: pointScope,
  revisionRef,
};

function answerRecord(action: "select" | "decline"): AnswerRecord {
  return {
    actor_subject: "principal-a",
    answered_at: "2026-12-15T12:00:00Z",
    answer: {
      action,
      case_id: caseId,
      frame_id: "percentage_point_change",
      frame_scope_ref: pointScope,
      option_id: action === "select" ? "percentage_point_change" : null,
      previous_revision_ref: revisionRef,
      unknown_id: "percent_interpretation",
    },
  };
}

function makeReadback(answers: AnswerRecord[] = []): Readback {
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
      admission_state: "candidate_unverified",
      candidate_lever_space: {},
      constraints: [],
      domain: "public health",
      evidence_leads: [],
      evidence_needs: [],
      frame_id: "relative_percent_change",
      jurisdiction_time: {
        as_of: "unknown",
        data_time: "unknown",
        policy_time: "unknown",
        region: "unknown",
        valid_time: "unknown",
      },
      measurement_version: "unknown",
      objectives: [],
      outcome: {
        direction: "maximize",
        estimand: "Rate change",
        metric_id: "rate",
        target_variable: "rate",
      },
      problem_statement: "Increase the rate by five relative percent.",
      source_excerpt: "raise the rate by five percent",
      target_population: [],
      unknowns: [unknown],
    },
    {
      admission_state: "candidate_unverified",
      candidate_lever_space: {},
      constraints: [],
      domain: "public health",
      evidence_leads: [],
      evidence_needs: [],
      frame_id: "percentage_point_change",
      jurisdiction_time: {
        as_of: "unknown",
        data_time: "unknown",
        policy_time: "unknown",
        region: "unknown",
        valid_time: "unknown",
      },
      measurement_version: "unknown",
      objectives: [],
      outcome: {
        direction: "maximize",
        estimand: "Rate change",
        metric_id: "rate",
        target_variable: "rate",
      },
      problem_statement: "Increase the rate by five percentage points.",
      source_excerpt: "raise the rate by five percentage points",
      target_population: [],
      unknowns: [unknown],
    },
  ];
  return {
    frame_scope_refs: {
      relative_percent_change: relativeScope,
      percentage_point_change: pointScope,
    },
    revision: {
      actor_subject: "principal-a",
      cell_id: "cell-a",
      change: "initial",
      created_at: "2026-12-15T12:00:00Z",
      original_language: "en",
      original_question: question,
      revision_number: 2,
      rule_version: "polisyos.problem_framing.explicit_scope.v2",
      schema_version: "polisyos.problem_framing.revision.v2",
      submission: {
        case_context: {
          answers,
          billing_status: "unrun",
          case_id: caseId,
          compiler_model: "policyos-framing-local-v1",
          status: "candidate_unverified",
          targets: [
            {
              baseline_excerpt: "current rate is 10 percent",
              baseline_percent: "10",
              change_excerpt: "increase by five percentage points",
              direction: "increase",
              option_id: "percentage_point_change",
              target_percent: "15",
            },
          ],
        },
        frames,
        language: "en",
        question,
      },
      tenant_id: "tenant-a",
    },
    revision_ref: revisionRef,
  } as unknown as Readback;
}

function renderFraming(
  overrides: Partial<React.ComponentProps<typeof ClerkProblemFraming>> = {},
) {
  const props: React.ComponentProps<typeof ClerkProblemFraming> = {
    acceptedSelection: null,
    canReplay: false,
    declined: false,
    draftQuestion: question,
    error: null,
    isPending: false,
    previousReadback: null,
    profileAvailable: true,
    readback: makeReadback(),
    selectedFrameId: null,
    status: "ready",
    onAnswer: vi.fn(),
    onBeginRevision: vi.fn(),
    onConfirmFrame: vi.fn(),
    onLaunch: vi.fn(),
    onResumeQuestion: vi.fn(),
    onReplay: vi.fn(),
    onSelectFrame: vi.fn(),
    ...overrides,
  };
  return { ...render(<ClerkProblemFraming {...props} />), props };
}

describe("ClerkProblemFraming", () => {
  it("submits a manual interpretation and shows its exact scope without launching", () => {
    const onAnswer = vi.fn();
    renderFraming({ onAnswer });

    expect(screen.getByText(pointScope)).toBeInTheDocument();
    expect(
      screen.getByText("clerk.framing.candidateTargets"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /clerk\.framing\.baseRate 10% · clerk\.framing\.targetRate 15%/u,
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Percentage points/u }));

    expect(onAnswer).toHaveBeenCalledWith(
      "percent_interpretation",
      "select",
      "percentage_point_change",
    );
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();
  });

  it("does not expose a launch after decline, even if a stale selection is supplied", () => {
    renderFraming({
      acceptedSelection: selection,
      declined: true,
      readback: makeReadback([answerRecord("decline")]),
      selectedFrameId: null,
      status: "declined",
    });

    expect(screen.getByText("clerk.framing.declined")).toBeInTheDocument();
    expect(
      screen.getByText(/clerk\.framing\.answerRecorded/u),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();
  });

  it("does not let an answer for one frame resolve the same unknown in another scope", () => {
    renderFraming({
      readback: makeReadback([answerRecord("select")]),
      selectedFrameId: "relative_percent_change",
    });

    expect(
      screen.getByText(/clerk\.framing\.answerRecorded/u),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Percentage points/u }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "clerk.framing.confirmFrame" }),
    ).not.toBeInTheDocument();
  });

  it("blocks options and launch when the current draft no longer matches the proposal", () => {
    renderFraming({
      acceptedSelection: selection,
      draftQuestion: "A changed question.",
      selectedFrameId: "percentage_point_change",
    });

    expect(screen.getByText("clerk.framing.draftChanged")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Percentage points/u }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();
  });

  it("shows request failure without enabling a retry or launch", () => {
    renderFraming({
      canReplay: false,
      error: "Framing proposal could not be created",
      readback: null,
      status: "error",
    });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Framing proposal could not be created",
    );
    expect(
      screen.queryByRole("button", { name: "clerk.framing.replayExact" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();
  });

  it("disables the confirmed launch while another request is active", () => {
    renderFraming({
      acceptedSelection: selection,
      isPending: true,
      selectedFrameId: "percentage_point_change",
    });

    expect(
      screen.getByRole("button", { name: "clerk.framing.launch" }),
    ).toBeDisabled();
  });

  it("launches only the confirmed persisted revision, frame, and scope", () => {
    const onLaunch = vi.fn();
    renderFraming({
      acceptedSelection: selection,
      onLaunch,
      selectedFrameId: "percentage_point_change",
    });

    fireEvent.click(
      screen.getByRole("button", { name: "clerk.framing.launch" }),
    );
    expect(onLaunch).toHaveBeenCalledWith(selection);
  });
});
