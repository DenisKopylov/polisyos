import { useState } from "react";

import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import {
  useSelectedSourceClaims,
  useSourceClaim,
} from "@/features/evidence/hooks/useSourceClaims";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Button, Card } from "@polisyos/atlas-ui";

const PUBLISHABILITY_STATUS_KEYS = {
  draft: "draft",
  internal_only: "internal_only",
  review_required: "review_required",
  publishable: "publishable",
  blocked: "blocked",
} as const;

function isPublishabilityStatus(
  value: string,
): value is keyof typeof PUBLISHABILITY_STATUS_KEYS {
  return Object.hasOwn(PUBLISHABILITY_STATUS_KEYS, value);
}

/** Read a deployment-selected claim without inferring a case or currentness binding. */
export function SourceClaimsPanel() {
  const { t } = useI18n();
  const authz = useMaybeAuthz();
  const [open, setOpen] = useState(false);
  const [chosen, setChosen] = useState<string | null>(null);
  const user = authz?.user;
  const generation = authz?.sessionGeneration;
  const scope =
    authz?.status === "ready" &&
    authz.can("runs.review") &&
    user?.principal_type === "user" &&
    user.cell_id &&
    typeof generation === "number"
      ? {
          generation,
          tenantId: user.tenant_id,
          cellId: user.cell_id,
          userId: user.user_id,
        }
      : null;
  const index = useSelectedSourceClaims(scope, open);
  const readyIds = !index.isFetching && !index.isError ? index.data : undefined;
  const activeId = chosen && readyIds?.includes(chosen) ? chosen : null;
  const claim = useSourceClaim(scope, activeId);
  const visible = !claim.isFetching && !claim.isError ? claim.data : undefined;

  if (!scope) return null;

  const revision = visible?.claim.metadata.source_claim_revision;
  const result = visible?.scoped_result;
  const publishability = visible?.claim.publishability;
  const publishabilityKey =
    publishability && isPublishabilityStatus(publishability)
      ? PUBLISHABILITY_STATUS_KEYS[publishability]
      : undefined;
  const publishabilityLabel =
    publishability === undefined
      ? t("sourceClaims.publishability.unknown", { status: "" })
      : publishabilityKey
        ? t(`sourceClaims.publishability.${publishabilityKey}`)
        : t("sourceClaims.publishability.unknown", {
            status: publishability,
          });
  return (
    <Card className="space-y-3" data-testid="source-claims-panel">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h3>{t("sourceClaims.title")}</h3>
        <Button
          type="button"
          variant="ghost"
          onClick={() => {
            setOpen(!open);
            setChosen(null);
          }}
        >
          {open ? t("sourceClaims.close") : t("sourceClaims.open")}
        </Button>
      </div>
      {open ? (
        <div className="space-y-3">
          {index.isFetching ? (
            <p role="status">{t("sourceClaims.loading")}</p>
          ) : null}
          {index.isError ? (
            <div>
              <p role="alert">{t("sourceClaims.unavailable")}</p>
              <Button
                type="button"
                variant="ghost"
                onClick={() => void index.refetch()}
              >
                {t("sourceClaims.recheck")}
              </Button>
            </div>
          ) : null}
          {readyIds && readyIds.length === 0 ? (
            <p>{t("sourceClaims.empty")}</p>
          ) : null}
          {readyIds && readyIds.length > 0 ? (
            <label className="block space-y-1">
              <span>{t("sourceClaims.select")}</span>
              <select
                className="border-line bg-surface block max-w-full rounded border px-3 py-2"
                value={activeId ?? ""}
                onChange={(event) =>
                  setChosen(event.currentTarget.value || null)
                }
              >
                <option value="">{t("sourceClaims.selectPrompt")}</option>
                {readyIds.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {activeId && claim.isFetching ? (
            <p role="status">{t("sourceClaims.loading")}</p>
          ) : null}
          {activeId && claim.isError ? (
            <div>
              <p role="alert">{t("sourceClaims.unavailable")}</p>
              <Button
                type="button"
                variant="ghost"
                onClick={() => void claim.refetch()}
              >
                {t("sourceClaims.recheck")}
              </Button>
            </div>
          ) : null}
          {visible && activeId ? (
            <div
              className="space-y-2"
              data-claim-publishability={visible.claim.publishability}
              data-testid="source-claim-result"
            >
              <p className="font-semibold">{visible.claim.text}</p>
              <p>
                {t("sourceClaims.support", {
                  status: t(
                    `sourceClaims.status.${visible.claim.support_status}`,
                  ),
                })}
              </p>
              <p data-testid="source-claim-publication-status">
                {t("sourceClaims.publication", {
                  status: publishabilityLabel,
                })}
              </p>
              {typeof revision === "number" &&
              Number.isSafeInteger(revision) &&
              revision > 0 ? (
                <p>{t("sourceClaims.revision", { revision })}</p>
              ) : null}
              {visible.claim.source_attribution.map((source) => (
                <p key={source}>{source}</p>
              ))}
              {result?.role === "factual" ? (
                <div>
                  <p>
                    {result.measure}: {result.numerator} / {result.denominator}{" "}
                    {result.unit}
                  </p>
                  <p>
                    {result.population} · {result.observation_window.start} –{" "}
                    {result.observation_window.end}
                  </p>
                  <p>
                    {t("sourceClaims.applicability", {
                      scope: result.applicability,
                    })}
                  </p>
                </div>
              ) : null}
              {result?.role === "causal" ? (
                <div>
                  <p>
                    {result.measure}: {result.value} {result.unit}
                  </p>
                  <p>
                    {result.population} · {result.observation_window.start} –{" "}
                    {result.observation_window.end}
                  </p>
                  <p>
                    {result.intervention} / {result.comparison}
                  </p>
                  <p>
                    {t("sourceClaims.applicability", {
                      scope: result.applicability,
                    })}
                  </p>
                </div>
              ) : null}
              {result?.role === "legal" ? (
                <div>
                  <p>
                    {result.instrument} · {result.jurisdiction}
                  </p>
                  <p>
                    {result.effective_window.start} –{" "}
                    {result.effective_window.end}
                  </p>
                  <p>
                    {result.included_group}
                    {result.excluded_group ? ` / ${result.excluded_group}` : ""}
                  </p>
                  <p>{result.consequence}</p>
                </div>
              ) : null}
              {!result ? <p>{t("sourceClaims.noResult")}</p> : null}
              <p className="text-muted text-sm">
                {t("sourceClaims.currentness")}
              </p>
              <Button
                type="button"
                variant="ghost"
                onClick={() => void claim.refetch()}
              >
                {t("sourceClaims.recheck")}
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}
    </Card>
  );
}
