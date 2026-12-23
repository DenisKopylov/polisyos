import { createContext, type ReactNode, useContext, useMemo } from "react";
import type { ProjectionFreshness } from "@polisyos/runtime-api-client";

import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  isEpochSemantics,
  type EpochSemantics,
} from "@/shared/lib/domain/epochSemantics";
import { cn } from "@/shared/lib/utils";

import { presentCacheAgeLabel } from "./cacheAgePresentation";
import { presentDecisionValidityStatus } from "./decisionValidityPresentation";

export {
  epochNonreceipt,
  formatEpochSemanticsSummary,
  isEpochSemantics,
  type EpochProjectionStatus,
  type EpochSemantics,
} from "@/shared/lib/domain/epochSemantics";

const EpochSemanticsContext = createContext<EpochSemantics | null>(null);

export function EpochSemanticsProvider({
  children,
  value,
}: {
  children: ReactNode;
  value: EpochSemantics;
}) {
  if (!isEpochSemantics(value)) {
    throw new TypeError("epoch semantics provider requires admitted semantics");
  }
  return (
    <EpochSemanticsContext.Provider value={value}>
      {children}
    </EpochSemanticsContext.Provider>
  );
}

export function useEpochSemantics(): EpochSemantics {
  return useContext(EpochSemanticsContext) ?? epochNonreceipt();
}

const AS_OF_REASONS = [
  "epoch_projection_not_established",
  "epoch_scope_unresolved",
  "owner_time_not_established",
] as const;

type Translate = ReturnType<typeof useOptionalI18n>["t"];

function asOfReasonLabel(
  reason: EpochSemantics["asOfReason"],
  t: Translate,
): string | null {
  if (reason === null) return null;
  return (AS_OF_REASONS as readonly string[]).includes(reason)
    ? t(`epochChrome.asOfReason.${reason}`)
    : reason;
}

function sourceTimeBasisLabel(
  basis: ProjectionFreshness["basis"] | null | undefined,
  t: Translate,
): string | null {
  switch (basis) {
    case "source_timestamp":
      return t("epochChrome.sourceTimeBasisValue.source_timestamp");
    case "filesystem_mtime":
      return t("epochChrome.sourceTimeBasisValue.filesystem_mtime");
    case "request_observation":
      return t("epochChrome.sourceTimeBasisValue.request_observation");
    default:
      return null;
  }
}

export type TimeSemanticsLabelProps = {
  cacheAgeLabel?: unknown;
  children?: ReactNode;
  className?: string;
  epochSemantics?: EpochSemantics | null;
  freshness?: ProjectionFreshness | null;
  payloadAsOf?: string | null;
  payloadTimeRole?: "payload" | "register_snapshot";
  txAt?: string | null;
  validAt?: string | null;
};

export function TimeSemanticsLabel({
  cacheAgeLabel,
  children,
  className,
  epochSemantics,
  freshness,
  payloadAsOf,
  payloadTimeRole = "payload",
  txAt,
  validAt,
}: TimeSemanticsLabelProps) {
  const { t } = useOptionalI18n();
  const inheritedEpochSemantics = useEpochSemantics();
  const epoch = useMemo(
    () => epochSemantics ?? inheritedEpochSemantics,
    [epochSemantics, inheritedEpochSemantics],
  );
  const cacheAge = presentCacheAgeLabel(cacheAgeLabel);
  const cacheAgeValue = cacheAge.ownerLabel ?? "unknown";
  const epochStatus = t(`epochChrome.status.${epoch.status}`);
  const validity = presentDecisionValidityStatus(epoch.validityStatus, t);
  const validityLabel =
    validity.label ?? t("epochChrome.status.not_established");
  const asOfLabel = epoch.asOf ?? asOfReasonLabel(epoch.asOfReason, t);
  const reportedOnly =
    freshness?.basis === "request_observation" &&
    freshness.state === "observed" &&
    Boolean(freshness.source_as_of);
  const sourceAsOfLabel =
    freshness?.basis === "filesystem_mtime"
      ? t("epochChrome.sourceFileModifiedAt")
      : reportedOnly
        ? t("epochChrome.reportedSourceTime")
        : t("epochChrome.sourceAsOf");
  const sourceAsOfValue =
    freshness?.basis === "source_timestamp" ||
    freshness?.basis === "filesystem_mtime" ||
    reportedOnly
      ? freshness.source_as_of
      : null;

  return (
    <dl
      className={cn(
        "text-muted-foreground grid min-w-0 grid-cols-1 gap-1 border-l-2 pl-2 text-xs",
        epoch.status === "current"
          ? "border-[var(--color-status-approved)]"
          : "border-[var(--color-status-warning)] bg-[color-mix(in_srgb,var(--color-status-warning)_8%,transparent)]",
        className,
      )}
      data-cache-age-presentation={cacheAge.classification}
      data-epoch-presentation={epoch.kind}
      data-epoch-status={epoch.status}
      data-validity-status={epoch.validityStatus ?? "not_established"}
      data-validity-recognition={validity.recognition}
      data-testid="time-semantics"
    >
      <TimeEntry
        label={t("epochChrome.validAt")}
        testId="valid-at"
        value={validAt}
      />
      <TimeEntry label={t("epochChrome.txAt")} testId="tx-at" value={txAt} />
      <TimeEntry
        label={
          payloadTimeRole === "register_snapshot"
            ? t("trust.asOfLabel")
            : t("epochChrome.payloadAsOf")
        }
        testId="payload-as-of"
        value={payloadAsOf}
      />
      <TimeEntry
        label={sourceAsOfLabel}
        testId="source-as-of"
        value={sourceAsOfValue}
      />
      <TimeEntry
        label={t("epochChrome.sourceTimeBasis")}
        testId="source-time-basis"
        value={sourceTimeBasisLabel(freshness?.basis, t)}
        rawValue={freshness?.basis}
      />
      <TimeEntry
        label={t("epochChrome.observedAt")}
        testId="observed-at"
        value={freshness?.observed_at}
      />
      <TimeEntry
        label={t("epochChrome.sourceState")}
        testId="source-state"
        value={freshness?.state}
      />
      <TimeEntry
        label={t("epochChrome.asOf")}
        testId="as-of"
        value={asOfLabel}
        rawValue={epoch.asOf ?? epoch.asOfReason}
      />
      <TimeEntry
        label={t("epochChrome.epoch")}
        testId="epoch"
        value={epoch.currentEpochRef ?? t("epochChrome.notEstablished")}
      />
      <TimeEntry
        label={t("epochChrome.epochStatus")}
        testId="epoch-status"
        value={epochStatus}
      />
      <TimeEntry
        label={t("epochChrome.validity")}
        testId="validity"
        value={validityLabel}
        rawValue={epoch.validityStatus}
        recognition={validity.recognition}
      />
      <TimeEntry
        label={t("epochChrome.revalidation")}
        testId="revalidation"
        value={t(
          epoch.revalidationRequired
            ? "epochChrome.required"
            : epoch.status === "not_established"
              ? "epochChrome.status.not_established"
              : "epochChrome.notRequired",
        )}
      />
      {children}
      <TimeEntry
        label={t("epochChrome.cacheAge")}
        testId="cache-age"
        value={`${cacheAgeValue} (${cacheAge.classification})`}
      />
    </dl>
  );
}

function TimeEntry({
  label,
  testId,
  value,
  rawValue = value,
  recognition,
}: {
  label: string;
  testId: string;
  value: string | null | undefined;
  rawValue?: string | null;
  recognition?: "recognized" | "unrecognized" | "not_established";
}) {
  const { t } = useOptionalI18n();
  const visibleValue =
    value !== null && value !== undefined && value.trim().length > 0
      ? value
      : t("epochChrome.valueUnknown");
  return (
    <div
      className="flex flex-wrap gap-1"
      data-raw-value={rawValue ?? ""}
      data-value-recognition={recognition}
      data-testid={`time-semantics-${testId}`}
    >
      <dt className="font-semibold">{label}:</dt>
      <dd className="min-w-0 font-mono [overflow-wrap:anywhere]">
        {visibleValue}
      </dd>
    </div>
  );
}
