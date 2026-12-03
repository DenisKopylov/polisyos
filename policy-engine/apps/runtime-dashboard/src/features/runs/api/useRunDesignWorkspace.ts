import { useSyncExternalStore } from "react";

import { runtimeApiClient } from "@/api/client";
import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { classifyRuntimeApiError, createRuntimeApiError } from "@/api/http";
import type { components } from "@/api/types";
import {
  AuthSessionChangedError,
  captureAuthSessionGuard,
  readAuthSessionGeneration,
  readAuthSessionState,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { API_BASE_URL } from "@/shared/lib/constants";

export type RunDesignWorkspace =
  components["schemas"]["RunDesignWorkspaceProjection"];

export function useRunDesignWorkspace(runId: string) {
  const authz = useMaybeAuthz();
  const session = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionState,
    readAuthSessionState,
  );
  const generation = readAuthSessionGeneration();
  const user =
    authz?.status === "ready" &&
    authz.sessionGeneration === generation &&
    authz.can("runs.review")
      ? authz.user
      : undefined;
  const scope =
    user?.tenant_id &&
    user.cell_id &&
    user.user_id &&
    session.status !== "expired"
      ? { cellId: user.cell_id, tenantId: user.tenant_id, userId: user.user_id }
      : null;

  const query = useGovernedQuery(
    governedQueryOptions(
      {
        enabled: scope !== null,
        queryKey: ["runs", runId, "design-workspace", generation, scope],
        queryFn: async () => {
          if (
            scope === null ||
            readAuthSessionGeneration() !== generation ||
            readAuthSessionState().status === "expired"
          ) {
            throw new AuthSessionChangedError();
          }
          const requireCurrentSession = captureAuthSessionGuard();
          try {
            const baseUrl = new URL(
              API_BASE_URL,
              globalThis.location.origin,
            ).toString();
            const { data, error, response } = await runtimeApiClient.GET(
              "/api/v1/runs/{run_id}/design-workspace",
              {
                baseUrl,
                cache: "no-store",
                params: { path: { run_id: runId } },
              },
            );
            if (error || !response.ok || !data) {
              throw createRuntimeApiError(
                response,
                error,
                "The selected design workspace is unavailable",
              );
            }
            return data;
          } finally {
            requireCurrentSession();
          }
        },
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );

  const projection =
    scope &&
    query.isSuccess &&
    !query.isFetching &&
    !query.isPaused &&
    query.data.run_id === runId
      ? query.data
      : undefined;
  const error =
    scope && query.isError && !(query.error instanceof AuthSessionChangedError)
      ? classifyRuntimeApiError(query.error)
      : undefined;
  const retry =
    error === "network" || error === "transient" || error === "unknown"
      ? () => {
          void query.refetch();
        }
      : undefined;
  return {
    projection,
    scope,
    loading: scope !== null && query.isFetching && !query.isPaused,
    error,
    retry,
  };
}
