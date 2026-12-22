import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
  queryOptions,
  type QueryFunctionContext,
  useQuery,
  useQueryClient,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  AuthSessionChangedError,
  readAuthSessionCredentialGeneration,
  readAuthSessionGeneration,
  readAuthSessionState,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import { governanceDebugSchema } from "../validators";
import {
  authMeQueryOptions,
  readAuthMeCredentialGeneration,
} from "./useAuthMe";
import {
  readInArtifactScope,
  useArtifactReadScope,
} from "./useArtifactReadScope";

export class GovernanceDebugReaderBindingError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "GovernanceDebugReaderBindingError";
  }
}

export class GovernanceDebugReaderUnavailableError extends Error {
  constructor() {
    super("Governance debug requires a verified Runtime reader");
    this.name = "GovernanceDebugReaderUnavailableError";
  }
}

type GovernanceDebugReaderScope = NonNullable<
  ReturnType<typeof useArtifactReadScope>
> & {
  cellId: string;
  authSessionRevision: string;
  credentialGeneration: number;
};

function useGovernanceDebugReaderScope(): GovernanceDebugReaderScope | null {
  const artifactScope = useArtifactReadScope();
  const authz = useMaybeAuthz();
  const sessionState = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionState,
    readAuthSessionState,
  );
  const credentialGeneration = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionCredentialGeneration,
    readAuthSessionCredentialGeneration,
  );
  const user = authz?.status === "ready" ? authz.user : undefined;
  const authSessionRevision = user?.auth_session_revision;
  const cellId = user?.cell_id;
  const observedCredentialGeneration = readAuthMeCredentialGeneration(user);

  return useMemo(() => {
    if (
      !artifactScope ||
      !user ||
      user.principal_type === "anonymous" ||
      !authSessionRevision ||
      !cellId ||
      artifactScope.cellId !== cellId ||
      authz?.sessionGeneration !== artifactScope.generation ||
      observedCredentialGeneration !== credentialGeneration ||
      sessionState.status === "expired" ||
      sessionState.status === "refreshing"
    ) {
      return null;
    }
    return {
      ...artifactScope,
      authSessionRevision,
      cellId,
      credentialGeneration,
    };
  }, [
    artifactScope,
    authSessionRevision,
    authz?.sessionGeneration,
    cellId,
    credentialGeneration,
    observedCredentialGeneration,
    sessionState.status,
    user,
  ]);
}

function assertCurrentReader(owner: GovernanceDebugReaderScope) {
  if (
    owner.generation !== readAuthSessionGeneration() ||
    owner.credentialGeneration !== readAuthSessionCredentialGeneration() ||
    readAuthSessionState().status === "expired" ||
    readAuthSessionState().status === "refreshing"
  ) {
    throw new AuthSessionChangedError();
  }
}

async function readInGovernanceScope<T>(
  owner: GovernanceDebugReaderScope,
  read: () => Promise<T>,
): Promise<T> {
  assertCurrentReader(owner);
  const result = await readInArtifactScope(owner, read);
  assertCurrentReader(owner);
  return result;
}

async function fetchGovernanceDebug(
  runId: string,
  owner: GovernanceDebugReaderScope,
  signal: AbortSignal,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/debug/runs/{run_id}/governance",
    {
      params: {
        path: {
          run_id: runId,
        },
      },
      signal,
    },
  );

  signal.throwIfAborted();
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load governance debug for ${runId}`,
    );
  }

  if (
    response.headers.get("X-PolicyOS-Reader-Revision") !==
      owner.authSessionRevision ||
    response.headers.get("X-PolicyOS-Reader-Cell") !== owner.cellId
  ) {
    throw new GovernanceDebugReaderBindingError(
      "Governance debug response does not match the verified reader",
    );
  }

  const parsed = governanceDebugSchema.parse(data);
  if (parsed.debug.run_id !== runId) {
    throw new GovernanceDebugReaderBindingError(
      "Governance debug response does not match the requested run ID",
    );
  }
  return {
    ...parsed,
    debug: {
      ...parsed.debug,
      issues: parsed.debug.issues ?? [],
      notes: parsed.debug.notes ?? [],
      fallback_from_decision_packet:
        parsed.debug.fallback_from_decision_packet ?? false,
    },
  };
}

function useWithdrawPreviousGovernanceScope(
  runId: string | undefined,
  owner: GovernanceDebugReaderScope | null,
) {
  const queryClient = useQueryClient();
  const queryKey = useMemo(
    () => queryKeys.runGovernanceDebug(runId ?? "unknown", { owner }),
    [owner, runId],
  );
  const keyIdentity = JSON.stringify(queryKey);
  const previous = useRef<{
    identity: string;
    queryKey: readonly unknown[];
  } | null>(null);

  useEffect(() => {
    if (runId) {
      queryClient.removeQueries({
        exact: true,
        queryKey: queryKeys.runGovernanceDebug(runId),
      });
    }
  }, [queryClient, runId]);

  useEffect(() => {
    if (previous.current && previous.current.identity !== keyIdentity) {
      const queryKeyToRemove = previous.current.queryKey;
      void queryClient
        .cancelQueries({ queryKey: queryKeyToRemove, exact: true })
        .then(() =>
          queryClient.removeQueries({
            queryKey: queryKeyToRemove,
            exact: true,
          }),
        );
    }
    previous.current =
      owner && runId ? { identity: keyIdentity, queryKey } : null;
  }, [keyIdentity, owner, queryClient, queryKey, runId]);
}

export function governanceDebugQueryOptions(
  runId: string,
  owner: GovernanceDebugReaderScope | null,
) {
  return queryOptions({
    queryKey: queryKeys.runGovernanceDebug(runId, { owner }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
    queryFn: async ({
      client,
      queryKey: activeQueryKey,
      signal,
    }: QueryFunctionContext) => {
      if (!owner) throw new GovernanceDebugReaderUnavailableError();
      try {
        return await readInGovernanceScope(owner, () =>
          fetchGovernanceDebug(runId, owner, signal),
        );
      } catch (error) {
        if (!signal.aborted) {
          const cached = client
            .getQueryCache()
            .find({ queryKey: activeQueryKey, exact: true });
          if (cached?.state.data !== undefined) {
            cached.setState({
              data: undefined,
              dataUpdatedAt: 0,
              status: "pending",
            });
          }
        }
        throw error;
      }
    },
  });
}

export function useGovernanceDebug(runId: string | undefined, enabled = true) {
  const owner = useGovernanceDebugReaderScope();
  useWithdrawPreviousGovernanceScope(runId, owner);
  return useQuery({
    ...governanceDebugQueryOptions(runId ?? "unknown", owner),
    enabled: Boolean(runId) && enabled && owner !== null,
  });
}

export function useSuspenseGovernanceDebug(runId: string) {
  // The workspace already revalidates the reader. Starting a second check
  // on every child mount would withdraw the workspace and remount this hook.
  const authz = useMaybeAuthz();
  const queryClient = useQueryClient();
  const owner = useGovernanceDebugReaderScope();
  useWithdrawPreviousGovernanceScope(runId, owner);
  if (!owner) {
    if (authz?.status === "loading") {
      throw queryClient.fetchQuery(authMeQueryOptions());
    }
    throw new GovernanceDebugReaderUnavailableError();
  }
  return useSuspenseQuery(governanceDebugQueryOptions(runId, owner));
}
