import { z } from "zod";

import type {
  TemporalCapabilitiesView as RuntimeTemporalCapabilities,
  TemporalEventPoint as RuntimeTemporalEventPoint,
  TemporalGapRange as RuntimeTemporalGap,
  TemporalRange as RuntimeTemporalRange,
  TemporalScope as RuntimeTemporalScope,
  TemporalSurfaceCapability as RuntimeTemporalSurface,
} from "@polisyos/runtime-api-client";

export type TemporalScope = {
  validAt?: RuntimeTemporalScope["valid_at"];
  txAt?: RuntimeTemporalScope["tx_at"];
  branch?: RuntimeTemporalScope["branch"];
  snapshotId?: RuntimeTemporalScope["snapshot_id"];
  scenarioId?: RuntimeTemporalScope["scenario_id"];
};

export type TemporalScopeKey = {
  branch: string | null;
  scenarioId: string | null;
  snapshotId: string | null;
  txAt: string | null;
  validAt: string | null;
};

export type TemporalRange = {
  earliest: RuntimeTemporalRange["earliest"];
  latest: RuntimeTemporalRange["latest"];
};

export const UNKNOWN_TEMPORAL_RANGE: TemporalRange = {
  earliest: null,
  latest: null,
};

export type TemporalEventPoint = {
  id: RuntimeTemporalEventPoint["id"];
  timestamp: RuntimeTemporalEventPoint["timestamp"];
  kind: RuntimeTemporalEventPoint["kind"];
  label: RuntimeTemporalEventPoint["label"];
  validAt?: RuntimeTemporalEventPoint["valid_at"];
  txAt?: RuntimeTemporalEventPoint["tx_at"];
  observed?: RuntimeTemporalEventPoint["observed"];
};

export type TemporalSurfaceCapability = {
  surface: RuntimeTemporalSurface["surface"];
  supported: RuntimeTemporalSurface["supported"];
  resolution: RuntimeTemporalSurface["resolution"];
  reasonCode?: RuntimeTemporalSurface["reason_code"];
  validRange?: TemporalRange | null;
  txRange?: TemporalRange | null;
  nearestEventPoints?: TemporalEventPoint[];
  gaps?: Array<{
    start?: RuntimeTemporalGap["start"];
    end?: RuntimeTemporalGap["end"];
    reasonCode: RuntimeTemporalGap["reason_code"];
    label?: RuntimeTemporalGap["label"];
  }>;
};

export type TemporalCapabilities = {
  runId?: RuntimeTemporalCapabilities["run_id"];
  defaultScope?: TemporalScope | null;
  validRange: TemporalRange;
  txRange: TemporalRange;
  resolution: RuntimeTemporalCapabilities["resolution"];
  surfaces: TemporalSurfaceCapability[];
  eventPoints: TemporalEventPoint[];
};

const explicitInstant = z.iso.datetime({ offset: true });

/** Keep the recorded precision and zone. A local clock reading cannot identify an instant. */
export function readExplicitInstant(
  value: string | null | undefined,
): string | null {
  return explicitInstant.safeParse(value).data ?? null;
}

function explicitInstantParts(value: string) {
  if (readExplicitInstant(value) === null) return null;
  const match =
    /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?)(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$/.exec(
      value,
    );
  if (!match) return null;
  const wholeSecond = Date.parse(`${match[1]}${match[3]}`);
  if (!Number.isFinite(wholeSecond)) return null;
  return { wholeSecond, fraction: match[2] ?? "" };
}

/** Compare zoned timestamps without discarding fractional digits. */
export function compareExplicitInstants(left: string, right: string) {
  const leftParts = explicitInstantParts(left);
  const rightParts = explicitInstantParts(right);
  if (!leftParts || !rightParts) return null;
  if (leftParts.wholeSecond !== rightParts.wholeSecond) {
    return leftParts.wholeSecond < rightParts.wholeSecond ? -1 : 1;
  }
  const width = Math.max(leftParts.fraction.length, rightParts.fraction.length);
  const leftFraction = leftParts.fraction.padEnd(width, "0");
  const rightFraction = rightParts.fraction.padEnd(width, "0");
  return leftFraction === rightFraction
    ? 0
    : leftFraction < rightFraction
      ? -1
      : 1;
}

/** Keep only complete millisecond clock ticks inside a half-open grant. */
export function containedClockBoundary(
  value: string,
  role: "start" | "end",
): number | null {
  const parts = explicitInstantParts(value);
  if (!parts) return null;
  const milliseconds = Number(parts.fraction.slice(0, 3).padEnd(3, "0"));
  const hasRemainder = /[1-9]/.test(parts.fraction.slice(3));
  return (
    parts.wholeSecond +
    milliseconds +
    (role === "start" && hasRemainder ? 1 : 0)
  );
}

/** Recheck a long deadline on each safe timer tick and cancel on scope change. */
export function scheduleClockBoundary(
  boundary: number,
  notify: () => void,
): () => void {
  const maxDelay = 2_147_483_647;
  const delay = () => Math.min(maxDelay, Math.max(0, boundary - Date.now()));
  const check = () => {
    if (Date.now() >= boundary) {
      notify();
    } else {
      timeout = globalThis.setTimeout(check, delay());
    }
  };
  let timeout = globalThis.setTimeout(check, delay());
  return () => globalThis.clearTimeout(timeout);
}

export function normalizeTemporalInstant(value: string | null | undefined) {
  if (!value) {
    return null;
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  return date.toISOString();
}

export function normalizeTemporalScope(
  scope: TemporalScope | null | undefined,
): TemporalScope | null {
  if (!scope) {
    return null;
  }
  const normalized: TemporalScope = {
    validAt: normalizeTemporalInstant(scope.validAt),
    txAt: normalizeTemporalInstant(scope.txAt),
    branch: normalizeOptionalString(scope.branch),
    snapshotId: normalizeOptionalString(scope.snapshotId),
    scenarioId: normalizeOptionalString(scope.scenarioId),
  };
  return hasTemporalScope(normalized) ? normalized : null;
}

export function hasTemporalScope(scope: TemporalScope | null | undefined) {
  return Boolean(
    scope?.validAt ||
    scope?.txAt ||
    scope?.branch ||
    scope?.snapshotId ||
    scope?.scenarioId,
  );
}

export function temporalScopeKey(
  scope: TemporalScope | null | undefined,
): TemporalScopeKey {
  const normalized = normalizeTemporalScope(scope);
  return {
    validAt: normalized?.validAt ?? null,
    txAt: normalized?.txAt ?? null,
    branch: normalized?.branch ?? null,
    snapshotId: normalized?.snapshotId ?? null,
    scenarioId: normalized?.scenarioId ?? null,
  };
}

export function compareTemporalScopes(
  left: TemporalScope | null | undefined,
  right: TemporalScope | null | undefined,
) {
  return (
    JSON.stringify(temporalScopeKey(left)) ===
    JSON.stringify(temporalScopeKey(right))
  );
}

export function toApiTemporalParams(scope: TemporalScope | null | undefined) {
  const normalized = normalizeTemporalScope(scope);
  if (!normalized) {
    return {};
  }
  return withoutUndefined({
    valid_at: normalized.validAt ?? undefined,
    tx_at: normalized.txAt ?? undefined,
    branch: normalized.branch ?? undefined,
    snapshot_id: normalized.snapshotId ?? undefined,
    scenario_id: normalized.scenarioId ?? undefined,
  });
}

export function fromApiTemporalScope(
  scope:
    | {
        valid_at?: string | null;
        tx_at?: string | null;
        branch?: string | null;
        snapshot_id?: string | null;
        scenario_id?: string | null;
      }
    | null
    | undefined,
): TemporalScope | null {
  return normalizeTemporalScope(
    scope
      ? {
          validAt: scope.valid_at,
          txAt: scope.tx_at,
          branch: scope.branch,
          snapshotId: scope.snapshot_id,
          scenarioId: scope.scenario_id,
        }
      : null,
  );
}

export function toApiTemporalRange(
  range:
    | {
        earliest?: string | null;
        latest?: string | null;
      }
    | null
    | undefined,
): TemporalRange {
  return {
    earliest: normalizeTemporalInstant(range?.earliest) ?? null,
    latest: normalizeTemporalInstant(range?.latest) ?? null,
  };
}

export function clampTemporalInstant(
  value: string,
  range: TemporalRange | null | undefined,
) {
  const instant = normalizeTemporalInstant(value);
  if (!instant || !range) {
    return instant;
  }
  const time = new Date(instant).getTime();
  const earliest = range.earliest ? new Date(range.earliest).getTime() : null;
  const latest = range.latest ? new Date(range.latest).getTime() : null;
  if (earliest !== null && time < earliest) {
    return range.earliest;
  }
  if (latest !== null && time > latest) {
    return range.latest;
  }
  return instant;
}

export function stepTemporalInstant(
  value: string | null | undefined,
  amountMs: number,
  range?: TemporalRange | null,
) {
  const base =
    normalizeTemporalInstant(value) ?? normalizeTemporalInstant(range?.latest);
  const next = new Date(
    (base ? new Date(base).getTime() : Date.now()) + amountMs,
  );
  return clampTemporalInstant(next.toISOString(), range) ?? next.toISOString();
}

export function formatTemporalAnnouncement(
  scope: TemporalScope,
  locale = "en",
) {
  const selected = formatTemporalDate(scope.validAt, locale);
  const knowledge = formatTemporalDate(scope.txAt, locale);
  if (locale.startsWith("uk")) {
    return scope.txAt
      ? "Вибрано час дії " + selected + ". Час реєстрації " + knowledge
      : "Вибрано час дії " + selected;
  }
  return scope.txAt
    ? "Requested valid time " + selected + ". Knowledge as of " + knowledge
    : "Requested valid time " + selected;
}

export function formatTemporalDate(
  value: string | null | undefined,
  locale = "en",
) {
  const normalized = normalizeTemporalInstant(value);
  if (!normalized) {
    return "latest";
  }
  const date = new Intl.DateTimeFormat(locale, {
    timeZone: "UTC",
    day: "numeric",
    month: "long",
    year: "numeric",
  }).format(new Date(normalized));
  return date + " " + normalized.slice(11, -1).replace(/\.000$/, "") + " UTC";
}

function normalizeOptionalString(value: string | null | undefined) {
  const trimmed = value?.trim();
  return trimmed ? trimmed : null;
}

function withoutUndefined<T extends Record<string, unknown>>(value: T) {
  return Object.fromEntries(
    Object.entries(value).filter(
      (entry): entry is [string, unknown] => entry[1] !== undefined,
    ),
  ) as Partial<T>;
}
