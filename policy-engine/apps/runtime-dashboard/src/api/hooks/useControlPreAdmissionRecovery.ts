import { useQuery } from "@tanstack/react-query";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";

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
}>;

export function useControlPreAdmissionRecovery(
  scope: ControlPreAdmissionRecoveryScope | null,
) {
  const authz = useMaybeAuthz();
  const identity = authz?.user;
  const authSessionRevision = identity?.auth_session_revision;
  const sessionGeneration = authz?.sessionGeneration;
  const session =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    scope !== null &&
    identity?.tenant_id === scope.tenantId &&
    identity.cell_id === scope.cellId &&
    identity.user_id === scope.userId &&
    authSessionRevision &&
    typeof sessionGeneration === "number"
      ? { authSessionRevision, sessionGeneration }
      : null;
  const query = useQuery({
    queryKey: queryKeys.controlPreAdmissionRecovery(scope, session),
    enabled: session !== null,
    queryFn: async ({
      signal,
    }): Promise<ControlPreAdmissionRecoveryData | null> => {
      if (scope === null || session === null) return null;
      const record = await controlPreAdmissionRecoveryRepository.read(scope);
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
      }
      if (!attempt) return { record, attempt: null };
      const updatedRecord = await controlPreAdmissionRecoveryRepository.observe(
        scope,
        attempt,
        record,
      );
      signal.throwIfAborted();
      if (updatedRecord) return { record: updatedRecord, attempt };
      const current = await controlPreAdmissionRecoveryRepository.read(scope);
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
  return data?.attempt &&
    (!query.isFetchedAfterMount || !query.isSuccess || query.isPaused)
    ? { ...query, data: { ...data, attempt: null } }
    : query;
}
