import type { GovernanceDebugPayload } from "@/api/validators";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/lib/utils";
import {
  normalizeGovernanceIssues,
  resolveGovernanceBlockerProjection,
} from "@/shared/lib/domain/governance";
import { GovernanceBlockerStatus } from "@/features/runs/components/GovernanceBlockerStatus";
import { LocalizedJsonPreview as JsonPreview } from "@/shared/ui/LocalizedJsonPreview";

import {
  authorityStatusBadgeProps,
  issueOpaqueAuthorityStatusPresentation,
} from "@/shared/ui/AuthorityStatusPresentation";
import { Badge } from "@polisyos/atlas-ui";

type GovernanceReportProps = {
  data: GovernanceDebugPayload["debug"];
};

export default function GovernanceReport({ data }: GovernanceReportProps) {
  const { t } = useI18n();
  const notes = data.notes ?? [];
  const issues = normalizeGovernanceIssues(data.issues);
  const blockerProjection = resolveGovernanceBlockerProjection(data);
  const ownerBlockerCount = blockerProjection.blockerCount;
  const ownerWarningCount = blockerProjection.warningCount;
  const ownerInfoCount = blockerProjection.infoCount;
  const ownerUnknownCount = blockerProjection.unknownCount;
  const displayCount = (count: number | null) =>
    count === null ? t("common.unknown") : formatNumber(count);
  const transportSummary = (data.transport_summary ?? null) as Record<
    string,
    unknown
  > | null;
  const contractWarnings = data.contract_warnings ?? [];
  const legalReportRef = data.links?.legal_report_ref;
  const legalReportArtifactId =
    legalReportRef?.kind === "lex.legal_report" &&
    legalReportRef.media_type === "application/json"
      ? legalReportRef.artifact_id
      : null;
  const linkEntries = Object.entries(data.links ?? {}).filter(
    ([key, value]) => key !== "legal_report_ref" && Boolean(value),
  );
  const ownerVerdict =
    typeof data.verdict === "string" && data.verdict.trim()
      ? data.verdict
      : null;

  return (
    <div className="space-y-3">
      <GovernanceBlockerStatus projection={blockerProjection} />
      <div className="border-line bg-panel flex flex-wrap items-center justify-between gap-2 rounded-xl border p-3">
        <div>
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.verdict")}
          </p>
          <div className="mt-1 flex items-center gap-2">
            <Badge
              data-owner-verdict-diagnostic={ownerVerdict ?? undefined}
              kind="neutral"
            >
              {ownerVerdict ?? t("common.unknown")}
            </Badge>
            {data.fallback_from_decision_packet ? (
              <span className="text-warning text-xs">
                {t("panels.governance.fallbackFromDecisionPacket")}
              </span>
            ) : null}
          </div>
        </div>
        <div className="grid grid-cols-4 gap-2 text-sm">
          <div
            role="group"
            aria-label={t("panels.governance.blockers")}
            className="bg-canvas/30 border-line rounded-lg border px-2 py-1"
          >
            <p className="text-muted text-xs">
              {t("panels.governance.blockers")}
            </p>
            <p
              className={
                blockerProjection.state === "blocked"
                  ? "text-danger font-semibold"
                  : "text-muted font-semibold"
              }
            >
              {displayCount(ownerBlockerCount)}
            </p>
          </div>
          <div
            role="group"
            aria-label={t("panels.governance.warnings")}
            className="bg-canvas/30 border-line rounded-lg border px-2 py-1"
          >
            <p className="text-muted text-xs">
              {t("panels.governance.warnings")}
            </p>
            <p className="text-warning font-semibold">
              {displayCount(ownerWarningCount)}
            </p>
          </div>
          <div
            role="group"
            aria-label={t("panels.governance.info")}
            className="bg-canvas/30 border-line rounded-lg border px-2 py-1"
          >
            <p className="text-muted text-xs">{t("panels.governance.info")}</p>
            <p className="text-success font-semibold">
              {displayCount(ownerInfoCount)}
            </p>
          </div>
          <div
            role="group"
            aria-label={t("panels.governance.unknown")}
            className="bg-canvas/30 border-line rounded-lg border px-2 py-1"
          >
            <p className="text-muted text-xs">
              {t("panels.governance.unknown")}
            </p>
            <p className="font-semibold">{displayCount(ownerUnknownCount)}</p>
          </div>
        </div>
      </div>

      <div className="grid gap-2 md:grid-cols-3">
        <div
          role="group"
          aria-label={t("panels.governance.legalExecution")}
          className="bg-canvas/30 border-line rounded-xl border p-3 text-sm"
        >
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.legalExecution")}
          </p>
          <p className="font-semibold">
            {data.legal_executed === true
              ? t("panels.governance.executed")
              : data.legal_executed === false
                ? t("panels.governance.notRun")
                : t("panels.governance.unknown").toLowerCase()}
          </p>
        </div>
        <div
          role="group"
          aria-label={t("panels.governance.legalReportReference")}
          className="bg-canvas/30 border-line rounded-xl border p-3 text-sm"
        >
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.legalReportReference")}
          </p>
          <p className="font-mono text-xs">
            {legalReportArtifactId ?? t("common.unknown")}
          </p>
        </div>
        <div
          role="group"
          aria-label={t("panels.governance.legalFindingVerification")}
          className="bg-canvas/30 border-line rounded-xl border p-3 text-sm"
        >
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.legalFindingVerification")}
          </p>
          <p className="font-semibold">
            {t("panels.governance.verificationNotEstablished")}
          </p>
        </div>
        <div className="bg-canvas/30 border-line rounded-xl border p-3 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.transport")}
          </p>
          <p className="font-semibold">
            {String(transportSummary?.status ?? "not_available")}
          </p>
          {transportSummary?.identification_engine ? (
            <p className="text-muted text-xs">
              {t("panels.governance.engine", {
                engine: String(transportSummary.identification_engine),
              })}
            </p>
          ) : null}
        </div>
        <div className="bg-canvas/30 border-line rounded-xl border p-3 text-sm">
          <p className="text-muted text-xs uppercase">
            {t("panels.governance.issueSummary")}
          </p>
          <p className="font-semibold">
            {t("panels.governance.summaryValues", {
              blockers: displayCount(ownerBlockerCount),
              warnings: displayCount(ownerWarningCount),
              info: displayCount(ownerInfoCount),
            })}
          </p>
        </div>
      </div>

      {notes.length > 0 ? (
        <div className="bg-canvas/30 border-line rounded-xl border p-3 text-sm">
          <p className="text-muted mb-1 text-xs uppercase">
            {t("panels.governance.notes")}
          </p>
          <ul className="space-y-1">
            {notes.map((note) => (
              <li key={note}>- {note}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {contractWarnings.length > 0 ? (
        <div className="bg-canvas/30 border-line rounded-xl border p-3 text-sm">
          <p className="text-muted mb-1 text-xs uppercase">
            {t("panels.governance.contractWarnings")}
          </p>
          <ul className="space-y-1">
            {contractWarnings.map((warning) => (
              <li key={warning} className="text-warning font-mono text-xs">
                {warning}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {linkEntries.length > 0 ? (
        <div className="bg-canvas/30 border-line rounded-xl border p-3 text-sm">
          <p className="text-muted mb-1 text-xs uppercase">
            {t("panels.governance.linkedArtifacts")}
          </p>
          <ul className="space-y-1">
            {linkEntries.map(([key, value]) => (
              <li key={key}>
                <span className="text-muted">{key}:</span>{" "}
                <span className="font-mono text-xs">{value?.artifact_id}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {issues.length > 0 ? (
        <div className="space-y-2">
          {issues.map((issue, index) => (
            <details
              key={`${issue.code}-${index}`}
              className="border-line bg-panel rounded-xl border p-3"
            >
              <summary className="cursor-pointer list-none">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Badge
                      {...authorityStatusBadgeProps(
                        issueOpaqueAuthorityStatusPresentation(issue.severity),
                      )}
                      data-owner-severity={issue.severity ?? undefined}
                    >
                      {issue.severity ?? t("common.unknown")}
                    </Badge>
                    <span className="font-mono text-xs">{issue.code}</span>
                    {issue.passId ? (
                      <span className="text-muted text-xs">
                        {t("panels.governance.pass", { passId: issue.passId })}
                      </span>
                    ) : null}
                  </div>
                  {issue.durationMs !== null ? (
                    <span className="text-muted text-xs">
                      {t("panels.governance.durationMs", {
                        duration: formatNumber(issue.durationMs),
                      })}
                    </span>
                  ) : null}
                </div>
                <p className="mt-1 text-sm">{issue.message}</p>
                {issue.path ? (
                  <p className="text-muted text-xs">
                    {t("panels.governance.path", { path: issue.path })}
                  </p>
                ) : null}
              </summary>
              <div className="border-line mt-3 border-t pt-3">
                <JsonPreview data={issue.raw} />
              </div>
            </details>
          ))}
        </div>
      ) : (
        <div className="bg-canvas/30 border-line text-muted rounded-xl border border-dashed p-3 text-sm">
          {t("panels.governance.emptyIssues")}
        </div>
      )}

      {data.validation_trace ? (
        <div className="border-line bg-panel rounded-xl border p-3">
          <p className="text-muted mb-1 text-xs uppercase">
            {t("panels.governance.validationTrace")}
          </p>
          <JsonPreview data={data.validation_trace} />
        </div>
      ) : null}

      {data.report_ref ? (
        <div className="text-muted text-xs">
          <p>
            {t("panels.governance.reportRef", {
              ref: data.report_ref.artifact_id,
            })}
          </p>
          {data.report_schema_version ? (
            <p>
              {t("panels.governance.reportSchema", {
                kind: data.report_kind ?? t("panels.governance.reportFallback"),
                version: data.report_schema_version,
              })}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
