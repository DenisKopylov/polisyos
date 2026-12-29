import { useMemo } from "react";

import { useCounterfactualMetrics } from "@/api/hooks/useCounterfactualMetrics";
import { useRunScenarios } from "@/api/hooks/useScenarioCapabilities";
import type { CounterfactualMetricsPayload } from "@/api/validators";
import { useMaybeCounterfactual } from "@/app/providers/useCounterfactual";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { jsonValueEquals } from "@/shared/lib/domain/jsonValueEquals";
import { cn } from "@/shared/lib/utils";
import {
  CounterfactualMetricChart,
  CounterfactualModeSwitch,
  ScenarioManifestPanel,
  ScenarioPicker,
} from "@/shared/ui/counterfactual";
import { CounterfactualQuantity } from "@/shared/ui/quantity";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

import { ScenarioInterventionValues } from "./ScenarioInterventionValues";
import {
  scenarioInventoryMessageKey,
  resolveScenarioInventory,
} from "@/api/hooks/scenarioInventory";
import { ScenarioStatusPanel } from "./ScenarioStatusPanel";

type ScenarioWorkbenchProps = {
  runId: string;
  className?: string;
};

const scenarioEpochNonreceipt = epochNonreceipt();

function generatedScenarioDefinition(
  scenario: CounterfactualMetricsPayload["scenario"],
) {
  // Generated requests can rebuild the computation timestamp and echo different
  // scenario selectors. The manifest ID and all other scope coordinates still match.
  return {
    ...scenario,
    computed_at: undefined,
    temporal_scope: scenario.temporal_scope
      ? { ...scenario.temporal_scope, scenario_id: undefined }
      : null,
  };
}

export function ScenarioWorkbench({
  runId,
  className,
}: ScenarioWorkbenchProps) {
  const { t } = useI18n();
  const counterfactual = useMaybeCounterfactual();
  const scenariosQuery = useRunScenarios(runId);
  const { inventoryState, scenarios } = resolveScenarioInventory(
    runId,
    scenariosQuery,
  );
  const selectedScenario =
    scenarios.find((scenario) => scenario.id === counterfactual?.scenarioId) ??
    scenarios[0] ??
    null;
  const selectedScenarioId = selectedScenario?.id ?? null;
  const metricsQuery = useCounterfactualMetrics(runId, {
    scenarioScope: {
      scenarioId: selectedScenarioId,
      mode: counterfactual?.mode ?? "actual",
    },
    enabled: Boolean(selectedScenarioId),
  });
  const selectedResult = useMemo(() => {
    const response = metricsQuery.data;
    if (
      !selectedScenario ||
      !response ||
      response.run_id !== runId ||
      response.metrics == null
    ) {
      return null;
    }
    const manifestHash = selectedScenario.manifest_hash;
    const hashlessGenerated =
      !manifestHash &&
      (selectedScenario.lifecycle_status ?? "generated") === "generated" &&
      (selectedScenario.revision ?? 1) === 1;
    const manifestMatches = hashlessGenerated
      ? jsonValueEquals(
          generatedScenarioDefinition(selectedScenario),
          generatedScenarioDefinition(response.scenario),
        )
      : manifestHash && jsonValueEquals(selectedScenario, response.scenario);
    if (!manifestMatches) return null;
    const rows = Object.values(response.metrics);
    if (rows.length === 0) return { scenario: response.scenario, rows };
    // The Runtime computes the reference hash even for generated manifests.
    const refHash = manifestHash || rows[0]?.scenario_ref.manifest_hash;
    return refHash &&
      rows.every(
        ({ scenario_ref }) =>
          scenario_ref.id === selectedScenario.id &&
          scenario_ref.baseline_run_id === runId &&
          scenario_ref.status === selectedScenario.status &&
          scenario_ref.manifest_hash === refHash,
      )
      ? { scenario: response.scenario, rows }
      : null;
  }, [metricsQuery.data, runId, selectedScenario]);
  const displayedScenario = selectedResult?.scenario ?? selectedScenario;
  const metricsState = !selectedScenario
    ? "inactive"
    : metricsQuery.isPending
      ? "pending"
      : metricsQuery.isError
        ? "request_error"
        : !metricsQuery.data?.metrics || !selectedResult
          ? "mismatch"
          : selectedResult.rows.length === 0
            ? "empty"
            : selectedScenario.status === "draft"
              ? "draft_rows"
              : "available";
  const metricsMessage =
    metricsState === "pending"
      ? t("shared.ui.counterfactual.loadingMetrics")
      : metricsState === "request_error"
        ? t("shared.ui.counterfactual.metricsLoadError")
        : metricsState === "mismatch"
          ? t("shared.ui.counterfactual.metricsResponseMismatch")
          : metricsState === "empty"
            ? displayedScenario?.status === "draft"
              ? t("shared.ui.counterfactual.draftNoEstimate")
              : t("shared.ui.counterfactual.noMetrics")
            : metricsState === "draft_rows"
              ? t("shared.ui.counterfactual.draftComparison")
              : metricsState === "available" &&
                  displayedScenario?.model_family ===
                    "runtime-counterfactual-linearized"
                ? t("shared.ui.counterfactual.sensitivityPreview")
                : null;
  const metrics =
    metricsState === "available" ? (selectedResult?.rows ?? []) : [];
  const pickerDisabledReason =
    inventoryState.kind === "available"
      ? undefined
      : t(scenarioInventoryMessageKey(inventoryState));

  return (
    <section className={cn("space-y-4", className)}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold">
            {t("shared.ui.counterfactual.workbench")}
          </h2>
          <p className="text-muted text-sm">
            {t("shared.ui.counterfactual.workbenchSubtitle")}
          </p>
        </div>
        <CounterfactualModeSwitch />
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(260px,0.8fr)_minmax(0,1.2fr)]">
        <div className="space-y-4">
          <ScenarioPicker
            disabledReason={pickerDisabledReason}
            scenarios={scenarios}
            value={selectedScenarioId}
          />
          {displayedScenario ? (
            <>
              <ScenarioManifestPanel scenario={displayedScenario} />
              {displayedScenario.interventions.map((intervention) => (
                <ScenarioInterventionValues
                  key={intervention.field + ":" + intervention.operator}
                  intervention={intervention}
                />
              ))}
            </>
          ) : null}
          <ScenarioStatusPanel
            inventoryState={inventoryState}
            scenario={displayedScenario}
          />
        </div>

        <div className="space-y-3">
          <h3 className="text-sm font-semibold">
            {t("shared.ui.counterfactual.metrics")}
          </h3>
          {metricsMessage ? (
            <p
              className="text-muted text-sm"
              role={
                metricsState === "request_error" || metricsState === "mismatch"
                  ? "alert"
                  : undefined
              }
            >
              {metricsMessage}
            </p>
          ) : null}
          {metricsState === "available" ? (
            <TimeSemanticsLabel epochSemantics={scenarioEpochNonreceipt} />
          ) : null}
          <div className="grid gap-2">
            {metrics.map((metric) => (
              <div
                key={metric.metric_id}
                className="border-border space-y-2 rounded-md border p-2"
              >
                <CounterfactualMetricChart
                  metric={metric}
                  assumptions={displayedScenario?.assumptions ?? []}
                />
                <CounterfactualQuantity value={metric} />
              </div>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
}
