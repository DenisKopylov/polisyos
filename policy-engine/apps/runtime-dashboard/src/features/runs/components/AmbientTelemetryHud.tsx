import { useEffect, useMemo, useReducer } from "react";
import { Activity, Radio, SlidersHorizontal, TimerReset } from "lucide-react";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import type { RunInspectorSummary } from "@/features/runs/context/RunInspectorContext";
import {
  completeReadingOnboardingStep,
  OPERATOR_CRAFT_CHANGED_EVENT,
  readReviewerThresholdProfile,
  setReviewerThreshold,
} from "@/features/runs/domain/operatorCraft";
import type { PublicDecisionPacket } from "@/features/runs/domain/publicationPacket";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import { formatDate, formatNumber, formatPercent } from "@/shared/lib/utils";
import { Badge, Slider } from "@polisyos/atlas-ui";

export function AmbientTelemetryHud({
  activeTab,
  packet,
  runId,
  summary,
}: {
  activeTab: string;
  packet: PublicDecisionPacket;
  runId: string;
  summary: RunInspectorSummary;
}) {
  const { locale, t } = useI18n();
  const authz = useMaybeAuthz();
  const scope = useMemo(
    () =>
      authz?.status === "ready" && authz.user?.tenant_id && authz.user.user_id
        ? {
            tenantId: authz.user.tenant_id,
            userId: authz.user.user_id,
          }
        : null,
    [authz?.status, authz?.user?.tenant_id, authz?.user?.user_id],
  );
  const temporalCursor = useMaybeTemporalCursor();
  const { flags, source, status } = useFeatureFlags();
  const [operatorCraftVersion, refreshOperatorCraft] = useReducer(
    (value: number) => value + 1,
    0,
  );
  const enabledFlagCount = Object.values(flags).filter(Boolean).length;
  const effectiveScope = temporalCursor?.effectiveScope ?? null;
  const validAt = readExplicitInstant(effectiveScope?.validAt);
  const thresholdProfile = useMemo(
    () => readReviewerThresholdProfile(scope),
    [operatorCraftVersion, scope],
  );
  useEffect(() => {
    const onChange = () => refreshOperatorCraft();
    globalThis.addEventListener?.(OPERATOR_CRAFT_CHANGED_EVENT, onChange);
    return () => {
      globalThis.removeEventListener?.(OPERATOR_CRAFT_CHANGED_EVENT, onChange);
    };
  }, []);

  function handleThresholdChange([next]: number[]) {
    if (typeof next !== "number") {
      return;
    }
    setReviewerThreshold({
      next,
      packet,
      reviewerId: scope?.userId,
      runId,
      sequence: thresholdProfile.auditEvent ? 1 : 0,
      scope,
    });
    completeReadingOnboardingStep({
      packet,
      reviewerId: scope?.userId,
      runId,
      scope,
      stepId: "set_threshold",
    });
    refreshOperatorCraft();
  }

  return (
    <aside
      aria-label={t("phase32.telemetry.title")}
      className="border-line bg-panel/95 shadow-panel mt-5 hidden min-w-0 rounded-2xl border p-3 [overflow-wrap:anywhere] md:block xl:sticky xl:top-4"
      data-testid="ambient-telemetry-hud"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <div className="flex min-w-0 items-center gap-2">
          <span className="bg-accent/15 text-accent rounded-full p-1.5">
            <Activity className="size-4" />
          </span>
          <div>
            <p className="text-sm font-semibold">
              {t("phase32.telemetry.title")}
            </p>
            <p className="text-muted font-mono text-[11px]">{runId}</p>
          </div>
        </div>
        <Badge kind={summary.liveTransport ? "info" : "warn"}>
          {summary.liveTransport
            ? t("phase32.telemetry.live")
            : t("phase32.telemetry.degraded")}
        </Badge>
      </div>

      <div className="mt-3 grid gap-2 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <span className="text-muted inline-flex items-center gap-1">
            <Radio className="size-3" />
            {t("phase32.telemetry.transport")}
          </span>
          <strong>{summary.transportStatus}</strong>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <span className="text-muted inline-flex items-center gap-1">
            <TimerReset className="size-3" />
            {t("phase32.telemetry.scope")}
          </span>
          <strong data-testid="ambient-telemetry-valid-at">
            {validAt ? (
              <time
                data-testid="ambient-telemetry-valid-at-time"
                dateTime={validAt}
              >
                {formatDate(validAt, locale, {
                  day: "numeric",
                  hour: "numeric",
                  minute: "2-digit",
                  month: "short",
                  second: "2-digit",
                  timeZone: "UTC",
                  timeZoneName: "short",
                  year: "numeric",
                })}
              </time>
            ) : (
              t("epochChrome.status.not_established")
            )}
          </strong>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <span className="text-muted">{t("phase32.telemetry.flags")}</span>
          <strong>
            {t("phase32.telemetry.flagCount", {
              value: formatNumber(enabledFlagCount),
              source,
              status: status.label,
            })}
          </strong>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <span className="text-muted">{t("phase32.telemetry.surface")}</span>
          <strong>{activeTab}</strong>
        </div>
        <div
          className="border-line bg-background/55 mt-1 rounded-xl border p-2"
          data-testid="ambient-trust-threshold"
        >
          <div className="mb-2 flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
            <span className="text-muted inline-flex items-center gap-1">
              <SlidersHorizontal className="size-3" />
              {t("phase36.threshold.short")}
            </span>
            <strong>
              {formatPercent(thresholdProfile.threshold, {
                maximumFractionDigits: 0,
              })}
            </strong>
          </div>
          <Slider
            aria-label={t("phase36.threshold.title")}
            max={1}
            min={0}
            step={0.05}
            value={[thresholdProfile.threshold]}
            onValueChange={handleThresholdChange}
            thumbLabels={[t("phase36.threshold.title")]}
          />
        </div>
      </div>
    </aside>
  );
}
