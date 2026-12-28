import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useLocation, useParams } from "react-router-dom";

import {
  readAuthSessionCredentialGeneration,
  subscribeAuthSession,
} from "@/app/auth/authSession";
import { useAuthzDecision, useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useAcquisitionRoutes } from "@/features/runs/api/useAcquisitionRoutes";
import { useCaseInspection } from "@/features/runs/api/useCaseInspection";
import { useEpochStaleness } from "@/features/runs/api/useEpochStaleness";
import {
  fetchHumanDecisionEvidence,
  freezeHumanDecisionSubmissionContext,
  humanDecisionSubmissionScopeKey,
  type HumanDecisionCreateController,
  type HumanDecisionSubmissionResult,
  type HumanDecisionSubmissionScope,
  useCreateHumanDecision,
  useHumanDecisionGate,
  useHumanDecisionReviewEffectiveness,
} from "@/features/runs/api/useHumanDecisions";
import type { RunPaperPacket } from "@/features/runs/api/useRunPaper";
import { CandidateCapacity } from "@/features/runs/components/CandidateCapacity";
import {
  AcquisitionApprovalFlow,
  type HumanDecisionRecoveryContext,
} from "@/features/runs/components/AcquisitionApprovalFlow";
import { CaseExecutorWorkspace } from "@/features/runs/components/CaseExecutorWorkspace";
import { CaseRolloutWorkspace } from "@/features/runs/components/CaseRolloutWorkspace";
import {
  epochSemanticsFromProjection,
  EpochStalenessView,
} from "@/features/runs/components/EpochStalenessView";
import { HumanDecisionGate } from "@/features/runs/components/HumanDecisionGate";
import { HumanDecisionPositionsPanel } from "@/features/runs/components/HumanDecisionPositionsPanel";
import { HumanDecisionReviewEffectivenessPanel } from "@/features/runs/components/HumanDecisionReviewEffectivenessPanel";
import { RunPaperStatusProjectionView } from "@/features/runs/components/RunPaperStatusProjection";
import {
  downloadRunPaperPacket,
  downloadRunPaperStatusMarkdown,
} from "@/features/runs/components/runPaperExport";
import { buildRunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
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

function sameHumanDecisionScope(
  left: HumanDecisionSubmissionScope,
  right: HumanDecisionSubmissionScope,
): boolean {
  return (
    left.actorKey === right.actorKey &&
    left.authorizationGeneration === right.authorizationGeneration &&
    left.authorized === right.authorized
  );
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
  const statusProjection = buildRunPaperStatusProjection(packet);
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

      <RunPaperStatusProjectionView projection={statusProjection} />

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
  currentCaseId,
  createDecision,
  runId,
}: Readonly<{
  canCreateHumanDecision: boolean;
  currentCaseId: string | null;
  createDecision: HumanDecisionCreateController<HumanDecisionRecoveryContext>;
  runId: string;
}>) {
  const { t } = useI18n();
  const location = useLocation();
  const activeRunId = useRef(runId);
  const activeScope = useRef(createDecision.scope);
  useLayoutEffect(() => {
    activeRunId.current = runId;
    activeScope.current = createDecision.scope;
  }, [runId, createDecision.scope]);
  const mounted = useRef(false);
  const gateQuery = useHumanDecisionGate(
    runId,
    location.search,
    true,
    humanDecisionSubmissionScopeKey(createDecision.scope),
  );
  const [submissionResult, setSubmissionResult] =
    useState<HumanDecisionSubmissionResult | null>(null);
  const [recoveryErrorCode, setRecoveryErrorCode] = useState<string | null>(
    null,
  );
  const [recoveryChecking, setRecoveryChecking] = useState(false);
  const capturedGate = gateQuery.data;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    setSubmissionResult(null);
    setRecoveryErrorCode(null);
    setRecoveryChecking(false);
  }, [
    runId,
    createDecision.scope.actorKey,
    createDecision.scope.authorizationGeneration,
  ]);

  function isCurrentScope(expected: HumanDecisionSubmissionScope): boolean {
    return (
      mounted.current &&
      activeRunId.current === runId &&
      sameHumanDecisionScope(activeScope.current, expected)
    );
  }

  function isCurrentAuthority(expected: HumanDecisionSubmissionScope): boolean {
    return (
      isCurrentScope(expected) &&
      canCreateHumanDecision &&
      expected.authorized &&
      activeScope.current.authorized
    );
  }

  function assertCurrentScope(expected: HumanDecisionSubmissionScope) {
    if (!isCurrentScope(expected)) {
      throw new TypeError("human_decision_submission_scope_changed");
    }
  }

  function assertCurrentAuthority(expected: HumanDecisionSubmissionScope) {
    assertCurrentScope(expected);
    if (!isCurrentAuthority(expected)) {
      throw new TypeError("human_decision_submission_not_authorized");
    }
  }

  function surfacedErrorCode(error: unknown): string {
    return error &&
      typeof error === "object" &&
      "code" in error &&
      typeof error.code === "string"
      ? error.code
      : "human_decision_recovery_unavailable";
  }

  async function checkSavedSubmission() {
    if (!createDecision.canRecoverPending) return;
    const expectedScope = activeScope.current;
    if (!isCurrentAuthority(expectedScope)) return;
    setRecoveryChecking(true);
    try {
      const result = await createDecision.recoverPending();
      if (!isCurrentAuthority(expectedScope)) return;
      if (
        (result.kind === "created" ||
          result.kind === "recovered_committed" ||
          result.kind === "recovered_expired") &&
        result.receipt.run_id !== runId
      ) {
        throw new TypeError("DS15-SAME-CASE-MISMATCH");
      }
      setSubmissionResult(result);
      setRecoveryErrorCode(null);
      gateQuery.clear();
      if (
        result.kind !== "recovery_pending" &&
        result.kind !== "recovery_not_established"
      ) {
        createDecision.resolvePending();
      }
    } catch (error) {
      if (isCurrentAuthority(expectedScope)) {
        setRecoveryErrorCode(surfacedErrorCode(error));
      }
    } finally {
      if (isCurrentScope(expectedScope)) setRecoveryChecking(false);
    }
  }

  const recoveryPosture = createDecision.recoveryPosture;
  const recoveryCanBeChecked = createDecision.canRecoverPending;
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
              : recoveryPosture?.kind === "recovery_pending"
                ? "recoveryPending"
                : recoveryPosture?.kind === "recovery_not_established"
                  ? "recoveryNotEstablished"
                  : recoveryPosture?.kind === "recovery_unavailable"
                    ? "recoveryUnavailable"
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
              "pages.runs.report.humanDecision.submission." +
                submissionStatusKey,
            )}
          </p>
          {submissionResult?.kind === "recovery_pending" ? (
            <code>{submissionResult.recovery.reservation_id}</code>
          ) : recoveryPosture?.kind === "recovery_pending" ? (
            <code>{recoveryPosture.recovery.reservation_id}</code>
          ) : null}
          {submissionResult?.kind === "recovery_not_established" ? (
            <code>{submissionResult.recovery.reason_code}</code>
          ) : recoveryPosture?.kind === "recovery_not_established" ? (
            <code>{recoveryPosture.recovery.reason_code}</code>
          ) : null}
          {recoveryErrorCode ? <code>{recoveryErrorCode}</code> : null}
          {recoveryPosture?.kind === "recovery_unavailable" ? (
            <code>{recoveryPosture.code}</code>
          ) : null}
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
              "policyos-run-" + runId + "-human-decision.json",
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
          canMutate={
            canCreateHumanDecision &&
            createDecision.scope.authorized &&
            !createDecision.isPending &&
            !createDecision.hasUnresolvedSubmission
          }
          captured={capturedGate}
          onOpenEvidence={async (artifactDigest) => {
            const expectedScope = activeScope.current;
            assertCurrentScope(expectedScope);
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
            assertCurrentScope(expectedScope);
            exportCapturedResponseBytes(
              "policyos-run-" +
                runId +
                "-evidence-" +
                artifactDigest.replace(":", "-"),
              evidence.bytes,
              evidence.mediaType,
            );
            await gateQuery.revalidate(continuation);
            assertCurrentScope(expectedScope);
          }}
          onSubmit={async (input) => {
            const expectedScope = activeScope.current;
            assertCurrentAuthority(expectedScope);
            const continuation = gateQuery.data?.packet.continuation;
            if (!continuation) {
              throw new TypeError(
                "DS9-SUBMISSION-REVALIDATION-SELECTOR-MISSING",
              );
            }
            const fresh = await gateQuery.revalidate(continuation);
            assertCurrentAuthority(expectedScope);
            if (
              fresh.packet.run_id !== runId ||
              !fresh.packet.continuation ||
              JSON.stringify(fresh.packet.continuation) !==
                JSON.stringify(continuation)
            ) {
              throw new TypeError("DS15-SAME-CASE-MISMATCH");
            }
            const exposureSessionRef =
              fresh.packet.exposure.exposure_session_ref;
            if (!exposureSessionRef) {
              throw new TypeError("DS9-EXPOSURE-SESSION-MISSING");
            }
            const body = freezeHumanDecisionSubmissionContext(
              buildHumanDecisionMutation(fresh.packet, input),
            );
            const context = freezeHumanDecisionSubmissionContext({
              body,
              continuation,
              exposureSessionRef,
              input,
              runId,
              scope: expectedScope,
            });
            const result = await createDecision.mutateAsync({
              body,
              context,
              exposureSessionRef,
              runId,
            });
            assertCurrentAuthority(expectedScope);
            if (
              (result.kind === "created" ||
                result.kind === "recovered_committed" ||
                result.kind === "recovered_expired") &&
              result.receipt.run_id !== runId
            ) {
              throw new TypeError("DS15-SAME-CASE-MISMATCH");
            }
            setSubmissionResult(result);
            setRecoveryErrorCode(null);
            gateQuery.clear();
            if (
              result.kind !== "recovery_pending" &&
              result.kind !== "recovery_not_established"
            ) {
              createDecision.resolvePending();
            }
          }}
        />
      ) : null}
      {capturedGate ? (
        <HumanDecisionPositionsPanel
          currentCaseId={currentCaseId}
          decisionRequest={capturedGate.packet.decision_request}
          runId={runId}
          tenantId={capturedGate.packet.tenant_id}
        />
      ) : null}
    </div>
  );
}

function AuthorizedCaseWorkspace({
  canCreateHumanDecision,
  createDecision,
  runId,
}: {
  canCreateHumanDecision: boolean;
  createDecision: HumanDecisionCreateController<HumanDecisionRecoveryContext>;
  runId: string;
}) {
  const { t } = useI18n();
  const location = useLocation();
  const query = useCaseInspection(runId, location.search);
  const inspectedCase =
    !query.isError && !query.isPaused && query.data?.packet.run.run_id === runId
      ? query.data
      : undefined;
  const currentCaseRecord = inspectedCase?.packet.case_record;
  const currentCaseId =
    currentCaseRecord && "case_id" in currentCaseRecord
      ? currentCaseRecord.case_id
      : null;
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
        <Button
          type="button"
          variant="ghost"
          onClick={() =>
            downloadRunPaperStatusMarkdown(
              runId,
              buildRunPaperStatusProjection(inspectedCase.packet),
            )
          }
        >
          {t("pages.runs.report.exportStatusMarkdown")}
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
            createDecision={createDecision}
            key={acquisitionRoute.run_id}
            route={acquisitionRoute}
          />
        ) : (
          <HumanDecisionWorkspace
            canCreateHumanDecision={canCreateHumanDecision}
            currentCaseId={currentCaseId}
            createDecision={createDecision}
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
  const authz = useMaybeAuthz();
  const credentialGeneration = useSyncExternalStore(
    subscribeAuthSession,
    readAuthSessionCredentialGeneration,
    readAuthSessionCredentialGeneration,
  );
  const identity = authz?.user;
  const hasVerifiedIdentity =
    authz?.status === "ready" &&
    authz.sessionGeneration !== null &&
    identity?.principal_type === "user" &&
    Boolean(identity.user_id.trim()) &&
    Boolean(identity.tenant_id.trim()) &&
    Boolean(identity.auth_session_revision);
  const actorKey =
    hasVerifiedIdentity && identity
      ? JSON.stringify([
          identity.tenant_id,
          identity.user_id,
          identity.cell_id ?? null,
        ])
      : "unverified";
  const canReview =
    authzDecision.kind === "verified" && authzDecision.can("runs.review");
  const canCreate =
    authzDecision.kind === "verified" &&
    authzDecision.can("runs.human_decisions.create");
  const scopeFingerprint = JSON.stringify([
    runId ?? null,
    actorKey,
    identity?.auth_session_revision ?? null,
    authz?.sessionGeneration ?? null,
    authz?.status ?? null,
    credentialGeneration,
    [...(authz?.permissions ?? [])].sort(),
    authzDecision.kind,
    canReview,
    canCreate,
  ]);
  const [authorityVersion, setAuthorityVersion] = useState({
    fingerprint: scopeFingerprint,
    generation: 1,
  });
  if (authorityVersion.fingerprint !== scopeFingerprint) {
    setAuthorityVersion((current) => ({
      fingerprint: scopeFingerprint,
      generation: current.generation + 1,
    }));
  }
  const authorizationGeneration =
    authorityVersion.fingerprint === scopeFingerprint
      ? authorityVersion.generation
      : authorityVersion.generation + 1;
  const submissionScope = useMemo<HumanDecisionSubmissionScope>(
    () => ({
      actorKey,
      authorizationGeneration,
      authorized: Boolean(hasVerifiedIdentity && canReview && canCreate),
    }),
    [
      actorKey,
      authorizationGeneration,
      canCreate,
      canReview,
      hasVerifiedIdentity,
    ],
  );
  const createDecision = useCreateHumanDecision<HumanDecisionRecoveryContext>(
    runId ?? "",
    submissionScope,
  );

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
      canCreateHumanDecision={
        hasVerifiedIdentity && authzDecision.can("runs.human_decisions.create")
      }
      createDecision={createDecision}
      runId={runId}
    />
  );
}
