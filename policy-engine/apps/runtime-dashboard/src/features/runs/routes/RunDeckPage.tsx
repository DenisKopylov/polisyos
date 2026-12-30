import { useMemo, useRef } from "react";
import { useParams } from "react-router-dom";

import { useRunErrors } from "@/api/hooks/useRunErrors";
import { useRunTimeline } from "@/api/hooks/useRunTimeline";
import { useEpochStaleness } from "@/features/runs/api/useEpochStaleness";
import {
  type RunPaperPacket,
  useRunPaper,
} from "@/features/runs/api/useRunPaper";
import { useTelemetryReadyMark } from "@/app/providers/TelemetryProvider";
import { PrefetchButton } from "@/app/routes/PrefetchButton";
import {
  RunInspectorProvider,
  useRunInspector,
} from "@/features/runs/context/RunInspectorContext";
import { coreRunIdFromDetails } from "@/features/runs/routes/useRunDetailSummary";
import { RunBreadcrumbs } from "@/features/runs/components/RunBreadcrumbs";
import { epochSemanticsFromProjection } from "@/features/runs/components/EpochStalenessView";
import {
  AtlasRunDeck,
  runDeckBasisLabel,
  type AtlasRunDeckCopy,
  type AtlasRunDeckSlideId,
  type RunDeckSourceBasis,
  type RunDeckTimeSemantics,
} from "@/features/runs/components/AtlasRunDeck";
import {
  buildAuditTrail,
  buildRunDeckSnapshot,
} from "@/features/runs/domain/compare";
import {
  buildRunDetailHref,
  buildRunReportHref,
} from "@/features/runs/domain/searchParams";
import { buildRunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatNumber } from "@/shared/lib/utils";
import {
  exportElementAsImage,
  triggerPrint,
} from "@/shared/export/printExport";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  PanelSkeleton,
} from "@polisyos/atlas-ui";
import { ApiErrorAlert, copyShareLink, exportJson } from "@/shared/ui";
import { Quantity, untracedDecisionQuantity } from "@/shared/ui/quantity";
import { epochNonreceipt } from "@/shared/ui/temporal/TimeSemanticsLabel";

type RunDeckBasisIssue =
  | "run_paper_packet_not_received"
  | "run_paper_basis_not_current"
  | "run_paper_decision_packet_disagreement";

type RunDeckBasisNotEstablished = Extract<
  RunDeckSourceBasis,
  { projection: null }
>;

function selectedArtifactRefIdentity(value: unknown): string | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return null;
  }
  const ref = value as Record<string, unknown>;
  const profile = ref.manifest_profile_sha256;
  if (
    typeof ref.artifact_id !== "string" ||
    !/^sha256:[0-9a-f]{64}$/u.test(ref.artifact_id) ||
    typeof ref.kind !== "string" ||
    typeof ref.media_type !== "string" ||
    (profile !== undefined &&
      profile !== null &&
      (typeof profile !== "string" || !/^sha256:[0-9a-f]{64}$/u.test(profile)))
  ) {
    return null;
  }
  return JSON.stringify([
    ref.artifact_id,
    ref.kind,
    ref.media_type,
    profile ?? null,
  ]);
}

function hasOneSelectedReference(
  candidates: readonly unknown[],
  selectedRef: unknown,
): boolean {
  const identity = selectedArtifactRefIdentity(selectedRef);
  return (
    identity !== null &&
    candidates.filter(
      (candidate) => selectedArtifactRefIdentity(candidate) === identity,
    ).length === 1
  );
}

function unavailableRunDeckBasis(
  runId: string,
  reason: RunDeckBasisIssue,
  packet?: RunPaperPacket,
  displayCandidateProjection = false,
): RunDeckBasisNotEstablished {
  const binding = packet?.basis_binding;
  return {
    binding: binding
      ? {
          binding_status: binding.binding_status,
          claim_currentness: binding.claim_currentness ?? null,
          decision_validity_status: binding.decision_validity_status,
        }
      : null,
    displayCandidateProjection,
    intendedAudiences: packet?.intended_audiences ?? null,
    mayAuthorize: false,
    projectionHash: packet?.projection_hash ?? null,
    projectionRuleVersion: packet?.projection_rule_version ?? null,
    reason,
    reportHref: packet?.report_href ?? null,
    runId,
    projection: null,
  };
}

function hasManagedClaimBasis(
  packet: RunPaperPacket | undefined,
  runArtifactRefs: readonly unknown[],
): boolean {
  const binding = packet?.basis_binding;
  if (
    binding &&
    (binding.decision_packet_ref != null ||
      binding.claim_head_ref != null ||
      binding.claim_ledger_ref != null ||
      binding.claim_head_generation != null ||
      binding.claim_currentness === "current" ||
      binding.decision_validity_status === "active")
  ) {
    return true;
  }
  const containsManagedRef = (value: unknown) => {
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      return false;
    }
    const kind = (value as Record<string, unknown>).kind;
    return (
      kind === "scientist.decision_packet" ||
      kind === "scientist.claim_ledger_head" ||
      kind === "scientist.claim_ledger"
    );
  };
  return (
    packet?.artifact_links.some((link) =>
      containsManagedRef(link.artifact_ref),
    ) || runArtifactRefs.some(containsManagedRef)
  );
}

function resolveRunDeckSourceBasis(
  packet: RunPaperPacket | undefined,
  runId: string,
  runArtifactRefs: readonly unknown[],
): RunDeckSourceBasis | RunDeckBasisNotEstablished {
  if (!packet) {
    return unavailableRunDeckBasis(
      runId,
      "run_paper_packet_not_received",
      undefined,
      !hasManagedClaimBasis(undefined, runArtifactRefs),
    );
  }
  const binding = packet.basis_binding;
  if (packet.run.run_id !== runId || (binding && binding.run_id !== runId)) {
    return unavailableRunDeckBasis(
      runId,
      "run_paper_decision_packet_disagreement",
      packet,
    );
  }
  if (!binding) {
    return unavailableRunDeckBasis(
      runId,
      "run_paper_basis_not_current",
      packet,
      !hasManagedClaimBasis(packet, runArtifactRefs),
    );
  }
  if (
    binding.authority_purpose !== "decision_packet_claim_head_linkage" ||
    !Object.is(binding.may_authorize, false) ||
    binding.tenant_id !== packet.run.tenant_id ||
    binding.cell_id !== packet.run.cell_id ||
    binding.binding_status !== "current" ||
    binding.predicate_class !== "recomputed" ||
    binding.decision_validity_status !== "active" ||
    binding.decision_validity_review_required !== false ||
    binding.decision_validity_evaluated_at == null ||
    binding.claim_currentness !== "current" ||
    binding.claim_bridge_pending !== false ||
    binding.completed_batch_denominator_established !== true ||
    binding.claim_predicate_class !== "independently_reconciled" ||
    binding.claim_head_generation == null ||
    !Array.isArray(binding.issues) ||
    binding.issues.length !== 0 ||
    !Array.isArray(binding.claim_lifecycle_limitations) ||
    binding.claim_lifecycle_limitations.length !== 0
  ) {
    return unavailableRunDeckBasis(
      runId,
      "run_paper_basis_not_current",
      packet,
      !hasManagedClaimBasis(packet, runArtifactRefs),
    );
  }
  const decisionPacketRef = binding.decision_packet_ref;
  const claimHeadRef = binding.claim_head_ref;
  const claimLedgerRef = binding.claim_ledger_ref;
  if (
    !decisionPacketRef ||
    !claimHeadRef ||
    !claimLedgerRef ||
    binding.decision_packet_content_hash !== decisionPacketRef.artifact_id ||
    !/^sha256:[0-9a-f]{64}$/u.test(binding.claim_head_content_hash ?? "") ||
    binding.claim_ledger_content_hash !== claimLedgerRef.artifact_id ||
    !hasOneSelectedReference(
      packet.artifact_links.map((link) => link.artifact_ref),
      decisionPacketRef,
    ) ||
    !hasOneSelectedReference(runArtifactRefs, decisionPacketRef)
  ) {
    return unavailableRunDeckBasis(
      runId,
      "run_paper_decision_packet_disagreement",
      packet,
      false,
    );
  }
  return {
    mayAuthorize: false,
    projection: buildRunPaperStatusProjection(packet),
    reportHref: packet.report_href,
  };
}

/** Keep the deck export stable and never include an unverified artifact reference. */
function exportRunDeckBasis(basis: RunDeckSourceBasis) {
  const status = runDeckBasisLabel(basis);
  if (basis.projection !== null) return { ...basis, status };
  const { binding, projection, ...context } = basis;
  return {
    ...context,
    bindingStatus: binding?.binding_status ?? null,
    claimCurrentness: binding?.claim_currentness ?? null,
    decisionValidityStatus: binding?.decision_validity_status ?? null,
    status,
  };
}

function RunDeckContent({ runId }: { runId: string }) {
  const { t } = useI18n();
  const summary = useRunInspector();
  const coreRunId = coreRunIdFromDetails(summary.run);
  const epochQuery = useEpochStaleness({
    enabled: Boolean(coreRunId),
    runId: coreRunId ?? "",
  });
  const epochProjection = epochQuery.data?.projection;
  const epochSemantics = epochProjection
    ? epochSemanticsFromProjection(epochProjection)
    : epochNonreceipt();
  const timelineQuery = useRunTimeline(coreRunId, Boolean(coreRunId));
  const errorsQuery = useRunErrors(coreRunId, Boolean(coreRunId));
  const runPaperQuery = useRunPaper(
    coreRunId ?? "",
    "",
    undefined,
    Boolean(coreRunId),
  );
  const deckRef = useRef<HTMLDivElement | null>(null);
  const auditTrail = useMemo(
    () =>
      buildAuditTrail({
        errors: errorsQuery.data?.errors ?? [],
        governanceIssues: summary.governanceIssues,
        timelineEvents: timelineQuery.data?.timeline.events ?? [],
      }),
    [
      errorsQuery.data?.errors,
      summary.governanceIssues,
      timelineQuery.data?.timeline.events,
    ],
  );
  const deck = useMemo(
    () => buildRunDeckSnapshot(summary, auditTrail, t),
    [auditTrail, summary, t],
  );
  const sourceBasis = useMemo(
    () =>
      runPaperQuery.isError
        ? unavailableRunDeckBasis(
            coreRunId ?? "",
            "run_paper_packet_not_received",
            undefined,
            !hasManagedClaimBasis(undefined, deck.report.artifactRefs),
          )
        : resolveRunDeckSourceBasis(
            runPaperQuery.data?.packet,
            coreRunId ?? "",
            deck.report.artifactRefs,
          ),
    [
      coreRunId,
      deck.report.artifactRefs,
      runPaperQuery.data?.packet,
      runPaperQuery.isError,
    ],
  );
  const { report } = deck;
  const blockerCountQuantity = untracedDecisionQuantity({
    point: report.blockerCount,
    metricId: "deck_blocker_count",
    label: deck.verdict.blockers,
    unit: { code: "{blocker}", system: "ucum", display: "blockers" },
  });
  const deckCopy = useMemo<AtlasRunDeckCopy>(
    () => ({
      blockerState: t("pages.runs.deck.blockerState"),
      closingEyebrow: t("pages.runs.deck.closingEyebrow"),
      closingTitle: t("pages.runs.deck.closingTitle"),
      confidence: t("pages.runs.deck.confidence"),
      dependencies: t("pages.runs.deck.dependencies"),
      evidenceEyebrow: t("pages.runs.deck.evidenceEyebrow"),
      exportSlide: t("pages.runs.deck.exportSlidePng"),
      holdForReview: t("pages.runs.deck.holdForReview"),
      metricsEyebrow: t("pages.runs.deck.metricsEyebrow"),
      sourceBasisAudience: t(
        "pages.runs.report.paper.fields.intendedAudiences",
      ),
      sourceBasisAuthority: t("pages.runs.report.paper.fields.authorityState"),
      sourceBasisHash: t("pages.runs.report.paper.fields.projectionHash"),
      sourceBasisLimitation: t(
        "pages.runs.causal.candidateReport.candidateOnly",
      ),
      sourceBasisNo: t("common.no"),
      sourceBasisNotEstablished: t("epochChrome.status.not_established"),
      sourceBasisReport: t("pages.runs.auditReport"),
      sourceBasisRule: t("pages.runs.report.paper.fields.projectionRule"),
      sourceBasisStatus: t("pages.runs.report.paper.fields.binding"),
      sourceBasisCurrent: t("epochChrome.status.current"),
      ratifyNow: t("pages.runs.deck.ratifyNow"),
      recommendation: t("pages.runs.deck.recommendation"),
      tradeoffEyebrow: t("pages.runs.deck.tradeoffEyebrow"),
      verdictEyebrow: t("pages.runs.deck.verdictEyebrow"),
      verdictTitle: t("pages.runs.deck.verdictTitle"),
    }),
    [t],
  );

  async function exportSlide(id: AtlasRunDeckSlideId) {
    const element = deckRef.current?.querySelector<HTMLElement>(
      `#run-deck-slide-${id}`,
    );
    if (!element) {
      return;
    }
    await exportElementAsImage(element, `run-${runId}-${id}.png`);
  }

  if (summary.runBootstrapPending) {
    return (
      <div
        aria-busy="true"
        aria-label={t("common.loading")}
        data-testid="run-deck-bootstrap"
        role="status"
      >
        <PanelSkeleton rows={8} />
      </div>
    );
  }

  if (summary.runDetailsQuery.isError) {
    return (
      <ApiErrorAlert
        title={t("pages.runs.loadRunDetailsError")}
        error={summary.runDetailsQuery.error}
      />
    );
  }

  if (!summary.run || !coreRunId) {
    return (
      <EmptyState
        title={t("pages.runs.unavailableRun")}
        body={t("pages.runs.deck.unavailableBody")}
      />
    );
  }

  if (
    summary.runDetailsQuery.isFetching ||
    runPaperQuery.isLoading ||
    runPaperQuery.isFetching
  ) {
    return (
      <div
        aria-busy="true"
        aria-label={t("common.loading")}
        data-testid="run-deck-basis-loading"
        role="status"
      >
        <PanelSkeleton rows={8} />
      </div>
    );
  }

  if (
    sourceBasis.projection === null &&
    !sourceBasis.displayCandidateProjection
  ) {
    return <RunDeckBasisUnavailable basis={sourceBasis} />;
  }

  return (
    <div className="space-y-5">
      <Card className="space-y-4 print:hidden">
        <RunBreadcrumbs runId={runId} />
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <p className="eyebrow">{t("pages.runs.deck.eyebrow")}</p>
            <h3>{deck.cover.title}</h3>
            <p className="topbar-subtitle">{deck.verdict.headline}</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              onClick={() =>
                exportJson(`run-${runId}-deck.json`, {
                  ...deck,
                  source_basis: exportRunDeckBasis(sourceBasis),
                })
              }
              variant="ghost"
            >
              {t("pages.runs.deck.exportJson")}
            </Button>
            <Button
              type="button"
              onClick={() =>
                void copyShareLink(
                  new URL(
                    window.location.pathname + window.location.search,
                    window.location.origin,
                  ),
                )
              }
              variant="ghost"
            >
              {t("common.shareView")}
            </Button>
            <Button
              type="button"
              onClick={async () => {
                if (!deckRef.current) {
                  return;
                }
                await exportElementAsImage(
                  deckRef.current,
                  `run-${runId}-deck.png`,
                );
              }}
              variant="ghost"
            >
              {t("pages.runs.deck.exportDeckPng")}
            </Button>
            <Button
              type="button"
              variant="primary"
              onClick={() =>
                triggerPrint({
                  contentSelector: "#run-deck-root",
                  includeTimestamp: true,
                  title: `Atlas decision deck ${runId}`,
                })
              }
            >
              {t("pages.runs.deck.printPdf")}
            </Button>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <PrefetchButton
            prefetch="intent"
            to={buildRunDetailHref(runId)}
            variant="ghost"
          >
            {t("pages.runs.deck.backToRun")}
          </PrefetchButton>
          <PrefetchButton
            prefetch="intent"
            to={buildRunReportHref(runId)}
            variant="ghost"
          >
            {t("pages.runs.auditReport")}
          </PrefetchButton>
        </div>
      </Card>

      <div
        className="space-y-3"
        data-testid="run-deck-root"
        id="run-deck-root"
        ref={deckRef}
      >
        {sourceBasis.projection === null ? (
          <RunDeckBasisUnavailable basis={sourceBasis} />
        ) : null}
        <AtlasRunDeck
          copy={deckCopy}
          deck={deck}
          onExportSlide={exportSlide}
          rootId="run-deck-content"
          sourceBasis={sourceBasis}
          timeSemantics={
            {
              epochSemantics,
              payloadAsOf: epochProjection?.owner_as_of,
              txAt: epochProjection?.temporal_scope.tx_at,
              validAt: epochProjection?.temporal_scope.valid_at,
            } satisfies RunDeckTimeSemantics
          }
        />
      </div>

      <Card className="space-y-4">
        <div className="grid gap-3 md:grid-cols-4">
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <p className="text-muted text-xs tracking-wide uppercase">
              {t("pages.runs.report.decisionScore")}
            </p>
            <p className="mt-2 text-2xl font-semibold">
              <Quantity
                value={report.decisionScore}
                precision={2}
                variant="hero"
              />
            </p>
          </div>
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <p className="text-muted text-xs tracking-wide uppercase">
              {t("pages.runs.report.blockers")}
            </p>
            <p className="mt-2 text-2xl font-semibold">
              <Quantity value={blockerCountQuantity} variant="hero" />
            </p>
          </div>
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <p className="text-muted text-xs tracking-wide uppercase">
              {t("pages.runs.report.artifacts")}
            </p>
            <p className="mt-2 text-2xl font-semibold">
              {formatNumber(report.artifactRefs.length)}
            </p>
          </div>
          <div className="bg-surface/75 border-line rounded-2xl border p-4">
            <p className="text-muted text-xs tracking-wide uppercase">
              {t("pages.runs.report.transport")}
            </p>
            <p className="mt-2 text-2xl font-semibold">
              {report.transportStatus}
            </p>
          </div>
        </div>
      </Card>
    </div>
  );
}

function RunDeckBasisUnavailable({
  basis,
}: {
  basis: RunDeckBasisNotEstablished;
}) {
  const { t } = useI18n();
  return (
    <Card
      className="space-y-4"
      data-run-deck-basis-may-authorize="false"
      data-run-deck-basis-reason={basis.reason}
      data-run-deck-basis-status={runDeckBasisLabel(basis)}
      data-testid="run-deck-basis-unestablished"
    >
      {basis.displayCandidateProjection ? (
        <div className="flex flex-wrap items-center gap-3">
          <Badge kind="warn">{t("epochChrome.status.not_established")}</Badge>
          <span>{t("pages.runs.report.paper.fields.authorityState")}</span>
          <code>{t("common.no")}</code>
        </div>
      ) : (
        <EmptyState
          body={t("pages.runs.deck.unavailableBody")}
          title={t("pages.runs.unavailableRun")}
        />
      )}
      <dl className="grid gap-2 font-mono text-xs sm:grid-cols-2">
        <div>
          <dt>{t("pages.runs.report.paper.fields.projectionHash")}</dt>
          <dd className="break-all">
            {basis.projectionHash ?? t("epochChrome.status.not_established")}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.fields.binding")}</dt>
          <dd>
            {basis.binding?.binding_status ??
              t("epochChrome.status.not_established")}
          </dd>
        </div>
        <div>
          <dt>{t("pages.runs.report.paper.fields.authorityState")}</dt>
          <dd>{t("common.no")}</dd>
        </div>
      </dl>
    </Card>
  );
}

export default function RunDeckPage() {
  const { t } = useI18n();
  const { runId } = useParams();

  useTelemetryReadyMark("runs.deck.page", {
    routeId: "runs.deck",
    runId,
  });

  if (!runId) {
    return (
      <Card>
        <EmptyState
          title={t("pages.runs.deck.requiredTitle")}
          body={t("pages.runs.deck.requiredBody")}
        />
      </Card>
    );
  }

  return (
    <RunInspectorProvider runId={runId}>
      <RunDeckContent runId={runId} />
    </RunInspectorProvider>
  );
}
