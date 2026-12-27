import { useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";

import {
  RuntimeApiClient,
  type AuthoritySurface,
  type RunAuthorityProjection,
} from "@polisyos/runtime-api-client";

import {
  AuthSessionChangedError,
  authAwareRuntimeFetch,
  captureAuthSessionGuard,
  readAuthSessionGeneration,
  readAuthSessionState,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { API_BASE_URL } from "@/shared/lib/constants";
import { coreArtifactRefSchema } from "@/shared/lib/domain/evidence";

export type AuthorityValue = RunAuthorityProjection["values"][number];
export type { AuthoritySurface };

/**
 * A flat display record over the served discriminated union.
 *
 * The union is normalized HERE rather than on the panel because narrowing it on the
 * glass would be a conditional in a rendered position, which the C02 gate refuses on
 * purpose. Nothing is invented in the process: `detail` is the producer's own `reason`
 * for a refusal and its own `metric_id` for a supplied value, so a supplied member can
 * never arrive and be silently blanked — the failure this slice exists to close.
 */
export type AuthorityMember = {
  detail: string;
  ownerSurface: string | null;
  refusalCode: string | null;
  state: AuthorityValue["state"];
  valueId: string;
};

function toMember(value: AuthorityValue): AuthorityMember {
  return value.state === "refused"
    ? {
        detail: value.reason,
        ownerSurface: value.owner_surface ?? null,
        refusalCode: value.refusal_code,
        state: value.state,
        valueId: value.value_id,
      }
    : {
        detail: value.metric_id,
        ownerSurface: null,
        refusalCode: null,
        state: value.state,
        valueId: value.value_id,
      };
}

/**
 * DS16-C05 — intake for the retired DS4-C23 inventory.
 *
 * WHY THIS HOOK USES THE PACKAGE CLIENT DIRECTLY, unlike its neighbours.
 * `src/api/client.ts` types `runtimeApiClient` from the LOCAL `src/api/types.ts`, which
 * C04 measured as 1504 lines stale against its own schema on `main` and deliberately did
 * not regenerate — repairing that drift is not this slice's scope and would have buried
 * an additive change under it. The generated `@polisyos/runtime-api-client` package is
 * the intake the DS16 plan names, C04 regenerated it, and it carries this operation. So
 * this hook consumes the package client and the stale local types stay untouched.
 *
 * The partition between the two surfaces is read from the producer's `surface` field,
 * never derived here by parsing a value id: deriving it would be a local routing
 * decision over authority data, the class of thing this slice keeps off the glass.
 *
 * There is no fallback list and no default. When the producer has not answered, the
 * panel renders its sanctioned refusal and nothing else — an invented placeholder is how
 * "unavailable" becomes "zero" one slice later.
 */
const authorityValuesClient = new RuntimeApiClient({
  baseUrl: API_BASE_URL,
  // The generated client calls `fetch(url, init)` with a path-relative URL, while
  // `authAwareRuntimeFetch` takes a `Request` and `new Request()` cannot parse a
  // relative URL. Resolving against the origin first keeps the session/refresh
  // behaviour every other hook gets.
  fetchImpl: (input, init) =>
    authAwareRuntimeFetch(
      new Request(new URL(String(input), globalThis.location.origin), {
        ...init,
        cache: "no-store",
      }),
    ),
});

export function useRunAuthorityValues(
  runId: string,
  surface: AuthoritySurface,
) {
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
    authz.can("runs.view")
      ? authz.user
      : undefined;
  const scope =
    user?.tenant_id && user.user_id && session.status !== "expired"
      ? {
          cellId: user.cell_id ?? null,
          tenantId: user.tenant_id,
          userId: user.user_id,
        }
      : null;
  const query = useQuery({
    enabled: scope !== null,
    queryFn: () => {
      if (
        scope === null ||
        readAuthSessionState().status === "expired" ||
        readAuthSessionGeneration() !== generation
      ) {
        throw new AuthSessionChangedError();
      }
      const requireCurrentSession = captureAuthSessionGuard();
      return authorityValuesClient
        .getRunAuthorityValues({ run_id: runId })
        .finally(requireCurrentSession);
    },
    queryKey: ["runs", runId, "authority-values", generation, scope],
    staleTime: 0,
  });

  // Query data survives failed refetches. Only expose a settled response for this
  // exact run and current authenticated scope to either consumer surface.
  const currentProjection =
    scope !== null &&
    query.isSuccess &&
    !query.isFetching &&
    !query.isPaused &&
    query.data.run_id === runId
      ? query.data
      : undefined;

  const values = (currentProjection?.values ?? [])
    .filter((value) => value.surface === surface)
    .map(toMember);

  const scientificProjection =
    surface === "scientific" && scope?.cellId && currentProjection
      ? currentProjection
      : undefined;

  const stress = scientificProjection?.stress_scenarios;
  const evidence = stress?.scenario_evidence;
  const stressScenarios =
    stress?.schema_version ===
      "polisyos.runtime.workflow_stress_refutation_projection.v1" &&
    stress.predicate_status === "recomputed" &&
    stress.score_status === "available" &&
    stress.score_profile === "finite_binary_scenario_v1" &&
    evidence?.stop_on_first_vulnerability === false
      ? [
          {
            ...stress,
            seeds: evidence.seed === null ? [] : [evidence.seed],
            tailPercentiles:
              evidence.tail_percentile === null
                ? []
                : [evidence.tail_percentile],
          },
        ]
      : [];

  const diagnostic = scientificProjection?.sensitivity_diagnostic;
  const sensitivityDiagnostics =
    diagnostic?.schema_version ===
      "polisyos.runtime.run_sensitivity_diagnostic_projection.v1" &&
    diagnostic.authority_purpose === "diagnostic_candidate_only" &&
    diagnostic.predicate_status === "recomputed" &&
    diagnostic.method_fqn === "causal.treatment_effects.tmle@1.0.0" &&
    diagnostic.effect_scale === "risk_ratio" &&
    diagnostic.profile === "selected_binary_tmle_risk_ratio.v1" &&
    Number.isFinite(diagnostic.e_value) &&
    diagnostic.e_value >= 1 &&
    Number.isFinite(diagnostic.risk_ratio) &&
    diagnostic.risk_ratio > 0 &&
    diagnostic.result_ref?.manifest_profile_sha256 &&
    coreArtifactRefSchema.safeParse(diagnostic.result_ref).success
      ? [diagnostic]
      : [];

  return { values, stressScenarios, sensitivityDiagnostics };
}
