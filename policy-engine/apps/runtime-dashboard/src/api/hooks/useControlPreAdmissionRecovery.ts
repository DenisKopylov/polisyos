import { useQuery } from "@tanstack/react-query";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useVerifiedControlScope } from "@/api/controlOperationIdentity";
import { readAuthSessionGeneration } from "@/app/auth/authSession";

import { queryKeys } from "../queryKeys";
import { classifyRuntimeApiError } from "../http";
import {
  controlPreAdmissionRecoveryRepository,
  type ControlPreAdmissionRecoveryScope,
} from "../controlPreAdmissionRecovery";
import type { ControlPreAdmissionAttemptResponse } from "../validators";
import {
  fetchControlPreAdmissionAttemptByIdempotencyKey,
  fetchControlPreAdmissionAttemptStatus,
} from "./useControlPreAdmissionAttemptStatus";

export type ControlPreAdmissionRecoveryResponse =
  ControlPreAdmissionAttemptResponse;
export type ControlPreAdmissionRecoveryData = Readonly<{
  record: NonNullable<
    Awaited<ReturnType<typeof controlPreAdmissionRecoveryRepository.read>>
  >;
  attempt: ControlPreAdmissionRecoveryResponse | null;
  retryParent?: ControlPreAdmissionRecoveryResponse | null;
}>;

type RecoveryRecord = ControlPreAdmissionRecoveryData["record"];
type PendingRecoveryState = Exclude<
  RecoveryRecord["noAttemptReleaseState"],
  "retained"
>;
type ProgramParentRecoveryRecord = NonNullable<
  PendingRecoveryState["programParent"]
>;
type VerifiedControlScope = NonNullable<
  ReturnType<typeof useVerifiedControlScope>
>;

/** Resolve only the caller's requested scope that matches the live verified principal. */
export function verifiedRecoveryScopeForRequest(
  requested: ControlPreAdmissionRecoveryScope | null,
  verified: VerifiedControlScope | null,
): VerifiedControlScope | null {
  if (
    requested === null ||
    verified === null ||
    verified.tenantId !== requested.tenantId ||
    verified.cellId !== requested.cellId ||
    verified.userId !== requested.userId ||
    (requested.controlActorRef !== undefined &&
      requested.controlActorRef !== verified.controlActorRef)
  ) {
    return null;
  }
  return verified;
}

function programParent(
  record: RecoveryRecord,
): ProgramParentRecoveryRecord | null {
  const state = record.noAttemptReleaseState;
  return state === "retained" ? null : (state.programParent ?? null);
}

function sameProgramParent(
  left: ProgramParentRecoveryRecord,
  right: ProgramParentRecoveryRecord,
) {
  return (
    left.scopeKey === right.scopeKey &&
    left.scopeSha256 === right.scopeSha256 &&
    left.bodySha256 === right.bodySha256 &&
    left.launchGenerationId === right.launchGenerationId &&
    left.idempotencyKey === right.idempotencyKey &&
    left.attemptId === right.attemptId &&
    left.status === right.status &&
    left.runId === right.runId &&
    left.jobId === right.jobId &&
    left.intentSha256 === right.intentSha256 &&
    left.lastSequence === right.lastSequence &&
    left.lastEventId === right.lastEventId
  );
}

function matchesAdmittedProgramParent(
  parent: ProgramParentRecoveryRecord,
  response: ControlPreAdmissionRecoveryResponse,
) {
  const lastEvent = response.history.at(-1);
  return (
    response.intent_sha256 === parent.intentSha256 &&
    lastEvent !== undefined &&
    lastEvent.sequence === parent.lastSequence &&
    lastEvent.event_id === parent.lastEventId
  );
}

async function readFreshProgramParent(
  record: RecoveryRecord,
  scope: ControlPreAdmissionRecoveryScope,
  signal: AbortSignal,
): Promise<ControlPreAdmissionRecoveryData | null> {
  const currentData = { record, attempt: null } as const;
  if (record.attemptId !== null || record.status !== null) return currentData;
  const parent = programParent(record);
  if (!parent) return currentData;

  const response = await fetchControlPreAdmissionAttemptStatus(
    parent.attemptId,
  );
  signal.throwIfAborted();
  if (!response) return currentData;

  await controlPreAdmissionRecoveryRepository.verifyAdmitted(scope, response, {
    attemptId: parent.attemptId,
    jobId: parent.jobId,
    runId: parent.runId,
  });
  signal.throwIfAborted();
  if (!matchesAdmittedProgramParent(parent, response)) return currentData;

  const current = await controlPreAdmissionRecoveryRepository.read(scope);
  signal.throwIfAborted();
  if (!current) return null;
  if (
    current.scopeKey !== record.scopeKey ||
    current.scopeSha256 !== record.scopeSha256 ||
    current.bodySha256 !== record.bodySha256 ||
    current.launchGenerationId !== record.launchGenerationId ||
    current.idempotencyKey !== record.idempotencyKey ||
    current.idempotencyKey === null ||
    current.attemptId !== null ||
    current.status !== null
  ) {
    return { record: current, attempt: null };
  }
  const currentParent = programParent(current);
  return currentParent && sameProgramParent(parent, currentParent)
    ? { record: current, attempt: null, retryParent: response }
    : { record: current, attempt: null };
}

export function useControlPreAdmissionRecovery(
  scope: ControlPreAdmissionRecoveryScope | null,
) {
  const authz = useMaybeAuthz();
  const verifiedScope = useVerifiedControlScope();
  const identity = authz?.user;
  const authSessionRevision = identity?.auth_session_revision;
  const sessionGeneration = authz?.sessionGeneration;
  const effectiveScope = verifiedRecoveryScopeForRequest(scope, verifiedScope);
  const session =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    effectiveScope !== null &&
    identity?.control_actor_ref === effectiveScope.controlActorRef &&
    authz.sessionGeneration === readAuthSessionGeneration() &&
    authSessionRevision &&
    typeof sessionGeneration === "number"
      ? { authSessionRevision, sessionGeneration }
      : null;
  const query = useQuery({
    queryKey: queryKeys.controlPreAdmissionRecovery(effectiveScope, session),
    enabled: session !== null,
    queryFn: async ({
      signal,
    }): Promise<ControlPreAdmissionRecoveryData | null> => {
      if (effectiveScope === null || session === null) return null;
      const record =
        await controlPreAdmissionRecoveryRepository.read(effectiveScope);
      signal.throwIfAborted();
      if (record === null) return null;
      if (
        record.idempotencyKey === null &&
        record.attemptId === null &&
        record.status === null
      ) {
        return null;
      }
      let attempt = record.attemptId
        ? await fetchControlPreAdmissionAttemptStatus(record.attemptId)
        : null;
      signal.throwIfAborted();
      if (!attempt && record.idempotencyKey) {
        attempt = await fetchControlPreAdmissionAttemptByIdempotencyKey(
          record.idempotencyKey,
        );
        signal.throwIfAborted();
        if (!attempt) {
          const parentData = await readFreshProgramParent(
            record,
            effectiveScope,
            signal,
          );
          signal.throwIfAborted();
          if (parentData) return parentData;
          return null;
        }
      }
      if (!attempt) return { record, attempt: null };
      const updatedRecord = await controlPreAdmissionRecoveryRepository.observe(
        effectiveScope,
        attempt,
        record,
      );
      signal.throwIfAborted();
      if (updatedRecord) return { record: updatedRecord, attempt };
      const current =
        await controlPreAdmissionRecoveryRepository.read(effectiveScope);
      signal.throwIfAborted();
      return current ? { record: current, attempt: null } : null;
    },
    refetchInterval: (query) =>
      query.state.data?.record.idempotencyKey ? 2_000 : false,
    // A transient read failure says nothing about whether the launch was
    // admitted. Retry only the read; never submit the launch again here.
    retry: (failureCount, error) =>
      classifyRuntimeApiError(error) === "transient" && failureCount < 2,
    retryDelay: (attempt) => Math.min(500 * 2 ** attempt, 1_000),
    refetchOnMount: "always",
    staleTime: 0,
  });

  // A new observer must verify the receipt for its current session.
  const data = query.data;
  if (
    data &&
    (!query.isFetchedAfterMount || !query.isSuccess || query.isPaused) &&
    (data.attempt || data.retryParent)
  ) {
    return {
      ...query,
      data: { ...data, attempt: null, retryParent: null },
    };
  }
  return query;
}
