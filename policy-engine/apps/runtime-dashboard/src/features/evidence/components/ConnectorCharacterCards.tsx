import type { ConnectorCharacterCard } from "../domain/productionSlice";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/lib/utils";
import { Quantity } from "@/shared/ui/quantity";
import { Badge, Card, EmptyState } from "@polisyos/atlas-ui";

export function ConnectorCharacterCards({
  cards,
}: {
  cards: ConnectorCharacterCard[];
}) {
  const { t } = useI18n();

  if (cards.length === 0) {
    return (
      <Card data-testid="connector-character-cards">
        <EmptyState
          title={t("phase32.connectors.emptyTitle")}
          body={t("phase32.connectors.emptyBody")}
        />
      </Card>
    );
  }

  return (
    <Card className="space-y-4" data-testid="connector-character-cards">
      <div className="panel-header">
        <div>
          <p className="eyebrow">{t("phase32.connectors.eyebrow")}</p>
          <h3>{t("phase32.connectors.title")}</h3>
        </div>
      </div>

      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        {cards.map((card) => (
          <article
            key={card.connectorId}
            className="border-line bg-surface/80 space-y-4 rounded-2xl border p-4"
          >
            <div className="flex items-start justify-between gap-3">
              <div>
                <h4 className="text-base font-semibold">{card.connectorId}</h4>
                <p className="text-muted mt-1 text-xs">
                  {t("phase32.connectors.namespaceVersion", {
                    namespace: card.namespace,
                    version: card.version,
                  })}
                </p>
              </div>
              {card.loaded === null ? (
                <Badge kind="neutral">{t("common.unknown")}</Badge>
              ) : (
                <Badge kind={card.loaded ? "ok" : "fail"}>
                  {card.loaded
                    ? t("phase32.connectors.loaded")
                    : t("phase32.connectors.unavailable")}
                </Badge>
              )}
            </div>

            <div className="flex items-center justify-between gap-2">
              <span className="text-muted text-xs font-semibold uppercase">
                {t("phase32.connectors.errorBudget")}
              </span>
              <Quantity
                format="percent"
                precision={0}
                value={card.errorBudgetBurn}
                variant="dense"
              />
            </div>

            <div className="text-muted grid gap-1 text-xs">
              <span>
                {t("phase32.connectors.datasets", {
                  value:
                    card.datasetCount === null
                      ? t("common.unknown")
                      : formatNumber(card.datasetCount),
                })}
              </span>
              <span>
                {t("phase32.connectors.profiles", {
                  value: formatNumber(card.profileCount),
                })}
              </span>
            </div>
          </article>
        ))}
      </div>
    </Card>
  );
}
