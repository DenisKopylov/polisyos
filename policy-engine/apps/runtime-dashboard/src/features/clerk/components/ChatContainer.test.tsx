import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { buildFeatureFlags } from "@/test/featureFlags";
import { createTestQueryClient } from "@/test/queryClient";

const {
  useChatStoreMock,
  useClerkNlRunMock,
  useClerkProblemFramingMock,
  useConversationContextMock,
  useFeatureFlagsMock,
} = vi.hoisted(() => ({
  useChatStoreMock: vi.fn(),
  useClerkNlRunMock: vi.fn(),
  useClerkProblemFramingMock: vi.fn(),
  useConversationContextMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: (...args: unknown[]) => useFeatureFlagsMock(...args),
}));

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetry: () => ({ track: vi.fn() }),
}));

vi.mock("@/app/providers/ToastProvider", () => ({
  useToast: () => ({ pushToast: vi.fn() }),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock("../state/useChatStore", () => ({
  useChatStore: (...args: unknown[]) => useChatStoreMock(...args),
}));

vi.mock("../hooks/useClerkNlRun", () => ({
  useClerkNlRun: (...args: unknown[]) => useClerkNlRunMock(...args),
}));

vi.mock("../hooks/useClerkProblemFraming", () => ({
  useClerkProblemFraming: (...args: unknown[]) =>
    useClerkProblemFramingMock(...args),
}));

vi.mock("../hooks/useConversationContext", () => ({
  useConversationContext: (...args: unknown[]) =>
    useConversationContextMock(...args),
}));

vi.mock("./ChatInput", () => ({
  ChatInput: ({ disabled }: { disabled?: boolean }) => (
    <div data-testid="chat-input">{String(disabled)}</div>
  ),
}));

vi.mock("./ChatMessage", () => ({
  ChatMessage: ({ message }: { message: { id: string } }) => (
    <div data-testid={`chat-message-${message.id}`}>{message.id}</div>
  ),
}));

vi.mock("./ClerkProblemFraming", () => ({
  ClerkProblemFraming: () => null,
}));

vi.mock("./ClerkFollowUpBar", () => ({
  ClerkFollowUpBar: () => <div data-testid="clerk-follow-up-bar" />,
}));

vi.mock("./ExportConversation", () => ({
  ExportConversation: () => <div data-testid="export-conversation" />,
}));

vi.mock("./ConversationHistorySearch", () => ({
  ConversationHistorySearch: () => <div data-testid="conversation-history" />,
}));

import { ChatContainer } from "./ChatContainer";

describe("ChatContainer", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    useFeatureFlagsMock.mockReturnValue({
      flags: buildFeatureFlags({ enableAtlasV2: true }),
    });
    const chatState = {
      conversationGeneration: 0,
      isStreaming: false,
      messages: [],
    };
    useChatStoreMock.mockImplementation((selector?: unknown) =>
      typeof selector === "function"
        ? (selector as (state: typeof chatState) => unknown)(chatState)
        : chatState,
    );
    useClerkNlRunMock.mockReturnValue({
      isLoading: false,
      submit: vi.fn(),
      recovery: {
        data: {
          record: {
            scopeKey: "c".repeat(64),
            scopeSha256: "c".repeat(64),
            bodySha256: "d".repeat(64),
            idempotencyKey: null,
            attemptId: "a".repeat(32),
            status: "settled",
            runId: "run-recovered",
            jobId: null,
            producerEventIds: ["producer-cost-event"],
            lastSequence: 2,
            updatedAt: "2026-10-12T10:00:00Z",
          },
          attempt: null,
        },
        error: null,
      },
    });

    useClerkProblemFramingMock.mockReturnValue({
      acceptedSelection: null,
      answer: vi.fn(),
      beginRevision: vi.fn(() => null),
      canReplay: false,
      clear: vi.fn(),
      confirmFrame: vi.fn(),
      declined: false,
      error: null,
      invalidateDraft: vi.fn(),
      isPending: false,
      previousReadback: null,
      propose: vi.fn(),
      question: null,
      readback: null,
      replayExact: vi.fn(),
      restore: vi.fn(),
      selectFrame: vi.fn(),
      selectedFrameId: null,
      status: "idle",
    });

    useConversationContextMock.mockReturnValue({
      contextualSuggestions: ["Follow up on transport readiness"],
    });
  });

  it("reloads the exact framing pointer stored with the active conversation", () => {
    const pointer = {
      caseId: "framing-case-1",
      frameId: "percentage_point_change",
      frameScopeRef: "sha256:" + "b".repeat(64),
      revisionRef: {
        artifact_id: "revision-2",
        kind: "polisyos.problem_framing.revision.v2",
        manifest_profile_sha256: "sha256:" + "a".repeat(64),
        media_type: "application/json",
      },
    };
    const restore = vi.fn();
    const chatState = {
      conversationGeneration: 1,
      isStreaming: false,
      messages: [
        {
          content: "Raise the rate by five percentage points.",
          id: "user-message",
          role: "user",
          timestamp: 1,
        },
        {
          content: "Candidate framing selected for a possible run.",
          framingSelection: pointer,
          id: "selection-message",
          role: "system",
          timestamp: 2,
        },
      ],
    };
    useChatStoreMock.mockImplementation((selector?: unknown) =>
      typeof selector === "function"
        ? (selector as (state: typeof chatState) => unknown)(chatState)
        : chatState,
    );
    const framing = {
      acceptedSelection: null,
      answer: vi.fn(),
      beginRevision: vi.fn(() => null),
      canReplay: false,
      clear: vi.fn(),
      confirmFrame: vi.fn(),
      declined: false,
      error: null,
      invalidateDraft: vi.fn(),
      isPending: false,
      previousReadback: null,
      propose: vi.fn(),
      question: null,
      readback: null,
      replayExact: vi.fn(),
      restore,
      selectFrame: vi.fn(),
      selectedFrameId: null,
      status: "idle",
    };
    useClerkProblemFramingMock.mockReturnValue({
      ...framing,
      restoreScope: null,
    });
    const view = () => (
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <ChatContainer />
        </MemoryRouter>
      </QueryClientProvider>
    );

    const { rerender } = render(view());
    expect(restore).not.toHaveBeenCalled();
    useClerkProblemFramingMock.mockReturnValue({
      ...framing,
      restoreScope: "ready-user-one",
    });
    rerender(view());
    rerender(view());
    expect(restore).toHaveBeenCalledTimes(1);
    expect(restore).toHaveBeenCalledWith(pointer);
  });

  it("renders the Atlas shell-lite brand treatment when Atlas v2 is enabled", () => {
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <ChatContainer />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getAllByRole("presentation", { hidden: true })).toHaveLength(
      2,
    );
    expect(screen.getByText("shell.header.shellLite")).toBeInTheDocument();
    expect(screen.getByText("clerk.newAnalysis")).toBeInTheDocument();
    expect(screen.getByText("clerk.welcomeTitle")).toBeInTheDocument();
    expect(
      screen.getByTestId("control-pre-admission-recovery"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("pre-admission-recovery-status"),
    ).toHaveTextContent("unknown");
    expect(screen.queryByText("run-recovered")).not.toBeInTheDocument();
    expect(screen.queryByText("producer-cost-event")).not.toBeInTheDocument();
  });
});
