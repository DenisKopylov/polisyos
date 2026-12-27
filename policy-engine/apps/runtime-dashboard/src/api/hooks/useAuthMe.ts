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
  AuthSessionChangedError,
  captureAuthSessionGuard,
  readAuthSessionCredentialGeneration,
  readAuthSessionGeneration,
  readAuthSessionState,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { deriveCurrentPermissions } from "@/app/authz/organizationActions";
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
const observedCredentialGenerations = new WeakMap<AuthMePayload, number>();

/** The local session which observed this exact Runtime identity reply. */
export function readAuthMeSessionGeneration(
  identity: AuthMePayload | undefined,
): number | null {
  return identity ? (observedSessionGenerations.get(identity) ?? null) : null;
}

/** The bearer generation which observed this exact Runtime identity reply. */
export function readAuthMeCredentialGeneration(
  identity: AuthMePayload | undefined,
): number | null {
  return identity
    ? (observedCredentialGenerations.get(identity) ?? null)
    : null;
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

function runReaderBinding(identity: AuthMePayload) {
  return JSON.stringify([
    identity.tenant_id,
    identity.cell_id ?? null,
    identity.user_id,
    identity.principal_type,
    identity.auth_session_revision ?? null,
    identity.mfa_verified,
    identity.organization_authority ?? null,
    [...identity.permissions].sort(),
    [...identity.roles].sort(),
  ]);
}

// Authenticate the transition against the last actual reply, independent of
// authMe cache eviction, test/loader prefill, or a credential refresh.
const observedRunReaders = new WeakMap<
  QueryFunctionContext["client"],
  {
    generation: number;
    identity: AuthMePayload;
  }
>();

function withdrawRunObservations(
  client: QueryFunctionContext["client"],
  keepViewBase = false,
) {
  // A direct Core URL may be reopened by another reader. Evict these reads
  // before mounting that reader and cancel any outstanding old requests.
  client.removeQueries({
    queryKey: ["runtime", "run"],
    predicate: ({ queryKey }) => {
      // The ordinary graph is shared by runs.view readers in this session.
      // useRunDetails separately checks reviewed fields against the exact
      // observed identity. Retained inputs and child reads are never shared.
      const selector = queryKey[3];
      return !(
        keepViewBase &&
        queryKey.length === 4 &&
        typeof selector === "object" &&
        selector !== null &&
        Object.hasOwn(selector, "temporal")
      );
    },
  });
  client.removeQueries({ queryKey: queryKeys.runsRoot() });
  client.removeQueries({ queryKey: ["runs"] });
}

async function fetchAuthMe({
  client,
}: QueryFunctionContext): Promise<AuthMePayload> {
  const generation = readAuthSessionGeneration();
  const credentialGeneration = readAuthSessionCredentialGeneration();
  const requireCurrentSession = captureAuthSessionGuard();
  const requireCurrentCredential = () => {
    if (readAuthSessionCredentialGeneration() !== credentialGeneration) {
      throw new AuthSessionChangedError();
    }
  };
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
    requireCurrentCredential();
    const contentType = response.headers.get("content-type") ?? "";
    const payload = contentType.includes("application/json")
      ? await response.json()
      : null;
    requireCurrentSession();
    requireCurrentCredential();

    if (!response.ok || !payload) {
      throw createRuntimeApiError(
        response,
        payload,
        "Failed to load auth principal",
      );
    }

    const identity = authMeSchema.parse(payload);
    requireCurrentSession();
    requireCurrentCredential();
    if (
      readUsableSessionGeneration() === generation &&
      readAuthSessionCredentialGeneration() === credentialGeneration
    ) {
      const prior = observedRunReaders.get(client);
      if (
        prior &&
        (prior.generation !== generation ||
          runReaderBinding(prior.identity) !== runReaderBinding(identity))
      ) {
        const shareBase =
          prior.generation === generation &&
          Boolean(identity.tenant_id) &&
          prior.identity.tenant_id === identity.tenant_id &&
          (prior.identity.auth_session_revision ?? null) ===
            (identity.auth_session_revision ?? null) &&
          JSON.stringify(prior.identity.organization_authority ?? null) ===
            JSON.stringify(identity.organization_authority ?? null) &&
          deriveCurrentPermissions(prior.identity).has("runs.view") &&
          deriveCurrentPermissions(identity).has("runs.view");
        withdrawRunObservations(client, shareBase);
      }
      observedRunReaders.set(client, { generation, identity });
      const previous = client.getQueryData<AuthMePayload>(queryKeys.authMe());
      if (previous) {
        observedSessionGenerations.delete(previous);
        observedCredentialGenerations.delete(previous);
      }
      const scope = authorityScope(identity);
      client.removeQueries({ queryKey: authMeAuthorityKey() });
      if (scope) client.setQueryData(authMeAuthorityKey(scope), identity);
      observedSessionGenerations.set(identity, generation);
      observedCredentialGenerations.set(identity, credentialGeneration);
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
  const credentialGeneration = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionCredentialGeneration,
    readAuthSessionCredentialGeneration,
  );
  const queryClient = useQueryClient();
  const select = useCallback(
    (identity: AuthMePayload) => {
      if (
        generation === null ||
        readAuthMeSessionGeneration(identity) !== generation ||
        readAuthMeCredentialGeneration(identity) !== credentialGeneration
      ) {
        return undefined;
      }
      const scope = authorityScope(identity);
      return !scope ||
        queryClient.getQueryData(authMeAuthorityKey(scope)) === identity
        ? identity
        : undefined;
    },
    [credentialGeneration, generation, queryClient],
  );

  return { credentialGeneration, generation, queryClient, select };
}

export function useAuthMe(watchSession = false) {
  const { credentialGeneration, generation, queryClient, select } =
    useVerifiedAuthMeSelection();
  const previousObservation = useRef({ generation, credentialGeneration });

  useEffect(() => {
    const previous = previousObservation.current;
    previousObservation.current = { generation, credentialGeneration };
    const sessionChanged = previous.generation !== generation;
    if (watchSession && sessionChanged) withdrawRunObservations(queryClient);
    const credentialChanged =
      previous.credentialGeneration !== credentialGeneration;
    if (
      !watchSession ||
      (!sessionChanged && !credentialChanged) ||
      (sessionChanged && previous.generation === null)
    ) {
      return;
    }

    // Only the Authz owner revalidates. The shared key must survive this local
    // observation boundary so all readers wait on the same Runtime response.
    const selection = { exact: true, queryKey: queryKeys.authMe() };
    const cancelled = queryClient.cancelQueries(selection);
    const priorIdentity = queryClient.getQueryData<AuthMePayload>(
      selection.queryKey,
    );
    if (
      priorIdentity &&
      (readAuthMeSessionGeneration(priorIdentity) !== generation ||
        readAuthMeCredentialGeneration(priorIdentity) !== credentialGeneration)
    ) {
      queryClient.removeQueries({ queryKey: authMeAuthorityKey() });
      observedSessionGenerations.delete(priorIdentity);
      observedCredentialGenerations.delete(priorIdentity);
    }
    if (generation === null) return;
    void cancelled.then(async () => {
      if (
        readUsableSessionGeneration() === generation &&
        readAuthSessionCredentialGeneration() === credentialGeneration
      ) {
        await queryClient.invalidateQueries(selection, {
          cancelRefetch: false,
        });
      }
    });
  }, [credentialGeneration, generation, queryClient, watchSession]);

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
