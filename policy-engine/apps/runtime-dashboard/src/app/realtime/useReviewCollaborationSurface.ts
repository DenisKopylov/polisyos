import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type RefObject,
} from "react";

import {
  readAuthSessionCredentialGeneration,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { useAuthz } from "@/app/authz/AuthzProvider";
import type {
  ReviewCollaborator,
  ReviewConnectionStatus,
  ReviewCursor,
  ReviewLease,
} from "@/app/realtime/ReviewCollaborationIndicators";
import { getRealtimeClient } from "@/app/realtime/realtimeClient";
import type {
  RealtimeSubscription,
  ReviewCursorSnapshot,
  ReviewLockSnapshot,
  ReviewPresenceSnapshot,
  ReviewResourceBinding,
} from "@/app/realtime/types";
import {
  interactionControl,
  type InteractionControl,
} from "@/shared/lib/domain/nonAuthorityNumeric";

type ReviewCollaborationSurfaceOptions = {
  enabled: boolean;
  resourceBinding?: ReviewResourceBinding;
  reviewId?: string | null;
  runId?: string | null;
  surfaceRef?: RefObject<HTMLElement | null>;
};

type ReviewCollaborationSurfaceState = {
  connectionError: boolean;
  cursors: ReviewCursor[];
  isLockedByAnother: boolean;
  lock: ReviewLease | null;
  participants: ReviewCollaborator[] | null;
  status: ReviewConnectionStatus;
};

type ScopedReviewCollaborationState = {
  identity: string;
  value: ReviewCollaborationSurfaceState;
};

type ReviewCollaborationStateUpdate =
  | ReviewCollaborationSurfaceState
  | ((
      current: ReviewCollaborationSurfaceState,
    ) => ReviewCollaborationSurfaceState);

type ReviewSnapshotChannel =
  | "review.cursor"
  | "review.lock"
  | "review.presence";

const INITIAL_STATE: ReviewCollaborationSurfaceState = {
  connectionError: false,
  cursors: [],
  isLockedByAnother: false,
  lock: null,
  participants: null,
  status: "disconnected",
};

const CURSOR_DELTA_EPSILON: InteractionControl = interactionControl(0.0025);

type SurfaceRect = {
  height: number;
  left: number;
  top: number;
  width: number;
};

function parseSnapshot(rawValue: string): unknown {
  try {
    return JSON.parse(rawValue);
  } catch {
    return null;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasOwn(value: Record<string, unknown>, key: string) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function matchesReviewSnapshotScope(
  value: unknown,
  channel: ReviewSnapshotChannel,
  reviewId: string,
  resourceBinding?: ReviewResourceBinding,
): value is Record<string, unknown> {
  if (
    !isRecord(value) ||
    value.channel !== channel ||
    value.review_id !== reviewId ||
    hasOwn(value, "grant_id") ||
    hasOwn(value, "review_grant_id")
  ) {
    return false;
  }

  if (resourceBinding) {
    return (
      value.resource_id === resourceBinding.resourceId &&
      value.audience === resourceBinding.audience
    );
  }

  return value.resource_id === undefined && value.audience === undefined;
}

function clearCollaborationState(
  connectionError: boolean,
  status: ReviewConnectionStatus = "disconnected",
): ReviewCollaborationSurfaceState {
  return {
    ...INITIAL_STATE,
    connectionError,
    status,
  };
}

export function useReviewCollaborationSurface({
  enabled,
  resourceBinding: resourceBindingInput,
  reviewId,
  runId,
  surfaceRef,
}: ReviewCollaborationSurfaceOptions): ReviewCollaborationSurfaceState {
  const { user } = useAuthz();
  const credentialGeneration = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionCredentialGeneration,
    readAuthSessionCredentialGeneration,
  );
  const participant = useMemo(
    () => ({
      accentColor: null,
      displayName: user?.display_name ?? user?.user_id ?? "Reviewer",
      participantId: user?.user_id ?? "reviewer",
    }),
    [user?.display_name, user?.user_id],
  );
  const resourceBinding = useMemo(
    () =>
      resourceBindingInput
        ? {
            audience: resourceBindingInput.audience,
            grantId: resourceBindingInput.grantId,
            resourceId: resourceBindingInput.resourceId,
          }
        : undefined,
    [
      resourceBindingInput?.audience,
      resourceBindingInput?.grantId,
      resourceBindingInput?.resourceId,
    ],
  );
  const isEnabled =
    enabled &&
    Boolean(reviewId) &&
    typeof WebSocket !== "undefined" &&
    typeof window !== "undefined";
  const scopeIdentity = JSON.stringify({
    credentialGeneration,
    enabled: isEnabled,
    participant: {
      accentColor: participant.accentColor,
      displayName: participant.displayName,
      participantId: participant.participantId,
    },
    resourceBinding: resourceBinding ?? null,
    reviewId: reviewId ?? null,
    runId: runId ?? null,
  });
  const [scopedState, setScopedState] =
    useState<ScopedReviewCollaborationState>(() => ({
      identity: "",
      value: INITIAL_STATE,
    }));
  const activeScopeIdentityRef = useRef(scopeIdentity);
  useLayoutEffect(() => {
    activeScopeIdentityRef.current = scopeIdentity;
  }, [scopeIdentity]);
  const setStateForScope = useCallback(
    (identity: string, update: ReviewCollaborationStateUpdate) => {
      if (activeScopeIdentityRef.current !== identity) return;
      setScopedState((current) => {
        if (activeScopeIdentityRef.current !== identity) return current;
        const currentValue =
          current.identity === identity ? current.value : INITIAL_STATE;
        return {
          identity,
          value: typeof update === "function" ? update(currentValue) : update,
        };
      });
    },
    [],
  );
  const state =
    scopedState.identity === scopeIdentity ? scopedState.value : INITIAL_STATE;
  const presenceRef = useRef<RealtimeSubscription | undefined>(undefined);
  const cursorRef = useRef<RealtimeSubscription | undefined>(undefined);
  const lockRef = useRef<RealtimeSubscription | undefined>(undefined);
  const engagedRef = useRef(false);
  const rectRef = useRef<SurfaceRect | null>(null);
  const pendingPointerRef = useRef<{ clientX: number; clientY: number } | null>(
    null,
  );
  const cursorFrameRef = useRef<number | null>(null);
  const lastCursorRef = useRef<{ x: number; y: number } | null>(null);

  useEffect(() => {
    if (!isEnabled || !reviewId) {
      setStateForScope(scopeIdentity, () => INITIAL_STATE);
      return;
    }

    setStateForScope(scopeIdentity, () => ({
      ...INITIAL_STATE,
      status: "connecting",
    }));

    const client = getRealtimeClient();
    let acceptingMessages = true;
    const baseRequest = {
      participant,
      reviewId,
      runId: runId ?? undefined,
      ...(resourceBinding ? { resourceBinding } : {}),
    };
    const handleError = () => {
      if (!acceptingMessages) return;
      acceptingMessages = false;
      setStateForScope(scopeIdentity, () => clearCollaborationState(true));
    };
    const handleClose = () => {
      if (!acceptingMessages) return;
      acceptingMessages = false;
      setStateForScope(scopeIdentity, (current) =>
        clearCollaborationState(current.connectionError),
      );
    };
    const subscriptions = [
      client.subscribe(
        {
          ...baseRequest,
          channel: "review.presence",
        },
        {
          onOpen: () => {
            if (!acceptingMessages) return;
            setStateForScope(scopeIdentity, () => ({
              ...INITIAL_STATE,
              status: "waiting",
            }));
          },
          onError: handleError,
          onClose: handleClose,
          onMessage: (event) => {
            const rawSnapshot = parseSnapshot(event.data);
            if (
              !acceptingMessages ||
              !matchesReviewSnapshotScope(
                rawSnapshot,
                "review.presence",
                reviewId,
                resourceBinding,
              ) ||
              rawSnapshot.type !== "presence.snapshot" ||
              !Array.isArray(rawSnapshot.participants)
            ) {
              return;
            }
            const snapshot = rawSnapshot as unknown as ReviewPresenceSnapshot;
            setStateForScope(scopeIdentity, (current) => ({
              ...current,
              connectionError: false,
              participants: snapshot.participants.map((item) => ({
                accentColor: item.accent_color,
                displayName: item.display_name,
                isSelf: item.participant_id === participant.participantId,
                lastSeenAt: item.last_seen_at,
                participantId: item.participant_id,
                sessionCount: item.session_count,
              })),
              status: "live",
            }));
          },
        },
      ),
      client.subscribe(
        {
          ...baseRequest,
          channel: "review.cursor",
        },
        {
          onError: handleError,
          onClose: handleClose,
          onMessage: (event) => {
            const rawSnapshot = parseSnapshot(event.data);
            if (
              !acceptingMessages ||
              !matchesReviewSnapshotScope(
                rawSnapshot,
                "review.cursor",
                reviewId,
                resourceBinding,
              ) ||
              rawSnapshot.type !== "cursor.snapshot" ||
              !Array.isArray(rawSnapshot.cursors)
            ) {
              return;
            }
            const snapshot = rawSnapshot as unknown as ReviewCursorSnapshot;
            setStateForScope(scopeIdentity, (current) => ({
              ...current,
              cursors: snapshot.cursors
                .filter(
                  (item) => item.participant_id !== participant.participantId,
                )
                .map((item) => ({
                  accentColor: item.accent_color,
                  displayName: item.display_name,
                  participantId: item.participant_id,
                  updatedAt: item.updated_at,
                  x: item.x,
                  y: item.y,
                })),
            }));
          },
        },
      ),
      client.subscribe(
        {
          ...baseRequest,
          channel: "review.lock",
        },
        {
          onError: handleError,
          onClose: handleClose,
          onMessage: (event) => {
            const rawSnapshot = parseSnapshot(event.data);
            if (
              !acceptingMessages ||
              !matchesReviewSnapshotScope(
                rawSnapshot,
                "review.lock",
                reviewId,
                resourceBinding,
              ) ||
              rawSnapshot.type !== "lock.snapshot" ||
              (rawSnapshot.lock !== null && !isRecord(rawSnapshot.lock))
            ) {
              return;
            }
            const snapshot = rawSnapshot as unknown as ReviewLockSnapshot;
            const lock = snapshot.lock
              ? {
                  accentColor: snapshot.lock.accent_color,
                  acquiredAt: snapshot.lock.acquired_at,
                  displayName: snapshot.lock.display_name,
                  expiresAt: snapshot.lock.expires_at,
                  isSelf:
                    snapshot.lock.participant_id === participant.participantId,
                  participantId: snapshot.lock.participant_id,
                }
              : null;

            setStateForScope(scopeIdentity, (current) => ({
              ...current,
              isLockedByAnother: Boolean(lock && !lock.isSelf),
              lock,
            }));
          },
        },
      ),
    ];

    presenceRef.current = subscriptions[0];
    cursorRef.current = subscriptions[1];
    lockRef.current = subscriptions[2];

    return () => {
      acceptingMessages = false;
      engagedRef.current = false;
      pendingPointerRef.current = null;
      lastCursorRef.current = null;
      presenceRef.current = undefined;
      cursorRef.current = undefined;
      lockRef.current = undefined;
      subscriptions.forEach((subscription) => subscription.close());
    };
  }, [
    isEnabled,
    participant,
    resourceBinding,
    reviewId,
    runId,
    scopeIdentity,
    setStateForScope,
  ]);

  useEffect(() => {
    const element = surfaceRef?.current;
    if (!isEnabled || !reviewId || !element) {
      return;
    }

    const updateRect = () => {
      const nextRect = element.getBoundingClientRect();
      if (nextRect.width <= 0 || nextRect.height <= 0) {
        rectRef.current = null;
        return null;
      }
      rectRef.current = {
        height: nextRect.height,
        left: nextRect.left,
        top: nextRect.top,
        width: nextRect.width,
      };
      return rectRef.current;
    };
    const acquireLock = () => {
      engagedRef.current = true;
      updateRect();
      lockRef.current?.send?.({ type: "lock.acquire" });
    };
    const releaseLock = () => {
      engagedRef.current = false;
      pendingPointerRef.current = null;
      lastCursorRef.current = null;
      if (cursorFrameRef.current != null) {
        window.cancelAnimationFrame(cursorFrameRef.current);
        cursorFrameRef.current = null;
      }
      cursorRef.current?.send?.({ type: "cursor.leave" });
      lockRef.current?.send?.({ type: "lock.release" });
    };
    const flushCursorUpdate = () => {
      cursorFrameRef.current = null;

      if (!engagedRef.current) {
        pendingPointerRef.current = null;
        return;
      }

      const rect = rectRef.current ?? updateRect();
      const pointer = pendingPointerRef.current;
      pendingPointerRef.current = null;

      if (!rect || !pointer) {
        return;
      }

      const x = (pointer.clientX - rect.left) / rect.width;
      const y = (pointer.clientY - rect.top) / rect.height;
      const clampedX = Math.min(Math.max(x, 0), 1);
      const clampedY = Math.min(Math.max(y, 0), 1);
      const last = lastCursorRef.current;

      if (
        last &&
        Math.abs(last.x - clampedX) < CURSOR_DELTA_EPSILON &&
        Math.abs(last.y - clampedY) < CURSOR_DELTA_EPSILON
      ) {
        return;
      }

      lastCursorRef.current = { x: clampedX, y: clampedY };
      cursorRef.current?.send?.({
        type: "cursor.update",
        x: clampedX,
        y: clampedY,
      });
    };
    const handleMouseEnter = () => {
      acquireLock();
    };
    const handleMouseLeave = () => {
      releaseLock();
    };
    const handleMouseMove = (event: MouseEvent) => {
      if (!engagedRef.current) {
        return;
      }
      pendingPointerRef.current = {
        clientX: event.clientX,
        clientY: event.clientY,
      };
      if (cursorFrameRef.current == null) {
        cursorFrameRef.current =
          window.requestAnimationFrame(flushCursorUpdate);
      }
    };
    const handleFocusIn = () => {
      acquireLock();
    };
    const handleFocusOut = (event: FocusEvent) => {
      const nextTarget = event.relatedTarget as Node | null;
      if (!nextTarget || !element.contains(nextTarget)) {
        releaseLock();
      }
    };
    const handleVisibilityChange = () => {
      if (document.visibilityState === "hidden") {
        releaseLock();
        return;
      }
      updateRect();
    };
    const handleViewportChange = () => {
      updateRect();
    };

    element.addEventListener("mouseenter", handleMouseEnter);
    element.addEventListener("mouseleave", handleMouseLeave);
    element.addEventListener("mousemove", handleMouseMove);
    element.addEventListener("focusin", handleFocusIn);
    element.addEventListener("focusout", handleFocusOut);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    window.addEventListener("resize", handleViewportChange);
    window.addEventListener("scroll", handleViewportChange, true);

    updateRect();

    const heartbeatTimer = window.setInterval(() => {
      if (!engagedRef.current || document.visibilityState === "hidden") {
        return;
      }
      presenceRef.current?.send?.({ type: "presence.heartbeat" });
      lockRef.current?.send?.({ type: "lock.renew" });
    }, 10_000);

    return () => {
      window.clearInterval(heartbeatTimer);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      window.removeEventListener("resize", handleViewportChange);
      window.removeEventListener("scroll", handleViewportChange, true);
      element.removeEventListener("mouseenter", handleMouseEnter);
      element.removeEventListener("mouseleave", handleMouseLeave);
      element.removeEventListener("mousemove", handleMouseMove);
      element.removeEventListener("focusin", handleFocusIn);
      element.removeEventListener("focusout", handleFocusOut);
      releaseLock();
    };
  }, [isEnabled, reviewId, scopeIdentity, surfaceRef]);

  return state;
}
