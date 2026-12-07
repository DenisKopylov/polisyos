import { Card, EmptyState, PanelSkeleton } from "@polisyos/atlas-ui";

import {
  type CycleBoardHealthProjection,
  useCycleBoardHealth,
} from "@/features/runs/api/useCycleBoardHealth";
import { useI18n } from "@/shared/i18n/LocaleProvider";

function HealthSignals({
  projection,
}: {
  projection: CycleBoardHealthProjection;
}) {
  const { t } = useI18n();
  const missing = t("pages.cycleBoard.health.notEstablished");

  return (
    <>
      <p className="text-muted-foreground text-sm">
        {t(
          projection.observation_scope === "operator_internal_frozen_rehearsal"
            ? "pages.cycleBoard.health.localScope"
            : "pages.cycleBoard.health.scope",
        )}
      </p>
      <dl className="grid gap-3 text-sm sm:grid-cols-2">
        <div>
          <dt className="font-medium">
            {t("pages.cycleBoard.health.campaign")}
          </dt>
          <dd>{missing}</dd>
        </div>
        <div>
          <dt className="font-medium">
            {t("pages.cycleBoard.health.diagnosis")}
          </dt>
          <dd>
            {t(`pages.cycleBoard.health.ceiling.${projection.search_ceiling}`)}
          </dd>
          <dd>
            {t(
              `pages.cycleBoard.health.causal.${projection.causal_interpretation}`,
            )}
          </dd>
        </div>
      </dl>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="border-b">
              <th className="py-2 pr-4" scope="col">
                {t("pages.cycleBoard.health.signal")}
              </th>
              <th className="py-2 pr-4" scope="col">
                {t("pages.cycleBoard.health.value")}
              </th>
              <th className="py-2 pr-4" scope="col">
                {t("pages.cycleBoard.health.window")}
              </th>
              <th className="py-2 pr-4" scope="col">
                {t("pages.cycleBoard.health.sources")}
              </th>
              <th className="py-2" scope="col">
                {t("pages.cycleBoard.health.uncertainty")}
              </th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {projection.signals.map((signal) => {
              const nameKey = `pages.cycleBoard.health.metricNames.${signal.metric_id}`;
              const name = t(nameKey);
              const reasonKey = signal.reason
                ? `pages.cycleBoard.health.reasons.${signal.reason}`
                : null;
              const reason = reasonKey ? t(reasonKey) : null;
              const uncertaintyKey = `pages.cycleBoard.health.uncertaintyMessages.${signal.uncertainty}`;
              const uncertainty = t(uncertaintyKey);
              return (
                <tr className="align-top" key={signal.metric_id}>
                  <th className="py-3 pr-4 font-medium" scope="row">
                    {name === nameKey ? signal.metric_id : name}
                    <span className="text-muted-foreground block font-normal">
                      {signal.owner}
                    </span>
                  </th>
                  <td className="py-3 pr-4">
                    {signal.status === "reported" &&
                      "owner_readings" in signal && (
                        <ul className="space-y-1">
                          {signal.owner_readings.map(
                            ({ reading, numerator, denominator }) => (
                              <li key={reading}>
                                {t(
                                  `pages.cycleBoard.health.ownerReadings.${reading}`,
                                )}{" "}
                                <span className="tabular-nums">
                                  {numerator} / {denominator}
                                </span>
                              </li>
                            ),
                          )}
                        </ul>
                      )}
                    {signal.status === "reported" &&
                      !("owner_readings" in signal) && (
                        <>
                          <p className="tabular-nums">{signal.value}</p>
                          <p className="tabular-nums">
                            {`${signal.numerator} / ${signal.denominator}`}
                          </p>
                          <p className="text-muted-foreground">
                            {t("pages.cycleBoard.health.reported")}
                          </p>
                        </>
                      )}
                    {signal.status === "not_established" && <p>{missing}</p>}
                    {reason ? (
                      <p className="text-muted-foreground">
                        {reason === reasonKey ? missing : reason}
                      </p>
                    ) : null}
                  </td>
                  <td className="py-3 pr-4">
                    {signal.window_start ? (
                      <time className="block" dateTime={signal.window_start}>
                        {signal.window_start}
                      </time>
                    ) : (
                      missing
                    )}
                    {signal.window_end ? (
                      <time className="block" dateTime={signal.window_end}>
                        {signal.window_end}
                      </time>
                    ) : null}
                  </td>
                  <td className="py-3 pr-4">
                    {signal.source_refs.length > 0 ? (
                      <ul className="space-y-1">
                        {signal.source_refs.map((ref) => (
                          <li className="font-mono break-all" key={ref}>
                            {ref}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      missing
                    )}
                  </td>
                  <td className="py-3">
                    {uncertainty === uncertaintyKey ? missing : uncertainty}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}

export function CycleBoardHealth() {
  const { t } = useI18n();
  const query = useCycleBoardHealth();
  const waiting = query.isLoading || query.isFetching;
  const projection =
    waiting || query.isPaused || query.isError ? undefined : query.data;

  return (
    <section aria-labelledby="cycle-board-health-heading">
      <Card aria-busy={waiting} className="space-y-4 p-4">
        <h2 className="text-lg font-semibold" id="cycle-board-health-heading">
          {t("pages.cycleBoard.health.title")}
        </h2>
        {waiting ? (
          <>
            <p className="sr-only" role="status">
              {t("pages.cycleBoard.health.loading")}
            </p>
            <PanelSkeleton rows={5} />
          </>
        ) : projection ? (
          <HealthSignals projection={projection} />
        ) : (
          <EmptyState
            title={t("pages.cycleBoard.health.loadError")}
            body={t("pages.cycleBoard.health.loadErrorBody")}
          />
        )}
      </Card>
    </section>
  );
}
