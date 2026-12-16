import type { ScenarioListPayload } from "@/api/validators";
import { useI18n } from "@/shared/i18n/LocaleProvider";

type ScenarioManifest = NonNullable<ScenarioListPayload["scenarios"]>[number];
type ScenarioIntervention = ScenarioManifest["interventions"][number];

type ScenarioInterventionValuesProps = {
  intervention: ScenarioIntervention;
};

function pointText(point: number | null | undefined, unavailable: string) {
  return typeof point === "number" && Number.isFinite(point)
    ? String(point)
    : unavailable;
}

export function ScenarioInterventionValues({
  intervention,
}: ScenarioInterventionValuesProps) {
  const { t } = useI18n();
  const label =
    intervention.value.label ??
    intervention.baseline_value?.label ??
    intervention.field;
  const constraintCount = intervention.constraint_ids?.length ?? 0;
  const constraintMessage = constraintCount
    ? t("shared.ui.counterfactual.constraintHint", {
        count: constraintCount,
      })
    : null;

  return (
    <div aria-label={label} className="space-y-2" role="group">
      <p className="text-sm font-semibold">{label}</p>
      <dl className="grid gap-2 sm:grid-cols-2">
        <div>
          <dt className="text-muted text-xs">
            {t("shared.ui.counterfactual.baselineValue")}
          </dt>
          <dd className="font-mono">
            <output data-testid="baseline-value">
              {pointText(
                intervention.baseline_value?.point,
                t("shared.ui.counterfactual.baselineValueUnavailable"),
              )}
            </output>
          </dd>
        </div>
        <div>
          <dt className="text-muted text-xs">
            {t("shared.ui.counterfactual.scenarioValue")}
          </dt>
          <dd className="font-mono">
            <output data-testid="scenario-value">
              {pointText(
                intervention.value.point,
                t("shared.ui.counterfactual.scenarioValueUnavailable"),
              )}
            </output>
          </dd>
        </div>
      </dl>
      {constraintMessage ? (
        <p className="text-xs text-[var(--chart-warning)]">
          {constraintMessage}
        </p>
      ) : null}
    </div>
  );
}
