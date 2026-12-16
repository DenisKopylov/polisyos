import { useRef } from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ReviewPresenceSummary } from "@/app/realtime/ReviewCollaborationIndicators";
import { WebSocketRealtimeTransport } from "@/app/realtime/websocketTransport";
import { renderWithProviders } from "@/test/render";
import { useReviewCollaborationSurface } from "./useReviewCollaborationSurface";

const subscribeMock = vi.fn();
const handlersByChannel = new Map<
  string,
  Parameters<typeof subscribeMock>[1]
>();

vi.mock("@/app/realtime/realtimeClient", () => ({
  getRealtimeClient: () => ({
    subscribe: subscribeMock,
  }),
}));

function SurfaceProbe() {
  const ref = useRef<HTMLButtonElement>(null);
  const collaboration = useReviewCollaborationSurface({
    enabled: true,
    reviewId: "review-1",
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
    </>
  );
}

describe("useReviewCollaborationSurface", () => {
  beforeEach(() => {
    subscribeMock.mockReset();
    handlersByChannel.clear();
  });

  it("separates connection, snapshot, and confirmed participant states", async () => {
    subscribeMock.mockImplementation((request, handlers) => {
      handlersByChannel.set(request.channel, handlers);
      return { close: vi.fn(), send: vi.fn() };
    });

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
        data: JSON.stringify({
          channel: "review.presence",
          participants: [],
          review_id: "another-review",
          type: "presence.snapshot",
        }),
      } as MessageEvent<string>);
    });
    expect(
      screen.getByText("Connected, waiting for a participant snapshot"),
    ).toBeVisible();

    act(() => {
      onMessage?.({
        data: JSON.stringify({
          channel: "review.presence",
          participants: [],
          review_id: "review-1",
          type: "presence.snapshot",
        }),
      } as MessageEvent<string>);
    });
    expect(screen.getByText("Live review")).toBeVisible();
    expect(screen.getByText("0 confirmed participants")).toBeVisible();

    act(() => {
      onMessage?.({
        data: JSON.stringify({
          channel: "review.presence",
          participants: [
            {
              accent_color: "#aabbcc",
              display_name: "Reviewer One",
              last_seen_at: "2026-11-29T20:00:00Z",
              participant_id: "reviewer-1",
              session_count: 1,
            },
          ],
          review_id: "review-1",
          type: "presence.snapshot",
        }),
      } as MessageEvent<string>);
    });
    expect(screen.getByText("1 confirmed participant")).toBeVisible();
    expect(screen.getByText("Reviewer One")).toBeVisible();

    act(() => {
      onMessage?.({
        data: JSON.stringify({
          channel: "review.presence",
          participants: [
            {
              accent_color: "#aabbcc",
              display_name: "Reviewer One",
              last_seen_at: "2026-11-29T20:00:00Z",
              participant_id: "reviewer-1",
              session_count: 1,
            },
            {
              accent_color: "#ccbbaa",
              display_name: "Reviewer Two",
              last_seen_at: "2026-11-29T20:00:01Z",
              participant_id: "reviewer-2",
              session_count: 2,
            },
          ],
          review_id: "review-1",
          type: "presence.snapshot",
        }),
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
    subscribeMock.mockImplementation((request, handlers) => {
      handlersByChannel.set(request.channel, handlers);
      return { close: vi.fn(), send: vi.fn() };
    });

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
});
