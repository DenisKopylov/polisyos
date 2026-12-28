import { useEffect, useState } from "react";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import {
  temporalScopeKey,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";

import {
  useRunModelInputInventoryPage,
  type ModelInputInventoryKind,
} from "@/api/hooks/useRunDetails";
import type {
  RunModelInputInitialObservationsProjection,
  RunModelInputUseActionsProjection,
} from "@/api/validators";

type InventoryFor<Kind extends ModelInputInventoryKind> = Kind extends "actions"
  ? RunModelInputUseActionsProjection
  : RunModelInputInitialObservationsProjection;

type PageState = {
  scopeKey: string;
  cursor: string | null;
  sourceJobId?: string;
};

export function useModelInputInventoryPager<
  Kind extends ModelInputInventoryKind,
>(runId: string, kind: Kind) {
  const authz = useMaybeAuthz();
  const temporalCursor = useMaybeTemporalCursor();
  const temporalScope: TemporalScope | null =
    temporalCursor?.committedScope ?? null;
  const generation = readAuthSessionGeneration();
  const scopeKey = JSON.stringify({
    runId,
    kind,
    temporal: temporalScopeKey(temporalScope),
    authStatus: authz?.status ?? "unavailable",
    generation,
    userId: authz?.user?.user_id ?? null,
    tenantId: authz?.user?.tenant_id ?? null,
    cellId: authz?.user?.cell_id ?? null,
    roles: [...(authz?.roles ?? [])].sort(),
    permissions: [...(authz?.permissions ?? [])].sort(),
  });
  const [pageState, setPageState] = useState<PageState>({
    scopeKey,
    cursor: null,
  });
  const cursor = pageState.scopeKey === scopeKey ? pageState.cursor : null;
  const query = useRunModelInputInventoryPage(runId, kind, cursor);

  useEffect(() => {
    setPageState((current) =>
      current.scopeKey === scopeKey ? current : { scopeKey, cursor: null },
    );
  }, [scopeKey]);

  const inventory =
    query.data?.kind === kind
      ? (query.data.inventory as InventoryFor<Kind> | undefined)
      : undefined;
  const expectedSourceJobId =
    pageState.scopeKey === scopeKey ? pageState.sourceJobId : undefined;
  const sourceJobId = inventory?.source_job_id;
  const sourceJobMismatch = Boolean(
    expectedSourceJobId && sourceJobId && expectedSourceJobId !== sourceJobId,
  );
  const visibleInventory = sourceJobMismatch ? undefined : inventory;
  const nextCursor = visibleInventory?.page?.next_cursor ?? null;

  useEffect(() => {
    if (
      pageState.scopeKey === scopeKey &&
      pageState.cursor === null &&
      !pageState.sourceJobId &&
      sourceJobId
    ) {
      setPageState((current) =>
        current.scopeKey === scopeKey && current.cursor === null
          ? { ...current, sourceJobId }
          : current,
      );
    }
  }, [pageState.cursor, pageState.scopeKey, scopeKey, sourceJobId]);

  return {
    authorized: query.authorized,
    cursor,
    error: query.error,
    inventory: visibleInventory,
    scopeKey,
    isError: query.isError || sourceJobMismatch,
    isLoading: query.authorized && query.isFetching,
    isFetching: query.isFetching,
    nextCursor,
    nextPage: () => {
      if (nextCursor === null || query.isFetching) return;
      setPageState({
        scopeKey,
        cursor: nextCursor,
        sourceJobId: expectedSourceJobId ?? sourceJobId,
      });
    },
    restart: () => {
      if (cursor === null) {
        setPageState({ scopeKey, cursor: null });
        void query.refetch();
        return;
      }
      setPageState({ scopeKey, cursor: null });
    },
  };
}
