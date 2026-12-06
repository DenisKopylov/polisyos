import { useState } from "react";
import { useLocation, useParams } from "react-router-dom";

import { useAuthzDecision } from "@/app/authz/AuthzProvider";
import { useAcquisitionRoutes } from "@/features/runs/api/useAcquisitionRoutes";
import { useCaseInspection } from "@/features/runs/api/useCaseInspection";
import { useEpochStaleness } from "@/features/runs/api/useEpochStaleness";
import {
  fetchHumanDecisionEvidence,
  HumanDecisionRecoveryAttemptError,
  type HumanDecisionSubmissionResult,
  useCreateHumanDecision,
  useHumanDecisionGate,
  useHumanDecisionReviewEffectiveness,
} from "@/features/runs/api/useHumanDecisions";
import type { RunPaperPacket } from "@/features/runs/api/useRunPaper";
import { CandidateCapacity } from "@/features/runs/components/CandidateCapacity";
import { AcquisitionApprovalFlow } from "@/features/runs/components/AcquisitionApprovalFlow";
import { CaseExecutorWorkspace } from "@/features/runs/components/CaseExecutorWorkspace";
import { CaseRolloutWorkspace } from "@/features/runs/components/CaseRolloutWorkspace";
import {
  epochSemanticsFromProjection,
  EpochStalenessView,
} from "@/features/runs/components/EpochStalenessView";
import { HumanDecisionGate } from "@/features/runs/components/HumanDecisionGate";
import { HumanDecisionReviewEffectivenessPanel } from "@/features/runs/components/HumanDecisionReviewEffectivenessPanel";
import { downloadRunPaperPacket } from "@/features/runs/components/runPaperExport";
import { buildHumanDecisionMutation } from "@/features/runs/domain/humanDecisionPresentation";
import {
  buildRunPaperSemanticRoster,
  presentRunPaper,
  type RunPaperSemanticNode,
} from "@/features/runs/domain/runPaperPresentation";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  evidenceArtifactRefKey,
  sameCoreArtifactRefView,
} from "@/shared/lib/domain/evidence";
import {
  epochNonreceipt,
  EpochSemanticsProvider,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import { Button, Card, EmptyState, PanelSkeleton } from "@polisyos/atlas-ui";

function semanticNodeValue(node: RunPaperSemanticNode): string {
  switch (node.kind) {
    case "array":
      return `[array:${String(node.length)}]`;
    case "object":
      return `[object:${node.members.join(",")}]`;
    case "null":
      return "null";
    case "boolean":
    case "number":
    case "string":
      return String(node.value);
  }
}

function assertNever(value: never): never {
  throw new TypeError(`Unhandled run paper case arm: ${JSON.stringify(value)}`);
}

function CaseRecordSummary({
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
        <section
          className="space-y-3"
          data-case-availability="artifact_missing"
          data-testid="case-inspection-unavailable"
        >
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-2 font-mono text-sm sm:grid-cols-2">
            <div>
              <dt>{t("pages.runs.report.paper.fields.availability")}</dt>
              <dd>{caseRecord.availability}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.capabilityState")}</dt>
              <dd>{caseRecord.capability_state}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.reason")}</dt>
              <dd>{caseRecord.reason_code}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.ownerRoute")}</dt>
              <dd>{caseRecord.owner_route}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.closureSignal")}</dt>
              <dd>{caseRecord.closure_signal}</dd>
            </div>
          </dl>
          <h3 className="font-semibold">
            {t("pages.runs.report.paper.mayNotUseFor")}
          </h3>
          <ul className="list-disc space-y-1 pl-5 font-mono text-sm">
            {caseRecord.may_not_use_for.map((deniedUse) => (
              <li key={deniedUse}>{deniedUse}</li>
            ))}
          </ul>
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
          data-case-availability="record_available_authority_abstaining"
          data-testid="case-inspection-authority-abstaining"
        >
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-2 font-mono text-sm sm:grid-cols-2">
            <div>
              <dt>{t("pages.runs.report.paper.fields.availability")}</dt>
              <dd>{caseRecord.availability}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.authorityProjection")}</dt>
              <dd>{caseRecord.authority_projection}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.case")}</dt>
              <dd>{caseRecord.case_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.binding")}</dt>
              <dd>{caseRecord.design_record_binding.binding_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.designRecord")}</dt>
              <dd>{caseRecord.design_record.record_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.designRecordRef")}</dt>
              <dd>
                {caseRecord.design_record_binding.design_record_ref.artifact_id}
              </dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.searchLedgerRef")}</dt>
              <dd>
                {caseRecord.design_record_binding.search_ledger_ref.artifact_id}
              </dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.run")}</dt>
              <dd>{caseRecord.design_record_binding.run_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.tenant")}</dt>
              <dd>{caseRecord.design_record_binding.tenant_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.cell")}</dt>
              <dd>{caseRecord.design_record_binding.cell_id ?? "null"}</dd>
            </div>
          </dl>
          {nonreceipts.map(([role, receipt]) => (
            <section key={role} data-case-authority-nonreceipt={role}>
              <h3 className="font-semibold">{role}</h3>
              <dl className="grid gap-2 font-mono text-sm sm:grid-cols-2">
                <div>
                  <dt>
                    {t("pages.runs.report.paper.fields.missingAuthority")}
                  </dt>
                  <dd>{receipt.missing_authority}</dd>
                </div>
                <div>
                  <dt>{t("pages.runs.report.paper.fields.status")}</dt>
                  <dd>{receipt.status}</dd>
                </div>
                <div>
                  <dt>{t("pages.runs.report.paper.fields.authorityState")}</dt>
                  <dd>{receipt.authority_state}</dd>
                </div>
                <div>
                  <dt>{t("pages.runs.report.paper.fields.ownerRoute")}</dt>
                  <dd>{receipt.owner_route}</dd>
                </div>
              </dl>
              <ul className="list-disc space-y-1 pl-5 font-mono text-sm">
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
          "blocker",
          "pages.runs.report.paper.groups.blockers",
          caseRecord.blockers,
        ],
        [
          "limitation",
          "pages.runs.report.paper.groups.limitations",
          caseRecord.limitations,
        ],
        [
          "objection",
          "pages.runs.report.paper.groups.objections",
          caseRecord.objections,
        ],
        [
          "abstention",
          "pages.runs.report.paper.groups.abstentions",
          caseRecord.abstentions,
        ],
      ] as const;
      return (
        <section
          className="space-y-4"
          data-case-availability="available"
          data-testid="case-inspection-available"
        >
          <h2 className="text-xl font-semibold">
            {t("pages.runs.report.paper.caseTitle")}
          </h2>
          <dl className="grid gap-2 font-mono text-sm sm:grid-cols-2">
            <div>
              <dt>{t("pages.runs.report.paper.fields.case")}</dt>
              <dd>{caseRecord.case_id}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.designRecord")}</dt>
              <dd>
                {caseRecord.design_record_binding.design_record_record_id}
              </dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.grounding")}</dt>
              <dd>{caseRecord.grounding_state.state}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.admission")}</dt>
              <dd>{caseRecord.admission_state.state}</dd>
            </div>
            <div>
              <dt>{t("pages.runs.report.paper.fields.promotion")}</dt>
              <dd>{caseRecord.promotion_state.state}</dd>
            </div>
          </dl>
          {issueGroups.map(([kind, titleKey, issues]) => (
            <section key={kind} data-case-issue-kind={kind}>
              <h3 className="font-semibold">{t(titleKey)}</h3>
              <ul className="space-y-2">
                {issues.map((issue) => (
                  <li key={issue.issue_id}>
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

function CaseWorkspaceDocument({ packet }: { packet: RunPaperPacket }) {
  const { t } = useI18n();
  const paper = presentRunPaper(packet);
  const semanticRoster = buildRunPaperSemanticRoster(paper);
  return (
    <Card
      className="space-y-6"
      data-run-paper-document="true"
      data-testid="case-workspace-document"
    >
      <header className="space-y-2">
        <p className="eyebrow">{t("pages.runs.report.paper.caseTitle")}</p>
        <h1 className="text-3xl font-semibold">
          {t("pages.runs.report.paper.runHeading", {
            runId: paper.run.run_id,
          })}
        </h1>
        <p className="font-mono text-xs break-all">{paper.projectionHash}</p>
      </header>

      <CaseRecordSummary caseRecord={paper.caseRecord} />

      <section
        className="space-y-2"
        data-testid="case-stage-trace"
        id="stage-trace"
      >
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.stageTrace")}
        </h2>
        <p className="font-mono text-sm">{paper.stageTrace.availability}</p>
        <p className="font-mono text-sm">{paper.stageTrace.owner_route}</p>
        {paper.stageTrace.availability === "available" ? (
          <p className="font-mono text-sm break-all">
            {paper.stageTrace.trace_ref.artifact_id}
          </p>
        ) : (
          <p>{paper.stageTrace.reason}</p>
        )}
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.admittedOutputs")}
        </h2>
        <ol className="space-y-2">
          {paper.artifactLinks.map((link) => (
            <li key={evidenceArtifactRefKey(link.artifact_ref)}>
              <a
                className="break-all underline"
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
      </section>

      <section
        className="space-y-2"
        data-run-paper-semantic-roster="true"
        data-run-paper-semantic-roster-size={semanticRoster.length}
      >
        <h2 className="text-xl font-semibold">
          {t("pages.runs.report.paper.completeFacts")}
        </h2>
        <dl className="space-y-1 font-mono text-xs">
          {semanticRoster.map((node) => (
            <div
              className="grid gap-1 py-1 sm:grid-cols-[minmax(12rem,1fr)_2fr]"
              data-run-paper-node="true"
              data-run-paper-path={node.path}
              data-run-paper-raw={JSON.stringify(node)}
              key={node.path || "/"}
            >
              <dt className="break-all">{node.path || "/"}</dt>
              <dd className="break-all">{semanticNodeValue(node)}</dd>
            </div>
          ))}
        </dl>
      </section>
    </Card>
  );
}

function HumanDecisionWorkspace({
  canCreateHumanDecision,
  runId,
}: Readonly<{ canCreateHumanDecision: boolean; runId: string }>) {
  const { t } = useI18n();
  const location = useLocation();
  const gateQuery = useHumanDecisionGate(runId, location.search);
  const createDecision = useCreateHumanDecision(runId);
  const [submissionResult, setSubmissionResult] =
    useState<HumanDecisionSubmissionResult | null>(null);
  const [recoveryErrorCode, setRecoveryErrorCode] = useState<string | null>(
    null,
  );
  const [recoveryChecking, setRecoveryChecking] = useState(false);
  const capturedGate = gateQuery.data;

  async function checkSavedSubmission() {
    setRecoveryChecking(true);
    try {
      const result = await createDecision.recoverPending();
      setSubmissionResult(result);
      setRecoveryErrorCode(null);
    } catch (error) {
      setRecoveryErrorCode(
        error &&
          typeof error === "object" &&
          "code" in error &&
          typeof error.code === "string"
          ? error.code
          : "human_decision_recovery_unavailable",
      );
    } finally {
      setRecoveryChecking(false);
    }
  }

  const recoveryCanBeChecked =
    createDecision.recoveryPosture !== null ||
    submissionResult?.kind === "recovery_pending" ||
    submissionResult?.kind === "recovery_not_established" ||
    recoveryErrorCode !== null;
  const submissionStatusKey = recoveryErrorCode
    ? "recoveryUnavailable"
    : submissionResult?.kind === "created"
      ? "created"
      : submissionResult?.kind === "recovered_committed"
        ? "recoveredCommitted"
        : submissionResult?.kind === "recovery_pending"
          ? "recoveryPending"
          : submissionResult?.kind === "recovery_not_established"
            ? "recoveryNotEstablished"
            : submissionResult?.kind === "recovered_expired"
              ? "recoveredExpired"
              : null;
  return (
    <div className="space-y-4" data-testid="human-decision-workspace">
      {submissionStatusKey ? (
        <Card
          className="space-y-2"
          data-testid="human-decision-submission-status"
          role={recoveryCanBeChecked ? "alert" : "status"}
        >
          <p>
            {t(
              `pages.runs.report.humanDecision.submission.${submissionStatusKey}`,
            )}
          </p>
          {submissionResult?.kind === "recovery_pending" ? (
            <code>{submissionResult.recovery.reservation_id}</code>
          ) : null}
          {submissionResult?.kind === "recovery_not_established" ? (
            <code>{submissionResult.recovery.reason_code}</code>
          ) : null}
          {recoveryErrorCode ? <code>{recoveryErrorCode}</code> : null}
          {recoveryCanBeChecked ? (
            <Button
              disabled={recoveryChecking}
              onClick={() => void checkSavedSubmission()}
              type="button"
              variant="secondary"
            >
              {t("pages.runs.report.humanDecision.submission.checkStatus")}
            </Button>
          ) : null}
        </Card>
      ) : null}
      <div data-testid="case-workspace-time-semantics">
        <TimeSemanticsLabel />
      </div>
      {capturedGate ? (
        <Button
          data-testid="human-decision-machine-export"
          type="button"
          variant="ghost"
          onClick={() =>
            exportCapturedResponseBytes(
              `policyos-run-${runId}-human-decision.json`,
              capturedGate.rawPacketBytes,
              "application/json",
            )
          }
        >
          {t("pages.runs.report.humanDecision.machineExport")}
        </Button>
      ) : null}
      {gateQuery.hasSelector && gateQuery.isLoading ? (
        <PanelSkeleton rows={6} />
      ) : null}
      {gateQuery.hasSelector && gateQuery.isError ? (
        <Card data-testid="human-decision-gate-error">
          <EmptyState
            body={t("pages.runs.report.humanDecision.unavailableBody")}
            title={t("pages.runs.report.humanDecision.unavailableTitle")}
          />
        </Card>
      ) : null}
      {capturedGate ? (
        <HumanDecisionGate
          canMutate={canCreateHumanDecision}
          captured={capturedGate}
          onOpenEvidence={async (artifactDigest) => {
            const current = gateQuery.data?.packet;
            const continuation = current?.continuation;
            const exposureSessionRef = current?.exposure.exposure_session_ref;
            if (!continuation || !exposureSessionRef) {
              throw new TypeError("DS9-EVIDENCE-REVALIDATION-SELECTOR-MISSING");
            }
            const evidence = await fetchHumanDecisionEvidence(
              runId,
              artifactDigest,
              exposureSessionRef,
            );
            exportCapturedResponseBytes(
              `policyos-run-${runId}-evidence-${artifactDigest.replace(":", "-")}`,
              evidence.bytes,
              evidence.mediaType,
            );
            await gateQuery.revalidate(continuation);
          }}
          onSubmit={async (input) => {
            const continuation = gateQuery.data?.packet.continuation;
            if (!continuation) {
              throw new TypeError(
                "DS9-SUBMISSION-REVALIDATION-SELECTOR-MISSING",
              );
            }
            const fresh = await gateQuery.revalidate(continuation);
            const exposureSessionRef =
              fresh.packet.exposure.exposure_session_ref;
            if (!exposureSessionRef) {
              throw new TypeError("DS9-EXPOSURE-SESSION-MISSING");
            }
            const body = buildHumanDecisionMutation(fresh.packet, input);
            try {
              const result = await createDecision.mutateAsync({
                body,
                exposureSessionRef,
                runId,
              });
              setSubmissionResult(result);
              setRecoveryErrorCode(null);
              gateQuery.clear();
            } catch (error) {
              if (error instanceof HumanDecisionRecoveryAttemptError) {
                setRecoveryErrorCode(error.code);
                gateQuery.clear();
                return;
              }
              throw error;
            }
          }}
        />
      ) : null}
    </div>
  );
}

function AuthorizedCaseWorkspace({
  canCreateHumanDecision,
  runId,
}: {
  canCreateHumanDecision: boolean;
  runId: string;
}) {
  const { t } = useI18n();
  const location = useLocation();
  const query = useCaseInspection(runId, location.search);
  const inspectedCase =
    !query.isError && !query.isPaused && query.data?.packet.run.run_id === runId
      ? query.data
      : undefined;
  const decisionPackets = inspectedCase?.packet.artifact_links.filter(
    ({ artifact_ref }) => artifact_ref.kind === "scientist.decision_packet",
  );
  const decisionPacketRef =
    decisionPackets?.length === 1 ? decisionPackets[0].artifact_ref : undefined;
  const epochQuery = useEpochStaleness({
    enabled: Boolean(
      decisionPacketRef?.media_type === "application/json" &&
      decisionPacketRef.manifest_profile_sha256,
    ),
    runId,
  });
  const routesQuery = useAcquisitionRoutes(runId);
  const reviewEffectiveness = useHumanDecisionReviewEffectiveness(runId);
  const acquisitionRoute = routesQuery.data?.packet.routes[0];

  if (query.isLoading) return <PanelSkeleton rows={8} />;
  if (!inspectedCase) {
    return (
      <Card>
        <EmptyState
          body={t("pages.runs.report.unavailableBody")}
          title={t("pages.runs.unavailableRun")}
        />
      </Card>
    );
  }

  const capturedEpoch =
    !epochQuery.isError &&
    !epochQuery.isPaused &&
    epochQuery.isFetchedAfterMount
      ? epochQuery.data
      : undefined;
  const projection = capturedEpoch?.projection;
  const caseEpoch =
    projection &&
    projection.run_id === runId &&
    sameCoreArtifactRefView(
      decisionPacketRef,
      projection.decision_packet_ref,
    ) &&
    projection.decision_packet_ref?.manifest_profile_sha256 &&
    projection.status === "not_established" &&
    projection.current_epoch_ref === null &&
    projection.decision_validity_status === null &&
    projection.owner_as_of === null &&
    !projection.fixture_only &&
    Object.values(projection.temporal_scope).every((value) => value === null)
      ? capturedEpoch
      : undefined;
  const epochSemantics = caseEpoch
    ? epochSemanticsFromProjection(caseEpoch.projection)
    : epochNonreceipt();

  return (
    <EpochSemanticsProvider value={epochSemantics}>
      <div
        className="min-w-0 space-y-4 [overflow-wrap:anywhere]"
        data-testid="case-workspace-page"
      >
        <div data-testid="case-workspace-boundary-time-semantics">
          {caseEpoch ? (
            <EpochStalenessView
              projection={caseEpoch.projection}
              rawBytes={caseEpoch.rawBytes}
            />
          ) : (
            <TimeSemanticsLabel />
          )}
        </div>
        <Button
          type="button"
          variant="ghost"
          onClick={() =>
            downloadRunPaperPacket(runId, inspectedCase.rawPacketBytes)
          }
        >
          {t("pages.runs.report.exportMachine")}
        </Button>
        <CaseRolloutWorkspace
          manifestRef={inspectedCase.packet.source.manifest_ref}
          runId={runId}
        />
        <CaseWorkspaceDocument packet={inspectedCase.packet} />
        {routesQuery.isLoading ? <PanelSkeleton rows={6} /> : null}
        {acquisitionRoute ? (
          <AcquisitionApprovalFlow
            canMutate={canCreateHumanDecision}
            key={acquisitionRoute.run_id}
            route={acquisitionRoute}
          />
        ) : (
          <HumanDecisionWorkspace
            canCreateHumanDecision={canCreateHumanDecision}
            key={runId}
            runId={runId}
          />
        )}
        {reviewEffectiveness.data ? (
          <HumanDecisionReviewEffectivenessPanel
            report={reviewEffectiveness.data}
          />
        ) : null}
      </div>
    </EpochSemanticsProvider>
  );
}

export default function CaseWorkspacePage() {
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
      <Card data-testid="case-inspection-access-unsettled">
        <EmptyState
          body={t("pages.cycleBoard.accessUnsettledBody")}
          title={t("pages.cycleBoard.accessUnsettledTitle")}
        />
      </Card>
    );
  }
  if (!authzDecision.can("runs.review")) {
    if (authzDecision.can("runs.view")) {
      return <CaseExecutorWorkspace runId={runId} />;
    }
    return (
      <Card data-testid="case-inspection-access-denied">
        <EmptyState
          body={t("pages.cycleBoard.accessDeniedBody")}
          title={t("pages.cycleBoard.accessDeniedTitle")}
        />
      </Card>
    );
  }
  return (
    <AuthorizedCaseWorkspace
      canCreateHumanDecision={authzDecision.can("runs.human_decisions.create")}
      runId={runId}
    />
  );
}
