import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";
import { z } from "zod";

import {
  normalizeTemporalInstant,
  toApiTemporalParams,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { fabricDecisionDataPayloadToQuantities } from "@/shared/ui/quantity";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import {
  runFabricDecisionDataSchema,
  type RunFabricDecisionDataPayload,
} from "../validators";

const responseInstant = z.iso.datetime({ offset: true });

function matchesTemporalAxis(
  requested: string | undefined,
  returned: string | null | undefined,
  maySupplyDefault: boolean,
) {
  if (returned == null) return requested === undefined;
  if (!responseInstant.safeParse(returned).success) return false;
  if (requested === undefined) return maySupplyDefault;

  // Request cursors use millisecond precision. A returned instant can use a
  // different UTC spelling, but must not differ below that precision.
  const fraction = returned.match(/\.(\d+)/)?.[1] ?? "";
  return (
    !/[1-9]/.test(fraction.slice(3)) &&
    normalizeTemporalInstant(returned) === requested
  );
}

function matchesFabricScope(
  requested: ReturnType<typeof toApiTemporalParams>,
  returned: RunFabricDecisionDataPayload["temporal_scope"],
) {
  if (Object.keys(requested).length === 0) return returned == null;
  if (returned == null) return false;

  // Runtime materializes missing clock coordinates for dated or named-snapshot
  // requests. Literal branch/scenario selection has no clock defaults.
  const maySupplyDefault = Boolean(
    requested.valid_at || requested.tx_at || requested.snapshot_id,
  );
  return (
    (returned.branch ?? undefined) === requested.branch &&
    (returned.snapshot_id ?? undefined) === requested.snapshot_id &&
    (returned.scenario_id ?? undefined) === requested.scenario_id &&
    matchesTemporalAxis(
      requested.valid_at,
      returned.valid_at,
      maySupplyDefault,
    ) &&
    matchesTemporalAxis(requested.tx_at, returned.tx_at, maySupplyDefault)
  );
}

async function fetchRunFabricDecisionData(
  runId: string,
  temporalScope?: TemporalScope | null,
) {
  const query = toApiTemporalParams(temporalScope);
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/runs/{run_id}/fabric-decision-data",
    {
      params: {
        path: {
          run_id: runId,
        },
        query,
      },
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load Fabric decision data for ${runId}`,
    );
  }

  const parsed = runFabricDecisionDataSchema.parse(data);
  if (!matchesFabricScope(query, parsed.temporal_scope)) {
    throw new Error(
      "Fabric decision data temporal scope differs from its request",
    );
  }
  return {
    ...parsed,
    decision_data: parsed.decision_data ?? [],
    quantities: fabricDecisionDataPayloadToQuantities(parsed),
  };
}

export function runFabricDecisionDataQueryOptions(
  runId: string,
  temporalScope?: TemporalScope | null,
) {
  return queryOptions({
    queryKey: queryKeys.runFabricDecisionData(runId, temporalScope),
    queryFn: () => fetchRunFabricDecisionData(runId, temporalScope),
  });
}

export function useRunFabricDecisionData(
  runId: string | undefined,
  enabled = true,
) {
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope = temporalCursor?.committedScope ?? null;
  return useQuery({
    ...runFabricDecisionDataQueryOptions(runId ?? "unknown", temporalScope),
    enabled: Boolean(runId) && enabled,
  });
}

export function useSuspenseRunFabricDecisionData(runId: string) {
  const temporalCursor = useMaybeTemporalCursor();
  return useSuspenseQuery(
    runFabricDecisionDataQueryOptions(
      runId,
      temporalCursor?.committedScope ?? null,
    ),
  );
}
