import { useId } from "react";
import type { ScenarioManifest } from "@polisyos/runtime-api-client";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";

import {
  scenarioInventoryMessageKey,
  type ScenarioInventoryState,
} from "@/api/hooks/scenarioInventory";

type ScenarioStatusProjection = Pick<
  ScenarioManifest,
  "known_limitations" | "stale_reasons" | "status"
>;

type ScenarioStatusPanelProps = {
  scenario: ScenarioStatusProjection | null;
  inventoryState: ScenarioInventoryState;
  className?: string;
};

export function ScenarioStatusPanel({
  scenario,
  inventoryState,
  className,
}: ScenarioStatusPanelProps) {
  const { t } = useI18n();
  const inventoryId = useId();
  const validationId = useId();
  const staleReasons = scenario?.stale_reasons ?? [];
  const limitations = scenario?.known_limitations ?? [];

  return (
    <div className={cn("space-y-3", className)}>
      <section
        aria-labelledby={inventoryId}
        className="border-border rounded-md border p-3"
      >
        <h3 className="text-sm font-semibold" id={inventoryId}>
          {t("shared.ui.counterfactual.scenarioInventory")}
        </h3>
        <p
          aria-live={inventoryState.kind === "pending" ? "polite" : undefined}
          className="text-muted mt-1 text-sm"
          role={inventoryState.kind === "error" ? "alert" : undefined}
        >
          {t(scenarioInventoryMessageKey(inventoryState))}
        </p>
      </section>

      <section
        aria-labelledby={validationId}
        className="border-border rounded-md border p-3"
      >
        <h3 className="text-sm font-semibold" id={validationId}>
          {t("shared.ui.counterfactual.validation")}
        </h3>
        {scenario ? (
          <>
            <dl className="mt-1 text-sm">
              <div>
                <dt className="text-muted">
                  {t("shared.ui.counterfactual.scenarioStatus")}
                </dt>
                <dd data-raw-value={scenario.status}>
                  {t(`shared.ui.counterfactual.status.${scenario.status}`)}
                </dd>
              </div>
            </dl>
            {staleReasons.length > 0 ? (
              <div className="mt-2">
                <h4 className="text-muted text-xs font-semibold">
                  {t("shared.ui.counterfactual.staleReasons")}
                </h4>
                <ul className="text-muted list-inside list-disc text-sm">
                  {staleReasons.map((reason) => (
                    <li key={reason}>{reason}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            {limitations.length > 0 ? (
              <div className="mt-2">
                <h4 className="text-muted text-xs font-semibold">
                  {t("shared.ui.counterfactual.knownLimitations")}
                </h4>
                <ul className="text-muted list-inside list-disc text-sm">
                  {limitations.map((limitation) => (
                    <li key={limitation}>{limitation}</li>
                  ))}
                </ul>
              </div>
            ) : null}
          </>
        ) : (
          <p className="text-muted mt-1 text-sm">
            {t("shared.ui.counterfactual.validationUnavailable")}
          </p>
        )}
      </section>
    </div>
  );
}
