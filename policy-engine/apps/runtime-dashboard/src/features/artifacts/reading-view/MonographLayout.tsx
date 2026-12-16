import { useMemo, useRef } from "react";

import {
  parseDecisionCardPayload,
  type DecisionMetric,
} from "@/shared/lib/domain/decision";
import {
  getReportedInterval,
  intervalSemanticsLabels,
  type ReportedInterval,
} from "@/shared/lib/domain/simulation";
import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import {
  asArray,
  asBoolean,
  asNumber,
  asRecord,
  asString,
  toDisplayLabel,
} from "@/shared/lib/parsing";
import {
  formatDate,
  formatDuration,
  formatNumber,
  formatPercent,
  cn,
} from "@/shared/lib/utils";
import { JanusGlyph } from "@/shared/brand/JanusGlyph";
import { ProvenanceStrip } from "@/shared/ui";
import HTEOutcomeView, {
  InvalidHTEOutcomeView,
} from "../components/HTEOutcomeView";
import { parseDecisionPacketHTEProjection } from "@/shared/lib/domain/decisionPacketHte";
import {
  AuthoredText,
  normalizeAuthoredNarrativeBlock,
  type AuthoredNarrativeBlock,
} from "@/shared/ui/authored-text";

import "@/styles/print.css";

import { DefinitionList } from "./DefinitionList";
import { FootnoteList, FootnoteReference } from "./Footnote";
import { MarginNotes } from "./MarginNotes";
import { PullQuote } from "./PullQuote";
import { TableOfContentsGlyphed } from "./TableOfContentsGlyphed";
import { useMarginNoteAnchors } from "./hooks/useMarginNoteAnchors";
import { useReadingProgress } from "./hooks/useReadingProgress";
import "./prose.css";
import {
  sectionGlyphForType,
  sectionLabelForType,
  type DecisionPacketSectionType,
  type ReadingViewDefinition,
  type ReadingViewDocument,
  type ReadingViewFootnote,
  type ReadingViewParagraph,
  type ReadingViewSection,
} from "./reading-view-tokens";

type MonographLayoutProps = {
  document: ReadingViewDocument;
  className?: string;
};

type OutlineEntry = {
  sectionId: string;
  title: string;
  sectionType: DecisionPacketSectionType;
};

function formatEnum(value: string | null | undefined) {
  if (!value) {
    return "Unknown";
  }
  return value
    .toLowerCase()
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function joinClauses(parts: string[]) {
  if (parts.length === 0) {
    return "";
  }
  if (parts.length === 1) {
    return parts[0];
  }
  if (parts.length === 2) {
    return `${parts[0]} and ${parts[1]}`;
  }
  return `${parts.slice(0, -1).join(", ")}, and ${parts.at(-1)}`;
}

function pluralize(count: number, noun: string) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

type PacketI18n = Pick<ReturnType<typeof useOptionalI18n>, "locale" | "t">;

function packetMessage(
  i18n: PacketI18n | undefined,
  path: string,
  fallback: string,
  variables?: Record<string, number>,
) {
  const translated = i18n?.t(path, variables);
  return translated && translated !== path ? translated : fallback;
}

function readNonNegativeCount(value: unknown): number | null {
  const count = asNumber(value);
  return count !== null && Number.isSafeInteger(count) && count >= 0
    ? count
    : null;
}

function isDefined<T>(value: T | null | undefined): value is T {
  return value !== null && value !== undefined;
}

function governanceItem(blockerCount: number | null) {
  return {
    detail:
      blockerCount === null
        ? "Owner blocker count is unavailable."
        : `The owner records ${blockerCount} blocker(s).`,
    glyph: "provenance" as const,
    id: "governance",
    label:
      blockerCount === null
        ? "Owner blocker count unavailable"
        : pluralize(blockerCount, "owner-recorded blocker"),
  };
}

function buildSectionProvenance(
  sectionType: DecisionPacketSectionType,
  packet: ReturnType<typeof parseDecisionCardPayload>,
) {
  if (!packet) {
    return [];
  }

  return [
    {
      glyph: sectionGlyphForType(sectionType),
      id: `${sectionType}-section`,
      label: sectionLabelForType(sectionType),
    },
    {
      detail: `Owner confidence label: ${packet.confidence ?? "Unknown"}.`,
      glyph: "evidence" as const,
      id: `${sectionType}-confidence`,
      label: `${packet.confidence ?? "Unknown"} confidence`,
    },
    governanceItem(packet.issues.blockerCount),
  ];
}

function parseOutline(payload: Record<string, unknown>) {
  const entries = new Map<string, OutlineEntry>();
  for (const value of asArray(payload.document_outline)) {
    const entry = asRecord(value);
    const sectionId = asString(entry?.section_id);
    const title = asString(entry?.title);
    const sectionType = asString(entry?.section_type);
    if (!sectionId || !title || !sectionType) {
      continue;
    }

    if (
      sectionType === "problem" ||
      sectionType === "intervention" ||
      sectionType === "evidence" ||
      sectionType === "policy" ||
      sectionType === "governance" ||
      sectionType === "reproducibility"
    ) {
      entries.set(sectionId, {
        sectionId,
        sectionType,
        title,
      });
    }
  }
  return entries;
}

function reportedIntervalSentence(
  interval: ReportedInterval,
  unit = "",
): string {
  const type = intervalSemanticsLabels[interval.semantics ?? "unknown"];
  const unitSuffix = unit ? ` ${unit}` : "";
  const lower =
    formatNumber(interval.lower, { maximumFractionDigits: 3 }) + unitSuffix;
  const upper =
    formatNumber(interval.upper, { maximumFractionDigits: 3 }) + unitSuffix;
  const level =
    interval.level !== null
      ? formatPercent(interval.level)
      : interval.semantics === "heuristic_range" ||
          interval.semantics === "deterministic_bounds"
        ? null
        : "level unknown";
  return [
    `${type} ${lower} to ${upper}`,
    level,
    interval.inferenceMethod,
    interval.method !== "none" && interval.method !== interval.inferenceMethod
      ? interval.method
      : null,
    interval.source,
  ]
    .filter(Boolean)
    .join(" · ");
}

function intervalSentence(metric: DecisionMetric): string | undefined {
  const interval = getReportedInterval(metric);
  return interval
    ? reportedIntervalSentence(
        interval,
        metric.reportedInterval ? metric.unit : undefined,
      )
    : undefined;
}

function metricSentence(metric: DecisionMetric) {
  const unit = metric.unit ? ` ${metric.unit}` : "";
  const interval = intervalSentence(metric);
  return `${metric.name} is estimated at ${metric.formatted}${unit}${interval ? ` (${interval})` : ""}`;
}

function buildDocumentSection(
  outline: Map<string, OutlineEntry>,
  section: Omit<ReadingViewSection, "sectionType" | "title"> & {
    fallbackTitle: string;
    fallbackType: DecisionPacketSectionType;
  },
): ReadingViewSection {
  const outlined = outline.get(section.id);
  return {
    ...section,
    sectionType: outlined?.sectionType ?? section.fallbackType,
    title: outlined?.title ?? section.fallbackTitle,
  };
}

function normalizeStrings(value: unknown, limit = 4) {
  return asArray(value)
    .map((item) => asString(item))
    .filter((item): item is string => Boolean(item))
    .slice(0, limit);
}

function normalizeDescriptions(
  value: unknown,
  limit = 4,
): ReadingViewFootnote[] {
  return asArray(value)
    .map((item, index) => {
      const record = asRecord(item);
      if (record) {
        const message =
          asString(record.description) ??
          asString(record.message) ??
          asString(record.reason);
        if (!message) {
          return null;
        }
        return {
          body: message,
          id: `issue-${index + 1}`,
        } satisfies ReadingViewFootnote;
      }
      const body = asString(item);
      return body
        ? ({ body, id: `issue-${index + 1}` } satisfies ReadingViewFootnote)
        : null;
    })
    .filter((item): item is ReadingViewFootnote => item !== null)
    .slice(0, limit);
}

function readText(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function readCoverageGaps(value: unknown): ReadingViewFootnote[] | null {
  if (!Array.isArray(value)) {
    return null;
  }

  const gaps = value.map((item: unknown, index) => {
    const record = asRecord(item);
    const body =
      readText(record?.description) ??
      readText(record?.message) ??
      readText(record?.reason) ??
      readText(item);
    return body ? { body, id: `source-gap-${index + 1}` } : null;
  });

  return gaps.every(isDefined) ? gaps : null;
}

const replayReferenceFields = {
  inputs: [
    "trinity_bundle_ref",
    "registry_bundle_ref",
    "data_snapshot_ref",
    "state_snapshot_ref",
    "input_bindings_ref",
    "norm_pack_ref",
    "knowledge_bundle_ref",
    "research_intent_ref",
    "environment_manifest_ref",
  ],
  artifacts: ["exec_plan_ref", "lowered_ir_ref", "state_snapshot_ref"],
} as const;

function readDeclaredReplayReferences(
  packet: Record<string, unknown>,
): ReadingViewDefinition[] {
  return Object.entries(replayReferenceFields).flatMap(([section, keys]) => {
    const refs = asRecord(packet[section]);
    const label = section === "inputs" ? "Declared input" : "Declared artifact";
    return keys.flatMap((key) => {
      const ref = refs?.[key];
      return typeof ref === "string" && /^sha256:[0-9a-f]{64}$/.test(ref)
        ? [{ definition: ref, term: `${label} ${key}` }]
        : [];
    });
  });
}

function readMissingReplayFields(value: unknown): string[] | null {
  if (!Array.isArray(value)) {
    return null;
  }
  const fields = value.map(readText);
  return fields.every(isDefined) ? fields : null;
}

function toReadingParagraph(
  id: string,
  content: string,
  author: ReadingViewParagraph["author"] = "human",
): ReadingViewParagraph {
  return {
    author,
    content,
    id,
  };
}

function normalizeParagraphs(
  value: unknown,
  fallbackParagraphs: string[],
  sectionId: string,
): ReadingViewParagraph[] {
  const authoredBlocks = asArray(value)
    .map((item) => asRecord(item))
    .filter((item): item is AuthoredNarrativeBlock =>
      Boolean(item && typeof item.content === "string" && item.content.trim()),
    )
    .map((block) => normalizeAuthoredNarrativeBlock(block));

  if (authoredBlocks.length > 0) {
    return authoredBlocks.map((block, index) => ({
      author: block.author,
      authorAgentVersion: block.authorAgentVersion,
      confidence: block.confidence,
      content: block.content,
      id: `${sectionId}-block-${block.id || index + 1}`,
      reviewedByHuman: block.reviewedByHuman,
      sourceRef: block.sourceRef,
      citationLanguage: block.citationLanguage,
      timestamp: block.timestamp,
    }));
  }

  return fallbackParagraphs.map((paragraph, index) =>
    toReadingParagraph(`${sectionId}-p${index + 1}`, paragraph),
  );
}

export function buildDecisionPacketDocument(
  payload: unknown,
  i18n?: Pick<ReturnType<typeof useOptionalI18n>, "locale" | "t">,
): ReadingViewDocument | null {
  const record = asRecord(payload);
  const packet = parseDecisionCardPayload(payload);
  if (!record || !packet || packet.sourceKind !== "decision_packet") {
    return null;
  }

  const selected = packet.causalReport;
  const basis = selected?.selectedBasis;
  if (packet.candidateCausalOnly && selected && basis) {
    const t = i18n?.t;
    const number = (value: number) =>
      formatNumber(value, { maximumSignificantDigits: 5 }, i18n?.locale);
    const title =
      t?.("pages.runs.causal.candidateReport.title") ??
      "Selected causal report";
    const unavailable = t?.("common.unavailable") ?? "Unavailable";
    const estimate =
      selected.pointEstimate === null
        ? unavailable
        : number(selected.pointEstimate);
    const status = selected.status ? formatEnum(selected.status) : null;
    const measurement = basis.measurement;
    const interval = basis.interval;
    const level =
      interval?.level != null
        ? formatPercent(interval.level, undefined, i18n?.locale)
        : null;
    const intervalTitle = level
      ? (t?.("pages.runs.causal.candidateReport.confidenceInterval", {
          level,
        }) ?? `Reported ${level} confidence interval`)
      : "Reported interval";
    const bounds = interval
      ? `${number(interval.lower)} – ${number(interval.upper)}`
      : unavailable;
    return {
      title,
      sections: [
        {
          id: "candidate_causal_result",
          title,
          sectionType: "evidence",
          paragraphs: [],
          highlights: [
            t?.("pages.runs.causal.candidateReport.candidateOnly") ??
              "Descriptive candidate view. Causal identification remains unestablished.",
            `${t?.("pages.runs.causal.candidateReport.estimate") ?? "Point estimate"} · ${estimate}`,
            status
              ? `${t?.("pages.runs.causal.candidateReport.status") ?? "Report status"} · ${status}`
              : null,
            selected.statusReason,
            `${t?.("pages.runs.causal.candidateReport.method") ?? "Method"} · ${formatEnum(basis.method)}`,
            `${t?.("pages.runs.causal.candidateReport.inferenceMethod") ?? "Inference method"} · ${formatEnum(basis.inferenceMethod)}`,
            `${intervalTitle} · ${bounds}`,
            ...(measurement
              ? [
                  `${t?.("runStress.unit") ?? "Unit"} · ${measurement.unitId}`,
                  `${t?.("pages.runs.causal.candidateReport.reportedScale") ?? "Reported source scale"} · ${measurement.scaleToUnit}`,
                  measurement.populationRef
                    ? `${t?.("pages.runs.causal.candidateReport.measurementPopulation") ?? "Declared measurement population"} · ${measurement.populationRef}`
                    : null,
                  measurement.temporalGranularity
                    ? `${t?.("pages.runs.causal.candidateReport.measurementGranularity") ?? "Declared measurement granularity"} · ${measurement.temporalGranularity}`
                    : null,
                  measurement.timeSupport
                    ? `${t?.("pages.runs.causal.candidateReport.measurementTimeSupport") ?? "Declared measurement time support"} · ${formatEnum(measurement.timeSupport)}`
                    : null,
                  measurement.nullEffect !== null
                    ? `${t?.("pages.runs.causal.candidateReport.nullEffect") ?? "Statistical null effect"} · ${number(measurement.nullEffect)}`
                    : null,
                ]
              : [
                  t?.("pages.runs.causal.candidateReport.unitNotEstablished") ??
                    "Outcome unit not established.",
                ]),
            `${t?.("pages.runs.causal.candidateReport.treated") ?? "Treated units"} · ${number(basis.treated)}`,
            `${t?.("pages.runs.causal.candidateReport.controls") ?? "Control units"} · ${number(basis.controls)}`,
            `${t?.("pages.runs.causal.candidateReport.prePeriods") ?? "Pre-treatment periods"} · ${number(basis.prePeriods)}`,
            `${t?.("pages.runs.causal.candidateReport.postPeriods") ?? "Post-treatment periods"} · ${number(basis.postPeriods)}`,
            t?.("pages.runs.causal.candidateReport.timeNotEstablished") ??
              "Active temporal scope not established.",
            `${t?.("pages.runs.causal.candidateReport.sourceReport") ?? "Source causal report"} · ${basis.report.artifact_id} · ${basis.report.manifest_profile_sha256}`,
            `${t?.("pages.runs.causal.candidateReport.methodResult") ?? "Method result and profile"} · ${basis.methodResult.artifact_id} · ${basis.methodResult.manifest_profile_sha256}`,
            `${t?.("pages.runs.causal.candidateReport.observationalSource") ?? "Observational source and profile"} · ${basis.observation.artifact_id} · ${basis.observation.manifest_profile_sha256}`,
            ...selected.limitations,
            selected.diagnosticsAvailable
              ? null
              : (t?.(
                  "pages.artifacts.decisionCard.causalReportDiagnosticsUnavailable",
                ) ?? "Report diagnostics unavailable"),
          ].filter(isDefined),
        },
      ],
    };
  }

  const outline = parseOutline(record);
  const policyAnswer = asRecord(record.policy_answer);
  const legalVerification = asRecord(record.legal_verification);
  const sourceCoverage = asRecord(record.source_coverage);
  const governance = asRecord(record.governance) ?? asRecord(record.feedback);
  const replay = asRecord(record.replay);
  const analysisLimits = asRecord(record.analysis_limits);
  const distributional = packet.distributional;
  const verifiedFindings = normalizeStrings(record.verified_findings);
  const hypotheses = normalizeStrings(record.hypotheses);
  const missingEvidence = normalizeStrings(policyAnswer?.missing_evidence);
  const notes = normalizeStrings(record.notes);
  const degradedPaths = normalizeDescriptions(record.degraded_paths, 6);
  const sourceReportLoadFailed = asArray(record.degraded_paths).some(
    (entry) => {
      const path = asRecord(entry);
      return (
        path?.component === "scientist.build_decision_packet" &&
        path.operation === "load_source_verification_report" &&
        path.reason === "source_verification_report_load_failed" &&
        path.degraded === true
      );
    },
  );
  const documentSections: ReadingViewSection[] = [];
  const causalReport = packet.causalReport;
  const causalLimits = causalReport
    ? [
        ...causalReport.limitations,
        ...(causalReport.diagnosticsAvailable
          ? []
          : ["Report diagnostics unavailable."]),
        "Causal identification remains unestablished in this summary.",
      ]
    : undefined;

  const executiveSummary =
    asString(policyAnswer?.executive_summary) ?? packet.policySummary;
  const reviewSignals = [
    asBoolean(policyAnswer?.needs_expert_review),
    asBoolean(legalVerification?.needs_expert_review),
  ];
  const reviewRequired = reviewSignals.includes(true);
  const reviewNotEstablished = reviewSignals.every((signal) => signal === null);
  const reviewSignalAvailable = reviewSignals.some((signal) => signal !== null);
  const reviewMessage = reviewRequired
    ? packetMessage(
        i18n,
        "pages.artifacts.monograph.reviewRequired",
        "The packet records a requirement for expert review. Complete that review before relying on this recommendation.",
      )
    : reviewNotEstablished
      ? packetMessage(
          i18n,
          "pages.artifacts.monograph.reviewNotEstablished",
          "This preview does not establish whether expert review is required.",
        )
      : packetMessage(
          i18n,
          "pages.artifacts.monograph.reviewNotRecorded",
          "The available packet fields do not indicate that expert review is required.",
        );

  if (
    executiveSummary ||
    verifiedFindings.length > 0 ||
    missingEvidence.length > 0 ||
    hypotheses.length > 0 ||
    reviewSignalAvailable
  ) {
    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "Recommendation",
        fallbackType: "policy",
        footnotes: missingEvidence.map((body, index) => ({
          body,
          id: `policy-answer-missing-${index + 1}`,
        })),
        highlights: causalLimits,
        highlightsTitle: causalLimits ? "Causal limitations" : undefined,
        id: "policy_answer",
        lede: executiveSummary ?? undefined,
        marginNotes: [
          {
            anchorId: "policy_answer-lede",
            body: [
              `Run ${packet.runId}`,
              packet.generatedAt ? formatDate(packet.generatedAt) : null,
              formatDuration(packet.totalDurationMs),
            ]
              .filter(Boolean)
              .join(" · "),
            id: "policy-answer-packet",
            label: "Packet",
          },
          {
            anchorId: "policy_answer-p1",
            body: `${packet.confidence ?? "Unknown"} owner confidence; blocker and warning counts remain owner-recorded fields.`,
            id: "policy-answer-confidence",
            label: "Confidence",
          },
        ],
        paragraphs: normalizeParagraphs(
          record.narrative_blocks ?? record.blocks,
          [
            `The packet carries owner decision grade ${packet.verdict || "Unknown"} across ${pluralize(packet.interventionCount, "intervention")} and owner confidence ${packet.confidence ?? "Unknown"}.`,
            reviewMessage,
            hypotheses.length > 0
              ? `Open hypotheses remain active: ${joinClauses(hypotheses)}.`
              : "No additional policy hypotheses are attached to the decision packet.",
          ],
          "policy_answer",
        ),
        provenanceItems: buildSectionProvenance("policy", packet),
        pullQuote: verifiedFindings[0] ?? executiveSummary ?? undefined,
      }),
    );
  }

  if (packet.policySummary !== "N/A" || packet.interventionCount > 0) {
    const legalBasisMap = asRecord(record.intervention_legal_basis_map);
    const legalBasisEntries = Object.entries(legalBasisMap ?? {}).flatMap(
      ([key, value]) => {
        const references = normalizeStrings(value, 3);
        return references.length > 0
          ? [{ label: toDisplayLabel(key), references }]
          : [];
      },
    );
    const legalBasisCount = legalBasisEntries.length;
    const legalBasisSummary =
      legalBasisCount > 0
        ? packetMessage(
            i18n,
            "pages.artifacts.monograph.legalBasisMapped",
            "Interventions linked to cited legal-basis entries · " +
              String(legalBasisCount) +
              ".",
            { count: legalBasisCount },
          )
        : packetMessage(
            i18n,
            "pages.artifacts.monograph.legalBasisNoMap",
            "No intervention-to-law references are available in this preview. Whether an intervention is legally authorized remains unestablished.",
          );
    const legalBasisCaveat =
      legalBasisCount > 0
        ? packetMessage(
            i18n,
            "pages.artifacts.monograph.legalBasisMapCaveat",
            "The preview shows at most four entries and up to three references for each. These references help reviewers locate cited law. They do not establish whether a provision applies to this actor, action, or period.",
          )
        : null;

    documentSections.push(
      buildDocumentSection(outline, {
        definitions: [
          {
            definition: String(packet.interventionCount),
            term: "Interventions",
          },
          {
            definition: packet.verdict || "Unknown",
            term: "Verdict",
          },
          {
            definition: packet.confidence ?? "Unknown",
            term: "Confidence",
          },
        ],
        fallbackTitle: "Intervention scope",
        fallbackType: "intervention",
        highlights:
          legalBasisCount > 0
            ? legalBasisEntries
                .slice(0, 4)
                .map(
                  ({ label, references }) =>
                    label + " — " + references.join(", "),
                )
            : undefined,
        highlightsTitle:
          legalBasisCount > 0 ? "Cited legal-basis entries" : undefined,
        id: "policy_summary",
        lede: packet.policySummary,
        paragraphs: normalizeParagraphs(
          undefined,
          [
            'The intervention envelope is currently summarised as "' +
              packet.policySummary +
              '".',
            "This packet models " +
              pluralize(packet.interventionCount, "intervention") +
              " and keeps the recommendation legible enough to scan in a single sitting.",
            legalBasisSummary,
            ...(legalBasisCaveat ? [legalBasisCaveat] : []),
          ],
          "policy_summary",
        ),
        provenanceItems: buildSectionProvenance("intervention", packet),
      }),
    );
  }

  if (
    packet.keyMetrics.length > 0 ||
    (packet.reportedIntervals?.length ?? 0) > 0 ||
    packet.metricComparisons.length > 0 ||
    causalReport ||
    asRecord(record.uncertainty)
  ) {
    const metricWarnings = packet.keyMetrics.flatMap(
      (metric) => metric.assumptionWarnings ?? [],
    );
    const comparisonWarnings = packet.metricComparisons.flatMap(
      (comparison) => comparison.assumptionWarnings,
    );
    const evidenceFootnotes = joinClauses(
      [...metricWarnings, ...comparisonWarnings].slice(0, 3),
    );
    const reportedIntervals = packet.reportedIntervals ?? [];
    const intervalHighlights = reportedIntervals.map(
      ({ metricId, interval }) =>
        `${toDisplayLabel(metricId)} · ${reportedIntervalSentence(interval)}.`,
    );
    const intervalSourceDefinitions = reportedIntervals.flatMap(
      ({ metricId, interval }) => {
        const sourceRef = interval.envelopeRef;
        if (
          !sourceRef ||
          !/^sha256:[0-9a-f]{64}$/u.test(sourceRef.artifactId) ||
          !sourceRef.manifestProfileSha256 ||
          !/^sha256:[0-9a-f]{64}$/u.test(sourceRef.manifestProfileSha256)
        ) {
          return [];
        }
        const label = toDisplayLabel(metricId);
        return [
          {
            term: `${label} source artifact`,
            definition: sourceRef.artifactId,
          },
          {
            term: `${label} source manifest profile`,
            definition: sourceRef.manifestProfileSha256,
          },
        ];
      },
    );
    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "Evidence and uncertainty",
        fallbackType: "evidence",
        definitions:
          intervalSourceDefinitions.length > 0
            ? intervalSourceDefinitions
            : undefined,
        footnotes: evidenceFootnotes
          ? [{ body: evidenceFootnotes, id: "evidence-assumptions" }]
          : undefined,
        highlights:
          causalReport || intervalHighlights.length > 0
            ? [
                ...(causalReport
                  ? [
                      causalReport.pointEstimate === null
                        ? "Point estimate unavailable."
                        : `Reported point estimate ${formatNumber(causalReport.pointEstimate, { maximumSignificantDigits: 5 })}.`,
                      causalReport.status
                        ? `Report status ${formatEnum(causalReport.status)}.`
                        : null,
                      causalReport.statusReason,
                      ...(causalLimits ?? []),
                    ]
                  : []),
                ...intervalHighlights,
              ].filter(isDefined)
            : undefined,
        highlightsTitle: causalReport
          ? intervalHighlights.length > 0
            ? "Causal report and reported intervals"
            : "Causal report"
          : intervalHighlights.length > 0
            ? "Reported intervals"
            : undefined,
        id: "evidence",
        lede: packet.keyMetrics[0]
          ? `${metricSentence(packet.keyMetrics[0])}.`
          : undefined,
        marginNotes: [
          packet.keyMetrics[0]
            ? {
                anchorId: "evidence-lede",
                body: `${intervalSentence(packet.keyMetrics[0]) ?? "Complete reported bounds are unavailable for the lead metric"}.`,
                id: "evidence-interval",
                label: "Interval",
              }
            : null,
          {
            anchorId: "evidence-p2",
            body:
              packet.metricComparisons.length > 0
                ? `${pluralize(packet.metricComparisons.length, "comparison")} in the validation family.`
                : "No metric-validation comparisons are attached to this packet.",
            id: "evidence-validation",
            label: "Validation",
          },
        ].filter(isDefined),
        paragraphs: normalizeParagraphs(
          record.evidence_summary_blocks,
          [
            packet.keyMetrics.length > 1
              ? `${joinClauses(
                  packet.keyMetrics
                    .slice(1, 3)
                    .map((metric) => metricSentence(metric)),
                )}.`
              : packet.keyMetrics.length === 1
                ? "Only one primary metric is currently surfaced above the fold."
                : "No primary metric is currently surfaced above the fold.",
            packet.metricComparisons.length > 0
              ? `The packet carries ${pluralize(packet.metricComparisons.length, "metric comparison")} under ${
                  packet.metricValidationFamilyAdjustment?.method
                    ? `${packet.metricValidationFamilyAdjustment.method.toUpperCase()} family adjustment`
                    : "an explicit validation family"
                }, helping the reader separate directional movement from statistically defensible movement.`
              : "No formal metric-validation family is attached, so the evidence section remains descriptive rather than adjudicative.",
            ...(causalReport
              ? []
              : [
                  "No standalone causal summary is embedded in the current packet preview.",
                ]),
          ],
          "evidence",
        ),
        provenanceItems: buildSectionProvenance("evidence", packet),
        pullQuote: packet.keyMetrics[0]
          ? metricSentence(packet.keyMetrics[0])
          : undefined,
      }),
    );
  }

  if (distributional) {
    const firstBreakdown = distributional.breakdowns[0];
    const exposedRows = firstBreakdown?.rows.slice(0, 4) ?? [];
    const [largestNegativeDelta] = exposedRows
      .filter((row) => row.primaryDelta < 0)
      .sort((left, right) => left.primaryDelta - right.primaryDelta);
    const {
      winnersCount,
      losersCount,
      winnersShare,
      losersShare,
      outcomeBasis,
      modeledRowsDenominator,
    } = distributional;
    const modeledShare = (value: number | null) =>
      value === null ? "unavailable" : formatPercent(value);
    const unavailable = i18n?.t("common.unavailable") ?? "unavailable";
    const populationShare = (value: number | null) =>
      value === null
        ? unavailable
        : formatPercent(value, undefined, i18n?.locale);
    const cohortCount = (value: number | null) =>
      value === null
        ? unavailable
        : formatNumber(value, undefined, i18n?.locale);
    const shares = {
      winners: populationShare(winnersShare),
      losers: populationShare(losersShare),
      denominator: modeledRowsDenominator
        ? cohortCount(modeledRowsDenominator.count)
        : unavailable,
    };
    const counts = {
      winners: cohortCount(winnersCount),
      losers: cohortCount(losersCount),
    };
    const populationSharesKey = modeledRowsDenominator
      ? "pages.artifacts.readingView.populationSharesBasis"
      : "pages.artifacts.readingView.populationSharesBasisUnknown";
    const populationShares =
      i18n?.t(populationSharesKey, shares) ??
      (modeledRowsDenominator
        ? `Shares among ${shares.denominator} selected modeled rows. Winner share ${shares.winners}. Loser share ${shares.losers}. External target-population coverage is not established.`
        : `Modeled population shares; selected-row denominator unavailable. Winner share ${shares.winners}. Loser share ${shares.losers}. External target-population coverage is not established.`);
    const cohortCounts =
      i18n?.t("pages.artifacts.readingView.cohortCounts", counts) ??
      `Modeled cohort counts. Winner count ${counts.winners}. Loser count ${counts.losers}.`;

    documentSections.push(
      buildDocumentSection(outline, {
        definitions: [
          {
            definition:
              distributional.giniBefore !== null
                ? formatNumber(distributional.giniBefore, {
                    maximumFractionDigits: 2,
                  })
                : "-",
            term: "Gini before",
          },
          {
            definition:
              distributional.giniAfter !== null
                ? formatNumber(distributional.giniAfter, {
                    maximumFractionDigits: 2,
                  })
                : "-",
            term: "Gini after",
          },
          {
            definition:
              distributional.giniDelta !== null
                ? formatNumber(distributional.giniDelta, {
                    maximumFractionDigits: 2,
                    signDisplay: "always",
                  })
                : "-",
            term: "Delta",
          },
        ],
        fallbackTitle: "Distributional effects",
        fallbackType: "evidence",
        highlights: exposedRows.map((row) => {
          const rowShare = modeledShare(row.populationShare);
          const rowHasBasis =
            row.memberCount !== undefined && row.denominator !== undefined;
          const shareKey = rowHasBasis
            ? "pages.artifacts.readingView.cohortShareBasis"
            : "pages.artifacts.readingView.cohortShareBasisUnknown";
          const shareCopy =
            i18n?.t(shareKey, {
              cohort: row.cohortLabel,
              members: rowHasBasis
                ? cohortCount(row.memberCount ?? null)
                : unavailable,
              denominator: row.denominator
                ? cohortCount(row.denominator.count)
                : unavailable,
              share: rowShare,
            }) ??
            (rowHasBasis
              ? `${row.cohortLabel}: ${cohortCount(row.memberCount ?? null)}/${cohortCount(row.denominator?.count ?? null)} selected modeled rows (${rowShare}).`
              : `${row.cohortLabel}: modeled share ${rowShare}; selected-row denominator unavailable.`);
          return `${row.cohortLabel} — ${formatNumber(row.primaryDelta, {
            maximumFractionDigits: 2,
            signDisplay: "always",
          })}${firstBreakdown?.primaryMetricUnit ? ` ${firstBreakdown.primaryMetricUnit}` : ""} · ${shareCopy}`;
        }),
        highlightsTitle: firstBreakdown
          ? `${firstBreakdown.dimensionLabel} cohorts`
          : undefined,
        id: "distributional",
        lede: populationShares,
        marginNotes: [
          {
            anchorId: "distributional-lede",
            body:
              distributional.vulnerableLosersCount === null
                ? "Vulnerable loser count unavailable."
                : `Modeled vulnerable loser count ${formatNumber(distributional.vulnerableLosersCount)}.`,
            id: "distributional-vulnerable",
            label: "Vulnerability",
          },
          largestNegativeDelta
            ? {
                anchorId: "distributional-p1",
                body: `${largestNegativeDelta.cohortLabel} has the largest negative delta in the preview at ${formatNumber(
                  largestNegativeDelta.primaryDelta,
                  {
                    maximumFractionDigits: 2,
                    signDisplay: "always",
                  },
                )}.`,
                id: "distributional-hardest-hit",
                label: "Reported delta",
              }
            : null,
        ].filter(isDefined),
        paragraphs: normalizeParagraphs(
          undefined,
          [
            cohortCounts,
            ...(outcomeBasis
              ? [
                  `Modeled cohort partition ${formatEnum(outcomeBasis.dimension)} · ${formatEnum(outcomeBasis.metricId)}.`,
                ]
              : []),
            distributional.giniDelta !== null
              ? `Overall inequality shifts by ${formatNumber(
                  distributional.giniDelta,
                  {
                    maximumFractionDigits: 3,
                    signDisplay: "always",
                  },
                )}, which keeps the packet anchored in distributional rather than average-case reasoning.`
              : "The packet does not currently surface a comparable inequality delta.",
          ],
          "distributional",
        ),
        provenanceItems: buildSectionProvenance("evidence", packet),
      }),
    );
  }

  if (
    governance ||
    legalVerification ||
    sourceCoverage ||
    sourceReportLoadFailed ||
    verifiedFindings.length > 0
  ) {
    const verifiedClaimCount = readNonNegativeCount(
      legalVerification?.verified_claim_count,
    );
    const verificationCycleCount = readNonNegativeCount(
      legalVerification?.verification_cycles_completed,
    );
    let legalVerificationSummary: string;
    if (!legalVerification) {
      legalVerificationSummary = packetMessage(
        i18n,
        "pages.artifacts.monograph.legalVerificationUnavailable",
        "No legal verification report is available in this preview. This view does not establish legal support.",
      );
    } else if (verifiedClaimCount !== null && verificationCycleCount !== null) {
      legalVerificationSummary = packetMessage(
        i18n,
        "pages.artifacts.monograph.legalCountsComplete",
        pluralize(verifiedClaimCount, "verified claim") +
          " recorded in the legal verification report. " +
          pluralize(verificationCycleCount, "review cycle") +
          " completed according to that report.",
        {
          claim_count: verifiedClaimCount,
          cycle_count: verificationCycleCount,
        },
      );
    } else if (verifiedClaimCount !== null) {
      legalVerificationSummary = packetMessage(
        i18n,
        "pages.artifacts.monograph.legalClaimCountOnly",
        pluralize(verifiedClaimCount, "verified claim") +
          " recorded in the legal verification report. The completed review-cycle count is not established.",
        { claim_count: verifiedClaimCount },
      );
    } else if (verificationCycleCount !== null) {
      legalVerificationSummary = packetMessage(
        i18n,
        "pages.artifacts.monograph.legalCycleCountOnly",
        pluralize(verificationCycleCount, "review cycle") +
          " recorded as completed in the legal verification report. The verified-claim count is not established.",
        { cycle_count: verificationCycleCount },
      );
    } else {
      legalVerificationSummary = packetMessage(
        i18n,
        "pages.artifacts.monograph.legalCountsUnestablished",
        "Verified-claim and completed review-cycle counts are not established in the available legal verification report.",
      );
    }
    const legalVerificationScope = legalVerification
      ? packetMessage(
          i18n,
          "pages.artifacts.monograph.legalVerificationScope",
          "Any counts shown here describe the verification report included in this packet. They do not establish that a cited provision authorizes this actor to take the intervention during the relevant period.",
        )
      : null;
    const unresolvedGaps = sourceReportLoadFailed
      ? null
      : readCoverageGaps(sourceCoverage?.unresolved_critical_gaps);
    let coverageSummary = "Source coverage is not established.";
    if (sourceReportLoadFailed) {
      coverageSummary =
        "The source verification report could not be loaded. " +
        coverageSummary;
    } else if (unresolvedGaps !== null) {
      coverageSummary =
        unresolvedGaps.length === 0
          ? "The source verification report lists no unresolved critical gaps."
          : "The source verification report lists " +
            pluralize(unresolvedGaps.length, "unresolved critical gap") +
            ".";
    }

    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "Governance and legal basis",
        fallbackType: "governance",
        footnotes: unresolvedGaps ?? undefined,
        highlights: verifiedFindings,
        highlightsTitle:
          verifiedFindings.length > 0 ? "Verified findings" : undefined,
        id: "governance",
        lede:
          packet.issues.blockerCount === null
            ? "The owner blocker count is unavailable; this preview does not infer governance clearance."
            : "The owner records " +
              pluralize(packet.issues.blockerCount, "blocker") +
              "; this preview does not infer clear-to-act status.",
        paragraphs: normalizeParagraphs(
          undefined,
          [
            legalVerificationSummary,
            ...(legalVerificationScope ? [legalVerificationScope] : []),
            coverageSummary,
            reviewMessage,
          ],
          "governance",
        ),
        provenanceItems: buildSectionProvenance("governance", packet),
      }),
    );
  } else {
    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "Source coverage",
        fallbackType: "evidence",
        id: "source_coverage",
        lede: "Source coverage is not established.",
        paragraphs: [],
      }),
    );
  }

  const readiness = replay?.readiness;
  const replaySummary = [
    readiness === "complete" ||
    readiness === "partial" ||
    readiness === "incomplete"
      ? `The packet declares ${readiness} replay readiness.`
      : "Replay readiness is not established.",
  ];
  if (replay?.fallback_from_decision_packet === true) {
    replaySummary.push("The packet declares a decision-packet fallback.");
  }

  const missingRefs = readMissingReplayFields(replay?.missing_refs);
  const strategy = replay?.strategy_hint;
  const replayParagraphs = [
    missingRefs === null
      ? "Missing replay reference fields are unestablished."
      : missingRefs.length === 0
        ? "The packet lists no missing replay reference fields."
        : `The packet lists ${pluralize(missingRefs.length, "missing replay reference field")}.`,
  ];
  if (strategy === "scientist" || strategy === "foundry") {
    replayParagraphs.push(
      `The packet suggests the ${formatEnum(strategy)} replay path.`,
    );
  }

  const suggestedNextStep = readText(replay?.suggested_next_step);
  const seed = asNumber(replay?.effective_seed);
  documentSections.push(
    buildDocumentSection(outline, {
      definitions: [
        {
          definition: "Availability unestablished",
          term: "Referenced revisions",
        },
        {
          definition: "Execution unestablished",
          term: "Completed re-execution",
        },
        {
          definition: asString(replay?.determinism_tier) ?? "-",
          term: "Determinism tier",
        },
        {
          definition: seed === null ? "-" : String(seed),
          term: "Seed",
        },
        ...readDeclaredReplayReferences(record),
      ],
      fallbackTitle: "Replay and runtime contracts",
      fallbackType: "reproducibility",
      footnotes: missingRefs?.map((body, index) => ({
        body,
        id: `replay-missing-${index + 1}`,
      })),
      id: "replay",
      lede: replaySummary.join(" "),
      marginNotes: suggestedNextStep
        ? [
            {
              anchorId: "replay-lede",
              body: suggestedNextStep,
              id: "replay-next-step",
              label: "Next step",
            },
          ]
        : undefined,
      paragraphs: normalizeParagraphs(undefined, replayParagraphs, "replay"),
      provenanceItems: buildSectionProvenance("reproducibility", packet),
    }),
  );

  if (analysisLimits || degradedPaths.length > 0 || notes.length > 0) {
    const labels = normalizeStrings(analysisLimits?.labels, 6);

    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "Limits and degraded paths",
        fallbackType: "problem",
        footnotes: degradedPaths,
        highlights: notes,
        highlightsTitle: notes.length > 0 ? "Packet notes" : undefined,
        id: "analysis_limits",
        lede:
          labels.length > 0
            ? `Current analysis limits include ${joinClauses(labels.map((label) => formatEnum(label)))}.`
            : "The packet does not enumerate named analysis-limit labels in the current preview.",
        marginNotes: [
          {
            anchorId: "analysis_limits-lede",
            body:
              degradedPaths.length > 0
                ? `${pluralize(degradedPaths.length, "degraded path")} are still recorded.`
                : "No degraded paths are listed in the current preview.",
            id: "analysis-limits-degraded",
            label: "Degraded",
          },
        ],
        paragraphs: normalizeParagraphs(
          undefined,
          [
            asBoolean(analysisLimits?.decision_packet_degraded) === true
              ? "The packet explicitly marks itself as degraded, so all downstream reading should be framed as conditional rather than final."
              : "No global degraded flag is attached to the packet-level analysis limits.",
            degradedPaths.length > 0
              ? "Degraded paths remain concentrated in supporting sections rather than in the UI shell, which is exactly why they should stay visible in the prose surface."
              : "The packet preview exposes no degraded-path envelopes, although reviewers should still scan the supporting artifacts when decisions are consequential.",
            notes.length > 0
              ? "Editorial notes remain attached to the packet and should be preserved in any exported or printed rendering."
              : "No free-form packet notes are attached to the current preview.",
          ],
          "analysis_limits",
        ),
        provenanceItems: buildSectionProvenance("problem", packet),
      }),
    );
  }

  const hteProjection = parseDecisionPacketHTEProjection(record);
  if (hteProjection.status !== "absent") {
    documentSections.push(
      buildDocumentSection(outline, {
        fallbackTitle: "HTE outcome",
        fallbackType: "evidence",
        hteProjection,
        id: "hte_outcome",
        paragraphs: [],
      }),
    );
  }

  if (documentSections.length === 0) {
    return null;
  }

  const outlineOrder = Array.from(outline.keys());
  const orderedSections =
    outlineOrder.length > 0
      ? [...documentSections].sort((left, right) => {
          const leftIndex = outlineOrder.indexOf(left.id);
          const rightIndex = outlineOrder.indexOf(right.id);
          if (leftIndex === -1 && rightIndex === -1) {
            return 0;
          }
          if (leftIndex === -1) {
            return 1;
          }
          if (rightIndex === -1) {
            return -1;
          }
          return leftIndex - rightIndex;
        })
      : documentSections;

  return {
    deck: "Decision packet · reading view",
    sections: orderedSections,
    subtitle: [
      `Run ${packet.runId}`,
      packet.generatedAt ? formatDate(packet.generatedAt) : null,
      `${packet.confidence ?? "Unknown"} confidence`,
    ]
      .filter(Boolean)
      .join(" · "),
    summary: executiveSummary ?? packet.policySummary,
    title:
      executiveSummary && executiveSummary !== packet.policySummary
        ? executiveSummary
        : `Decision packet for ${packet.runId}`,
  };
}

function SectionBody({
  inlineMarginNotes,
  section,
}: {
  inlineMarginNotes: boolean;
  section: ReadingViewSection;
}) {
  const { t } = useOptionalI18n();
  const footnotes = section.footnotes ?? [];
  let footnoteCursor = 0;
  const ledeAuthor = section.paragraphs[0]?.author ?? "human";

  return (
    <div className="reading-section-body">
      {section.lede ? (
        <AuthoredText
          as="p"
          author={ledeAuthor}
          className="text-[1.18rem] leading-[1.75] text-[color:color-mix(in_srgb,var(--ink)_92%,transparent)]"
        >
          <span data-margin-anchor={`${section.id}-lede`} />
          {section.lede}{" "}
          {footnotes[footnoteCursor] ? (
            <FootnoteReference
              noteId={footnotes[footnoteCursor++].id}
              label={String(footnoteCursor)}
            />
          ) : null}
        </AuthoredText>
      ) : null}

      {section.hteProjection?.status === "valid" ? (
        <HTEOutcomeView outcome={section.hteProjection.outcome} />
      ) : section.hteProjection?.status === "invalid" ? (
        <InvalidHTEOutcomeView />
      ) : null}

      {section.pullQuote ? <PullQuote>{section.pullQuote}</PullQuote> : null}

      {section.definitions?.length ? (
        <DefinitionList items={section.definitions} />
      ) : null}

      {section.highlights?.length ? (
        <div>
          {section.highlightsTitle ? (
            <p
              className="text-muted mb-3 text-[0.72rem] font-semibold tracking-[0.18em] uppercase"
              data-authored-exempt="true"
              data-authored-exempt-reason="Reading-view highlight title is structural chrome, not authored prose."
            >
              {section.highlightsTitle}
            </p>
          ) : null}
          <ul className="reading-inline-list">
            {section.highlights.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {section.paragraphs.map((paragraph, index) => (
        <AuthoredText
          key={paragraph.id}
          as="p"
          author={paragraph.author}
          authorAgentVersion={paragraph.authorAgentVersion}
          confidence={paragraph.confidence}
          reviewedByHuman={paragraph.reviewedByHuman}
          sourceRef={paragraph.sourceRef}
          timestamp={paragraph.timestamp}
        >
          <span data-margin-anchor={`${section.id}-p${index + 1}`} />
          {paragraph.citationLanguage ? (
            <span lang={paragraph.citationLanguage}>{paragraph.content}</span>
          ) : (
            paragraph.content
          )}{" "}
          {footnotes[footnoteCursor] ? (
            <FootnoteReference
              noteId={footnotes[footnoteCursor++].id}
              label={String(footnoteCursor)}
            />
          ) : null}
        </AuthoredText>
      ))}

      {section.provenanceItems?.length ? (
        <ProvenanceStrip
          className="mt-4"
          density="compact"
          items={section.provenanceItems}
          title={t("pages.artifacts.readingView.provenanceTitle")}
        />
      ) : null}

      {inlineMarginNotes && section.marginNotes?.length ? (
        <MarginNotes inline notes={section.marginNotes} />
      ) : null}

      {section.footnotes?.length ? (
        <FootnoteList notes={section.footnotes} />
      ) : null}
    </div>
  );
}

export function MonographLayout({ document, className }: MonographLayoutProps) {
  const { t } = useOptionalI18n();
  const articleRef = useRef<HTMLElement | null>(null);
  const { activeSectionId, progress } = useReadingProgress(articleRef);
  const { positions, isInline } = useMarginNoteAnchors(articleRef);
  const marginNotes = useMemo(
    () => document.sections.flatMap((section) => section.marginNotes ?? []),
    [document.sections],
  );

  return (
    <div className={cn("monograph-layout", className)}>
      <aside className="monograph-sidebar">
        <div className="monograph-sidebar-card">
          <span className="monograph-medallion">
            <JanusGlyph decorative size={32} variant="mark" />
          </span>
          {document.deck ? (
            <p
              className="text-muted text-[0.72rem] font-semibold tracking-[0.2em] uppercase"
              data-authored-exempt="true"
              data-authored-exempt-reason="Reading-view deck label is structural chrome, not authored prose."
            >
              {document.deck}
            </p>
          ) : null}
          <div>
            <h1 className="text-[1.45rem] leading-tight font-semibold tracking-tight">
              {document.title}
            </h1>
            {document.subtitle ? (
              <p
                className="text-muted mt-2 text-sm leading-relaxed"
                data-authored-exempt="true"
                data-authored-exempt-reason="Reading-view subtitle is structural chrome, not authored prose."
              >
                {document.subtitle}
              </p>
            ) : null}
          </div>
          <div className="monograph-progress" aria-hidden="true">
            <span style={{ transform: `scaleX(${progress})` }} />
          </div>
        </div>
        <TableOfContentsGlyphed
          activeSectionId={activeSectionId}
          sections={document.sections}
        />
      </aside>

      <main className="monograph-main">
        <div className="monograph-prose-frame">
          <article
            ref={articleRef}
            className="prose"
            aria-label={document.title}
          >
            <header className="mb-12">
              {document.summary ? (
                <AuthoredText
                  as="p"
                  author="human"
                  className="text-xl leading-[1.7] text-[color:color-mix(in_srgb,var(--ink)_94%,transparent)]"
                >
                  {document.summary}
                </AuthoredText>
              ) : null}
            </header>

            <div className="space-y-14">
              {document.sections.map((section) => (
                <section
                  key={section.id}
                  id={section.id}
                  className="monograph-section scroll-mt-24"
                  data-reading-section-id={section.id}
                >
                  <header className="reading-section-header">
                    <p
                      className="text-muted flex items-center gap-2 text-[0.72rem] font-semibold tracking-[0.18em] uppercase"
                      data-authored-exempt="true"
                      data-authored-exempt-reason="Reading-view section label is structural chrome, not authored prose."
                    >
                      <JanusGlyph decorative size={16} variant="line" />
                      {sectionLabelForType(section.sectionType)}
                    </p>
                    <h2>{section.title}</h2>
                  </header>
                  <SectionBody inlineMarginNotes={isInline} section={section} />
                </section>
              ))}
            </div>
          </article>

          {!isInline ? (
            <MarginNotes notes={marginNotes} positions={positions} />
          ) : null}
        </div>
      </main>
    </div>
  );
}
