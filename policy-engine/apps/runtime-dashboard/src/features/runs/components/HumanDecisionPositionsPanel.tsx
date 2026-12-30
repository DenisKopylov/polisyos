import { Card } from "@polisyos/atlas-ui";

import {
  humanDecisionPositionSelectorFromGateRequest,
  useHumanDecisionPositions,
} from "@/api/hooks/useHumanDecisionPositions";
import type { components } from "@/api/types";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

type PositionReadback =
  components["schemas"]["HumanDecisionPositionSetReadback"];

function countPositions(
  readback: PositionReadback,
  position: PositionReadback["positions"][number]["position"],
  currentness: PositionReadback["positions"][number]["currentness"],
): number {
  return readback.positions.filter(
    (entry) => entry.position === position && entry.currentness === currentness,
  ).length;
}

export function HumanDecisionPositionsPanel({
  currentCaseId,
  decisionRequest,
  runId,
  tenantId,
}: Readonly<{
  currentCaseId: string | null | undefined;
  decisionRequest:
    | components["schemas"]["HumanDecisionRequestSurface"]
    | null
    | undefined;
  runId: string;
  tenantId: string | null | undefined;
}>) {
  const { t } = useI18n();
  const selector = humanDecisionPositionSelectorFromGateRequest(
    decisionRequest,
    currentCaseId,
  );
  const query = useHumanDecisionPositions(runId, tenantId, selector);

  return (
    <Card
      className="min-w-0 space-y-4 break-words"
      data-testid="human-decision-positions"
    >
      <div>
        <p className="eyebrow">
          {t("pages.runs.report.humanDecision.positions.eyebrow")}
        </p>
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.humanDecision.positions.title")}
        </h2>
      </div>
      <p>{t("pages.runs.report.humanDecision.positions.scopeNote")}</p>

      {!selector ? (
        <p role="status">
          {t("pages.runs.report.humanDecision.positions.scopeMissing")}
        </p>
      ) : query.isPending ? (
        <p aria-live="polite" role="status">
          {t("pages.runs.report.humanDecision.positions.loading")}
        </p>
      ) : query.isError || !query.data ? (
        <p role="status">
          {t("pages.runs.report.humanDecision.positions.unavailable")}
        </p>
      ) : (
        <div className="space-y-4">
          {query.data.artifact_inventory_status === "complete" ? (
            <p>
              {t("pages.runs.report.humanDecision.positions.inventoryComplete")}
            </p>
          ) : (
            <p role="status">
              {t(
                "pages.runs.report.humanDecision.positions.inventoryNotEstablished",
              )}
            </p>
          )}
          {query.data.options.length > 0 ? (
            <ol className="space-y-3">
              {query.data.options.map((option, index) => (
                <li
                  className="border-border-subtle rounded-md border p-3"
                  key={option.option_id}
                >
                  <h3 className="font-semibold">
                    {t("pages.runs.report.humanDecision.positions.option")}{" "}
                    {index + 1}
                  </h3>
                  <dl className="mt-2 grid gap-x-4 gap-y-2 text-sm sm:grid-cols-2">
                    <div>
                      <dt>
                        {t(
                          "pages.runs.report.humanDecision.positions.currentSupport",
                        )}
                      </dt>
                      <dd>{option.current_support_count}</dd>
                    </div>
                    <div>
                      <dt>
                        {t(
                          "pages.runs.report.humanDecision.positions.currentObjections",
                        )}
                      </dt>
                      <dd>{option.current_objection_count}</dd>
                    </div>
                    <div>
                      <dt>
                        {t(
                          "pages.runs.report.humanDecision.positions.currentAdvice",
                        )}
                      </dt>
                      <dd>{option.current_advice_count}</dd>
                    </div>
                    <div>
                      <dt>
                        {t(
                          "pages.runs.report.humanDecision.positions.currentRecusals",
                        )}
                      </dt>
                      <dd>{option.current_recusal_count}</dd>
                    </div>
                  </dl>
                  {option.current_support_count === 0 ? (
                    <p className="mt-2 text-sm">
                      {t("pages.runs.report.humanDecision.positions.noSupport")}
                    </p>
                  ) : null}
                </li>
              ))}
            </ol>
          ) : query.data.artifact_inventory_status === "complete" ? (
            <p>{t("pages.runs.report.humanDecision.positions.noPositions")}</p>
          ) : null}
          <dl className="grid gap-2 text-sm sm:grid-cols-2">
            <div>
              <dt>
                {t(
                  "pages.runs.report.humanDecision.positions.expiredObjections",
                )}
              </dt>
              <dd>{countPositions(query.data, "objection", "expired")}</dd>
            </div>
            <div>
              <dt>
                {t(
                  "pages.runs.report.humanDecision.positions.revalidationObjections",
                )}
              </dt>
              <dd>
                {countPositions(
                  query.data,
                  "objection",
                  "revalidation_required",
                )}
              </dd>
            </div>
          </dl>
          <p>
            {t("pages.runs.report.humanDecision.positions.denominatorNote")}
          </p>
          <p>{t("pages.runs.report.humanDecision.positions.noAuthority")}</p>
          <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />
        </div>
      )}
    </Card>
  );
}
