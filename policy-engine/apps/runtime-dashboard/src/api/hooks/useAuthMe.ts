import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";
import {
  queryOptions,
  type QueryFunctionContext,
  useQuery,
  useQueryClient,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  authAwareRuntimeFetch,
  captureAuthSessionGuard,
  readAuthSessionGeneration,
  readAuthSessionState,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { buildRuntimeApiUrl } from "@/api/url";
import { createRuntimeApiError } from "@/api/http";
import { authMeAuthorityKey, queryKeys } from "@/api/queryKeys";
import { authMeSchema, type AuthMePayload } from "@/api/validators";

export const FALLBACK_AUTH_ME: AuthMePayload = {
  meta: {
    generated_at: new Date("2026-03-10T00:00:00Z").toISOString(),
    request_id: "fallback-auth-me",
    source_kinds: [],
  },
  user_id: "fixture-analyst",
  display_name: "Fixture Analyst",
  tenant_id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  principal_type: "user",
  cell_id: "cell-a",
  roles: ["analyst"],
  permissions: [
    "dashboard.view",
    "evidence.promotions.approve",
    "evidence.promotions.reject",
    "evidence.review",
    "evidence.view",
    "knowledge.view",
    "mode.analyst",
    "platform.view",
    "runs.launch",
    "runs.review",
    "runs.view",
  ],
  mfa_verified: true,
  feature_overrides: {
    enableReviewCollaboration: false,
  },
};

const observedSessionGenerations = new WeakMap<AuthMePayload, number>();

/** The local session which observed this exact Runtime identity reply. */
export function readAuthMeSessionGeneration(
  identity: AuthMePayload | undefined,
): number | null {
  return identity ? (observedSessionGenerations.get(identity) ?? null) : null;
}

function readUsableSessionGeneration() {
  return readAuthSessionState().status === "expired"
    ? null
    : readAuthSessionGeneration();
}

function authorityScope(identity: AuthMePayload) {
  const revision = identity.auth_session_revision;
  if (!revision) return null;
  return {
    tenantId: identity.tenant_id,
    cellId: identity.cell_id ?? null,
    userId: identity.user_id,
    revision,
  };
}

async function fetchAuthMe({
  client,
}: QueryFunctionContext): Promise<AuthMePayload> {
  const generation = readAuthSessionGeneration();
  const requireCurrentSession = captureAuthSessionGuard();
  try {
    const url = new URL(
      buildRuntimeApiUrl("/api/v1/auth/me"),
      globalThis.location?.href,
    );
    const response = await authAwareRuntimeFetch(
      new Request(url, {
        cache: "no-store",
        headers: {
          accept: "application/json",
        },
      }),
    );
    requireCurrentSession();
    const contentType = response.headers.get("content-type") ?? "";
    const payload = contentType.includes("application/json")
      ? await response.json()
      : null;
    requireCurrentSession();

    if (!response.ok || !payload) {
      throw createRuntimeApiError(
        response,
        payload,
        "Failed to load auth principal",
      );
    }

    const identity = authMeSchema.parse(payload);
    if (readUsableSessionGeneration() === generation) {
      const previous = client.getQueryData<AuthMePayload>(queryKeys.authMe());
      if (previous) observedSessionGenerations.delete(previous);
      const scope = authorityScope(identity);
      client.removeQueries({ queryKey: authMeAuthorityKey() });
      if (scope) client.setQueryData(authMeAuthorityKey(scope), identity);
      observedSessionGenerations.set(identity, generation);
    }
    return identity;
  } catch (error) {
    requireCurrentSession();
    throw error;
  }
}

export function authMeQueryOptions() {
  return queryOptions({
    queryKey: queryKeys.authMe(),
    queryFn: fetchAuthMe,
    staleTime: 0,
    retry: false,
    refetchOnMount: "always",
    // A freshly verified identical payload still belongs to its own local session.
    structuralSharing: false,
  });
}

function useVerifiedAuthMeSelection() {
  const generation = useSyncExternalStore(
    subscribeAuthSession,
    readUsableSessionGeneration,
    readUsableSessionGeneration,
  );
  const queryClient = useQueryClient();
  const select = useCallback(
    (identity: AuthMePayload) => {
      if (
        generation === null ||
        readAuthMeSessionGeneration(identity) !== generation
      ) {
        return undefined;
      }
      const scope = authorityScope(identity);
      return !scope ||
        queryClient.getQueryData(authMeAuthorityKey(scope)) === identity
        ? identity
        : undefined;
    },
    [generation, queryClient],
  );

  return { generation, queryClient, select };
}

export function useAuthMe(watchSession = false) {
  const { generation, queryClient, select } = useVerifiedAuthMeSelection();
  const previousGeneration = useRef(generation);

  useEffect(() => {
    const previous = previousGeneration.current;
    previousGeneration.current = generation;
    if (!watchSession || previous === generation || previous === null) return;

    // Only the Authz owner revalidates. The shared key must survive this local
    // observation boundary so all readers wait on the same Runtime response.
    const selection = { exact: true, queryKey: queryKeys.authMe() };
    const cancelled = queryClient.cancelQueries(selection);
    const priorIdentity = queryClient.getQueryData<AuthMePayload>(
      selection.queryKey,
    );
    if (
      priorIdentity &&
      readAuthMeSessionGeneration(priorIdentity) !== generation
    ) {
      queryClient.removeQueries({ queryKey: authMeAuthorityKey() });
      observedSessionGenerations.delete(priorIdentity);
    }
    if (generation === null) return;
    void cancelled.then(async () => {
      if (readUsableSessionGeneration() === generation) {
        await queryClient.invalidateQueries(selection, {
          cancelRefetch: false,
        });
      }
    });
  }, [generation, queryClient, watchSession]);

  return useQuery({
    ...authMeQueryOptions(),
    enabled: generation !== null,
    select,
  });
}

export function useSuspenseAuthMe() {
  const { select } = useVerifiedAuthMeSelection();
  return useSuspenseQuery({ ...authMeQueryOptions(), select });
}
