import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  authAwareRuntimeFetch,
  captureAuthSessionGuard,
} from "@/app/auth/authSession";
import { buildRuntimeApiUrl } from "@/api/url";
import { createRuntimeApiError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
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

async function fetchAuthMe(): Promise<AuthMePayload> {
  const requireCurrentSession = captureAuthSessionGuard();
  try {
    const response = await authAwareRuntimeFetch(
      new Request(buildRuntimeApiUrl("/api/v1/auth/me"), {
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

    return authMeSchema.parse(payload);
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
  });
}

export function useAuthMe() {
  return useQuery(authMeQueryOptions());
}

export function useSuspenseAuthMe() {
  return useSuspenseQuery(authMeQueryOptions());
}
