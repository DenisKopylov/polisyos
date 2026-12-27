import { Link, useLocation, useParams } from "react-router-dom";

import { useAuthzDecision } from "@/app/authz/AuthzProvider";
import { useRunDetails } from "@/api/hooks/useRunDetails";
import { useEpochStaleness } from "@/features/runs/api/useEpochStaleness";
import {
  type RunPaperPacket,
  useRunPaper,
} from "@/features/runs/api/useRunPaper";
import { epochSemanticsFromProjection } from "@/features/runs/components/EpochStalenessView";
import { CandidateCapacity } from "@/features/runs/components/CandidateCapacity";
import { RunPaperStatusProjectionView } from "@/features/runs/components/RunPaperStatusProjection";
import {
  downloadRunPaperPacket,
  downloadRunPaperStatusMarkdown,
} from "@/features/runs/components/runPaperExport";
import { buildRunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
import {
  buildRunPaperSemanticRoster,
  presentRunPaper,
  type RunPaperSemanticNode,
} from "@/features/runs/domain/runPaperPresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate } from "@/shared/i18n/formatters/date";
import { formatNumber } from "@/shared/i18n/formatters/number";
import type { ProductLocale } from "@/shared/i18n/locale";
import { coreRunIdFromDetails } from "@/features/runs/routes/useRunDetailSummary";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import {
  type EpochSemantics,
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import type { AdmittedEpochStalenessProjection } from "@/features/runs/domain/epochStaleness";
import { Button, Card, EmptyState, PanelSkeleton } from "@polisyos/atlas-ui";

function measuredCapacityReopenHref(
  packet: RunPaperPacket,
  coreRunId: string,
): string | null {
  const caseRecord = packet.case_record;
  const pins = packet.replay_pins;
  if (
    caseRecord.availability !== "candidate_capacity" ||
    packet.run.run_id !== coreRunId ||
    caseRecord.measurement_basis.mode !== "declared_inputs_matched" ||
    !Number.isSafeInteger(caseRecord.measurement_basis.measured_input_count) ||
    caseRecord.measurement_basis.measured_input_count <= 0 ||
    pins.manifest_artifact_id !== packet.source.manifest_ref.artifact_id ||
    pins.manifest_schema_version !== packet.source.manifest_schema_version ||
    pins.paper_projection_hash !== packet.projection_hash ||
    pins.paper_projection_rule_version !== packet.projection_rule_version ||
    Object.values(pins).some((pin) => pin.trim().length === 0)
  ) {
    return null;
  }

  const search = new URLSearchParams({
    mode: "nl",
    fromRun: coreRunId,
    reopenMeasured: "1",
    manifest_artifact_id: pins.manifest_artifact_id,
    manifest_schema_version: pins.manifest_schema_version,
    paper_projection_hash: pins.paper_projection_hash,
    paper_projection_rule_version: pins.paper_projection_rule_version,
  });
  return `/compose?${search.toString()}`;
}

function PaperFact({
  field,
  label,
  value,
}: {
  field: string;
  label: string;
  value: string | number;
}) {
  return (
    <div className="min-w-0" data-run-paper-field={field}>
      <dt className="text-muted text-xs font-semibold tracking-wide uppercase">
        {label}
      </dt>
      <dd className="mt-1 font-mono text-sm break-all">{value}</dd>
    </div>
  );
}

const runPaperTimestampFormat = {
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
  month: "short",
  second: "2-digit",
  timeZone: "UTC",
  timeZoneName: "short",
  year: "numeric",
} satisfies Intl.DateTimeFormatOptions;

function isRunPaperTimestampPath(path: string): boolean {
  return (
    path === "/run/started_at" ||
    path === "/run/finished_at" ||
    /^\/caseRecord(?:\/[^/]+)*\/as_of$/u.test(path)
  );
}

function formatRunPaperTimestamp(
  value: string | null | undefined,
  locale: ProductLocale,
): string | null | undefined {
  return value ? formatDate(value, locale, runPaperTimestampFormat) : value;
}

function semanticNodeValue(
  node: RunPaperSemanticNode,
  locale: ProductLocale,
): string {
  switch (node.kind) {
    case "array":
      return `[array:${String(node.length)}]`;
    case "object":
      return `[object:${node.members.join(",")}]`;
    case "null":
      return "null";
    case "boolean":
      return String(node.value);
    case "string":
      if (isRunPaperTimestampPath(node.path)) {
        return formatRunPaperTimestamp(node.value, locale) ?? node.value;
      }
      return String(node.value);
    case "number":
      return node.path === "/run/duration_ms" && Number.isFinite(node.value)
        ? formatNumber(node.value, { maximumFractionDigits: 0 }, locale)
        : String(node.value);
  }
}

function assertNever(value: never): never {
  throw new TypeError(`Unhandled run paper case arm: ${JSON.stringify(value)}`);
}

function CaseRecordSection({
  caseRecord,
}: {
  caseRecord: RunPaperPacket["case_record"];
}) {
  const { t } = useI18n();
  switch (caseRecord.availability) {
    case "candidate_capacity":
      return <CandidateCapacity caseRecord={caseRecord} />;
    case "artifact_missing":
      return (
        <section className="space-y-3" data-run-paper-case="artifact_missing">
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-3 sm:grid-cols-2">
            <PaperFact
              field="case.availability"
              label={t("pages.runs.report.paper.fields.availability")}
              value={caseRecord.availability}
            />
            <PaperFact
              field="case.capability_state"
              label={t("pages.runs.report.paper.fields.capabilityState")}
              value={caseRecord.capability_state}
            />
            <PaperFact
              field="case.reason_code"
              label={t("pages.runs.report.paper.fields.reason")}
              value={caseRecord.reason_code}
            />
            <PaperFact
              field="case.owner_route"
              label={t("pages.runs.report.paper.fields.ownerRoute")}
              value={caseRecord.owner_route}
            />
            <PaperFact
              field="case.closure_signal"
              label={t("pages.runs.report.paper.fields.closureSignal")}
              value={caseRecord.closure_signal}
            />
          </dl>
          <div>
            <h3 className="text-sm font-semibold">
              {t("pages.runs.report.paper.mayNotUseFor")}
            </h3>
            <ul className="mt-2 list-disc space-y-1 pl-5 font-mono text-sm">
              {caseRecord.may_not_use_for.map((use) => (
                <li key={use} data-run-paper-case-denied-use={use}>
                  {use}
                </li>
              ))}
            </ul>
          </div>
        </section>
      );
    case "record_available_authority_abstaining": {
      const nonreceipts = [
        ["grounding", caseRecord.grounding_nonreceipt],
        ["admission", caseRecord.admission_nonreceipt],
        ["promotion", caseRecord.promotion_nonreceipt],
      ] as const;
      return (
        <section
          className="space-y-4"
          data-run-paper-case="record_available_authority_abstaining"
          data-testid="run-paper-case-authority-abstaining"
        >
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-3 sm:grid-cols-2">
            <PaperFact
              field="case.availability"
              label={t("pages.runs.report.paper.fields.availability")}
              value={caseRecord.availability}
            />
            <PaperFact
              field="case.authority_projection"
              label={t("pages.runs.report.paper.fields.authorityProjection")}
              value={caseRecord.authority_projection}
            />
            <PaperFact
              field="case.case_id"
              label={t("pages.runs.report.paper.fields.case")}
              value={caseRecord.case_id}
            />
            <PaperFact
              field="case.binding_id"
              label={t("pages.runs.report.paper.fields.binding")}
              value={caseRecord.design_record_binding.binding_id}
            />
            <PaperFact
              field="case.design_record_id"
              label={t("pages.runs.report.paper.fields.designRecord")}
              value={caseRecord.design_record.record_id}
            />
            <PaperFact
              field="case.design_record_ref"
              label={t("pages.runs.report.paper.fields.designRecordRef")}
              value={
                caseRecord.design_record_binding.design_record_ref.artifact_id
              }
            />
            <PaperFact
              field="case.search_ledger_ref"
              label={t("pages.runs.report.paper.fields.searchLedgerRef")}
              value={
                caseRecord.design_record_binding.search_ledger_ref.artifact_id
              }
            />
            <PaperFact
              field="case.binding_run_id"
              label={t("pages.runs.report.paper.fields.run")}
              value={caseRecord.design_record_binding.run_id}
            />
            <PaperFact
              field="case.binding_tenant_id"
              label={t("pages.runs.report.paper.fields.tenant")}
              value={caseRecord.design_record_binding.tenant_id}
            />
            <PaperFact
              field="case.binding_cell_id"
              label={t("pages.runs.report.paper.fields.cell")}
              value={caseRecord.design_record_binding.cell_id ?? "null"}
            />
          </dl>
          {nonreceipts.map(([role, receipt]) => (
            <section key={role} data-run-paper-authority-nonreceipt={role}>
              <h3 className="font-semibold">{role}</h3>
              <dl className="grid gap-3 sm:grid-cols-2">
                <PaperFact
                  field={`case.${role}.missing_authority`}
                  label={t("pages.runs.report.paper.fields.missingAuthority")}
                  value={receipt.missing_authority}
                />
                <PaperFact
                  field={`case.${role}.status`}
                  label={t("pages.runs.report.paper.fields.status")}
                  value={receipt.status}
                />
                <PaperFact
                  field={`case.${role}.authority_state`}
                  label={t("pages.runs.report.paper.fields.authorityState")}
                  value={receipt.authority_state}
                />
                <PaperFact
                  field={`case.${role}.owner_route`}
                  label={t("pages.runs.report.paper.fields.ownerRoute")}
                  value={receipt.owner_route}
                />
              </dl>
              <ul className="mt-2 list-disc space-y-1 pl-5 font-mono text-sm">
                {receipt.denied_uses.map((deniedUse) => (
                  <li key={deniedUse}>{deniedUse}</li>
                ))}
              </ul>
            </section>
          ))}
        </section>
      );
    }
    case "available": {
      const issueGroups = [
        [
          "blockers",
          "pages.runs.report.paper.groups.blockers",
          caseRecord.blockers,
        ],
        [
          "limitations",
          "pages.runs.report.paper.groups.limitations",
          caseRecord.limitations,
        ],
        [
          "objections",
          "pages.runs.report.paper.groups.objections",
          caseRecord.objections,
        ],
        [
          "abstentions",
          "pages.runs.report.paper.groups.abstentions",
          caseRecord.abstentions,
        ],
      ] as const;
      return (
        <section className="space-y-4" data-run-paper-case="available">
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-3 sm:grid-cols-2">
            <PaperFact
              field="case.availability"
              label={t("pages.runs.report.paper.fields.availability")}
              value={caseRecord.availability}
            />
            <PaperFact
              field="case.case_id"
              label={t("pages.runs.report.paper.fields.case")}
              value={caseRecord.case_id}
            />
            <PaperFact
              field="case.design_record_id"
              label={t("pages.runs.report.paper.fields.designRecord")}
              value={caseRecord.design_record_binding.design_record_record_id}
            />
            <PaperFact
              field="case.grounding_state"
              label={t("pages.runs.report.paper.fields.grounding")}
              value={caseRecord.grounding_state.state}
            />
            <PaperFact
              field="case.admission_state"
              label={t("pages.runs.report.paper.fields.admission")}
              value={caseRecord.admission_state.state}
            />
            <PaperFact
              field="case.promotion_state"
              label={t("pages.runs.report.paper.fields.promotion")}
              value={caseRecord.promotion_state.state}
            />
          </dl>
          {issueGroups.map(([group, titleKey, issues]) => (
            <section key={group} data-run-paper-issue-group={group}>
              <h3 className="font-semibold">{t(titleKey)}</h3>
              <ul className="mt-2 space-y-2">
                {issues.map((issue) => (
                  <li
                    key={issue.issue_id}
                    className="border-line border-l-2 pl-3"
                  >
                    <strong>{issue.statement}</strong>
                    <div className="font-mono text-xs">
                      {issue.status} · {issue.owner_route} · {issue.code}
                    </div>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </section>
      );
    }
    default:
      return assertNever(caseRecord);
  }
}

function RunPaperDocument({
  epochProjection,
  epochSemantics,
  packet,
}: {
  epochProjection?: AdmittedEpochStalenessProjection;
  epochSemantics: EpochSemantics;
  packet: RunPaperPacket;
}) {
  const { label, locale, t } = useI18n();
  const paper = presentRunPaper(packet);
  const semanticRoster = buildRunPaperSemanticRoster(paper);
  const statusProjection = buildRunPaperStatusProjection(packet);
  const displayEpochSemantics = epochSemantics.asOf
    ? {
        ...epochSemantics,
        asOf:
          formatRunPaperTimestamp(epochSemantics.asOf, locale) ??
          epochSemantics.asOf,
      }
    : epochSemantics;
  return (
    <Card
      className="run-paper-document space-y-6 print:shadow-none"
      data-paper-payload="run-paper"
      data-print-document="true"
      data-run-paper-document="true"
      data-run-paper-display-locale={locale}
      data-testid="run-paper-document"
    >
      <header
        className="border-line space-y-3 border-b pb-4"
        data-print-keep-together="true"
        data-testid="run-paper-identity"
      >
        <p className="eyebrow">{t("pages.runs.report.paper.eyebrow")}</p>
        <h1 className="text-3xl font-semibold">
          {t("pages.runs.report.paper.runHeading", { runId: paper.run.run_id })}
        </h1>
      </header>

      <RunPaperStatusProjectionView projection={statusProjection} />

      <section
        data-print-keep-together="true"
        data-testid="run-paper-time-semantics"
      >
        <TimeSemanticsLabel
          epochSemantics={displayEpochSemantics}
          payloadAsOf={formatRunPaperTimestamp(
            epochProjection?.owner_as_of,
            locale,
          )}
          txAt={formatRunPaperTimestamp(
            epochProjection?.temporal_scope.tx_at,
            locale,
          )}
          validAt={formatRunPaperTimestamp(
            epochProjection?.temporal_scope.valid_at,
            locale,
          )}
        />
      </section>

      <section data-print-keep-together="true">
        <dl className="grid gap-3 sm:grid-cols-2">
          <PaperFact
            field="packet.schema_version"
            label={t("pages.runs.report.paper.fields.packetSchema")}
            value={paper.packetSchemaVersion}
          />
          <PaperFact
            field="packet.projection_rule_version"
            label={t("pages.runs.report.paper.fields.projectionRule")}
            value={paper.projectionRuleVersion}
          />
          <PaperFact
            field="packet.projection_hash"
            label={t("pages.runs.report.paper.fields.projectionHash")}
            value={paper.projectionHash}
          />
          <PaperFact
            field="packet.intended_audiences"
            label={t("pages.runs.report.paper.fields.intendedAudiences")}
            value={paper.intendedAudiences.join(", ")}
          />
          <PaperFact
            field="replay.manifest_artifact_id"
            label={t("pages.runs.report.paper.fields.manifest")}
            value={paper.replayPins.manifest_artifact_id}
          />
          <PaperFact
            field="replay.manifest_schema_version"
            label={t("pages.runs.report.paper.fields.manifestSchemaVersion")}
            value={paper.replayPins.manifest_schema_version}
          />
          <PaperFact
            field="replay.paper_projection_rule_version"
            label={t("pages.runs.report.paper.fields.replayProjectionRule")}
            value={paper.replayPins.paper_projection_rule_version}
          />
          <PaperFact
            field="replay.paper_projection_hash"
            label={t("pages.runs.report.paper.fields.replayProjectionHash")}
            value={paper.replayPins.paper_projection_hash}
          />
        </dl>
      </section>

      <section className="space-y-3">
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.runState")}
        </h2>
        <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <PaperFact
            field="run.status"
            label={t("pages.runs.report.paper.fields.status")}
            value={label("runStatuses", paper.run.status)}
          />
          <PaperFact
            field="run.run_terminality"
            label={t("pages.runs.report.paper.fields.terminality")}
            value={paper.run.run_terminality}
          />
          <PaperFact
            field="run.source_kind"
            label={t("pages.runs.report.paper.fields.sourceKind")}
            value={paper.run.source_kind}
          />
          <PaperFact
            field="run.tenant_id"
            label={t("pages.runs.report.paper.fields.tenant")}
            value={paper.run.tenant_id}
          />
          {paper.run.cell_id ? (
            <PaperFact
              field="run.cell_id"
              label={t("pages.runs.report.paper.fields.cell")}
              value={paper.run.cell_id}
            />
          ) : null}
          {paper.run.started_at ? (
            <PaperFact
              field="run.started_at"
              label={t("pages.runs.report.paper.fields.startedAt")}
              value={
                formatRunPaperTimestamp(paper.run.started_at, locale) ??
                paper.run.started_at
              }
            />
          ) : null}
          {paper.run.finished_at ? (
            <PaperFact
              field="run.finished_at"
              label={t("pages.runs.report.paper.fields.finishedAt")}
              value={
                formatRunPaperTimestamp(paper.run.finished_at, locale) ??
                paper.run.finished_at
              }
            />
          ) : null}
          {paper.run.duration_ms !== null &&
          paper.run.duration_ms !== undefined ? (
            <PaperFact
              field="run.duration_ms"
              label={t("pages.runs.report.paper.fields.durationMs")}
              value={formatNumber(
                paper.run.duration_ms,
                { maximumFractionDigits: 0 },
                locale,
              )}
            />
          ) : null}
        </dl>
      </section>

      <CaseRecordSection caseRecord={paper.caseRecord} />

      <section className="space-y-3" id="stage-trace">
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.stageTrace")}
        </h2>
        <dl className="grid gap-3 sm:grid-cols-2">
          <PaperFact
            field="stage_trace.availability"
            label={t("pages.runs.report.paper.fields.availability")}
            value={paper.stageTrace.availability}
          />
          <PaperFact
            field="stage_trace.owner_route"
            label={t("pages.runs.report.paper.fields.ownerRoute")}
            value={paper.stageTrace.owner_route}
          />
          {paper.stageTrace.availability === "available" ? (
            <PaperFact
              field="stage_trace.artifact_id"
              label={t("pages.runs.report.paper.fields.traceArtifact")}
              value={paper.stageTrace.trace_ref.artifact_id}
            />
          ) : (
            <PaperFact
              field="stage_trace.reason"
              label={t("pages.runs.report.paper.fields.reason")}
              value={paper.stageTrace.reason}
            />
          )}
        </dl>
      </section>

      <section className="space-y-3">
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.admittedOutputs")}
        </h2>
        <p
          className="font-mono text-sm"
          data-run-paper-field="artifact_links.count"
        >
          {paper.artifactLinks.length}
        </p>
        {paper.artifactLinks.length > 0 ? (
          <ol className="space-y-2">
            {paper.artifactLinks.map((link) => (
              <li key={evidenceArtifactRefKey(link.artifact_ref)}>
                <a
                  className="break-all underline"
                  data-paper-link-eligible="true"
                  data-run-paper-artifact-link={link.artifact_ref.artifact_id}
                  data-run-paper-artifact-ref-key={evidenceArtifactRefKey(
                    link.artifact_ref,
                  )}
                  href={link.href}
                >
                  {link.artifact_ref.kind} · {link.artifact_ref.artifact_id}
                </a>
                <p className="text-muted font-mono text-xs">
                  {t("pages.runs.manifestProfile")}:{" "}
                  {link.artifact_ref.manifest_profile_sha256 ??
                    t("pages.runs.manifestProfileUnqualified")}
                </p>
              </li>
            ))}
          </ol>
        ) : null}
      </section>

      <section
        className="space-y-3"
        data-run-paper-semantic-roster="true"
        data-run-paper-semantic-roster-size={semanticRoster.length}
      >
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.completeFacts")}
        </h2>
        <dl className="space-y-1 font-mono text-xs">
          {semanticRoster.map((node) => (
            <div
              className="border-line grid gap-1 border-b py-1 sm:grid-cols-[minmax(12rem,1fr)_2fr]"
              data-run-paper-node="true"
              data-run-paper-path={node.path}
              data-run-paper-raw={JSON.stringify(node)}
              key={node.path || "/"}
            >
              <dt className="break-all">{node.path || "/"}</dt>
              <dd className="break-all">{semanticNodeValue(node, locale)}</dd>
            </div>
          ))}
        </dl>
      </section>

      <footer className="print-provenance-summary">
        <dl className="space-y-2">
          <PaperFact
            field="source.manifest_schema"
            label={t("pages.runs.report.paper.fields.manifestSchema")}
            value={`${paper.source.manifest_schema_name}@${paper.source.manifest_schema_version}`}
          />
          <PaperFact
            field="source.registry_bundle"
            label={t("pages.runs.report.paper.fields.registryBundle")}
            value={paper.source.registry_bundle.artifact_id}
          />
          {paper.source.producer ? (
            <PaperFact
              field="source.producer"
              label={t("pages.runs.report.paper.fields.producer")}
              value={`${paper.source.producer.component}@${paper.source.producer.version}`}
            />
          ) : null}
          {paper.source.environment ? (
            <>
              <PaperFact
                field="source.environment.python"
                label={t("pages.runs.report.paper.fields.pythonEnvironment")}
                value={paper.source.environment.python}
              />
              <PaperFact
                field="source.environment.platform"
                label={t("pages.runs.report.paper.fields.platformEnvironment")}
                value={paper.source.environment.platform}
              />
              <PaperFact
                field="source.environment.deps_lock_hash"
                label={t("pages.runs.report.paper.fields.dependenciesLock")}
                value={paper.source.environment.deps_lock_hash}
              />
            </>
          ) : null}
          <PaperFact
            field="packet.replay_address"
            label={t("pages.runs.report.paper.fields.replayAddress")}
            value={paper.replayAddress}
          />
        </dl>
      </footer>
    </Card>
  );
}

function LoadedRunReportPage({
  coreRunId,
  rawSearch,
}: {
  coreRunId: string;
  rawSearch: string;
}) {
  const { t } = useI18n();
  const query = useRunPaper(coreRunId, rawSearch);
  const reopenMeasuredHref = query.data
    ? measuredCapacityReopenHref(query.data.packet, coreRunId)
    : null;
  const epochQuery = useEpochStaleness({ runId: coreRunId });
  const epochProjection = epochQuery.data?.projection;
  const epochSemantics = epochProjection
    ? epochSemanticsFromProjection(epochProjection)
    : epochNonreceipt();

  if (query.isLoading) return <PanelSkeleton rows={8} />;
  if (query.isError || !query.data) {
    return (
      <Card>
        <EmptyState
          body={t("pages.runs.report.unavailableBody")}
          title={t("pages.runs.unavailableRun")}
        />
      </Card>
    );
  }
  return (
    <div
      className="min-w-0 space-y-4 [overflow-wrap:anywhere]"
      data-testid="run-report-page"
    >
      <div className="flex flex-wrap gap-2" data-print-hidden="true">
        {reopenMeasuredHref ? (
          <Link
            className="font-semibold underline"
            data-print-hidden="true"
            data-testid="reopen-measured-capacity"
            to={reopenMeasuredHref}
          >
            {t("pages.runs.report.paper.capacity.reopenMeasured")}
          </Link>
        ) : null}
        <Button
          type="button"
          variant="ghost"
          onClick={() =>
            downloadRunPaperPacket(coreRunId, query.data.rawPacketBytes)
          }
        >
          {t("pages.runs.report.exportMachine")}
        </Button>
        <Button
          type="button"
          variant="ghost"
          onClick={() =>
            downloadRunPaperStatusMarkdown(
              coreRunId,
              buildRunPaperStatusProjection(query.data.packet),
            )
          }
        >
          {t("pages.runs.report.exportStatusMarkdown")}
        </Button>
        <Button type="button" variant="primary" onClick={() => window.print()}>
          {t("pages.runs.report.printPdf")}
        </Button>
      </div>
      <RunPaperDocument
        epochProjection={epochProjection}
        epochSemantics={epochSemantics}
        packet={query.data.packet}
      />
    </div>
  );
}

function AuthorizedRunReportPage({ runId }: { runId: string }) {
  const { t } = useI18n();
  const location = useLocation();
  const runDetailsQuery = useRunDetails(runId, { resolveCurrentAlias: true });
  const cachedRun = runDetailsQuery.data?.run;
  const resolvingCurrentAlias =
    typeof cachedRun?.run_id === "string" &&
    cachedRun.run_id !== runId &&
    runDetailsQuery.isFetching;
  const coreRunId = coreRunIdFromDetails(
    runDetailsQuery.isError || resolvingCurrentAlias ? undefined : cachedRun,
  );

  if (runDetailsQuery.isLoading || resolvingCurrentAlias) {
    return <PanelSkeleton rows={8} />;
  }
  if (runDetailsQuery.isError || !coreRunId) {
    return (
      <Card>
        <EmptyState
          body={t("pages.runs.report.unavailableBody")}
          title={t("pages.runs.unavailableRun")}
        />
      </Card>
    );
  }
  return (
    <LoadedRunReportPage coreRunId={coreRunId} rawSearch={location.search} />
  );
}

export default function RunReportPage() {
  const { t } = useI18n();
  const { runId } = useParams();
  const authzDecision = useAuthzDecision();

  if (!runId) {
    return (
      <Card>
        <EmptyState
          body={t("pages.runs.report.requiredBody")}
          title={t("pages.runs.report.requiredTitle")}
        />
      </Card>
    );
  }
  if (authzDecision.kind === "unknown") {
    return (
      <Card data-testid="run-paper-access-unsettled">
        <EmptyState
          body={t("pages.cycleBoard.accessUnsettledBody")}
          title={t("pages.cycleBoard.accessUnsettledTitle")}
        />
      </Card>
    );
  }
  if (!authzDecision.can("runs.review")) {
    return (
      <Card data-testid="run-paper-access-denied">
        <EmptyState
          body={t("pages.cycleBoard.accessDeniedBody")}
          title={t("pages.cycleBoard.accessDeniedTitle")}
        />
      </Card>
    );
  }
  return <AuthorizedRunReportPage runId={runId} />;
}
