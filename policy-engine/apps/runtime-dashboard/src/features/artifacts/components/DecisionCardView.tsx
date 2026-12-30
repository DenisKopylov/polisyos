import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import { startTransition, useEffect, useMemo, useRef, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { useDecisionGradeAssessment } from "@/features/artifacts/components/useDecisionGradeAssessment";
import MetricValidationComparisonTable from "@/features/artifacts/components/MetricValidationComparisonTable";
import HTEOutcomeView, {
  InvalidHTEOutcomeView,
} from "@/features/artifacts/components/HTEOutcomeView";
import {
  ReportedIntervalSummary,
  reportedIntervalBoundFormat,
} from "@/features/artifacts/components/simulation/MetricsPanel";
import {
  buildArtifactHref,
  type ArtifactView,
} from "@/features/artifacts/domain/searchParams";
import {
  MonographLayout,
  buildDecisionPacketDocument,
} from "@/features/artifacts/reading-view/MonographLayout";
import { ReadingViewToggle } from "@/features/artifacts/reading-view/ReadingViewToggle";
import { useFeatureFlag } from "@/app/providers/FeatureFlagProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Button, Select } from "@polisyos/atlas-ui";
import { DecisionCard, ProvenanceStrip, chartTheme } from "@/shared/ui";
import { UncertaintyBand } from "@/shared/charts";
import type { ProvenanceItem } from "@/shared/brand/provenance-adapter";
import {
  metricIdentifiability,
  parseDecisionCardPayload,
  type DecisionCardViewModel,
} from "@/shared/lib/domain/decision";
import { parseDecisionPacketHTEProjection } from "@/shared/lib/domain/decisionPacketHte";
import {
  getConfidenceBands,
  getReportedInterval,
} from "@/shared/lib/domain/simulation";
import { useGlobalShortcut } from "@/shared/lib/hooks/useKeyboardShortcuts";
import { asArray, asRecord, toDisplayLabel } from "@/shared/lib/parsing";
import {
  formatDuration,
  formatNumber,
  formatPercent,
} from "@/shared/lib/utils";
import { triggerPrint } from "@/shared/export/printExport";

type DecisionCardViewProps = {
  payload: unknown;
  artifactKind: string;
  viewMode?: ArtifactView;
  onViewModeChange?: (nextViewMode: ArtifactView) => void;
};

type Translate = ReturnType<typeof useI18n>["t"];

function decisionEyebrowItems(
  card: DecisionCardViewModel,
  t: Translate,
): ProvenanceItem[] {
  const items: ProvenanceItem[] = [
    {
      id: "intervention",
      glyph: "intervention",
      label: t("pages.artifacts.decisionCard.eyebrowInterventions", {
        count: card.interventionCount,
      }),
    },
  ];
  if (card.issues.blockerCount !== null) {
    items.push({
      id: "governance",
      glyph: "provenance",
      label: `${card.issues.blockerCount} owner-recorded blocker(s)`,
    });
  } else {
    items.push({
      id: "governance",
      glyph: "provenance",
      label: "Owner blocker count unavailable",
    });
  }
  items.push({
    id: "evidence",
    glyph: "evidence",
    label: card.confidence
      ? `Owner confidence: ${card.confidence}`
      : "Owner confidence unavailable",
  });
  return items;
}

export default function DecisionCardView({
  payload,
  artifactKind,
  viewMode,
  onViewModeChange,
}: DecisionCardViewProps) {
  const { locale, t } = useI18n();
  const narrativeViewEnabled = useFeatureFlag("enableNarrativeView");
  const isDecisionExport = artifactKind === "scientist.decision_grade_export";
  const internalAssessment = useDecisionGradeAssessment(
    isDecisionExport ? payload : null,
  );
  const selectedPayload = isDecisionExport ? internalAssessment : payload;
  const card = useMemo(
    () => parseDecisionCardPayload(selectedPayload),
    [selectedPayload],
  );
  const internalAssessmentWarnings = asArray(
    internalAssessment?.decision_warnings,
  ).filter((warning): warning is string => typeof warning === "string");
  const internalAssessmentValue = (value: unknown) =>
    typeof value === "string"
      ? value
      : t("pages.artifacts.decisionGradeExport.unknown");
  const hteProjection = useMemo(
    () =>
      artifactKind === "scientist.decision_packet"
        ? parseDecisionPacketHTEProjection(payload)
        : { status: "absent" as const },
    [artifactKind, payload],
  );
  const htePanel =
    hteProjection.status === "valid" ? (
      <HTEOutcomeView outcome={hteProjection.outcome} />
    ) : hteProjection.status === "invalid" ? (
      <InvalidHTEOutcomeView />
    ) : null;
  const readingDocument = useMemo(
    () => buildDecisionPacketDocument(payload, { locale, t }),
    [locale, payload, t],
  );
  const [localViewMode, setLocalViewMode] = useState<ArtifactView>("default");
  const [selectedBreakdown, setSelectedBreakdown] = useState<string>(
    card?.distributional?.breakdowns[0]?.dimensionLabel ?? "",
  );
  const printButtonRef = useRef<HTMLButtonElement | null>(null);
  const resolvedViewMode = viewMode ?? localViewMode;
  const isReadingView = resolvedViewMode === "reading";

  const canUseReadingView =
    narrativeViewEnabled &&
    artifactKind === "scientist.decision_packet" &&
    readingDocument !== null;

  function setReadingViewMode(nextViewMode: ArtifactView) {
    if (viewMode === undefined) {
      setLocalViewMode(nextViewMode);
    }
    onViewModeChange?.(nextViewMode);
  }

  useEffect(() => {
    if (!canUseReadingView && isReadingView) {
      setReadingViewMode("default");
    }
  }, [canUseReadingView, isReadingView]);

  useEffect(() => {
    if (isReadingView) {
      printButtonRef.current?.focus();
    }
  }, [isReadingView]);

  useGlobalShortcut(
    "decision-reading-view",
    { key: "r" },
    t("pages.artifacts.decisionCard.readingViewShortcut"),
    () => {
      if (!canUseReadingView) {
        return;
      }
      startTransition(() => {
        setReadingViewMode(isReadingView ? "default" : "reading");
      });
    },
    {
      enabled: canUseReadingView,
      group: t("pages.artifacts.decisionCard.readingViewShortcutGroup"),
    },
  );

  const activeBreakdown = useMemo(() => {
    const breakdowns = card?.distributional?.breakdowns ?? [];
    if (breakdowns.length === 0) {
      return null;
    }
    if (!selectedBreakdown) {
      return breakdowns[0];
    }
    return (
      breakdowns.find((item) => item.dimensionLabel === selectedBreakdown) ??
      breakdowns[0]
    );
  }, [card?.distributional?.breakdowns, selectedBreakdown]);

  if (internalAssessment === undefined) return null;
  if (!card) {
    if (asRecord(payload)?.causal_projection_status === "not_established") {
      return (
        <section
          aria-label={t("pages.artifacts.decisionCard.causalReportTitle")}
          className="border-line bg-panel rounded-xl border p-4"
        >
          <p>
            {t("pages.artifacts.decisionCard.causalReportEstimateUnavailable")}
          </p>
          <TimeSemanticsLabel
            className="mt-3"
            epochSemantics={epochNonreceipt()}
          />
        </section>
      );
    }
    return (
      <div className="bg-canvas/30 border-line rounded-xl border border-dashed p-4">
        <h3 className="mb-1 text-lg font-semibold">
          {t("pages.artifacts.decisionCard.title")}
        </h3>
        <p className="text-muted text-sm">
          {t("pages.artifacts.decisionCard.parseError", { artifactKind })}
        </p>
      </div>
    );
  }

  const printTargetId = `decision-packet-viewer-${card.runId.replace(/[^a-z0-9_-]+/gi, "-")}`;
  const causalReport = card.causalReport;
  // generatedAt is the packet producer's clock, not an admitted epoch as_of.
  // This selected artifact has no bound epoch projection, so do not inherit a
  // potentially unrelated parent run epoch into either screen or print output.
  const actions = canUseReadingView ? (
    <div className="reading-view-toggle sticky top-4 z-[var(--z-sticky)] ml-auto flex w-fit items-center gap-2 print:hidden">
      <Button
        ref={printButtonRef}
        size="sm"
        type="button"
        variant="ghost"
        onClick={() =>
          triggerPrint({
            contentSelector: `#${printTargetId}`,
            includeTimestamp: true,
            title:
              card.candidateCausalOnly && readingDocument
                ? readingDocument.title
                : t("pages.artifacts.decisionCard.printTitle", {
                    runId: card.runId,
                  }),
          })
        }
      >
        {t("pages.runs.report.printPdf")}
      </Button>
      <ReadingViewToggle
        onPressedChange={(nextPressed) => {
          startTransition(() => {
            setReadingViewMode(nextPressed ? "reading" : "default");
          });
        }}
        pressed={isReadingView}
      />
    </div>
  ) : null;

  if (canUseReadingView && isReadingView && readingDocument) {
    return (
      <div
        className="space-y-4"
        id={printTargetId}
        data-testid="decision-packet-print-target"
      >
        {actions}
        <MonographLayout document={readingDocument} />
      </div>
    );
  }

  if (card.candidateCausalOnly && readingDocument) {
    return (
      <div
        id={printTargetId}
        className="space-y-3"
        data-testid="decision-packet-print-target"
      >
        {actions}
        <TimeSemanticsLabel
          className="mt-3"
          epochSemantics={epochNonreceipt()}
        />
        <section
          aria-label={readingDocument.title}
          className="border-line bg-panel rounded-xl border p-4"
        >
          <h3 className="mb-2 text-base font-semibold">
            {readingDocument.title}
          </h3>
          <ul className="space-y-2 text-sm break-words">
            {readingDocument.sections[0]?.highlights?.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </section>
      </div>
    );
  }

  return (
    <div
      className="space-y-3"
      id={printTargetId}
      data-testid="decision-packet-print-target"
    >
      {actions}
      {causalReport?.pointEstimate !== null ? (
        <TimeSemanticsLabel
          className="mt-3"
          epochSemantics={epochNonreceipt()}
        />
      ) : null}
      <DecisionCard
        title={t("pages.artifacts.decisionCard.runTitle", {
          runId: card.runId,
        })}
        subtitle={
          <>
            <span>
              {t("pages.artifacts.decisionCard.subtitle", {
                sourceKind: card.sourceKind,
              })}
            </span>
            <span className="text-muted mx-2">·</span>
            <span>
              {t("pages.artifacts.decisionCard.generatedAt", {
                date:
                  readExplicitInstant(card.generatedAt) ?? t("common.unknown"),
              })}
            </span>
          </>
        }
        eyebrow={
          <ProvenanceStrip
            title={t("pages.artifacts.decisionCard.eyebrowTitle")}
            items={decisionEyebrowItems(card, t)}
            density="compact"
          />
        }
        verdict={card.verdict}
        ownerVerdictLabel={
          artifactKind === "scientist.decision_grade_export"
            ? (card.verdict ?? t("common.unknown"))
            : undefined
        }
        confidence={`confidence:${card.confidence ?? "unknown"}`}
        summary={card.policySummary}
        diagnostics={card.diagnosticsBadges.map((badge) => ({
          kind: "neutral",
          label: badge.label,
        }))}
        meta={[
          {
            label: t("pages.artifacts.decisionCard.metaInterventions"),
            value: card.interventionCount,
          },
          {
            label: t("pages.artifacts.decisionCard.metaIssues"),
            value: t("pages.artifacts.decisionCard.metaIssuesSummary", {
              blockers: card.issues.blockerCount,
              info: card.issues.infoCount,
              warnings: card.issues.warningCount,
            }),
          },
          {
            label: t("pages.artifacts.decisionCard.metaBlockedPasses"),
            value:
              card.issues.blockedPasses.length > 0
                ? card.issues.blockedPasses.join(", ")
                : "-",
          },
          {
            label: t("pages.artifacts.decisionCard.metaDuration"),
            value: formatDuration(card.totalDurationMs),
          },
        ]}
      />

      {internalAssessment ? (
        <section
          aria-label={t("pages.artifacts.decisionGradeExport.title")}
          className="border-line bg-panel rounded-xl border p-4"
          data-testid="decision-grade-export-metadata"
        >
          <h4 className="mb-2 text-base font-semibold">
            {t("pages.artifacts.decisionGradeExport.title")}
          </h4>
          <p className="text-muted mb-3 text-sm">
            {t("pages.artifacts.decisionGradeExport.internalUseNotice")}
          </p>
          <dl className="grid grid-cols-1 gap-3 text-sm md:grid-cols-2 xl:grid-cols-3">
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.internalStatus")}
              </dt>
              <dd>
                {internalAssessmentValue(internalAssessment.decision_status)}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.statusSource")}
              </dt>
              <dd className="font-mono text-xs break-words">
                {internalAssessmentValue(
                  internalAssessment.decision_status_source,
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.version")}
              </dt>
              <dd className="font-mono text-xs break-words">
                {internalAssessmentValue(internalAssessment.decision_version)}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.versionSource")}
              </dt>
              <dd className="font-mono text-xs break-words">
                {internalAssessmentValue(
                  internalAssessment.decision_version_source,
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.audience")}
              </dt>
              <dd>
                {internalAssessmentValue(internalAssessment.decision_audience)}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.suitability")}
              </dt>
              <dd>
                {internalAssessmentValue(
                  internalAssessment.decision_suitability,
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.freshness")}
              </dt>
              <dd>
                {internalAssessmentValue(internalAssessment.decision_freshness)}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.actionPermission")}
              </dt>
              <dd>
                {internalAssessment.decision_can_authorize_action === false
                  ? t("pages.artifacts.decisionGradeExport.noActionPermission")
                  : t(
                      "pages.artifacts.decisionGradeExport.actionPermissionUnestablished",
                    )}
              </dd>
            </div>
            <div className="md:col-span-2 xl:col-span-3">
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.nextStep")}
              </dt>
              <dd>
                {internalAssessmentValue(internalAssessment.decision_next_step)}
              </dd>
            </div>
            <div className="md:col-span-2 xl:col-span-3">
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.warnings")}
              </dt>
              <dd>
                {internalAssessmentWarnings.length > 0 ? (
                  <ul className="list-disc space-y-1 pl-5">
                    {internalAssessmentWarnings.map((warning, index) => (
                      <li
                        key={`${index}:${warning}`}
                        className="font-mono text-xs break-words"
                      >
                        {warning}
                      </li>
                    ))}
                  </ul>
                ) : (
                  t("pages.artifacts.decisionGradeExport.noWarningsRecorded")
                )}
              </dd>
            </div>
            <div className="md:col-span-2 xl:col-span-3">
              <dt className="text-muted">
                {t("pages.artifacts.decisionGradeExport.authorityScope")}
              </dt>
              <dd className="font-mono text-xs break-words">
                {internalAssessmentValue(
                  internalAssessment.decision_authority_scope,
                )}
              </dd>
            </div>
          </dl>
        </section>
      ) : null}

      <section className="border-line bg-panel rounded-xl border p-4">
        <h4 className="mb-2 text-base font-semibold">
          {t("pages.artifacts.decisionCard.keyMetrics")}
        </h4>
        {card.keyMetrics.length > 0 ? (
          <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">
            {card.keyMetrics.map((metric) => {
              const interval = getReportedInterval(metric);
              const bands = getConfidenceBands(interval);
              return (
                <article
                  key={metric.name}
                  className="bg-canvas/30 border-line rounded-lg border p-2 text-sm print:break-inside-avoid"
                >
                  <p className="text-muted text-xs uppercase">{metric.name}</p>
                  <p className="font-semibold">
                    {metric.formatted}
                    {metric.unit ? ` ${metric.unit}` : ""}
                  </p>
                  {interval ? (
                    <ReportedIntervalSummary
                      interval={interval}
                      minimumFractionDigits={2}
                      unit={metric.reportedInterval ? metric.unit : undefined}
                    />
                  ) : null}
                  {metric.conditionalModelSensitivity ? (
                    <p
                      className="text-muted mt-1 text-xs"
                      data-gate-eligible="false"
                      data-testid="conditional-model-sensitivity"
                    >
                      {t("pages.artifacts.decisionCard.conditionalModelRange", {
                        lower: formatNumber(
                          metric.conditionalModelSensitivity.lower,
                          {
                            minimumFractionDigits: 2,
                            maximumFractionDigits: 2,
                            signDisplay: "always",
                          },
                          locale,
                        ),
                        upper: formatNumber(
                          metric.conditionalModelSensitivity.upper,
                          {
                            minimumFractionDigits: 2,
                            maximumFractionDigits: 2,
                            signDisplay: "always",
                          },
                          locale,
                        ),
                      })}
                      {metric.unit ? ` ${metric.unit}` : ""}
                      {" · "}
                      {metric.conditionalModelSensitivity.scope ===
                      "same_selected_observations"
                        ? t(
                            "pages.artifacts.decisionCard.conditionalModelSameSelectedObservations",
                          )
                        : t(
                            "pages.artifacts.decisionCard.conditionalModelDeclaredOnly",
                          )}
                      {" · "}
                      {t(
                        "pages.artifacts.decisionCard.conditionalModelNotGateEligible",
                      )}
                    </p>
                  ) : null}
                  {bands.length > 0 ? (
                    <UncertaintyBand
                      estimate={interval?.point ?? metric.value}
                      bands={bands}
                      label={t("pages.artifacts.decisionCard.intervalLabel", {
                        metric: metric.name,
                      })}
                      unit={metric.unit ? ` ${metric.unit}` : ""}
                      disputed={Boolean(metric.assumptionWarnings?.length)}
                      identifiability={metricIdentifiability(metric)}
                      boundFormat={{
                        ...reportedIntervalBoundFormat,
                        minimumFractionDigits: 2,
                      }}
                      className="mt-3"
                      height={78}
                    />
                  ) : null}
                  {metric.testLabel ||
                  metric.pValue != null ||
                  metric.pAdj != null ? (
                    <p className="text-muted text-xs">
                      {metric.testLabel ??
                        t("pages.artifacts.decisionCard.statTest")}
                      {metric.pAdj != null
                        ? `, p_adj=${metric.pAdj.toFixed(4)}`
                        : metric.pValue != null
                          ? `, p=${metric.pValue.toFixed(4)}`
                          : ""}
                      {metric.significant != null
                        ? metric.significant
                          ? `, ${t("pages.artifacts.decisionCard.significant")}`
                          : `, ${t("pages.artifacts.decisionCard.notSignificant")}`
                        : ""}
                    </p>
                  ) : null}
                </article>
              );
            })}
          </div>
        ) : (
          <p className="text-muted text-sm">
            {t("pages.artifacts.decisionCard.emptyMetrics")}
          </p>
        )}
      </section>

      {(card.reportedIntervals?.length ?? 0) > 0 ? (
        <section
          aria-label={t("pages.artifacts.decisionCard.reportedIntervals")}
          className="border-line bg-panel rounded-xl border p-4"
        >
          <h4 className="mb-2 text-base font-semibold">
            {t("pages.artifacts.decisionCard.reportedIntervals")}
          </h4>
          <div className="grid gap-2 md:grid-cols-2">
            {card.reportedIntervals?.map(({ metricId, interval }) => {
              const sourceRef = interval.envelopeRef;
              const hasSelectedSource =
                sourceRef !== null &&
                /^sha256:[0-9a-f]{64}$/u.test(sourceRef.artifactId) &&
                sourceRef.manifestProfileSha256 !== null &&
                /^sha256:[0-9a-f]{64}$/u.test(sourceRef.manifestProfileSha256);
              return (
                <article
                  key={metricId}
                  className="bg-canvas/30 border-line rounded-lg border p-2 text-sm"
                >
                  <p className="text-muted text-xs uppercase">
                    {toDisplayLabel(metricId)}
                  </p>
                  <ReportedIntervalSummary
                    interval={interval}
                    minimumFractionDigits={2}
                  />
                  {hasSelectedSource ? (
                    <a
                      className="text-xs underline decoration-dotted underline-offset-2"
                      href={buildArtifactHref(sourceRef.artifactId, {
                        manifestProfileSha256: sourceRef.manifestProfileSha256,
                      })}
                    >
                      {t("common.openArtifact")}
                    </a>
                  ) : null}
                </article>
              );
            })}
          </div>
        </section>
      ) : null}

      {causalReport ? (
        <section
          aria-label={t("pages.artifacts.decisionCard.causalReportTitle")}
          className="border-line bg-panel rounded-xl border p-4"
        >
          <h4 className="mb-2 text-base font-semibold">
            {t("pages.artifacts.decisionCard.causalReportTitle")}
          </h4>
          <p className="text-sm">
            {causalReport.pointEstimate === null
              ? t(
                  "pages.artifacts.decisionCard.causalReportEstimateUnavailable",
                )
              : t("pages.artifacts.decisionCard.causalReportEstimate", {
                  value: formatNumber(
                    causalReport.pointEstimate,
                    { maximumSignificantDigits: 5 },
                    locale,
                  ),
                })}
          </p>
          {causalReport.status ? (
            <p className="text-muted text-sm">
              {t("pages.artifacts.decisionCard.causalReportStatus", {
                status: toDisplayLabel(causalReport.status),
              })}
            </p>
          ) : null}
          {causalReport.statusReason ? (
            <p className="text-muted text-sm">{causalReport.statusReason}</p>
          ) : null}
          {causalReport.limitations.length > 0 ? (
            <ul className="mt-2 list-disc pl-5 text-sm">
              {causalReport.limitations.map((limitation) => (
                <li key={limitation}>{limitation}</li>
              ))}
            </ul>
          ) : null}
          {causalReport.pointEstimate === null ? (
            <TimeSemanticsLabel
              className="mt-3"
              epochSemantics={epochNonreceipt()}
            />
          ) : null}
          {causalReport.diagnosticsAvailable ? null : (
            <p className="text-muted text-sm">
              {t(
                "pages.artifacts.decisionCard.causalReportDiagnosticsUnavailable",
              )}
            </p>
          )}
          <p className="text-muted mt-2 text-sm">
            {t(
              "pages.artifacts.decisionCard.causalReportIdentificationUnestablished",
            )}
          </p>
        </section>
      ) : null}

      {htePanel}

      <MetricValidationComparisonTable
        title={t("pages.artifacts.decisionCard.metricValidation")}
        comparisons={card.metricComparisons}
        familyAdjustment={card.metricValidationFamilyAdjustment}
      />

      {card.distributional ? (
        <section className="border-line bg-panel rounded-xl border p-4">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h4 className="text-base font-semibold">
              {t("pages.artifacts.decisionCard.distributionalImpact")}
            </h4>
            {card.distributional.breakdowns.length > 1 ? (
              <Select
                value={activeBreakdown?.dimensionLabel ?? ""}
                onChange={(event) => setSelectedBreakdown(event.target.value)}
                className="w-auto rounded-lg px-2 py-1"
              >
                {card.distributional.breakdowns.map((breakdown) => (
                  <option
                    key={breakdown.dimensionLabel}
                    value={breakdown.dimensionLabel}
                  >
                    {breakdown.dimensionLabel}
                  </option>
                ))}
              </Select>
            ) : null}
          </div>

          <div className="grid gap-2 md:grid-cols-4">
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-sm">
              <p className="text-muted text-xs uppercase">
                {t("pages.artifacts.decisionCard.gini")}
              </p>
              <p className="font-semibold">
                {card.distributional.giniBefore?.toFixed(4) ?? "-"}{" "}
                {t("pages.artifacts.decisionCard.to")}{" "}
                {card.distributional.giniAfter?.toFixed(4) ?? "-"}
              </p>
              <p className="text-muted text-xs">
                {t("pages.artifacts.decisionCard.delta")}{" "}
                {card.distributional.giniDelta?.toFixed(4) ?? "-"}
              </p>
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-sm">
              <p className="text-muted text-xs uppercase">
                {t("pages.artifacts.decisionCard.winnersLosers")}
              </p>
              <p className="font-semibold">
                {card.distributional.winnersCount ?? t("common.unavailable")} /{" "}
                {card.distributional.losersCount ?? t("common.unavailable")}
              </p>
              <p className="text-muted text-xs">
                {t(
                  card.distributional.modeledRowsDenominator
                    ? "pages.artifacts.simulation.distributionalPanel.populationShareBasis"
                    : "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown",
                  {
                    denominator:
                      card.distributional.modeledRowsDenominator?.count ??
                      t("common.unavailable"),
                    winners:
                      card.distributional.winnersShare === null
                        ? t("common.unavailable")
                        : formatPercent(
                            card.distributional.winnersShare,
                            undefined,
                            locale,
                          ),
                    losers:
                      card.distributional.losersShare === null
                        ? t("common.unavailable")
                        : formatPercent(
                            card.distributional.losersShare,
                            undefined,
                            locale,
                          ),
                  },
                )}
              </p>
              {card.distributional.outcomeBasis ? (
                <p className="text-muted text-xs">
                  {t(
                    "pages.artifacts.simulation.distributionalPanel.outcomeBasis",
                    {
                      dimension: toDisplayLabel(
                        card.distributional.outcomeBasis.dimension,
                      ),
                      metric: toDisplayLabel(
                        card.distributional.outcomeBasis.metricId,
                      ),
                    },
                  )}
                </p>
              ) : null}
            </div>
            <div className="bg-canvas/30 border-line rounded-lg border p-2 text-sm">
              <p className="text-muted text-xs uppercase">
                {t("pages.artifacts.decisionCard.vulnerableLosers")}
              </p>
              <p className="font-semibold">
                {card.distributional.vulnerableLosersCount ??
                  t("common.unavailable")}
              </p>
            </div>
          </div>

          {activeBreakdown ? (
            <div className="bg-canvas/20 border-line mt-3 h-64 rounded-lg border p-2">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart
                  data={activeBreakdown.rows}
                  margin={{ top: 12, right: 16, left: 8, bottom: 8 }}
                >
                  <CartesianGrid
                    strokeDasharray="3 3"
                    stroke={chartTheme.grid}
                  />
                  <XAxis dataKey="cohortLabel" tick={{ fontSize: 12 }} />
                  <YAxis tick={{ fontSize: 12 }} />
                  <Tooltip />
                  <Bar dataKey="primaryDelta" name="Primary delta">
                    {activeBreakdown.rows.map((row) => (
                      <Cell
                        key={row.cohortLabel}
                        fill={
                          row.primaryDelta >= 0
                            ? row.isVulnerable
                              ? chartTheme.warning
                              : chartTheme.success
                            : chartTheme.alert
                        }
                      />
                    ))}
                  </Bar>
                </BarChart>
              </ResponsiveContainer>
            </div>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}
