import { useRef } from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  ReviewCursorLayer,
  ReviewLockNotice,
  ReviewPresenceSummary,
} from "@/app/realtime/ReviewCollaborationIndicators";
import { setAuthAccessToken } from "@/app/auth/authSession";
import { WebSocketRealtimeTransport } from "@/app/realtime/websocketTransport";
import type {
  RealtimeSubscriptionHandlers,
  ReviewResourceBinding,
  WebSocketRealtimeSubscriptionRequest,
} from "@/app/realtime/types";
import { renderWithProviders } from "@/test/render";
import { useReviewCollaborationSurface } from "./useReviewCollaborationSurface";

const { currentUser, subscribeMock } = vi.hoisted(() => ({
  currentUser: {
    display_name: "Test Analyst" as string,
    user_id: "test-analyst" as string,
  },
  subscribeMock: vi.fn(),
}));

const handlersByChannel = new Map<string, RealtimeSubscriptionHandlers>();
type CapturedSubscription = {
  close: () => void;
  handlers: RealtimeSubscriptionHandlers;
  request: WebSocketRealtimeSubscriptionRequest;
};
const capturedSubscriptions: CapturedSubscription[] = [];

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();
  return {
    ...actual,
    useAuthz: () => ({ user: currentUser }),
  };
});

vi.mock("@/app/realtime/realtimeClient", () => ({
  getRealtimeClient: () => ({
    subscribe: subscribeMock,
  }),
}));

const RESOURCE_A: ReviewResourceBinding = {
  audience: "reviewer",
  grantId: "grant-a",
  resourceId: "urn:policyos:artifact:review-a",
};
const RESOURCE_B: ReviewResourceBinding = {
  audience: "reviewer",
  grantId: "grant-b",
  resourceId: "urn:policyos:artifact:review-b",
};

function SessionSurfaceProbe() {
  const collaboration = useReviewCollaborationSurface({
    enabled: true,
    resourceBinding: RESOURCE_A,
    reviewId: "review-1",
  });
  return (
    <div data-testid="session-participants">
      {collaboration.participants?.map((item) => item.displayName).join(",") ??
        "no-snapshot"}
    </div>
  );
}

function SurfaceProbe({
  resourceBinding,
  reviewId = "review-1",
}: {
  resourceBinding?: ReviewResourceBinding;
  reviewId?: string;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const collaboration = useReviewCollaborationSurface({
    enabled: true,
    resourceBinding,
    reviewId,
    runId: "run-1",
    surfaceRef: ref,
  });

  return (
    <>
      <button ref={ref} data-testid="review-surface" type="button">
        review surface
      </button>
      <ReviewPresenceSummary
        connectionError={collaboration.connectionError}
        participants={collaboration.participants}
        status={collaboration.status}
      />
      <ReviewLockNotice lock={collaboration.lock} />
      <ReviewCursorLayer cursors={collaboration.cursors} />
    </>
  );
}

function captureSubscriptions() {
  subscribeMock.mockImplementation((request, handlers) => {
    const close = vi.fn();
    handlersByChannel.set(request.channel, handlers);
    capturedSubscriptions.push({
      close,
      handlers,
      request: request as WebSocketRealtimeSubscriptionRequest,
    });
    return { close, send: vi.fn() };
  });
}

function sendSnapshot(handlers: RealtimeSubscriptionHandlers, value: unknown) {
  handlers.onMessage?.({
    data: JSON.stringify(value) ?? "",
  } as MessageEvent<string>);
}

function scopeFields(
  resourceBinding: ReviewResourceBinding,
  reviewId = "review-1",
) {
  return {
    audience: resourceBinding.audience,
    resource_id: resourceBinding.resourceId,
    review_id: reviewId,
  };
}

function presenceSnapshot(
  reviewId: string,
  participants: Array<Record<string, unknown>>,
  resourceBinding?: ReviewResourceBinding,
) {
  return {
    channel: "review.presence",
    participants,
    ...(resourceBinding
      ? scopeFields(resourceBinding, reviewId)
      : { review_id: reviewId }),
    type: "presence.snapshot",
  };
}

function cursorSnapshot(
  reviewId: string,
  cursors: Array<Record<string, unknown>>,
  resourceBinding?: ReviewResourceBinding,
) {
  return {
    channel: "review.cursor",
    cursors,
    ...(resourceBinding
      ? scopeFields(resourceBinding, reviewId)
      : { review_id: reviewId }),
    type: "cursor.snapshot",
  };
}

function lockSnapshot(
  reviewId: string,
  lock: Record<string, unknown> | null,
  resourceBinding?: ReviewResourceBinding,
) {
  return {
    channel: "review.lock",
    lock,
    ...(resourceBinding
      ? scopeFields(resourceBinding, reviewId)
      : { review_id: reviewId }),
    type: "lock.snapshot",
  };
}

function presenceParticipant(participantId: string, displayName: string) {
  return {
    accent_color: "#aabbcc",
    display_name: displayName,
    last_seen_at: "2026-11-29T20:00:00Z",
    participant_id: participantId,
    session_count: 1,
  };
}

describe("useReviewCollaborationSurface", () => {
  beforeEach(() => {
    setAuthAccessToken(null);
    subscribeMock.mockReset();
    handlersByChannel.clear();
    capturedSubscriptions.length = 0;
    currentUser.user_id = "test-analyst";
    currentUser.display_name = "Test Analyst";
  });

  it("separates connection, snapshot, and confirmed participant states", async () => {
    captureSubscriptions();

    renderWithProviders(<SurfaceProbe />);

    expect(await screen.findByText("Connecting review stream")).toBeVisible();
    expect(screen.getByText("Participant count unavailable")).toBeVisible();

    act(() => {
      handlersByChannel.get("review.presence")?.onOpen?.(new Event("open"));
    });
    expect(
      screen.getByText("Connected, waiting for a participant snapshot"),
    ).toBeVisible();

    const onMessage = handlersByChannel.get("review.presence")?.onMessage;
    expect(onMessage).toBeDefined();

    act(() => {
      onMessage?.({
        data: JSON.stringify(presenceSnapshot("another-review", [])) ?? "",
      } as MessageEvent<string>);
    });
    expect(
      screen.getByText("Connected, waiting for a participant snapshot"),
    ).toBeVisible();

    act(() => {
      onMessage?.({
        data: JSON.stringify(presenceSnapshot("review-1", [])) ?? "",
      } as MessageEvent<string>);
    });
    expect(screen.getByText("Live review")).toBeVisible();
    expect(screen.getByText("0 confirmed participants")).toBeVisible();

    act(() => {
      onMessage?.({
        data:
          JSON.stringify(
            presenceSnapshot("review-1", [
              presenceParticipant("reviewer-1", "Reviewer One"),
            ]),
          ) ?? "",
      } as MessageEvent<string>);
    });
    expect(screen.getByText("1 confirmed participant")).toBeVisible();
    expect(screen.getByText("Reviewer One")).toBeVisible();

    act(() => {
      onMessage?.({
        data:
          JSON.stringify(
            presenceSnapshot("review-1", [
              presenceParticipant("reviewer-1", "Reviewer One"),
              presenceParticipant("reviewer-2", "Reviewer Two"),
            ]),
          ) ?? "",
      } as MessageEvent<string>);
    });
    expect(screen.getByText("2 confirmed participants")).toBeVisible();
    expect(screen.getByText("Reviewer Two")).toBeVisible();

    act(() => {
      handlersByChannel.get("review.presence")?.onClose?.(new Event("close"));
    });
    expect(screen.getByText("Review stream disconnected")).toBeVisible();
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.queryByText("2 confirmed participants")).toBeNull();
  });

  it("keeps a connection failure separate from the disconnected status", async () => {
    captureSubscriptions();

    renderWithProviders(<SurfaceProbe />);
    await screen.findByText("Connecting review stream");

    const presenceHandlers = handlersByChannel.get("review.presence");
    act(() => {
      presenceHandlers?.onError?.(new Event("error"));
      presenceHandlers?.onClose?.(new Event("close"));
    });

    expect(screen.getByText("Review stream disconnected")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not connect to the review stream",
    );
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
  });

  it("routes engagement and departure through each live subscription", () => {
    const messages: [string, string][] = [];
    const closed: string[] = [];
    class Socket {
      static OPEN = 1;
      readyState = Socket.OPEN;
      readonly channel: string;

      constructor(url: string) {
        this.channel = new URL(url).searchParams.get("channel") ?? "";
      }

      send(data: string) {
        const message = JSON.parse(data) as { type: string };
        messages.push([this.channel, message.type]);
      }

      close() {
        closed.push(this.channel);
        this.readyState = 3;
      }
    }

    vi.stubGlobal("WebSocket", Socket);
    vi.useFakeTimers();
    try {
      const transport = new WebSocketRealtimeTransport();
      subscribeMock.mockImplementation(transport.subscribe.bind(transport));
      const { unmount } = renderWithProviders(<SurfaceProbe />);
      const surface = screen.getByTestId("review-surface");
      fireEvent.mouseEnter(surface);
      act(() => {
        vi.advanceTimersByTime(10_000);
      });
      fireEvent.mouseLeave(surface);
      expect(messages).toEqual([
        ["review.lock", "lock.acquire"],
        ["review.presence", "presence.heartbeat"],
        ["review.lock", "lock.renew"],
        ["review.cursor", "cursor.leave"],
        ["review.lock", "lock.release"],
      ]);
      unmount();
      expect(new Set(closed)).toEqual(
        new Set(["review.cursor", "review.lock", "review.presence"]),
      );
      act(() => {
        vi.advanceTimersByTime(10_000);
      });
      expect(messages).toHaveLength(5);
    } finally {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });

  it("throttles cursor updates and avoids layout reads on every mouse move", () => {
    const sendByChannel = new Map<string, ReturnType<typeof vi.fn>>();
    const frameQueue: FrameRequestCallback[] = [];

    subscribeMock.mockImplementation((request, handlers) => {
      const send = vi.fn();
      sendByChannel.set(request.channel, send);
      handlersByChannel.set(request.channel, handlers);
      if (request.channel === "review.presence") {
        handlers.onOpen?.(new Event("open"));
      }
      return { close: vi.fn(), send };
    });
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      frameQueue.push(callback);
      return frameQueue.length;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(
      () => undefined,
    );

    const rectSpy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockReturnValue({
        bottom: 100,
        height: 100,
        left: 0,
        right: 100,
        top: 0,
        width: 100,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      } as DOMRect);

    renderWithProviders(<SurfaceProbe />);

    const surface = screen.getByTestId("review-surface");
    fireEvent.mouseEnter(surface);

    const rectCallsAfterEnter = rectSpy.mock.calls.length;
    const cursorSend = sendByChannel.get("review.cursor");
    const lockSend = sendByChannel.get("review.lock");

    expect(lockSend).toHaveBeenCalledWith({ type: "lock.acquire" });

    fireEvent.mouseMove(surface, { clientX: 40, clientY: 50 });
    frameQueue.shift()?.(16);
    fireEvent.mouseMove(surface, { clientX: 40, clientY: 50 });
    frameQueue.shift()?.(32);
    fireEvent.mouseMove(surface, { clientX: 80, clientY: 70 });
    frameQueue.shift()?.(48);

    expect(cursorSend).toHaveBeenCalledTimes(2);
    expect(cursorSend).toHaveBeenNthCalledWith(1, {
      type: "cursor.update",
      x: 0.4,
      y: 0.5,
    });
    expect(cursorSend).toHaveBeenNthCalledWith(2, {
      type: "cursor.update",
      x: 0.8,
      y: 0.7,
    });
    expect(rectSpy.mock.calls.length).toBe(rectCallsAfterEnter);
  });

  it("requires the exact review and resource scope on presence, cursor, and lock", () => {
    captureSubscriptions();

    renderWithProviders(<SurfaceProbe resourceBinding={RESOURCE_A} />);

    expect(capturedSubscriptions).toHaveLength(3);
    expect(
      capturedSubscriptions.map((subscription) => subscription.request.channel),
    ).toEqual(["review.presence", "review.cursor", "review.lock"]);
    for (const subscription of capturedSubscriptions) {
      expect(subscription.request.resourceBinding).toEqual(RESOURCE_A);
    }

    const presence = handlersByChannel.get("review.presence");
    const cursor = handlersByChannel.get("review.cursor");
    const lock = handlersByChannel.get("review.lock");
    expect(presence).toBeDefined();
    expect(cursor).toBeDefined();
    expect(lock).toBeDefined();

    act(() => {
      sendSnapshot(
        presence!,
        presenceSnapshot(
          "wrong-review",
          [presenceParticipant("foreign-presence", "Wrong Review Presence")],
          RESOURCE_A,
        ),
      );
      sendSnapshot(
        cursor!,
        cursorSnapshot(
          "review-1",
          [
            {
              accent_color: "#ccbbdd",
              display_name: "Wrong Resource Cursor",
              participant_id: "foreign-cursor",
              updated_at: "2026-11-29T20:00:00Z",
              x: 0.3,
              y: 0.4,
            },
          ],
          RESOURCE_B,
        ),
      );
      sendSnapshot(
        lock!,
        lockSnapshot(
          "review-1",
          {
            accent_color: "#ccbbaa",
            acquired_at: "2026-11-29T20:00:00Z",
            display_name: "Wrong Review Lock",
            expires_at: "2026-11-29T21:00:00Z",
            participant_id: "foreign-lock",
          },
          { ...RESOURCE_A, audience: "another-audience" },
        ),
      );
    });

    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.queryByText("Wrong Review Presence")).toBeNull();
    expect(screen.queryByText("Wrong Resource Cursor")).toBeNull();
    expect(screen.queryByText("Wrong Review Lock")).toBeNull();

    act(() => {
      sendSnapshot(
        presence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("bound-presence", "Bound Participant")],
          RESOURCE_A,
        ),
      );
      sendSnapshot(
        cursor!,
        cursorSnapshot(
          "review-1",
          [
            {
              accent_color: "#aabbcc",
              display_name: "Bound Cursor",
              participant_id: "bound-cursor",
              updated_at: "2026-11-29T20:00:00Z",
              x: 0.3,
              y: 0.4,
            },
          ],
          RESOURCE_A,
        ),
      );
      sendSnapshot(
        lock!,
        lockSnapshot(
          "review-1",
          {
            accent_color: "#ccbbaa",
            acquired_at: "2026-11-29T20:00:00Z",
            display_name: "Bound Lock Owner",
            expires_at: "2026-11-29T21:00:00Z",
            participant_id: "bound-lock",
          },
          RESOURCE_A,
        ),
      );
    });

    expect(screen.getByText("Bound Participant")).toBeVisible();
    expect(screen.getByText("Bound Cursor")).toBeVisible();
    expect(
      screen.getByText("Bound Lock Owner is reviewing this surface"),
    ).toBeVisible();

    act(() => {
      sendSnapshot(presence!, {
        ...presenceSnapshot(
          "review-1",
          [
            presenceParticipant(
              "foreign-presence",
              "Foreign Resource Participant",
            ),
          ],
          RESOURCE_B,
        ),
        grant_id: "must-not-be-in-a-snapshot",
      });
      sendSnapshot(
        cursor!,
        cursorSnapshot(
          "review-1",
          [
            {
              accent_color: "#ccbbdd",
              display_name: "Foreign Resource Cursor",
              participant_id: "foreign-cursor",
              updated_at: "2026-11-29T20:00:01Z",
              x: 0.8,
              y: 0.9,
            },
          ],
          RESOURCE_B,
        ),
      );
      sendSnapshot(
        lock!,
        lockSnapshot(
          "review-1",
          {
            accent_color: "#ddccbb",
            acquired_at: "2026-11-29T20:00:01Z",
            display_name: "Foreign Resource Lock",
            expires_at: "2026-11-29T21:00:00Z",
            participant_id: "foreign-lock",
          },
          RESOURCE_B,
        ),
      );
    });

    expect(screen.getByText("Bound Participant")).toBeVisible();
    expect(screen.getByText("Bound Cursor")).toBeVisible();
    expect(
      screen.getByText("Bound Lock Owner is reviewing this surface"),
    ).toBeVisible();
    expect(screen.queryByText("Foreign Resource Participant")).toBeNull();
    expect(screen.queryByText("Foreign Resource Cursor")).toBeNull();
    expect(
      screen.queryByText("Foreign Resource Lock is reviewing this surface"),
    ).toBeNull();

    act(() => {
      lock?.onClose?.(
        new CloseEvent("close", {
          code: 4403,
          reason: "Review authorization denied",
        }),
      );
    });

    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.getByText("Review stream disconnected")).toBeVisible();
    expect(screen.queryByText("Bound Participant")).toBeNull();
    expect(screen.queryByText("Bound Cursor")).toBeNull();
    expect(
      screen.queryByText("Bound Lock Owner is reviewing this surface"),
    ).toBeNull();

    act(() => {
      sendSnapshot(
        presence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("late-reviewer", "Late Refused Snapshot")],
          RESOURCE_A,
        ),
      );
    });
    expect(screen.queryByText("Late Refused Snapshot")).toBeNull();
  });

  it("discards a late snapshot when credentials change for the same participant", () => {
    captureSubscriptions();
    renderWithProviders(<SurfaceProbe resourceBinding={RESOURCE_A} />);
    const old = capturedSubscriptions.slice(0, 3);
    const stale = presenceSnapshot(
      "review-1",
      [presenceParticipant("reader", "Earlier session")],
      RESOURCE_A,
    );
    act(() => sendSnapshot(old[0]!.handlers, stale));
    expect(screen.getByText("Earlier session")).toBeVisible();
    act(() => setAuthAccessToken("synthetic-next-session"));
    for (const subscription of old)
      expect(subscription.close).toHaveBeenCalledOnce();
    expect(capturedSubscriptions).toHaveLength(6);
    act(() => sendSnapshot(old[0]!.handlers, stale));
    expect(screen.queryByText("Earlier session")).toBeNull();
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
  });

  it("ignores a delayed disconnect after returning to the same room", () => {
    captureSubscriptions();
    const view = renderWithProviders(
      <SurfaceProbe resourceBinding={RESOURCE_A} />,
    );
    const first = capturedSubscriptions[0]!.handlers;
    view.rerender(<SurfaceProbe resourceBinding={RESOURCE_B} />);
    view.rerender(<SurfaceProbe resourceBinding={RESOURCE_A} />);
    const current = capturedSubscriptions[6]!.handlers;
    act(() =>
      sendSnapshot(
        current,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("return", "Current visit")],
          RESOURCE_A,
        ),
      ),
    );
    expect(screen.getByText("Current visit")).toBeVisible();
    act(() => first.onClose?.(new Event("close")));
    expect(screen.getByText("Current visit")).toBeVisible();
  });

  it("withdraws old results when the resource or participant changes", () => {
    captureSubscriptions();

    const view = renderWithProviders(
      <SurfaceProbe resourceBinding={RESOURCE_A} />,
    );
    const firstResourceSubscriptions = capturedSubscriptions.slice(0, 3);
    const firstPresence = firstResourceSubscriptions[0]?.handlers;
    expect(firstPresence).toBeDefined();

    act(() => {
      sendSnapshot(
        firstPresence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("reviewer-a", "Resource A Participant")],
          RESOURCE_A,
        ),
      );
    });
    expect(screen.getByText("Resource A Participant")).toBeVisible();

    view.rerender(<SurfaceProbe resourceBinding={RESOURCE_B} />);
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.queryByText("Resource A Participant")).toBeNull();
    for (const subscription of firstResourceSubscriptions) {
      expect(subscription.close).toHaveBeenCalledOnce();
    }
    const secondResourceSubscriptions = capturedSubscriptions.slice(3, 6);
    expect(secondResourceSubscriptions).toHaveLength(3);
    for (const subscription of secondResourceSubscriptions) {
      expect(subscription.request.resourceBinding).toEqual(RESOURCE_B);
    }

    act(() => {
      sendSnapshot(
        firstPresence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("reviewer-a", "Stale Resource A Participant")],
          RESOURCE_A,
        ),
      );
    });
    expect(screen.queryByText("Stale Resource A Participant")).toBeNull();

    const secondPresence = secondResourceSubscriptions[0]?.handlers;
    expect(secondPresence).toBeDefined();
    act(() => {
      sendSnapshot(
        secondPresence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("reviewer-b", "Resource B Participant")],
          RESOURCE_B,
        ),
      );
    });
    expect(screen.getByText("Resource B Participant")).toBeVisible();

    currentUser.user_id = "second-reviewer";
    currentUser.display_name = "Second Reviewer";
    view.rerender(<SurfaceProbe resourceBinding={RESOURCE_B} />);
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.queryByText("Resource B Participant")).toBeNull();
    for (const subscription of secondResourceSubscriptions) {
      expect(subscription.close).toHaveBeenCalledOnce();
    }
    const secondParticipantSubscriptions = capturedSubscriptions.slice(6, 9);
    expect(secondParticipantSubscriptions).toHaveLength(3);
    for (const subscription of secondParticipantSubscriptions) {
      expect(subscription.request.participant.participantId).toBe(
        "second-reviewer",
      );
      expect(subscription.request.resourceBinding).toEqual(RESOURCE_B);
    }

    act(() => {
      sendSnapshot(
        secondPresence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("reviewer-b", "Stale Participant Snapshot")],
          RESOURCE_B,
        ),
      );
    });
    expect(screen.queryByText("Stale Participant Snapshot")).toBeNull();

    const secondParticipantPresence =
      secondParticipantSubscriptions[0]?.handlers;
    expect(secondParticipantPresence).toBeDefined();
    act(() => {
      sendSnapshot(
        secondParticipantPresence!,
        presenceSnapshot(
          "review-1",
          [presenceParticipant("reviewer-c", "Second Participant Snapshot")],
          RESOURCE_B,
        ),
      );
    });
    expect(screen.getByText("Second Participant Snapshot")).toBeVisible();
  });
});
