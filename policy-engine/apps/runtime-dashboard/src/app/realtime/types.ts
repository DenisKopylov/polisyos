export type RealtimeChannel =
  | "review.cursor"
  | "review.lock"
  | "review.presence"
  | "runs.byId"
  | "runs.global";

export type RealtimeEvent = MessageEvent<string>;

export type RealtimeSubscription = {
  close: () => void;
  send?: (payload: ReviewRealtimeClientMessage) => void;
};

export type RealtimeParticipant = {
  accentColor?: string | null;
  displayName: string;
  participantId: string;
};

export type ReviewResourceBinding = {
  audience: string;
  grantId: string;
  resourceId: string;
};

export type RealtimeSubscriptionHandlers = {
  onClose?: (event: CloseEvent | Event) => void;
  onError?: (event: Event) => void;
  onMessage?: (event: RealtimeEvent) => void;
  onOpen?: (event: Event) => void;
};

type RealtimeSubscriptionRequestBase<TChannel extends RealtimeChannel> = {
  channel: TChannel;
  cursor?: string | null;
};

export type RunsRealtimeSubscriptionRequest =
  | RealtimeSubscriptionRequestBase<"runs.global">
  | (RealtimeSubscriptionRequestBase<"runs.byId"> & {
      runId: string;
    });

export type ReviewRealtimeSubscriptionRequest = RealtimeSubscriptionRequestBase<
  "review.cursor" | "review.lock" | "review.presence"
> & {
  participant: RealtimeParticipant;
  resourceBinding?: ReviewResourceBinding;
  reviewId: string;
  runId?: string;
};

export type WebSocketRealtimeSubscriptionRequest =
  ReviewRealtimeSubscriptionRequest;

export type RealtimeSubscriptionRequest =
  | RunsRealtimeSubscriptionRequest
  | WebSocketRealtimeSubscriptionRequest;

export type ReviewRealtimeClientMessage =
  | { type: "cursor.leave" }
  | { type: "cursor.update"; x: number; y: number }
  | { type: "lock.acquire" | "lock.release" | "lock.renew" }
  | { type: "presence.heartbeat" };

type ReviewSnapshotScope =
  | { audience?: never; resource_id?: never; review_id: string }
  | { audience: string; resource_id: string; review_id: string };

export type ReviewPresenceSnapshot = ReviewSnapshotScope & {
  channel: "review.presence";
  participants: Array<{
    accent_color: string;
    display_name: string;
    last_seen_at: string;
    participant_id: string;
    session_count: number;
  }>;
  type: "presence.snapshot";
};

export type ReviewCursorSnapshot = ReviewSnapshotScope & {
  channel: "review.cursor";
  cursors: Array<{
    accent_color: string;
    display_name: string;
    participant_id: string;
    updated_at: string;
    x: number;
    y: number;
  }>;
  type: "cursor.snapshot";
};

export type ReviewLockSnapshot = ReviewSnapshotScope & {
  channel: "review.lock";
  lock: {
    accent_color: string;
    acquired_at: string;
    display_name: string;
    expires_at: string;
    participant_id: string;
  } | null;
  type: "lock.snapshot";
};

export interface RealtimeTransport<
  TRequest extends RealtimeSubscriptionRequest = RealtimeSubscriptionRequest,
> {
  subscribe(
    request: TRequest,
    handlers: RealtimeSubscriptionHandlers,
  ): RealtimeSubscription;
}
