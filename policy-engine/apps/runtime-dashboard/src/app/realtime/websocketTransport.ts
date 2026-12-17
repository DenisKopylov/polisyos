import {
  readAuthSessionCredentialGeneration,
  readAuthSessionState,
} from "@/app/auth/authSession";
import { buildRuntimeWebSocketUrl } from "@/api/url";
import type {
  RealtimeSubscription,
  RealtimeSubscriptionHandlers,
  RealtimeTransport,
  ReviewRealtimeClientMessage,
  WebSocketRealtimeSubscriptionRequest,
} from "@/app/realtime/types";

const REVIEW_AUTH_SUBPROTOCOL = "policyos.review.v1";

function resolveWebSocketUrl(request: WebSocketRealtimeSubscriptionRequest) {
  return buildRuntimeWebSocketUrl("/api/v1/review/live", {
    accent_color: request.participant.accentColor ?? undefined,
    audience: request.resourceBinding?.audience,
    channel: request.channel,
    display_name: request.participant.displayName,
    participant_id: request.participant.participantId,
    resource_id: request.resourceBinding?.resourceId,
    review_grant_id: request.resourceBinding?.grantId,
    review_id: request.reviewId,
    run_id: request.runId ?? undefined,
  });
}

export function isBearerReviewSocketUrlAllowed(value: string) {
  try {
    const resolved = new URL(
      value,
      typeof window !== "undefined" ? window.location.href : "http://localhost",
    );
    if (resolved.protocol === "wss:") return true;
    if (resolved.protocol !== "ws:") return false;

    const hostname = resolved.hostname
      .toLowerCase()
      .replace(/^\[/u, "")
      .replace(/\]$/u, "");
    if (hostname === "localhost" || hostname.endsWith(".localhost")) {
      return true;
    }
    if (hostname === "::1") return true;

    const octets = hostname.split(".");
    return (
      octets.length === 4 &&
      octets[0] === "127" &&
      octets
        .slice(1)
        .every((octet) => /^\d{1,3}$/u.test(octet) && Number(octet) <= 255)
    );
  } catch {
    return false;
  }
}

function prepareClientMessage(
  payload: ReviewRealtimeClientMessage,
  request: WebSocketRealtimeSubscriptionRequest,
) {
  let message: ReviewRealtimeClientMessage;
  switch (payload.type) {
    case "cursor.update":
      if (!Number.isFinite(payload.x) || !Number.isFinite(payload.y))
        return null;
      message = { type: payload.type, x: payload.x, y: payload.y };
      break;
    case "cursor.leave":
    case "lock.acquire":
    case "lock.release":
    case "lock.renew":
    case "presence.heartbeat":
      message = { type: payload.type };
      break;
    default:
      return null;
  }

  const binding = request.resourceBinding;
  if (!binding) return message;
  return {
    ...message,
    audience: binding.audience,
    resource_id: binding.resourceId,
    review_id: request.reviewId,
  };
}

class WebSocketSubscription implements RealtimeSubscription {
  private authenticated: boolean;

  constructor(
    private readonly socket: WebSocket,
    private readonly request: WebSocketRealtimeSubscriptionRequest,
    requiresAuthentication: boolean,
  ) {
    this.authenticated = !requiresAuthentication;
  }

  markAuthenticated() {
    this.authenticated = true;
  }

  close() {
    if (
      this.socket.readyState === WebSocket.CONNECTING ||
      this.socket.readyState === WebSocket.OPEN
    ) {
      this.socket.close();
    }
  }

  send(payload: ReviewRealtimeClientMessage) {
    if (this.socket.readyState !== WebSocket.OPEN || !this.authenticated) {
      return;
    }
    const message = prepareClientMessage(payload, this.request);
    if (message === null) return;
    this.socket.send(JSON.stringify(message));
  }
}

export class WebSocketRealtimeTransport implements RealtimeTransport<WebSocketRealtimeSubscriptionRequest> {
  subscribe(
    request: WebSocketRealtimeSubscriptionRequest,
    handlers: RealtimeSubscriptionHandlers,
  ): RealtimeSubscription {
    if (typeof WebSocket === "undefined") {
      throw new Error("WebSocket is not available in this environment");
    }

    const url = resolveWebSocketUrl(request);
    const accessToken = readAuthSessionState().accessToken;
    const credentialGeneration = readAuthSessionCredentialGeneration();
    if (accessToken !== null && !isBearerReviewSocketUrlAllowed(url)) {
      handlers.onError?.(new Event("error"));
      return { close: () => undefined };
    }

    const socket =
      accessToken === null
        ? new WebSocket(url)
        : new WebSocket(url, REVIEW_AUTH_SUBPROTOCOL);
    const subscription = new WebSocketSubscription(
      socket,
      request,
      accessToken !== null,
    );
    let authenticationFrameSent = false;

    socket.onopen = (event) => {
      if (accessToken !== null) {
        if (
          authenticationFrameSent ||
          socket.protocol !== REVIEW_AUTH_SUBPROTOCOL
        ) {
          handlers.onError?.(new Event("error"));
          socket.close(
            4401,
            "Review authentication protocol was not negotiated",
          );
          return;
        }
        if (
          readAuthSessionCredentialGeneration() !== credentialGeneration ||
          readAuthSessionState().accessToken !== accessToken
        ) {
          handlers.onError?.(new Event("error"));
          socket.close(4401, "Review session changed during connection");
          return;
        }

        socket.send(
          JSON.stringify({
            type: "review.authenticate",
            access_token: accessToken,
          }),
        );
        authenticationFrameSent = true;
        subscription.markAuthenticated();
      }
      handlers.onOpen?.(event);
    };
    socket.onclose = (event) => {
      handlers.onClose?.(event);
    };
    socket.onerror = (event) => {
      handlers.onError?.(event);
    };
    socket.onmessage = (event) => {
      if (accessToken !== null && !authenticationFrameSent) return;
      handlers.onMessage?.({
        data: event.data,
        lastEventId: "",
      } as MessageEvent<string>);
    };

    return subscription;
  }
}

let sharedWebSocketTransport: WebSocketRealtimeTransport | null = null;

export function getWebSocketRealtimeTransport() {
  if (!sharedWebSocketTransport) {
    sharedWebSocketTransport = new WebSocketRealtimeTransport();
  }
  return sharedWebSocketTransport;
}

/** Reset the shared singleton — useful for tests and HMR. */
export function resetWebSocketRealtimeTransport() {
  sharedWebSocketTransport = null;
}
