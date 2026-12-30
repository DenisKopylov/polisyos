import type { GovernanceDebugPayload } from "@/api/validators";
import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { useArtifactManifest } from "@/api/hooks/useArtifactManifest";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/lib/utils";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import {
  normalizeGovernanceIssues,
  resolveGovernanceBlockerProjection,
} from "@/shared/lib/domain/governance";
import { GovernanceBlockerStatus } from "@/features/runs/components/GovernanceBlockerStatus";
import { LocalizedJsonPreview as JsonPreview } from "@/shared/ui/LocalizedJsonPreview";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

import {
  authorityStatusBadgeProps,
  issueOpaqueAuthorityStatusPresentation,
} from "@/shared/ui/AuthorityStatusPresentation";
import { Badge } from "@polisyos/atlas-ui";

type GovernanceReportProps = {
  data: GovernanceDebugPayload["debug"];
};

type NormativeReportView = {
  status: "reviewed" | "limited" | "contested" | "missing" | "not_established";
  jurisdiction: string | null;
  asOf: string | null;
  asOfInstant: string | null;
  candidateCount: number | null;
  issueCount: number | null;
};

function projectNormativeReport(
  value: unknown,
  artifact: {
    artifact_id: string;
    manifest_profile_sha256?: string | null;
  },
  expected: { artifact_id: string; manifest_profile_sha256?: string | null },
  manifestInputs: Array<{
    artifact_id: string;
    manifest_profile_sha256?: string | null;
    role: string;
  }>,
): NormativeReportView | null {
  if (
    artifact.artifact_id !== expected.artifact_id ||
    !expected.manifest_profile_sha256 ||
    artifact.manifest_profile_sha256 !== expected.manifest_profile_sha256 ||
    !value ||
    typeof value !== "object" ||
    Array.isArray(value)
  ) {
    return null;
  }
  const report = value as Record<string, unknown>;
  if (
    report.schema_version !== "policyos.lex.normative_applicability_report.v1"
  ) {
    return null;
  }
  const coverage =
    report.legal_source_coverage &&
    typeof report.legal_source_coverage === "object" &&
    !Array.isArray(report.legal_source_coverage)
      ? (report.legal_source_coverage as Record<string, unknown>)
      : null;
  const target =
    report.target_context &&
    typeof report.target_context === "object" &&
    !Array.isArray(report.target_context)
      ? (report.target_context as Record<string, unknown>)
      : {};
  const summary =
    report.summary &&
    typeof report.summary === "object" &&
    !Array.isArray(report.summary)
      ? (report.summary as Record<string, unknown>)
      : {};
  const conflicts = Array.isArray(report.conflicts) ? report.conflicts : null;
  const issues = Array.isArray(report.issues) ? report.issues : null;
  const asExactRef = (candidate: unknown, kind: string) => {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate))
      return false;
    const ref = candidate as Record<string, unknown>;
    return (
      ref.kind === kind &&
      ref.media_type === "application/json" &&
      typeof ref.artifact_id === "string" &&
      typeof ref.manifest_profile_sha256 === "string" &&
      /^sha256:[0-9a-f]{64}$/u.test(ref.manifest_profile_sha256)
    );
  };
  const coverageRequest =
    coverage?.request &&
    typeof coverage.request === "object" &&
    !Array.isArray(coverage.request)
      ? (coverage.request as Record<string, unknown>)
      : null;
  const segments = Array.isArray(coverage?.segments) ? coverage.segments : null;
  const inventory =
    coverage?.inventory &&
    typeof coverage.inventory === "object" &&
    !Array.isArray(coverage.inventory)
      ? (coverage.inventory as Record<string, unknown>)
      : null;
  const segmentsReviewed = Boolean(
    segments?.length &&
    segments.every((segment) => {
      if (!segment || typeof segment !== "object" || Array.isArray(segment))
        return false;
      const row = segment as Record<string, unknown>;
      const actionCoverage = row.action_coverage;
      const required = row.required_by_action;
      return Boolean(
        actionCoverage &&
        typeof actionCoverage === "object" &&
        !Array.isArray(actionCoverage) &&
        required &&
        typeof required === "object" &&
        !Array.isArray(required) &&
        Object.keys(actionCoverage).length > 0 &&
        Object.keys(actionCoverage).sort().join("|") ===
          Object.keys(required).sort().join("|") &&
        Object.values(actionCoverage).every(
          (status) => status === "verified_source_basis",
        ),
      );
    }),
  );
  const allowedUses = [
    "legal_effect",
    "institutional_authority",
    "publication",
  ];
  const mayNotUseFor = coverage?.may_not_use_for;
  const reviewRef =
    coverage && asExactRef(coverage.review_ref, "lex.corpus_review")
      ? (coverage.review_ref as Record<string, unknown>)
      : null;
  const reviewBoundAsInput = Boolean(
    reviewRef &&
    manifestInputs.some(
      (input) =>
        input.role === "legal_corpus_review" &&
        input.artifact_id === reviewRef.artifact_id &&
        input.manifest_profile_sha256 === reviewRef.manifest_profile_sha256,
    ),
  );
  const completeReviewedCoverage = Boolean(
    coverage?.schema_version ===
      "policyos.lex.selected_legal_source_coverage.v1" &&
    coverage.status === "verified_within_declared_scope" &&
    coverage.authoritative_for === "selected_legal_source_coverage" &&
    reviewRef &&
    reviewBoundAsInput &&
    coverageRequest &&
    asExactRef(coverageRequest.profile_ref, "lex.corpus_review_profile") &&
    typeof coverageRequest.start === "string" &&
    typeof coverageRequest.end === "string" &&
    typeof coverageRequest.knowledge_cutoff === "string" &&
    Array.isArray(coverageRequest.relation_refs) &&
    Array.isArray(coverageRequest.action_ids) &&
    coverageRequest.action_ids.length > 0 &&
    coverage.scope &&
    typeof coverage.scope === "object" &&
    !Array.isArray(coverage.scope) &&
    inventory &&
    Array.isArray(inventory.requirements) &&
    inventory.requirement_count === inventory.requirements.length &&
    segmentsReviewed &&
    Array.isArray(coverage.unexpected_relation_refs) &&
    coverage.unexpected_relation_refs.length === 0 &&
    coverage.refused_relations &&
    typeof coverage.refused_relations === "object" &&
    !Array.isArray(coverage.refused_relations) &&
    Object.keys(coverage.refused_relations).length === 0 &&
    Array.isArray(mayNotUseFor) &&
    allowedUses.every((use) => mayNotUseFor.includes(use)) &&
    typeof target.jurisdiction === "string" &&
    target.jurisdiction.length > 0 &&
    typeof target.as_of === "string" &&
    target.as_of.length > 0 &&
    report.retrieval_status === "completed" &&
    report.legal_corpus_snapshot &&
    typeof report.legal_corpus_snapshot === "object" &&
    !Array.isArray(report.legal_corpus_snapshot) &&
    conflicts !== null &&
    issues !== null,
  );
  const coverageStatus = coverage?.status;
  const status =
    report.retrieval_status === "missing_store"
      ? "missing"
      : conflicts && conflicts.length > 0
        ? "contested"
        : coverage?.schema_version ===
              "policyos.lex.selected_legal_source_coverage.v1" &&
            coverageStatus === "limited"
          ? "limited"
          : completeReviewedCoverage
            ? "reviewed"
            : "not_established";
  const count = (field: string) =>
    typeof summary[field] === "number" && Number.isFinite(summary[field])
      ? summary[field]
      : null;
  const asOf = typeof target.as_of === "string" ? target.as_of : null;
  return {
    status,
    jurisdiction:
      typeof target.jurisdiction === "string" ? target.jurisdiction : null,
    asOf,
    asOfInstant: readExplicitInstant(asOf),
    candidateCount: count("candidate_norm_count"),
    issueCount: issues?.length ?? null,
  };
}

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
  const normativeReportRef = data.links?.normative_applicability_report_ref;
  const normativeReportExpectedRef =
    normativeReportRef?.kind === "lex.normative_applicability_report" &&
    normativeReportRef.media_type === "application/json" &&
    normativeReportRef.manifest_profile_sha256
      ? normativeReportRef
      : undefined;
  const normativeReportQuery = useArtifactContent(normativeReportExpectedRef, {
    maxBytes: 16 * 1024,
  });
  const normativeManifestQuery = useArtifactManifest(
    normativeReportExpectedRef,
  );
  const normativeManifest = normativeManifestQuery.data?.artifact;
  const normativeArtifact = normativeReportQuery.data?.artifact;
  const normativeReport =
    !normativeReportQuery.isError &&
    normativeReportQuery.isSuccess &&
    normativeArtifact?.kind === "lex.normative_applicability_report" &&
    normativeArtifact.mode === "json" &&
    !normativeArtifact.truncated &&
    normativeReportExpectedRef
      ? projectNormativeReport(
          normativeArtifact.preview,
          normativeArtifact,
          normativeReportExpectedRef,
          !normativeManifestQuery.isError && normativeManifestQuery.isSuccess
            ? (normativeManifest?.inputs ?? [])
            : [],
        )
      : null;
  const normativeStatusLabel = normativeReportQuery.isError
    ? t("panels.governance.normativeUnavailable")
    : !normativeReportRef
      ? t("panels.governance.normativeMissing")
      : normativeReportQuery.isPending || normativeReportQuery.isFetching
        ? t("panels.governance.normativeLoading")
        : t(
            `panels.governance.normativeStatus.${normativeReport?.status ?? "not_established"}`,
          );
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

      <div
        role="group"
        aria-label={t("panels.governance.normativeApplicability")}
        className="bg-canvas/30 border-line rounded-xl border p-3 text-sm"
      >
        <p className="text-muted text-xs uppercase">
          {t("panels.governance.normativeApplicability")}
        </p>
        <p className="font-semibold">{normativeStatusLabel}</p>
        {normativeReportRef?.artifact_id ? (
          <p className="text-muted mt-1 font-mono text-xs">
            {t("panels.governance.reportRef", {
              ref: normativeReportRef.artifact_id,
            })}
          </p>
        ) : null}
        {normativeReport ? (
          <dl className="text-muted mt-2 grid gap-1 text-xs sm:grid-cols-2">
            {normativeReport.jurisdiction ? (
              <div>
                <dt className="inline">
                  {t("panels.governance.normativeJurisdiction")}:{" "}
                </dt>
                <dd className="inline">{normativeReport.jurisdiction}</dd>
              </div>
            ) : null}
            {normativeReport.asOf ? (
              <div>
                <dt className="inline">
                  {t("panels.governance.normativeAsOf")}:{" "}
                </dt>
                <dd className="inline">{normativeReport.asOf}</dd>
              </div>
            ) : null}
            <div>
              <dt className="inline">
                {t("panels.governance.normativeCandidates")}:{" "}
              </dt>
              <dd className="inline">
                {normativeReport.candidateCount ?? t("common.unknown")}
              </dd>
            </div>
            <div>
              <dt className="inline">
                {t("panels.governance.normativeIssues")}:{" "}
              </dt>
              <dd className="inline">
                {normativeReport.issueCount ?? t("common.unknown")}
              </dd>
            </div>
          </dl>
        ) : null}
        {normativeReport ? (
          <TimeSemanticsLabel
            className="mt-2"
            epochSemantics={epochNonreceipt()}
            payloadAsOf={normativeReport.asOfInstant}
          />
        ) : null}
        <p className="text-muted mt-2 text-xs">
          {t("panels.governance.normativeAuthorityBoundary")}
        </p>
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
