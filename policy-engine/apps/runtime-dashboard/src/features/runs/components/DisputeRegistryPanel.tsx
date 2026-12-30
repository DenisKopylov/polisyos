import { useMemo, useRef, useState } from "react";

import type { GovernanceIssueView } from "@/shared/lib/domain/governance";
import { useAuthz } from "@/app/authz/AuthzProvider";
import type { AuthorityLocalScope } from "@/app/offline/authorityLocalState";
import {
  buildDisputeRecords,
  createDisputeStatus,
  type DisputeRecord,
  readStoredDisputes,
  writeStoredDisputes,
} from "@/features/runs/domain/disputes";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate, formatNumber } from "@/shared/lib/utils";
import { Badge, Button, Card, Input, Label, Select } from "@polisyos/atlas-ui";

function statusKind(status: DisputeRecord["status"]) {
  if (status.label === "resolved") return "ok";
  if (status.label === "open") return "fail";
  return "warn";
}

function DisputeRegistryPanel({
  issues,
  runId,
  scope,
}: {
  issues: GovernanceIssueView[];
  runId: string;
  scope: AuthorityLocalScope | null;
}) {
  const { locale, t } = useI18n();
  const [draftTitle, setDraftTitle] = useState("");
  const [draftBasis, setDraftBasis] = useState("policy");
  const [feedback, setFeedback] = useState<"saved" | "failed" | null>(null);
  const titleRef = useRef<HTMLInputElement>(null);
  const [localDisputes, setLocalDisputes] = useState<DisputeRecord[]>(() =>
    readStoredDisputes(scope, runId),
  );
  const disputes = buildDisputeRecords(issues, localDisputes);
  const openNotes = disputes.filter(
    (dispute) =>
      dispute.authorityPurpose === "case_management_note" &&
      dispute.status.label === "open",
  ).length;
  const reportedIssues = disputes.filter(
    (dispute) => dispute.authorityPurpose === "governance_projection",
  ).length;

  return (
    <Card className="space-y-4" data-testid="dispute-registry-panel">
      <div className="panel-header">
        <div>
          <p className="eyebrow">{t("phase32.disputes.eyebrow")}</p>
          <h3>{t("phase32.disputes.title")}</h3>
          <p className="topbar-subtitle mt-2">{t("phase32.disputes.body")}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Badge kind={reportedIssues > 0 ? "warn" : "neutral"}>
            {t("phase32.disputes.reportedCount", {
              value: formatNumber(reportedIssues),
            })}
          </Badge>
          <Badge kind="neutral">
            {t("phase32.disputes.openCount", {
              value: formatNumber(openNotes),
            })}
          </Badge>
        </div>
      </div>

      <div className="border-line bg-surface/80 grid gap-3 rounded-2xl border p-3 md:grid-cols-[minmax(0,1fr)_10rem_auto]">
        <div>
          <Label htmlFor="dispute-title">
            {t("phase32.disputes.titleLabel")}
          </Label>
          <Input
            id="dispute-title"
            ref={titleRef}
            value={draftTitle}
            onChange={(event) => {
              setDraftTitle(event.target.value);
              setFeedback(null);
            }}
            placeholder={t("phase32.disputes.placeholder")}
          />
        </div>
        <div>
          <Label htmlFor="dispute-basis">{t("phase32.disputes.basis")}</Label>
          <Select
            id="dispute-basis"
            value={draftBasis}
            onChange={(event) => {
              setDraftBasis(event.target.value);
              setFeedback(null);
            }}
          >
            <option value="policy">{t("phase32.disputes.basisPolicy")}</option>
            <option value="data">{t("phase32.disputes.basisData")}</option>
            <option value="legal">{t("phase32.disputes.basisLegal")}</option>
          </Select>
        </div>
        <div className="flex items-end">
          <Button
            type="button"
            disabled={!draftTitle.trim()}
            onClick={() => {
              let now: string;
              try {
                now = new Date().toISOString();
              } catch {
                setFeedback("failed");
                return;
              }
              const next = [
                {
                  actor: "reviewer",
                  authorityPurpose: "case_management_note",
                  basis: draftBasis,
                  id: `local:${runId}:${now}`,
                  openedAt: now,
                  status: createDisputeStatus("open"),
                  target: "decision",
                  title: draftTitle.trim(),
                },
                ...localDisputes,
              ] satisfies DisputeRecord[];
              if (!writeStoredDisputes(scope, runId, next)) {
                setFeedback("failed");
                return;
              }
              setLocalDisputes(next);
              setDraftTitle("");
              setFeedback("saved");
              titleRef.current?.focus();
            }}
            variant="primary"
          >
            {t("phase32.disputes.add")}
          </Button>
        </div>
      </div>

      <p role="status" aria-live="polite">
        {feedback === "saved"
          ? t("phase32.disputes.localSaved")
          : feedback === "failed"
            ? t("phase32.disputes.localSaveFailed")
            : ""}
      </p>

      <div className="space-y-2">
        {disputes.map((dispute) => (
          <article
            key={dispute.id}
            className="border-line bg-surface/70 rounded-2xl border p-3"
            data-authority-purpose={dispute.authorityPurpose}
          >
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <p className="font-semibold">{dispute.title}</p>
                {(() => {
                  const isGovernance = dispute.actor === "governance";
                  const dateValue = isGovernance
                    ? dispute.reportedAt
                    : dispute.openedAt;
                  const dateRole = isGovernance ? "reportedAt" : "openedAt";
                  const dateLabel = t(`phase32.disputes.${dateRole}`, {
                    date: dateValue
                      ? formatDate(dateValue, locale, {
                          timeZone: "UTC",
                          dateStyle: "medium",
                          timeStyle: "long",
                        })
                      : t("common.unknown"),
                  });
                  return (
                    <p className="text-muted mt-1 text-xs">
                      {t("phase32.disputes.meta", {
                        actor: isGovernance
                          ? t("phase32.disputes.actorGovernance")
                          : t("phase32.disputes.actorReviewer"),
                        basis:
                          dispute.basis === "policy"
                            ? t("phase32.disputes.basisPolicy")
                            : dispute.basis === "data"
                              ? t("phase32.disputes.basisData")
                              : dispute.basis === "legal"
                                ? t("phase32.disputes.basisLegal")
                                : dispute.basis,
                        target:
                          dispute.target === "decision"
                            ? t("phase32.disputes.targetDecision")
                            : dispute.target,
                      })}
                      {" · "}
                      {dateValue ? (
                        <time
                          data-time-role={
                            isGovernance ? "reported_at" : "opened_at"
                          }
                          dateTime={dateValue}
                        >
                          {dateLabel}
                        </time>
                      ) : (
                        <span
                          data-time-role={
                            isGovernance ? "reported_at" : "opened_at"
                          }
                          data-time-status="not-established"
                        >
                          {dateLabel}
                        </span>
                      )}
                    </p>
                  );
                })()}
              </div>
              <Badge kind={statusKind(dispute.status)}>
                {dispute.status.label === "open"
                  ? t("phase32.disputes.statusOpen")
                  : dispute.status.label === "under_review"
                    ? t("phase32.disputes.statusUnderReview")
                    : dispute.status.label === "resolved"
                      ? t("phase32.disputes.statusResolved")
                      : dispute.status.label}
              </Badge>
            </div>
            <p className="text-muted mt-2 font-mono text-xs">
              {dispute.authorityPurpose === "case_management_note"
                ? t("phase32.disputes.caseManagementNote")
                : t("phase32.disputes.governanceProjection")}
            </p>
          </article>
        ))}
        {disputes.length === 0 ? (
          <p className="text-muted text-sm">{t("phase32.disputes.empty")}</p>
        ) : null}
      </div>
    </Card>
  );
}

function ScopedDisputeRegistryPanel({
  issues,
  runId,
}: {
  issues: GovernanceIssueView[];
  runId: string;
}) {
  const authz = useAuthz();
  const scope = useMemo<AuthorityLocalScope | null>(
    () =>
      authz.status === "ready" && authz.user?.tenant_id && authz.user.user_id
        ? {
            tenantId: authz.user.tenant_id,
            userId: authz.user.user_id,
          }
        : null,
    [authz.status, authz.user?.tenant_id, authz.user?.user_id],
  );
  const persistenceBinding = JSON.stringify(
    scope
      ? ["scoped", scope.tenantId, scope.userId, runId]
      : ["unscoped", runId],
  );

  return (
    <DisputeRegistryPanel
      key={persistenceBinding}
      issues={issues}
      runId={runId}
      scope={scope}
    />
  );
}

export { ScopedDisputeRegistryPanel as DisputeRegistryPanel };
