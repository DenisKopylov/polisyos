import { queryOptions, useQuery } from "@tanstack/react-query";
import { useMemo, useSyncExternalStore } from "react";

import {
  authAwareRuntimeFetch,
  AuthSessionChangedError,
  readAuthSessionCredentialGeneration,
  readAuthSessionGeneration,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { API_BASE_URL } from "@/shared/lib/constants";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError, isRuntimeApiRequestError } from "../http";
import { queryKeys } from "../queryKeys";
import type { components } from "../types";
import {
  capabilityDiscoveryResponseSchema,
  type CapabilityDiscoveryPayload,
} from "../validators";

export type CapabilitySearchRequest =
  components["schemas"]["CapabilityDiscoveryRequest"];

const allCapabilityResourceKinds = [
  "method",
  "dataset",
  "source",
  "legal_norm",
  "case",
  "agent",
] as const;

const observedEpochByPartition = new Map<string, string>();

function epochPartition(
  request: CapabilitySearchRequest,
  baseUrl: string,
  generation: number,
  credentialGeneration: number,
) {
  return JSON.stringify({
    audience: request.audience,
    authorityPurpose: request.search.authority_purpose,
    baseUrl,
    credentialGeneration,
    generation,
    resourceKinds: request.resource_kinds,
  });
}

export function createCapabilitySearchRequest(
  queryText: string,
  requestId: string,
): CapabilitySearchRequest {
  const normalizedQuery = queryText.trim();
  const matchAll = normalizedQuery.length === 0;
  const ownerQuery = matchAll ? "*" : normalizedQuery;
  const authorityPurpose = "capability_discovery";
  return {
    audience: "REVIEWER",
    resource_kinds: [...allCapabilityResourceKinds],
    search: {
      allowed_modes: [
        "exact",
        "alias",
        "lexical",
        "semantic",
        "relational",
        "derived",
      ],
      authority_purpose: authorityPurpose,
      budget: matchAll ? { match_all: true } : {},
      construct_refs: [ownerQuery],
      intent: authorityPurpose,
      query_text: ownerQuery,
      request_id: requestId,
      required_layers: ["capability_discovery"],
      rule_version: "policyos.capability_discovery.v1",
      schema_version: "policyos.core.contracts.search.v1",
    },
  };
}

export function withCapabilitySearchQuery(
  request: CapabilitySearchRequest,
  queryText: string,
): CapabilitySearchRequest {
  const normalizedQuery = queryText.trim();
  const matchAll = normalizedQuery.length === 0;
  const ownerQuery = matchAll ? "*" : normalizedQuery;
  const budget = Object.fromEntries(
    Object.entries(request.search.budget ?? {}).filter(
      ([key]) => key !== "match_all",
    ),
  );
  return {
    ...request,
    search: {
      ...request.search,
      budget: matchAll ? { ...budget, match_all: true } : budget,
      construct_refs: [ownerQuery],
      query_text: ownerQuery,
    },
  };
}

export type CapturedCapabilitySearch = Readonly<{
  rawBytes: Uint8Array;
  response: CapabilityDiscoveryPayload;
  serverEpoch: string | null;
}>;

type CapabilitySearchFetch = (request: Request) => Promise<Response>;

function resolveServerEpoch(
  response: CapabilityDiscoveryPayload,
): string | null {
  return response.frontier.index_version_refs.length > 0
    ? JSON.stringify([...response.frontier.index_version_refs].sort())
    : null;
}

function assertCurrentReader(generation: number, credentialGeneration: number) {
  if (
    readAuthSessionGeneration() !== generation ||
    readAuthSessionCredentialGeneration() !== credentialGeneration
  ) {
    throw new AuthSessionChangedError();
  }
}

export async function fetchCapabilitySearch(
  request: CapabilitySearchRequest,
  fetchImpl: CapabilitySearchFetch = authAwareRuntimeFetch,
  baseUrl?: string,
): Promise<CapturedCapabilitySearch> {
  const generation = readAuthSessionGeneration();
  const credentialGeneration = readAuthSessionCredentialGeneration();
  let rawBytes: Uint8Array | null = null;
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/control/capabilities/search",
    {
      baseUrl,
      body: request,
      fetch: async (capturedRequest) => {
        const captured = await fetchImpl(capturedRequest);
        const bytes = new Uint8Array(await captured.clone().arrayBuffer());
        assertCurrentReader(generation, credentialGeneration);
        rawBytes = bytes;
        return captured;
      },
      parseAs: "json",
    },
  );
  assertCurrentReader(generation, credentialGeneration);
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      "Failed to search runtime capabilities",
    );
  }
  if (rawBytes === null) {
    throw new TypeError(
      "contract_error: capability search response bytes were not captured",
    );
  }
  const parsed = capabilityDiscoveryResponseSchema.parse(data);
  return Object.freeze({
    rawBytes: new Uint8Array(rawBytes),
    response: parsed,
    serverEpoch: resolveServerEpoch(parsed),
  });
}

export function capabilitySearchQueryOptions(
  request: CapabilitySearchRequest,
  baseUrl?: string,
  enabled = true,
) {
  const generation = readAuthSessionGeneration();
  const credentialGeneration = readAuthSessionCredentialGeneration();
  const resolvedBaseUrl = baseUrl ?? API_BASE_URL;
  const partition = epochPartition(
    request,
    resolvedBaseUrl,
    generation,
    credentialGeneration,
  );
  const observedEpoch = observedEpochByPartition.get(partition) ?? null;
  return queryOptions({
    enabled,
    gcTime: 0,
    queryKey: queryKeys.capabilitySearch(request, observedEpoch, {
      baseUrl: resolvedBaseUrl,
      credentialGeneration,
      generation,
    }),
    queryFn: async () => {
      assertCurrentReader(generation, credentialGeneration);
      const captured = await fetchCapabilitySearch(
        request,
        authAwareRuntimeFetch,
        baseUrl,
      );
      assertCurrentReader(generation, credentialGeneration);
      if (captured.serverEpoch !== null) {
        observedEpochByPartition.set(partition, captured.serverEpoch);
      }
      return captured;
    },
    refetchOnMount: "always",
    staleTime: 0,
    retry: (failureCount, error) =>
      failureCount < 1 &&
      !(error instanceof AuthSessionChangedError) &&
      !(isRuntimeApiRequestError(error) && error.status === 429),
  });
}

export function useCapabilitySearch(
  request: CapabilitySearchRequest,
  baseUrl?: string,
  enabled = true,
) {
  const generation = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionGeneration,
    readAuthSessionGeneration,
  );
  const credentialGeneration = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionCredentialGeneration,
    readAuthSessionCredentialGeneration,
  );
  const requestSnapshot = JSON.stringify(request);
  const resolvedBaseUrl = baseUrl ?? API_BASE_URL;
  const options = useMemo(
    () => capabilitySearchQueryOptions(request, resolvedBaseUrl, enabled),
    [
      requestSnapshot,
      resolvedBaseUrl,
      enabled,
      generation,
      credentialGeneration,
    ],
  );
  return useQuery(options);
}
