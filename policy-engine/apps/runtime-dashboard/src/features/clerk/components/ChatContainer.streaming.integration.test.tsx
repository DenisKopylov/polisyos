import { QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import en from "@/shared/i18n/locales/en.json";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { buildFeatureFlags } from "@/test/featureFlags";
import { createTestQueryClient } from "@/test/queryClient";
import {
  hydrateChatStoreForIdentity,
  useChatStore,
} from "../state/useChatStore";
import { ChatContainer } from "./ChatContainer";

const launch = vi.hoisted(() => vi.fn());

vi.mock("@/api/hooks/useLaunchNlRun", () => ({
  useLaunchNlRun: () => ({
    mutateAsync: launch,
    recovery: { data: null, error: null },
  }),
}));

vi.mock("@/api/hooks/useLlmProfiles", () => ({
  useLlmProfiles: () => ({
    data: {
      profiles: [
        {
          base_url: "https://api.openai.test/v1",
          enabled: true,
          model_id: "model-1",
          profile_id: "clerk_primary",
          provider: "openai",
        },
      ],
    },
    isLoading: false,
  }),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => null,
  useAuthz: () => ({
    status: "ready",
    user: { tenant_id: "tenant", cell_id: "cell", user_id: "principal" },
  }),
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => ({
    flags: buildFeatureFlags({ enableAtlasV2: false }),
  }),
}));

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetry: () => ({ track: vi.fn() }),
}));

vi.mock("@/app/providers/ToastProvider", () => ({
  useToast: () => ({ pushToast: vi.fn() }),
}));

class LiveRunSource extends EventTarget {
  static sources: LiveRunSource[] = [];
  onopen?: (event: Event) => void;
  onerror?: (event: Event) => void;
  close = vi.fn();

  constructor(readonly url: string) {
    super();
    LiveRunSource.sources.push(this);
  }

  snapshot(runId: string, cursor: string, status: string, finishedAt?: string) {
    this.dispatchEvent(
      new MessageEvent("snapshot", {
        lastEventId: cursor,
        data: JSON.stringify({
          run_id: runId,
          cursor,
          status,
          finished_at: finishedAt,
        }),
      }),
    );
  }
}

const firstSnapshot = "2026-11-30T10:00:01Z";
const earlierSnapshot = "2026-11-30T10:00:00Z";
const freshSnapshot = "2026-11-30T10:00:02Z";

function renderChat() {
  render(
    <QueryClientProvider client={createTestQueryClient()}>
      <LocaleProvider>
        <MemoryRouter>
          <ChatContainer />
        </MemoryRouter>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText(en.clerk.modelProfileLabel), {
    target: { value: "clerk_primary" },
  });
}

function composer() {
  return screen.getByPlaceholderText(en.clerk.chatPlaceholder);
}

async function submitQuestion(question: string, runId: string) {
  launch.mockResolvedValueOnce({ status: "accepted", run_id: runId });
  fireEvent.change(composer(), { target: { value: question } });
  fireEvent.click(screen.getByRole("button", { name: en.clerk.chatSubmit }));
  return waitFor(() => {
    const source = LiveRunSource.sources.at(-1);
    expect(source?.url).toContain(`/api/v1/runs/${runId}/live`);
    return source!;
  });
}

describe("Clerk live-run tracking", () => {
  beforeEach(() => {
    launch.mockReset();
    LiveRunSource.sources = [];
    vi.stubGlobal("EventSource", LiveRunSource);
    localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    hydrateChatStoreForIdentity(null);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("waits for a fresh snapshot of the active run across a disconnect and reconnect", async () => {
    useChatStore.getState().addSystemMessage({
      id: "prior-message",
      timestamp: 1,
      content: "Prior analysis",
      structured: { suggestions: ["Follow up on the prior analysis"] },
    });
    renderChat();
    expect(
      screen.getByRole("group", { name: en.clerk.suggestedFollowUps }),
    ).toBeVisible();
    const source = await submitQuestion(
      "Original policy question",
      "active-run",
    );

    act(() => {
      source.snapshot("active-run", firstSnapshot, "producer_running");
      source.onerror?.(new Event("error"));
    });
    expect(
      screen.getByText(en.collaboration.toolbar.disconnected),
    ).toBeVisible();
    expect(screen.getByText("producer_running")).toBeVisible();
    expect(composer()).toBeDisabled();
    expect(
      screen.getByRole("button", { name: en.clerk.chatSubmit }),
    ).toBeDisabled();
    expect(
      screen.queryByLabelText(en.clerk.processing),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: en.clerk.suggestedFollowUps }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("toolbar", { name: en.clerk.followUpActions }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).not.toBeInTheDocument();
    fireEvent.keyDown(composer(), { key: "Enter" });
    expect(launch).toHaveBeenCalledTimes(1);

    act(() => source.onopen?.(new Event("open")));
    expect(screen.getByText("Waiting for a run update.")).toBeVisible();
    act(() => {
      source.snapshot(
        "other-run",
        freshSnapshot,
        "wrong_terminal",
        freshSnapshot,
      );
      source.snapshot(
        "active-run",
        earlierSnapshot,
        "stale_terminal",
        earlierSnapshot,
      );
    });
    expect(screen.getByText("Waiting for a run update.")).toBeVisible();
    expect(screen.getByText("producer_running")).toBeVisible();
    expect(composer()).toBeDisabled();
    expect(
      screen.queryByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).not.toBeInTheDocument();
    expect(source.close).not.toHaveBeenCalled();

    act(() =>
      source.snapshot(
        "active-run",
        freshSnapshot,
        "producer_finished",
        freshSnapshot,
      ),
    );
    expect(screen.getByText("producer_finished")).toBeVisible();
    expect(
      screen.getByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).toHaveAttribute("href", "/runs/active-run");
    expect(
      screen.getByRole("toolbar", { name: en.clerk.followUpActions }),
    ).toBeVisible();
    expect(
      screen.queryByText("Waiting for a run update."),
    ).not.toBeInTheDocument();
    expect(composer()).toBeEnabled();
    expect(source.close).toHaveBeenCalledTimes(1);
  });

  it("releases the local composer on request and fences the stopped stream", async () => {
    renderChat();
    const stopped = await submitQuestion(
      "First policy question",
      "stopped-run",
    );
    act(() => stopped.onerror?.(new Event("error")));
    fireEvent.click(screen.getByRole("button", { name: "Stop tracking" }));
    expect(stopped.close).toHaveBeenCalledTimes(1);
    expect(composer()).toBeEnabled();
    expect(
      screen.queryByRole("toolbar", { name: en.clerk.followUpActions }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).not.toBeInTheDocument();

    const active = await submitQuestion("Another question", "next-run");
    act(() =>
      stopped.snapshot(
        "stopped-run",
        freshSnapshot,
        "late_terminal",
        freshSnapshot,
      ),
    );
    expect(composer()).toBeDisabled();
    expect(screen.queryByText("late_terminal")).not.toBeInTheDocument();
    expect(active.close).not.toHaveBeenCalled();
  });
});
