import { z } from "zod";

import { createRuntimeApiError } from "@/api/http";
import { buildRuntimeApiUrl } from "@/api/url";
import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import type { components } from "@/api/types";
import {
  authAwareRuntimeFetch,
  captureAuthSessionGuard,
} from "@/app/auth/authSession";

const claimId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$/u);
const dateWindow = z.object({ start: z.string(), end: z.string() });
const sourceResult = z.discriminatedUnion("role", [
  z.object({
    role: z.literal("factual"),
    measure: z.string(),
    population: z.string(),
    observation_window: dateWindow,
    numerator: z.number().int().nonnegative(),
    denominator: z.number().int().positive(),
    unit: z.string(),
    applicability: z.string(),
  }),
  z.object({
    role: z.literal("causal"),
    measure: z.string(),
    population: z.string(),
    observation_window: dateWindow,
    denominator: z.number().int().positive(),
    value: z.string(),
    unit: z.string(),
    intervention: z.string(),
    comparison: z.string(),
    identification: z.string(),
    applicability: z.string(),
  }),
  z.object({
    role: z.literal("legal"),
    instrument: z.string(),
    jurisdiction: z.string(),
    effective_window: dateWindow,
    included_group: z.string(),
    excluded_group: z.string().nullable(),
    consequence: z.string(),
  }),
]);
const claimView = z.object({
  claim: z.object({
    claim_id: claimId,
    text: z.string(),
    support_status: z.enum([
      "unsupported",
      "weakly_supported",
      "supported",
      "contested",
      "refuted",
      "not_evaluable",
    ]),
    publishability: z.string(),
    source_attribution: z.array(z.string()).default([]),
    blocked_reasons: z.array(z.string()).default([]),
    metadata: z.record(z.string(), z.unknown()).default({}),
  }),
  scoped_result: sourceResult.nullable().optional(),
});
const selectionList = z.object({ claim_ids: z.array(claimId) }).strict();

export type SourceClaimView = z.infer<typeof claimView>;

async function fetchSourceClaim(path: string): Promise<unknown> {
  const requireSession = captureAuthSessionGuard();
  const origin =
    typeof window === "undefined" ? "http://localhost" : window.location.origin;
  const url = new URL(buildRuntimeApiUrl(path), origin);
  const response = await authAwareRuntimeFetch(
    new Request(url, {
      cache: "no-store",
      headers: { Accept: "application/json" },
    }),
  );
  const payload: unknown = await response.json().catch(() => undefined);
  requireSession();
  if (!response.ok) {
    throw createRuntimeApiError(
      response,
      payload,
      "Source claim is unavailable",
    );
  }
  if (
    !response.headers.get("cache-control")?.toLowerCase().includes("no-store")
  ) {
    throw new TypeError("Source claim response is missing its no-store policy");
  }
  return payload;
}

export async function readSelectedSourceClaims(): Promise<string[]> {
  const data = await fetchSourceClaim("/api/v1/evidence/source-claims");
  const result: components["schemas"]["SourceClaimSelectionList"] =
    selectionList.parse(data);
  if (new Set(result.claim_ids).size !== result.claim_ids.length) {
    throw new TypeError(
      "Source claim selection contains duplicate identifiers",
    );
  }
  return result.claim_ids;
}

export async function readSourceClaim(id: string): Promise<SourceClaimView> {
  const validId = claimId.parse(id);
  const data = await fetchSourceClaim(
    `/api/v1/evidence/source-claims/${encodeURIComponent(validId)}`,
  );
  const view = claimView.parse(data);
  if (view.claim.claim_id !== validId) {
    throw new TypeError(
      "Source claim response differs from the selected claim",
    );
  }
  if (view.claim.support_status !== "supported" && view.scoped_result) {
    throw new TypeError("Source claim has a result without supported evidence");
  }
  return view;
}

type ReaderScope = Readonly<{
  generation: number;
  tenantId: string;
  cellId: string;
  userId: string;
}>;

/** Read only deployment-selected claim identifiers for the verified session. */
export function useSelectedSourceClaims(
  scope: ReaderScope | null,
  enabled: boolean,
) {
  return useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: ["source-claims", "selections", scope] as const,
        queryFn: readSelectedSourceClaims,
        enabled: enabled && scope !== null,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
}

/** Recompute the selected claim without retaining prior source authority. */
export function useSourceClaim(scope: ReaderScope | null, id: string | null) {
  return useGovernedQuery(
    governedQueryOptions(
      {
        queryKey: ["source-claims", "selected", scope, id] as const,
        queryFn: () => readSourceClaim(id ?? ""),
        enabled: scope !== null && id !== null,
        retry: false,
      },
      { kind: "never_cache_authority" },
    ),
  );
}
