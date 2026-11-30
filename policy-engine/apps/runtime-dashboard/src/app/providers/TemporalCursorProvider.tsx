import {
  type PropsWithChildren,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";

import {
  clampTemporalInstant,
  compareTemporalScopes,
  normalizeTemporalScope,
  stepTemporalInstant,
  UNKNOWN_TEMPORAL_RANGE,
  type TemporalCapabilities,
  type TemporalRange,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import {
  TemporalRuntimeBridgeProvider,
  type TemporalRuntimeBridgeValue,
} from "@/shared/ui/temporal/TemporalRuntimeBridge";
import {
  readTemporalScopeFromLocation,
  replaceTemporalScopeInCurrentUrl,
} from "./temporal-url";

export function TemporalCursorProvider({ children }: PropsWithChildren) {
  const [selection, setSelection] = useState(readLocationSelection);
  const { committedScope, previewScope } = selection;
  const [capabilities, setCapabilities] = useState<TemporalCapabilities | null>(
    null,
  );

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const syncFromUrl = () => setSelection(readLocationSelection());
    window.addEventListener("popstate", syncFromUrl);
    return () => window.removeEventListener("popstate", syncFromUrl);
  }, []);

  const range = capabilities?.validRange ?? UNKNOWN_TEMPORAL_RANGE;
  const txRange = capabilities?.txRange ?? UNKNOWN_TEMPORAL_RANGE;
  const effectiveScope =
    previewScope ?? committedScope ?? capabilities?.defaultScope ?? null;

  const setPreviewScope = useCallback(
    (scope: TemporalScope | null) => {
      setSelection((current) => ({
        ...current,
        previewScope: clampScopeToRange(scope, range, txRange),
      }));
    },
    [range, txRange],
  );

  const commitScope = useCallback(
    (scope: TemporalScope | null, options: { replaceUrl?: boolean } = {}) => {
      const nextScope = clampScopeToRange(scope, range, txRange);
      const pathname = globalThis.location?.pathname ?? null;
      setSelection((current) => ({
        pathname,
        committedScope:
          current.pathname === pathname &&
          compareTemporalScopes(current.committedScope, nextScope)
            ? current.committedScope
            : nextScope,
        previewScope: nextScope,
      }));
      if (options.replaceUrl ?? true) {
        replaceTemporalScopeInCurrentUrl(nextScope);
      }
    },
    [range, txRange],
  );

  const commitPreview = useCallback(
    (options: { replaceUrl?: boolean } = {}) => {
      commitScope(previewScope, options);
    },
    [commitScope, previewScope],
  );

  const resetScope = useCallback(
    (options: { replaceUrl?: boolean } = {}) => {
      commitScope(null, options);
    },
    [commitScope],
  );

  const stepValidTime = useCallback(
    (amountMs: number, options: { commit?: boolean } = {}) => {
      const base = effectiveScope?.validAt ?? range.latest;
      if (!base) return;
      const nextValidAt = stepTemporalInstant(base, amountMs, range);
      const nextScope = normalizeTemporalScope({
        ...(effectiveScope ?? {}),
        validAt: nextValidAt,
      });
      if (options.commit ?? true) {
        commitScope(nextScope);
      } else {
        setSelection((current) => ({ ...current, previewScope: nextScope }));
      }
    },
    [commitScope, effectiveScope, range],
  );

  const readPendingRouteScope = useCallback(
    () =>
      (globalThis.location?.pathname ?? null) === selection.pathname
        ? undefined
        : readLocationSelection().committedScope,
    [selection.pathname],
  );

  const setTemporalCapabilities = useCallback(
    (nextCapabilities: TemporalCapabilities | null) => {
      const nextSelection = readLocationSelection();
      setSelection((current) =>
        current.pathname === nextSelection.pathname ? current : nextSelection,
      );
      setCapabilities(nextCapabilities);
    },
    [],
  );

  const value = useMemo<TemporalRuntimeBridgeValue>(
    () => ({
      capabilities,
      committedScope,
      commitPreview,
      commitScope,
      effectiveScope,
      eventPoints: capabilities?.eventPoints ?? [],
      previewScope,
      readPendingRouteScope,
      range,
      resetScope,
      setPreviewScope,
      setTemporalCapabilities,
      stepValidTime,
      txRange,
    }),
    [
      capabilities,
      committedScope,
      commitPreview,
      commitScope,
      effectiveScope,
      previewScope,
      range,
      readPendingRouteScope,
      resetScope,
      setPreviewScope,
      setTemporalCapabilities,
      stepValidTime,
      txRange,
    ],
  );

  return (
    <TemporalRuntimeBridgeProvider value={value}>
      {children}
    </TemporalRuntimeBridgeProvider>
  );
}

function readLocationSelection() {
  const location = globalThis.location;
  const scope = location ? readTemporalScopeFromLocation(location) : null;
  return {
    pathname: location?.pathname ?? null,
    committedScope: scope,
    previewScope: scope,
  };
}

function clampScopeToRange(
  scope: TemporalScope | null | undefined,
  range: TemporalRange,
  txRange: TemporalRange,
) {
  const normalized = normalizeTemporalScope(scope);
  if (!normalized) {
    return null;
  }
  return normalizeTemporalScope({
    ...normalized,
    validAt: normalized.validAt
      ? clampTemporalInstant(normalized.validAt, range)
      : null,
    txAt: normalized.txAt
      ? clampTemporalInstant(normalized.txAt, txRange)
      : null,
  });
}
