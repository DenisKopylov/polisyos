import { afterEach, describe, expect, it, vi } from "vitest";

import * as authSession from "@/app/auth/authSession";
import {
  isBearerReviewSocketUrlAllowed,
  WebSocketRealtimeTransport,
} from "@/app/realtime/websocketTransport";
import type {
  ReviewRealtimeClientMessage,
  WebSocketRealtimeSubscriptionRequest,
} from "@/app/realtime/types";

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static negotiatedProtocol: string | null = null;

  onopen: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  protocol: string;
  readyState = MockWebSocket.OPEN;
  readonly sent: string[] = [];
  readonly closeCalls: Array<[number | undefined, string | undefined]> = [];
  readonly requestedProtocols: string | string[] | undefined;

  constructor(
    readonly url: string,
    protocols?: string | string[],
  ) {
    this.requestedProtocols = protocols;
    this.protocol =
      MockWebSocket.negotiatedProtocol ??
      (Array.isArray(protocols) ? (protocols[0] ?? "") : (protocols ?? ""));
  }

  close(code?: number, reason?: string) {
    this.closeCalls.push([code, reason]);
    this.readyState = 3;
  }

  send(data: string) {
    this.sent.push(data);
  }
}

const participant = {
  displayName: "Reviewer One",
  participantId: "reviewer-1",
};

function subscribe(
  request: WebSocketRealtimeSubscriptionRequest,
  handlers: Parameters<WebSocketRealtimeTransport["subscribe"]>[1] = {},
) {
  const sockets: MockWebSocket[] = [];
  class CapturingWebSocket extends MockWebSocket {
    constructor(url: string, protocols?: string | string[]) {
      super(url, protocols);
      sockets.push(this);
    }
  }
  vi.stubGlobal("WebSocket", CapturingWebSocket);
  const subscription = new WebSocketRealtimeTransport().subscribe(
    request,
    handlers,
  );
  const socket = sockets[0];
  if (!socket) throw new Error("The transport did not create a socket");
  return { socket, subscription };
}

afterEach(() => {
  MockWebSocket.negotiatedProtocol = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WebSocketRealtimeTransport", () => {
  it("binds a separate resource in the URL and every client message", () => {
    vi.spyOn(authSession, "readAuthSessionState").mockReturnValue({
      accessToken: null,
      lastError: null,
      refreshedAt: null,
      status: "anonymous",
    });
    const { socket, subscription } = subscribe({
      channel: "review.cursor",
      participant,
      resourceBinding: {
        audience: "reviewer",
        grantId: "grant-1",
        resourceId: "urn:policyos:artifact:review-1",
      },
      reviewId: "review-1",
    });

    const url = new URL(socket.url);
    expect(url.searchParams.get("review_id")).toBe("review-1");
    expect(url.searchParams.get("review_grant_id")).toBe("grant-1");
    expect(url.searchParams.get("resource_id")).toBe(
      "urn:policyos:artifact:review-1",
    );
    expect(url.searchParams.get("audience")).toBe("reviewer");
    expect(url.searchParams.has("grant_id")).toBe(false);

    subscription.send?.({
      audience: "wrong-audience",
      grant_id: "must-not-be-sent",
      grantId: "must-not-be-sent",
      resource_id: "urn:wrong-resource",
      review_grant_id: "must-not-be-sent",
      review_id: "wrong-review",
      type: "cursor.update",
      x: 0.4,
      y: 0.6,
    } as unknown as ReviewRealtimeClientMessage);

    expect(socket.sent).toHaveLength(1);
    expect(JSON.parse(socket.sent[0] ?? "")).toEqual({
      audience: "reviewer",
      resource_id: "urn:policyos:artifact:review-1",
      review_id: "review-1",
      type: "cursor.update",
      x: 0.4,
      y: 0.6,
    });
  });

  it("sends one bearer login frame after protocol and credential checks", () => {
    const bearer = "private-bearer-value";
    vi.spyOn(authSession, "readAuthSessionState").mockReturnValue({
      accessToken: bearer,
      lastError: null,
      refreshedAt: 1,
      status: "authenticated",
    });
    vi.spyOn(
      authSession,
      "readAuthSessionCredentialGeneration",
    ).mockReturnValue(8);
    const onOpen = vi.fn();
    const { socket, subscription } = subscribe(
      {
        channel: "review.presence",
        participant,
        reviewId: "review-1",
      },
      { onOpen },
    );

    expect(socket.requestedProtocols).toBe("policyos.review.v1");
    expect(socket.url).not.toContain(bearer);
    expect(String(socket.requestedProtocols)).not.toContain(bearer);
    expect(isBearerReviewSocketUrlAllowed(socket.url)).toBe(true);

    socket.onopen?.(new Event("open"));
    expect(socket.sent).toEqual([
      JSON.stringify({
        type: "review.authenticate",
        access_token: bearer,
      }),
    ]);
    expect(onOpen).toHaveBeenCalledOnce();

    subscription.send?.({
      type: "presence.heartbeat",
      access_token: "must-not-be-sent-after-login",
    } as unknown as ReviewRealtimeClientMessage);
    expect(JSON.parse(socket.sent[1] ?? "")).toEqual({
      type: "presence.heartbeat",
    });
  });

  it("refuses a non-loopback ws URL when a bearer is present", () => {
    expect(isBearerReviewSocketUrlAllowed("wss://runtime.example/review")).toBe(
      true,
    );
    expect(isBearerReviewSocketUrlAllowed("ws://localhost:8000/review")).toBe(
      true,
    );
    expect(isBearerReviewSocketUrlAllowed("ws://127.0.0.2:8000/review")).toBe(
      true,
    );
    expect(isBearerReviewSocketUrlAllowed("ws://[::1]:8000/review")).toBe(true);
    expect(isBearerReviewSocketUrlAllowed("ws://runtime.example/review")).toBe(
      false,
    );
  });

  it("does not send a bearer if the negotiated protocol or credential changed", () => {
    const bearer = "private-bearer-value";
    vi.spyOn(authSession, "readAuthSessionState").mockReturnValue({
      accessToken: bearer,
      lastError: null,
      refreshedAt: 1,
      status: "authenticated",
    });
    vi.spyOn(authSession, "readAuthSessionCredentialGeneration")
      .mockReturnValueOnce(8)
      .mockReturnValue(9);
    MockWebSocket.negotiatedProtocol = "unexpected.protocol";
    const onOpen = vi.fn();
    const onError = vi.fn();
    const { socket } = subscribe(
      {
        channel: "review.presence",
        participant,
        reviewId: "review-1",
      },
      { onError, onOpen },
    );

    socket.onopen?.(new Event("open"));
    expect(socket.sent).toEqual([]);
    expect(socket.closeCalls).toEqual([
      [4401, "Review authentication protocol was not negotiated"],
    ]);
    expect(onOpen).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledOnce();

    MockWebSocket.negotiatedProtocol = null;
    const changedCredential = vi.spyOn(
      authSession,
      "readAuthSessionCredentialGeneration",
    );
    changedCredential.mockReset().mockReturnValueOnce(10).mockReturnValue(11);
    const changed = subscribe(
      {
        channel: "review.presence",
        participant,
        reviewId: "review-2",
      },
      { onOpen },
    );
    changed.socket.onopen?.(new Event("open"));
    expect(changed.socket.sent).toEqual([]);
    expect(changed.socket.closeCalls).toEqual([
      [4401, "Review session changed during connection"],
    ]);
    expect(onOpen).toHaveBeenCalledTimes(0);
  });

  it("keeps an ordinary room unbound without bearer login", () => {
    vi.spyOn(authSession, "readAuthSessionState").mockReturnValue({
      accessToken: null,
      lastError: null,
      refreshedAt: null,
      status: "anonymous",
    });
    const { socket, subscription } = subscribe({
      channel: "review.presence",
      participant,
      reviewId: "ordinary-review",
    });

    const url = new URL(socket.url);
    expect(url.searchParams.get("review_id")).toBe("ordinary-review");
    expect(url.searchParams.has("review_grant_id")).toBe(false);
    expect(url.searchParams.has("resource_id")).toBe(false);
    expect(url.searchParams.has("audience")).toBe(false);
    expect(socket.requestedProtocols).toBeUndefined();

    subscription.send?.({ type: "presence.heartbeat" });
    expect(socket.sent).toEqual(['{"type":"presence.heartbeat"}']);
  });
});
