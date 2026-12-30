import crypto from "node:crypto";
import { IntlMessageFormat } from "intl-messageformat";

import { formatIcuMessage, isPluralMessage } from "./messages/icu-messages";
import governanceCopy from "./messages/governance-copy.json";
import en from "./locales/en.json";
import ru from "./locales/ru.json";
import uk from "./locales/uk.json";
import { PRIMARY_LOCALE } from "./locale";

type Catalog = Record<string, unknown>;

function comparePaths(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0;
}

function collectPaths(value: unknown, prefix = ""): string[] {
  if (typeof value !== "object" || value == null || Array.isArray(value)) {
    return prefix ? [prefix] : [];
  }

  return Object.entries(value as Catalog).flatMap(([key, nested]) =>
    collectPaths(nested, prefix ? `${prefix}.${key}` : key),
  );
}

const COUNT_MESSAGE_ALLOWLIST = new Map<string, string>([
  [
    "causal.canvas.svgAccessibleName",
    "The node total follows a fixed graph label in both languages.",
  ],
  [
    "pages.dashboard.toolbar.addWidget",
    "Parenthesized badge counter; the imperative label does not agree with the count.",
  ],
  [
    "pages.dashboard.toolbar.views",
    "Parenthesized badge counter; `Views` is a fixed toolbar label.",
  ],
  [
    "pages.composer.planSummary",
    "Numeric NL-iteration cap value; it is not a noun-bearing quantity phrase.",
  ],
  [
    "pages.cycleBoard.confidenceLedger.positiveEmpty.status",
    "The count modifies the invariant issued-status predicate; no counted noun changes form in either active locale.",
  ],
  [
    "pages.runs.activeRunAnnouncement",
    "Count is the total denominator in “row … of”; it has no agreeing noun.",
  ],
  ["pages.runs.pageCount", "Machine-readable `name=value` pagination metric."],
  [
    "pages.evidence.sourceSearch.countObserved",
    "Displays two observed numbers beside the fixed returned and limit labels.",
  ],
  [
    "pages.runs.pageCountWithTotal",
    "Machine-readable pagination metric paired with a total.",
  ],
  [
    "pages.runs.missingRefs",
    "Postfixed diagnostic tally; fixed technical label rather than a quantified phrase.",
  ],
  [
    "pages.runs.blockers",
    "Postfixed diagnostic tally; fixed technical label rather than a quantified phrase.",
  ],
  [
    "pages.platform.registeredConnectors",
    "Predicative status “registered”; no noun form is selected by count.",
  ],
  [
    "panels.reviewCollaboration.reviewers",
    "Declared, unenforced: the only tracked caller currently selects this key when `participants.length > 1`; singular uses `panels.reviewCollaboration.solo`, but no witness binds that caller guard.",
  ],
  [
    "panels.dataIntelligence.catalogMatches",
    "Colon-delimited result metric; the count is not adjacent to the fixed label.",
  ],
  [
    "panels.dataIntelligence.discoverCandidates",
    "Parenthesized action badge; the action label does not agree with count.",
  ],
  ["panels.agentPipeline.diagnostics", "Colon-delimited diagnostic metric."],
  [
    "panels.agentPipeline.iteration",
    "Iteration identifier, not a noun quantity.",
  ],
  [
    "panels.agentPipeline.overBudget",
    "Numeric budget delta with an invariant predicate, not a counted noun.",
  ],
  ["panels.errors.total", "Aggregate total metric with no agreeing noun."],
  [
    "panels.nodeDebug.timelineEvents",
    "Parenthesized badge counter; the timeline label is fixed.",
  ],
  [
    "shared.ui.quantity.miniGraph.hidden",
    "Generic `{kind}` supplies the noun; this template cannot choose its inflection.",
  ],
  [
    "collaboration.toolbar.onlineCount",
    "Online-status predicate, not a noun quantity.",
  ],
  [
    "controlJob.humanReviewUnresolved",
    "Postfixed summary tally for a fixed diagnostic-status label.",
  ],
  [
    "pages.artifacts.monograph.legalBasisMapped",
    "Appends a numeral to a fixed legal-basis metric label; it does not select noun agreement.",
  ],
  [
    "panels.governance.blockerStatus.blocked",
    "Adds a numeral to a fixed blocked-report label; it does not select noun agreement.",
  ],
  [
    "panels.governance.blockerStatus.blockedFromPacket",
    "Adds a numeral to a fixed blocked-packet label; it does not select noun agreement.",
  ],
]);

const ADDITIVE_NUMERIC_VARIABLE_REASONS = [
  ["edges", "Number of edges in the rendered graph."],
  ["above", "Number of finite estimates above the supplied reference."],
  ["scale", "Source-declared numeric scale factor."],
  [
    "atOrBelow",
    "Number of finite estimates at or below the supplied reference.",
  ],
  [
    "claim_count",
    "Number of claims recorded as verified by the legal review report.",
  ],
  [
    "cycle_count",
    "Number of review cycles recorded as completed by the legal review report.",
  ],
  ["scored", "Number of backlog rows with an established ranking score."],
  ["tiedGroupCount", "Number of distinct ranking scores shared by rows."],
  ["unavailable", "Number of backlog rows without an established score."],
  ["year", "Validated nominal year for the displayed distribution."],
  ["members", "Validated modeled-agent-row membership cardinality."],
  ["edition", "Immutable, ordinal policy revision number."],
  ["limit", "Configured upper bound for returned source-search records."],
  ["number", "Ordinal source-search query variant shown beside its label."],
] as const;
const ADDITIVE_NUMERIC_VARIABLE_NAMES = new Set<string>(
  ADDITIVE_NUMERIC_VARIABLE_REASONS.map(([variable]) => variable),
);

const NUMERIC_VARIABLE_REASONS = new Map<string, string>([
  [
    "admitted",
    "Admitted-response cardinality from the quarantine owner projection.",
  ],
  ["accepted", "Accepted-item numerator in an accepted/total ratio."],
  ["afterJobs", "Observed effective worker count after execution."],
  ["accuracy", "Measured correctness proportion."],
  ["act", "Ordinal Act number."],
  ["actual", "Measured value, including elapsed seconds."],
  ["after", "Numeric endpoint of a before/after range."],
  ["alpha", "Statistical alpha scalar."],
  ["artifacts", "Artifact cardinality in count-bearing summary uses."],
  ["attempt", "Ordinal attempt number."],
  ["available", "Available-profile cardinality."],
  ["before", "Numeric endpoint of a before/after range."],
  ["bindings", "Binding cardinality."],
  ["bins", "Quantile-dot bin cardinality."],
  ["blocked", "Blocked-item tally."],
  ["blockers", "Blocker tally."],
  ["beforeJobs", "Observed effective worker count before execution."],
  ["budget", "Quantitative budget denominator."],
  ["candidates", "Candidate cardinality."],
  ["completed", "Progress numerator."],
  ["cycle", "Ordinal candidate-cycle index."],
  ["cycleIndex", "Ordinal cycle index from the persisted candidate history."],
  [
    "completeness",
    "Preview completeness proportion formatted as a percentage.",
  ],
  [
    "confidenceCount",
    "Cardinality of backlog rows whose binding confidence is zero.",
  ],
  ["confidence", "Confidence percentage or out-of-100 quantity."],
  ["cost", "Price per million."],
  ["demandOne", "Cardinality of backlog rows with route demand 1.0."],
  ["demandTwo", "Cardinality of backlog rows with route demand 2.0."],
  ["denominator", "Observed sample-count denominator."],
  ["depth", "Graph or workflow depth."],
  ["docs", "Document cardinality."],
  ["duration", "Time quantity, sometimes preformatted."],
  ["durationMs", "Duration in milliseconds."],
  ["end", "Numeric end of the displayed simulation horizon."],
  ["entryJobs", "Observed effective worker count at joblib entry."],
  ["eValue", "E-value scalar."],
  ["events", "Event cardinality."],
  ["exitJobs", "Observed effective worker count at joblib exit."],
  [
    "fallbacks",
    "Fallback-plan cardinality derived from the caller array length.",
  ],
  ["fps", "Frames-per-second quantity."],
  [
    "generation",
    "Ordinal action generation from the persisted acquisition-history row; the component verifies it is an integer.",
  ],
  ["index", "Ordinal section, note, or timeline position."],
  ["info", "Informational-issue tally."],
  ["interval", "Preformatted numeric confidence-interval range."],
  ["lag", "Time-lag quantity."],
  ["latency", "Latency in milliseconds."],
  ["level", "Confidence percentage."],
  ["losers", "Population-share quantity."],
  ["lower", "Numeric interval lower bound."],
  ["maxNodes", "Numeric node-rendering threshold."],
  ["minimum", "Minimum contrast ratio."],
  ["numerator", "Observed sample-count numerator."],
  ["needs", "Need cardinality."],
  ["nodes", "Graph-node cardinality."],
  ["observed", "Observed budget quantity."],
  ["orders", "Comma-separated checked interaction-order indices."],
  ["p10", "Tenth-percentile value."],
  ["p90", "Ninetieth-percentile value."],
  ["parameters", "Parameter cardinality."],
  ["percent", "Explicit percentage."],
  ["plans", "Plan cardinality."],
  ["policies", "Policy-recommendation cardinality."],
  ["position", "Row ordinal."],
  ["positivePct", "Explicit positive percentage."],
  ["promotions", "Promotion cardinality."],
  ["priority", "Numeric intervention priority from the typed Trinity domain."],
  ["quality", "Quality-floor scalar."],
  ["quantities", "Estimated-quantity cardinality."],
  ["raw", "Raw-response cardinality from the quarantine owner projection."],
  ["rate", "Success-rate quantity."],
  ["revision", "Ordinal revision number supplied by the owning record."],
  ["ratio", "Numeric ratio."],
  ["required", "Required dwell seconds."],
  ["rows", "Row cardinality."],
  ["scoreCount", "Cardinality of backlog rows whose ranking score is zero."],
  ["score", "Numeric score or floor."],
  ["seconds", "Explicit seconds."],
  ["selected", "Selected-profile cardinality."],
  ["share", "Cohort or population share."],
  ["shown", "Number of rows currently shown before a list is truncated."],
  ["strength", "Explicit percentage strength."],
  ["start", "Numeric start of the displayed simulation horizon."],
  ["step", "Numeric simulation step or step index."],
  ["success", "Successful-outcome cardinality."],
  ["target", "Section count at one use; identifier or value elsewhere."],
  ["threshold", "E-value or fairness threshold scalar."],
  ["total", "Count or ratio denominator."],
  ["upper", "Numeric interval upper bound."],
  ["value", "Count-bearing in selected Phase 32/34 uses; generic elsewhere."],
  ["warned", "Warning tally."],
  ["warnings", "Warning tally."],
  ["winners", "Population-share quantity."],
  ...ADDITIVE_NUMERIC_VARIABLE_REASONS,
]);

const NUMERIC_VARIABLE_KEY_SET_SHA256 =
  "bd18b2930697c52a7cdf12cd769a632809a7f2ca15467278e88c8465fd733b5c";

const NON_NUMERIC_VARIABLE_REASONS = new Map<string, string>(
  `actor
affected
alias
artifactId
artifactKind
ast
authority
baseRunId
basis
candidate
code
connector
coverage
createdAt
dataset
date
diff
direction
disposition
effort
engine
filename
focus
from
group
hash
hints
how
kind
known
label
lane
likelihood
method
methodology
metric
mode
name
namespace
needId
next
outcome
outputDir
parity
passId
path
planId
policy
promotionId
query
reaction
reason
reasons
ref
refs
relation
requirements
requestId
residual
route
runId
scenarioId
significance
skeleton
source
sourceKind
state
status
targetRunId
time
timestamp
title
to
txAt
type
unlock
updatedAt
valid
validAt
verdict
version
view
what
why`
    .split("\n")
    .map((variable) => [
      variable,
      "Institutionally supplied owner declaration: nonquantitative for this gate; caller type is not inferred.",
    ]),
);

NON_NUMERIC_VARIABLE_REASONS.set(
  "actionJobId",
  "RunModelInputUse action_job_id is a validated opaque job identifier, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "jobState",
  "RunModelInputUse job_state is one of the typed lifecycle labels, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "sourceJobId",
  "RunModelInputUse source_job_id is a validated opaque job identifier, not a quantity.",
);

NON_NUMERIC_VARIABLE_REASONS.set(
  "candidate",
  "OverviewTab renders old_candidate_id and new_candidate_id only after both pass string checks; these are opaque candidate IDs, not counts.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "outcome",
  "OverviewTab renders terminal_outcome only after it matches the typed reentry_completed or quarantined_no_growth branch; this is categorical status text.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "route",
  "OverviewTab renders route_id only after typeof row.route_id === string; this is an opaque route identifier, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "purpose",
  "OverviewTab renders authority_purpose only after the strict Native history schema accepts candidate_observation_only; this is a typed authority-purpose label, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "currentness",
  "OverviewTab renders currentness_status only after the strict Native history schema accepts not_established; this is a typed status, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "publication",
  "OverviewTab stringifies publication_authority only after the strict Native history schema accepts false; this is a typed authority-boundary value, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "cohort",
  "Distributional reading views pass a validated cohort label, not a quantity.",
);
NON_NUMERIC_VARIABLE_REASONS.set(
  "role",
  "Distributional histogram labels use the validated baseline/counterfactual role enum.",
);

for (const [variable, reason] of [
  ["action", "A typed planner-action label, not a quantity."],
  [
    "attribute",
    "ContrastEnforcer renders the inspected exemption attribute name as descriptive text, not as a quantity.",
  ],
  ["afterDigest", "SHA-256 identity of estimator parameters after execution."],
  ["afterEstimator", "Estimator class identity after execution."],
  ["atomIds", "Comma-separated intervention atom identifiers."],
  ["atoms", "Comma-separated intervention atom identifiers."],
  [
    "beforeDigest",
    "SHA-256 identity of estimator parameters before execution.",
  ],
  ["beforeEstimator", "Estimator class identity before execution."],
  ["candidateRef", "Opaque candidate artifact reference."],
  ["certified", "Boolean N9 certification state rendered as text."],
  ["classification", "Typed interaction-classification label."],
  ["composition", "Typed policy-composition status."],
  ["current", "Provenance status of the current candidate basis."],
  [
    "dimension",
    "DistributionalPanel and DecisionCardView format the modeled cohort partition dimension as a display label.",
  ],
  ["entryBackend", "Joblib backend identity observed at entry."],
  ["entryDigest", "SHA-256 identity of joblib configuration at entry."],
  ["entryVersion", "Joblib implementation version observed at entry."],
  ["exitBackend", "Joblib backend identity observed at exit."],
  ["exitDigest", "SHA-256 identity of joblib configuration at exit."],
  ["exitVersion", "Joblib implementation version observed at exit."],
  ["field", "Candidate-model coefficient field name."],
  ["front", "Typed candidate-front assignment."],
  ["generationStatus", "Terminal status of the persisted generation run."],
  ["grade", "Typed candidate decision-grade label."],
  ["grounding", "Typed grounding status from the candidate projection."],
  [
    "groundingCurrentValid",
    "Boolean current-grounding check rendered as text.",
  ],
  ["intent", "Opaque predictive-calibration intent identifier."],
  ["issues", "Comma-separated contract issue codes."],
  ["job", "Opaque job identifier in the retained evaluation reference."],
  ["nextAction", "Typed value-of-information action label."],
  ["nodeRef", "Opaque node artifact reference."],
  ["parseWarning", "Parser warning text for a stored legacy HTE result."],
  ["problem", "Opaque problem reference bound to the candidate attempt."],
  ["provenance", "Typed provenance classification or state."],
  ["refinement", "Typed candidate-refinement decision."],
  ["relationship", "Typed relationship between candidate compositions."],
  ["result", "Typed candidate-basis comparison outcome."],
  ["run", "Opaque run identifier in the retained evaluation reference."],
  ["sampling", "Typed sampling-policy label."],
  ["scope", "Typed simulation-scope label."],
  ["search", "Typed search-iteration status."],
  ["simulation", "Typed simulation status."],
  ["slot", "Candidate outcome-world slot identifier."],
  ["stage", "Typed candidate-evaluation stage."],
  ["terminal", "Typed terminal action or outcome label."],
  ["unit", "Declared outcome unit label."],
  ["years", "OverviewTab formats the holdout years as a single year or range."],
] as const) {
  NON_NUMERIC_VARIABLE_REASONS.set(variable, reason);
}

NON_NUMERIC_VARIABLE_REASONS.set(
  "id",
  "Opaque graph node identifier used for selection.",
);

NON_NUMERIC_VARIABLE_REASONS.set(
  "endpoint",
  "Provider destination displayed to the reviewer before sending the request.",
);

const NON_NUMERIC_VARIABLE_KEY_SET_SHA256 =
  "d2dd694a72a00a58b03e5bc576e9f86fa9814ee13fd17efee986301efca347ce";
const INTERPOLATION_VARIABLE_KEY_SET_SHA256 =
  "d0467a16ab4bad801c46289bfc1e043d54793e549e82cf02398361b6fa6dd5a3";
const ACTIVE_LOCALE_KEY_SET_SHA256 =
  "8aff2ffc484308c2790e81e293f06b06d34f02703b5e35aaf83749ddc242b4f1";
const BASE_ACTIVE_LOCALE_LEAF_COUNT = 3376;
const E02_CLOSEOUT_LOCALE_KEYS = new Set([
  "commandPalette.draftsUnavailable",
  "commandPalette.noSavedDrafts",
  "commandPalette.savedDrafts",
  "common.admissionRecovery.openRun",
  "pages.runs.predictiveCalibration.intentAccepted",
  "shared.ui.apiErrorAlert.access.next",
  "shared.ui.apiErrorAlert.access.summary",
  "shared.ui.apiErrorAlert.conflict.next",
  "shared.ui.apiErrorAlert.conflict.summary",
  "shared.ui.apiErrorAlert.missing.next",
  "shared.ui.apiErrorAlert.missing.summary",
  "shared.ui.apiErrorAlert.mutationUncertain",
  "shared.ui.apiErrorAlert.mutationOutcomeTitle",
  "shared.ui.apiErrorAlert.offline.next",
  "shared.ui.apiErrorAlert.offline.summary",
  "shared.ui.apiErrorAlert.server.next",
  "shared.ui.apiErrorAlert.server.summary",
  "shared.ui.apiErrorAlert.technicalDetails",
  "shared.ui.apiErrorAlert.unknown.next",
  "shared.ui.apiErrorAlert.unknown.summary",
  "shared.ui.apiErrorAlert.validation.next",
  "shared.ui.apiErrorAlert.validation.summary",
  "panels.reviewCollaboration.confirmedParticipants",
  "panels.reviewCollaboration.connectionError",
  "panels.reviewCollaboration.disconnected",
  "panels.reviewCollaboration.participantsUnavailable",
  "panels.reviewCollaboration.waiting",
  "pages.artifacts.bureaucratic.asOfNotEstablished",
  "pages.artifacts.bureaucratic.confidenceInterval",
  "pages.artifacts.bureaucratic.noTemporalScopeSelected",
  "pages.artifacts.bureaucratic.selectedTemporalScope",
  "pages.artifacts.bureaucratic.documentStatus.archived",
  "pages.artifacts.bureaucratic.documentStatus.draft",
  "pages.artifacts.bureaucratic.documentStatus.signed_external",
  "pages.artifacts.bureaucratic.docxUnavailable",
  "pages.artifacts.bureaucratic.draftNotice",
  "pages.artifacts.bureaucratic.epistemicOrigins.evidence_filled",
  "pages.artifacts.bureaucratic.epistemicOrigins.imported",
  "pages.artifacts.bureaucratic.epistemicOrigins.model_generated",
  "pages.artifacts.bureaucratic.epistemicOrigins.operator_filled",
  "pages.artifacts.bureaucratic.epochAsOf",
  "pages.artifacts.bureaucratic.epochStatus.contested",
  "pages.artifacts.bureaucratic.epochStatus.current",
  "pages.artifacts.bureaucratic.epochStatus.not_established",
  "pages.artifacts.bureaucratic.epochStatus.revalidation_required",
  "pages.artifacts.bureaucratic.epochStatus.stale",
  "pages.artifacts.bureaucratic.epochUnestablished",
  "pages.artifacts.bureaucratic.epochValidity",
  "pages.artifacts.bureaucratic.genreNames.analitichna_zapyska",
  "pages.artifacts.bureaucratic.genreNames.expert_vysnovok",
  "pages.artifacts.bureaucratic.genreNames.postanova_kmu",
  "pages.artifacts.bureaucratic.genreNames.zakonoproekt",
  "pages.artifacts.bureaucratic.htmlDownload",
  "pages.artifacts.bureaucratic.htmlValidationStatus",
  "pages.artifacts.bureaucratic.print",
  "pages.artifacts.bureaucratic.provenance",
  "pages.artifacts.bureaucratic.revalidationRequired",
  "pages.artifacts.bureaucratic.sourceLinkUnavailable",
  "pages.artifacts.bureaucratic.sources",
  "pages.artifacts.bureaucratic.validityUnestablished",
  "pages.composer.invalidFields",
  "pages.runs.causal.candidateReport.candidateOnly",
  "pages.runs.causal.candidateReport.confidenceInterval",
  "pages.runs.causal.candidateReport.controls",
  "pages.runs.causal.candidateReport.estimate",
  "pages.runs.causal.candidateReport.inferenceMethod",
  "pages.runs.causal.candidateReport.limitations",
  "pages.runs.causal.candidateReport.measurementPopulation",
  "pages.runs.causal.candidateReport.method",
  "pages.runs.causal.candidateReport.methodResult",
  "pages.runs.causal.candidateReport.nullEffect",
  "pages.runs.causal.candidateReport.observationalSource",
  "pages.runs.causal.candidateReport.postPeriods",
  "pages.runs.causal.candidateReport.prePeriods",
  "pages.runs.causal.candidateReport.reportedScale",
  "pages.runs.causal.candidateReport.selectedPacket",
  "pages.runs.causal.candidateReport.sourceReport",
  "pages.runs.causal.candidateReport.sourceDeclaredUnit",
  "pages.runs.causal.candidateReport.representation",
  "pages.runs.causal.candidateReport.semanticDefinition",
  "pages.runs.causal.candidateReport.sourceCurrentnessNotEstablished",
  "pages.runs.causal.candidateReport.status",
  "pages.runs.causal.candidateReport.statusReason",
  "pages.runs.causal.candidateReport.timeNotEstablished",
  "pages.runs.causal.candidateReport.title",
  "pages.runs.causal.candidateReport.treated",
  "pages.runs.causal.candidateReport.unitNotEstablished",
  "pages.artifacts.decisionCard.causalReportDiagnosticsUnavailable",
  "pages.artifacts.decisionCard.causalReportEstimate",
  "pages.artifacts.decisionCard.causalReportEstimateUnavailable",
  "pages.artifacts.decisionCard.causalReportIdentificationUnestablished",
  "pages.artifacts.decisionCard.causalReportStatus",
  "pages.artifacts.decisionCard.causalReportTitle",
  "pages.artifacts.decisionCard.reportedIntervals",
  "pages.artifacts.simulation.distributionalPanel.outcomeBasis",
  "pages.evidence.estimatedDatasets",
  "pages.evidence.knownDatasets",
  "pages.evidence.loadedConnectors",
  "pages.runs.candidateSimulation.modelInputContinuationN6Deferred",
  "pages.runs.predictiveCalibration.holdoutYears",
  "pages.runs.predictiveCalibration.outcomeRelationRef",
  "pages.runs.predictiveCalibration.outcomeRelationUnavailable",
  "pages.runs.predictiveCalibration.selectedOutcomeLevel",
  "pages.runs.predictiveCalibration.seriesCoverage",
  "pages.runs.predictiveCalibration.seriesRate",
  "shared.charts.uncertaintyBand.levelUnknown",
  "shared.charts.uncertaintyBand.reportedBounds",
  "shared.charts.uncertaintyBand.semantics.confidence_interval",
  "shared.charts.uncertaintyBand.semantics.credible_interval",
  "shared.charts.uncertaintyBand.semantics.deterministic_bounds",
  "shared.charts.uncertaintyBand.semantics.heuristic_range",
  "shared.charts.uncertaintyBand.semantics.unknown",
  "shell.header.workspaceAccessCheckRejected",
  "shell.header.workspaceAccessChecking",
  "shell.header.workspaceAccessUnverified",
  "shell.header.workspaceSessionRequired",
  "shell.header.help",
  "shell.header.roleNotReported",
  "shell.header.roleUnverified",
  "shell.header.searchWork",
  "shell.header.verifiedRoles",
  "shell.liveUpdates.connected",
  "shell.liveUpdates.degradedPolling",
  "shell.liveUpdates.statusChanged",
  "shell.liveUpdates.unknownStatus",
  "shell.liveUpdates.waitingForDecision",
  "surfaceRegistry.panels.sensitivityAvailability.description",
  "surfaceRegistry.panels.sensitivityAvailability.label",
  "surfaceRegistry.panels.stressTestAvailability.description",
  "surfaceRegistry.panels.stressTestAvailability.label",
  "causal.pathAnalysis.directedEdge",
  "causal.pathAnalysis.structuralOnly",
  "causal.pathAnalysis.twoEdgeDirectedChain",
  "pages.lex.hybridSearchMode",
  "pages.lex.searchExecutionFailed",
  "pages.lex.searchExecutionRelationUnavailable",
  "pages.lex.stageLabels.embed",
  "pages.lex.stageLabels.graph",
  "pages.lex.stageLabels.parse",
  "pages.lex.stageLabels.spo",
  "pages.lex.stageLabels.structure",
  "capabilityDiscovery.coveragePartial",
  "capabilityDiscovery.coverageUnknown",
  "panels.dataIntelligence.previewActualSource",
  "panels.dataIntelligence.previewAttemptedSource",
  "panels.dataIntelligence.previewEmpty",
  "panels.dataIntelligence.previewInsufficientCoverage",
  "panels.dataIntelligence.previewReturnedError",
  "panels.governance.legalExecution",
  "panels.dataIntelligence.resolvedMetricCandidates",
  "panels.dataIntelligence.useMetricCandidate",
  "panels.governance.legalFindingVerification",
  "panels.governance.legalReportReference",
  "panels.governance.verificationNotEstablished",
  "shared.a11y.contrastEnforcer.coverage",
  "shared.a11y.contrastEnforcer.truncation",
  "labels.runStatuses.ok",
  "labels.runStatuses.partial",
  "common.admissionRecovery.continuation.requestPause",
  "common.admissionRecovery.continuation.pauseRequested",
  "common.admissionRecovery.continuation.pausedAfterN5",
  "common.admissionRecovery.continuation.selectedCheckpoint",
  "common.admissionRecovery.continuation.resumeSameRun",
  "common.admissionRecovery.continuation.checkpointUnavailable",
  "pages.runs.causal.candidateReport.measurementGranularity",
  "pages.runs.causal.candidateReport.measurementTimeSupport",
  "pages.composer.dataSource.retainedScopeTitle",
  "pages.composer.dataSource.retainedScopeUse",
  "pages.composer.dataSource.retainedScopeHistorical",
  "pages.composer.dataSource.retainedScopeGroup",
  "pages.composer.dataSource.retainedScopePeriod",
  "pages.composer.dataSource.retainedScopeUnit",
  "pages.artifacts.profileComparison.blocked",
  "pages.artifacts.profileComparison.complete",
  "pages.artifacts.profileComparison.contested",
  "pages.artifacts.profileComparison.partial",
  "pages.artifacts.profileComparison.retry",
  "pages.artifacts.profileComparison.scope",
  "pages.artifacts.profileComparison.unavailable",
  "pages.composer.compareRecipients",
  "pages.composer.comparisonInvalid",
  "pages.composer.comparisonNeedsConfirmation",
  "pages.composer.comparisonNotice",
  "panels.governance.normativeApplicability",
  "panels.governance.normativeAsOf",
  "panels.governance.normativeAuthorityBoundary",
  "panels.governance.normativeCandidates",
  "panels.governance.normativeIssues",
  "panels.governance.normativeJurisdiction",
  "panels.governance.normativeLoading",
  "panels.governance.normativeMissing",
  "panels.governance.normativeStatus.contested",
  "panels.governance.normativeStatus.limited",
  "panels.governance.normativeStatus.missing",
  "panels.governance.normativeStatus.not_established",
  "panels.governance.normativeStatus.reviewed",
  "panels.governance.normativeUnavailable",
]);
const E02_CLOSEOUT_RU_LEAF_VALUE_SHA256 =
  "9c0980ef43b33d6267ae9c2d1987fca7db83289cdf0437bfa865f79a15f054f4";
// E02 closeout and its follow-up repairs add copy to the two active catalogs.
const CONDITIONAL_MODEL_COPY_RU = new Map<string, string>([
  [
    "pages.artifacts.decisionCard.conditionalModelDeclaredOnly",
    "только для заявленных моделей",
  ],
  [
    "pages.artifacts.decisionCard.conditionalModelNotGateEligible",
    "не служит основанием для допуска",
  ],
  [
    "pages.artifacts.decisionCard.conditionalModelRange",
    "Условный диапазон разности средних между моделями: {lower} до {upper}",
  ],
  [
    "pages.artifacts.decisionCard.conditionalModelSameSelectedObservations",
    "по одним и тем же выбранным наблюдениям",
  ],
]);

// These additions were introduced together with bounded run detail and
// generation-bound evidence surfaces. Keep the original base and V32 cohorts
// pinned; the two path lists below record where the later leaves belong.
const RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS = [
  "pages.artifacts.bureaucratic.jurisdiction",
  "pages.artifacts.bureaucratic.jurisdictionPlaceholder",
  "pages.artifacts.bureaucratic.jurisdictionRequired",
  "pages.artifacts.bureaucratic.jurisdictionSupport",
  "pages.artifacts.bureaucratic.jurisdictions.ua",
  "pages.runs.artifactPreviewTruncated",
  "pages.runs.cursorExpiredBody",
  "pages.runs.cursorInvalidBody",
  "pages.runs.pageContinuationAvailable",
  "pages.runs.pageContinuationMissing",
  "pages.runs.pageScope",
  "pages.runs.restartFromFirstPage",
  "phase35.explanations.next",
  "phase35.explanations.previous",
  "phase35.explanations.range",
] as const;

const V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS = [
  "clerk.contextCandidate.completionObservation",
  "clerk.contextCandidate.completionRelation.above",
  "clerk.contextCandidate.completionRelation.at",
  "clerk.contextCandidate.completionRelation.below",
  "clerk.contextCandidate.completionRelation.unknown",
  "clerk.contextCandidate.emptyResponse",
  "clerk.contextCandidate.finishReason",
  "clerk.contextCandidate.finishReasons.length",
  "clerk.contextCandidate.finishReasons.missing",
  "clerk.contextCandidate.finishReasons.other",
  "clerk.contextCandidate.finishReasons.stop",
  "clerk.contextCandidate.no",
  "clerk.contextCandidate.reportedUsageVsLimit",
  "clerk.contextCandidate.requestedCompletionLimit",
  "clerk.contextCandidate.yes",
] as const;
const RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS_SET = new Set<string>(
  RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS,
);
const V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS_SET = new Set<string>(
  V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS,
);

const ADDITIVE_ACTIVE_LOCALE_KEYS = new Set([
  ...CONDITIONAL_MODEL_COPY_RU.keys(),
  ...RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS_SET,
  "pages.login.sessionRecoveryBody",
  "pages.login.sessionRecoveryTitle",
  // Explicit report-time labels and the split reported/local dispute counts.
  "pages.evidence.sourceSearch.attemptObservedAt",
  "pages.evidence.sourceSearch.reportObservedAt",
  "pages.evidence.sourceSearch.sourceDate",
  "pages.artifacts.bureaucratic.templateReviewCurrentness",
  "pages.artifacts.viewers.reportedLegalStatus",
  "phase32.disputes.reportedCount",
  "phase32.disputes.openedAt",
  "phase32.disputes.reportedAt",
  // Read-only human-decision position inventory and explicit non-consent states.
  "pages.runs.report.humanDecision.positions.currentAdvice",
  "pages.runs.report.humanDecision.positions.currentObjections",
  "pages.runs.report.humanDecision.positions.currentRecusals",
  "pages.runs.report.humanDecision.positions.currentSupport",
  "pages.runs.report.humanDecision.positions.denominatorNote",
  "pages.runs.report.humanDecision.positions.eyebrow",
  "pages.runs.report.humanDecision.positions.expiredObjections",
  "pages.runs.report.humanDecision.positions.inventoryComplete",
  "pages.runs.report.humanDecision.positions.inventoryNotEstablished",
  "pages.runs.report.humanDecision.positions.loading",
  "pages.runs.report.humanDecision.positions.noAuthority",
  "pages.runs.report.humanDecision.positions.noPositions",
  "pages.runs.report.humanDecision.positions.noSupport",
  "pages.runs.report.humanDecision.positions.option",
  "pages.runs.report.humanDecision.positions.revalidationObjections",
  "pages.runs.report.humanDecision.positions.scopeMissing",
  "pages.runs.report.humanDecision.positions.scopeNote",
  "pages.runs.report.humanDecision.positions.title",
  "pages.runs.report.humanDecision.positions.unavailable",
  // Monitoring consent, review reasons and observations in the run inspector.
  "pages.runs.feedback.actions.authorize_reissue",
  "pages.runs.feedback.actions.evaluate_feedback",
  "pages.runs.feedback.actions.review_reissue_plan",
  "pages.runs.feedback.actions.review_source_basis",
  "pages.runs.feedback.asOf",
  "pages.runs.feedback.basis",
  "pages.runs.feedback.basisUnknown",
  "pages.runs.feedback.checked",
  "pages.runs.feedback.consent",
  "pages.runs.feedback.invalidReport",
  "pages.runs.feedback.limits",
  "pages.runs.feedback.next",
  "pages.runs.feedback.nextReview",
  "pages.runs.feedback.noReviewScheduled",
  "pages.runs.feedback.subscription",
  "pages.runs.feedback.subscriptionStates.not_established",
  "pages.runs.feedback.noAction",
  "pages.runs.feedback.noCheck",
  "pages.runs.feedback.read",
  "pages.runs.feedback.reasons.completed_hte_dependency_basis_not_established",
  "pages.runs.feedback.reasons.completed_hte_selection_status_not_established",
  "pages.runs.feedback.reasons.epoch_validity_batch_pending",
  "pages.runs.feedback.reasons.institutional_event_intake_coverage_limited",
  "pages.runs.feedback.reasons.institutional_harm_withdrawal_requires_owner_review",
  "pages.runs.feedback.reasons.legacy_packet_missing_validity_envelope",
  "pages.runs.feedback.reasons.other",
  "pages.runs.feedback.reasons.superseded_by",
  "pages.runs.feedback.reasons.unverified_institutional_harm_signal_warning_only",
  "pages.runs.feedback.reasons.verified_institutional_harm_signal_requires_owner_review",
  "pages.runs.feedback.result",
  "pages.runs.feedback.results.current",
  "pages.runs.feedback.results.degraded",
  "pages.runs.feedback.results.reissued",
  "pages.runs.feedback.results.review_required",
  "pages.runs.feedback.results.revoked",
  "pages.runs.feedback.results.stale",
  "pages.runs.feedback.results.superseded",
  "pages.runs.feedback.results.unknown",
  "pages.runs.feedback.results.withdrawn",
  "pages.runs.feedback.states.approved_pending_cost",
  "pages.runs.feedback.states.expired",
  "pages.runs.feedback.states.none",
  "pages.runs.feedback.states.recheck",
  "pages.runs.feedback.states.revoked",
  "pages.runs.feedback.states.scheduled",
  "pages.runs.feedback.states.unknown",
  "pages.runs.feedback.title",
  "pages.runs.feedback.unavailable",
  "shell.header.myAccess.trigger",
  "shell.header.myAccess.title",
  "shell.header.myAccess.intro",
  "shell.header.myAccess.boundary",
  "shell.header.myAccess.user",
  "shell.header.myAccess.tenant",
  "shell.header.myAccess.cell",
  "shell.header.myAccess.notEstablished",
  "shell.header.myAccess.membership",
  "shell.header.myAccess.membershipRevision",
  "shell.header.myAccess.sourceRevision",
  "shell.header.myAccess.membershipSource",
  "shell.header.myAccess.localDirectory",
  "shell.header.myAccess.groups",
  "shell.header.myAccess.noGroups",
  "shell.header.myAccess.unavailable",
  "shell.header.myAccess.appointments",
  "shell.header.myAccess.noAppointments",
  "shell.header.myAccess.appointment",
  "shell.header.myAccess.reason",
  "shell.header.myAccess.validFrom",
  "shell.header.myAccess.validUntil",
  "shell.header.myAccess.recordedAt",
  "shell.header.myAccess.actions",
  "shell.header.myAccess.effect",
  "shell.header.myAccess.resourceKind",
  "shell.header.myAccess.resourceId",
  "shell.header.myAccess.appointmentStatus.verified",
  "shell.header.myAccess.appointmentStatus.review_required",
  "shell.header.myAccess.appointmentStatus.revoked",
  "shell.header.myAccess.actionStatus.available",
  "shell.header.myAccess.actionStatus.denied",
  "shell.header.myAccess.actionStatus.review_required",
  "shell.header.myAccess.actionStatus.contested",
  "shell.header.myAccess.actionStatus.revoked",
  "shell.header.myAccess.actionStatus.not_established",
  "shell.header.myAccess.effectValue.allow",
  "shell.header.myAccess.effectValue.deny",
  "shell.header.myAccess.reasonText.verified",
  "shell.header.myAccess.reasonText.expired",
  "shell.header.myAccess.reasonText.notCurrent",
  "shell.header.myAccess.reasonText.revoked",
  "shell.header.myAccess.reasonText.exactScope",
  "shell.header.myAccess.reasonText.legacy",
  "shell.header.myAccess.reasonText.review",
  "shell.header.myAccess.reasonText.conflict",
  "shell.header.myAccess.reasonText.denied",
  "shell.header.myAccess.reasonText.exactResource",
  "shell.header.myAccess.reasonText.notEstablished",
  "shell.header.myAccess.reasonText.unknown",
  "shell.header.myAccess.issuer",
  "shell.header.myAccess.verifier",
  ...E02_CLOSEOUT_LOCALE_KEYS,
  "pages.artifacts.bureaucratic.cancelDraftEdits",
  "pages.artifacts.bureaucratic.documentLanguage",
  "pages.artifacts.bureaucratic.documentLanguageOptions.en",
  "pages.artifacts.bureaucratic.documentLanguageOptions.uk",
  "pages.artifacts.bureaucratic.draftAccessRevoked",
  "pages.artifacts.bureaucratic.draftConflict",
  "pages.artifacts.bureaucratic.draftDecisionNotCurrent",
  "pages.artifacts.bureaucratic.draftExportAuthorityBlocked",
  "pages.artifacts.bureaucratic.draftFieldUnavailable",
  "pages.artifacts.bureaucratic.draftForbidden",
  "pages.artifacts.bureaucratic.draftInvalid",
  "pages.artifacts.bureaucratic.draftLanguageReentry",
  "pages.artifacts.bureaucratic.draftNetworkError",
  "pages.artifacts.bureaucratic.draftNotFound",
  "pages.artifacts.bureaucratic.draftReopenError",
  "pages.artifacts.bureaucratic.draftSaveError",
  "pages.artifacts.bureaucratic.draftSaved",
  "pages.artifacts.bureaucratic.draftSourceStale",
  "pages.artifacts.bureaucratic.draftVersion",
  "pages.artifacts.bureaucratic.editableText",
  "pages.artifacts.bureaucratic.editableTitle",
  "pages.artifacts.bureaucratic.editorTitle",
  "pages.artifacts.bureaucratic.exportUnsavedDraft",
  "pages.artifacts.bureaucratic.noEditableFields",
  "pages.artifacts.bureaucratic.savingDraft",
  "pages.artifacts.bureaucratic.saveDraft",
  "pages.artifacts.bureaucratic.unsavedDraft",
  "epochChrome.perturbation.semantic_basis_change",
  "clerk.historyRetainedNotice",
  "panels.agentPipeline.observedActivitySpan",
  "panels.agentPipeline.observedStepDuration",
  "panels.agentPipeline.providerLatency",
  "pages.composer.artifactIdInvalid",
  "pages.composer.draftSaving",
  "pages.composer.draftSaved",
  "pages.composer.draftSaveFailed",
  "pages.composer.draftConflictTitle",
  "pages.composer.draftConflictBody",
  "pages.composer.draftConflictLocal",
  "pages.composer.draftConflictStored",
  "pages.composer.draftConflictEmpty",
  "pages.composer.draftConflictApply",
  "pages.composer.draftConflictSaveFailed",
  "pages.composer.draftRemovedTitle",
  "pages.composer.draftRemovedBody",
  "pages.composer.draftRestoreLocal",
  "pages.composer.draftDiscardLocal",
  "phase32.freshness.runCandidatesAndPlans",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.appointment_denominator_state",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.appointment_sufficiency_state",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.authority_posture",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.population_count",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.population_state",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.promotion_blockers",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.register_blockers",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.source.validation.status",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.verified_appointment_refs",
  "pages.cycleBoard.confidenceLedger.readerDetails.fields.would_populate_when",
  "pages.cycleBoard.confidenceLedger.readerDetails.states.institutional_authority_unappointed",
  "pages.cycleBoard.confidenceLedger.readerDetails.states.not_established",
  "pages.cycleBoard.confidenceLedger.readerDetails.states.passed",
  "pages.cycleBoard.confidenceLedger.readerDetails.states.recomputed_empty",
  "pages.cycleBoard.confidenceLedger.readerDetails.states.valid_zero",
  "pages.cycleBoard.health.campaign",
  "pages.cycleBoard.health.causal.not_established",
  "pages.cycleBoard.health.ceiling.not_established",
  "pages.cycleBoard.health.diagnosis",
  "pages.cycleBoard.health.loadError",
  "pages.cycleBoard.health.loadErrorBody",
  "pages.cycleBoard.health.loading",
  "pages.cycleBoard.health.metricNames.adapter-semantic-loss",
  "pages.cycleBoard.health.metricNames.demand-pull-vs-abstention",
  "pages.cycleBoard.health.metricNames.envelope-expansion-rate",
  "pages.cycleBoard.health.metricNames.governance-throughput",
  "pages.cycleBoard.health.metricNames.search-recall@known-seeds+index-staleness",
  "pages.cycleBoard.health.notEstablished",
  "pages.cycleBoard.health.reasons.campaign_measurement_not_established",
  "pages.cycleBoard.health.reasons.g1_probe_invalid",
  "pages.cycleBoard.health.reasons.g1_probe_miss",
  "pages.cycleBoard.health.reasons.g1_probe_miss_and_stale",
  "pages.cycleBoard.health.reasons.g1_probe_scope_only",
  "pages.cycleBoard.health.reasons.local_owner_history_unavailable",
  "pages.cycleBoard.health.reasons.grounding_effort_thread_cpu_nanoseconds",
  "pages.cycleBoard.health.reasons.g1_probe_stale",
  "pages.cycleBoard.health.reported",
  "pages.cycleBoard.health.scope",
  "pages.cycleBoard.health.localScope",
  "pages.cycleBoard.health.ownerReadings.routed",
  "pages.cycleBoard.health.ownerReadings.grounded_result",
  "pages.cycleBoard.health.ownerReadings.grounded_abstention",
  "pages.cycleBoard.health.ownerReadings.unchanged_blocker",
  "pages.cycleBoard.health.ownerReadings.out_of_envelope_abstention",
  "pages.cycleBoard.health.signal",
  "pages.cycleBoard.health.sources",
  "pages.cycleBoard.health.title",
  "pages.cycleBoard.health.uncertainty",
  "pages.cycleBoard.health.uncertaintyMessages.bounded_seed_probe_not_campaign",
  "pages.cycleBoard.health.uncertaintyMessages.frozen_local_rehearsal",
  "pages.cycleBoard.health.uncertaintyMessages.bounded_grounding_run",
  "pages.cycleBoard.health.value",
  "pages.cycleBoard.health.window",
  "pages.artifacts.readingView.cohortCounts",
  "pages.artifacts.readingView.populationShares",
  "pages.artifacts.distributionalHistogram.binRange",
  "pages.artifacts.distributionalHistogram.chartLabel",
  "pages.artifacts.distributionalHistogram.descriptiveOnly",
  "pages.artifacts.distributionalHistogram.invalidSource",
  "pages.artifacts.distributionalHistogram.measuredStatus",
  "pages.artifacts.distributionalHistogram.nominalYear",
  "pages.artifacts.distributionalHistogram.notMeasured",
  "pages.artifacts.distributionalHistogram.pairedNotice",
  "pages.artifacts.distributionalHistogram.priceBase",
  "pages.artifacts.distributionalHistogram.probability",
  "pages.artifacts.distributionalHistogram.reason",
  "pages.artifacts.distributionalHistogram.reasonCodes.distribution_attempt_not_selected",
  "pages.artifacts.distributionalHistogram.reasonCodes.distribution_bins_invalid",
  "pages.artifacts.distributionalHistogram.reasonCodes.execution_source_not_admitted",
  "pages.artifacts.distributionalHistogram.reasonCodes.leaf_not_selected_run_output",
  "pages.artifacts.distributionalHistogram.reasonCodes.measurement_basis_absent",
  "pages.artifacts.distributionalHistogram.reasonCodes.measurement_basis_invalid",
  "pages.artifacts.distributionalHistogram.reasonCodes.none",
  "pages.artifacts.distributionalHistogram.reasonCodes.outcome_unit_not_established",
  "pages.artifacts.distributionalHistogram.reasonCodes.selected_run_identity_mismatch",
  "pages.artifacts.distributionalHistogram.reasonCodes.selected_run_unavailable",
  "pages.artifacts.distributionalHistogram.reasonCodes.simulation_attempt_not_selected",
  "pages.artifacts.distributionalHistogram.reasonCodes.simulation_invocation_not_selected",
  "pages.artifacts.distributionalHistogram.reasonCodes.source_edges_invalid",
  "pages.artifacts.distributionalHistogram.reasonCodes.source_size_limit",
  "pages.artifacts.distributionalHistogram.reasonCodes.source_snapshot_mismatch",
  "pages.artifacts.distributionalHistogram.role",
  "pages.artifacts.distributionalHistogram.roles.baseline",
  "pages.artifacts.distributionalHistogram.roles.counterfactual",
  "pages.artifacts.distributionalHistogram.sampleSize",
  "pages.artifacts.distributionalHistogram.slot",
  "pages.artifacts.distributionalHistogram.source",
  "pages.artifacts.distributionalHistogram.title",
  "pages.artifacts.distributionalHistogram.unit",
  "pages.artifacts.distributionalHistogram.weightingMode",
  "pages.artifacts.distributionalHistogram.weightingNotice",
  "pages.artifacts.distributionalHistogram.xAxis",
  "pages.artifacts.distributionalHistogram.yAxis",
  "pages.artifacts.readingView.cohortShareBasis",
  "pages.artifacts.readingView.cohortShareBasisUnknown",
  "pages.artifacts.readingView.populationSharesBasis",
  "pages.artifacts.readingView.populationSharesBasisUnknown",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasis",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown",
  "pages.artifacts.simulation.metricsPanel.axis.ordinalStep",
  "pages.artifacts.simulation.metricsPanel.axis.sourceTime",
  "pages.dashboard.artifactBearingRuns",
  "pages.dashboard.avgDurationSampleHint",
  "pages.dashboard.graphDatabaseNotConfirmed",
  "pages.dashboard.graphDatabaseReadable",
  "pages.dashboard.graphReadinessUnknown",
  "pages.dashboard.runsInSample",
  "pages.dashboard.sampleScopeComplete",
  "pages.dashboard.sampleScopePartial",
  "pages.dashboard.sampleScopeUnknown",
  "pages.runs.policyDiff.correspondingQuantileDifferences",
  "pages.runs.policyDiff.pairedDifferenceDistributionUnavailable",
  "pages.runs.report.humanDecision.gate.actionsUnavailable",
  "pages.runs.report.humanDecision.gate.evidenceLoadFailed",
  "pages.cycleBoard.acquisition.backlog.scoreCoverage",
  "pages.cycleBoard.acquisition.backlog.legacySourceNotice",
  "pages.cycleBoard.acquisition.backlog.legacyScoreUnestablished",
  "pages.cycleBoard.acquisition.backlog.emptyQueue",
  "pages.cycleBoard.acquisition.backlog.tiedScoreGroups",
  "pages.cycleBoard.acquisition.backlog.scoreNotEstablished",
  "pages.cycleBoard.acquisition.backlog.scoreStatus.established",
  "pages.cycleBoard.acquisition.backlog.scoreStatus.not_established",
  "pages.cycleBoard.acquisition.backlog.bindingConfidence",
  "pages.cycleBoard.acquisition.backlog.bindingCount",
  "pages.cycleBoard.acquisition.backlog.noBinding",
  "runSensitivity.candidateOnly",
  "runSensitivity.eValue",
  "runSensitivity.method",
  "runSensitivity.result",
  "runSensitivity.riskRatio",
  "runSensitivity.source",
  "runSensitivity.title",
  "runStress.authorityValues",
  "runStress.direction",
  "runStress.evaluatedCount",
  "runStress.iterationLimit",
  "runStress.lowerBound",
  "runStress.metric",
  "runStress.parameter",
  "runStress.parameterRanges",
  "runStress.passFraction",
  "runStress.passedCount",
  "runStress.report",
  "runStress.results",
  "runStress.ruleSpecification",
  "runStress.scenario",
  "runStress.seed",
  "runStress.source",
  "runStress.status",
  "runStress.stopOnFirstVulnerability",
  "runStress.strategy",
  "runStress.tailPercentile",
  "runStress.threshold",
  "runStress.title",
  "runStress.unit",
  "runStress.upperBound",
  "runStress.warning",
  "shared.charts.accessibility.rowLabel",
  "shared.charts.common.barChartTitle",
  "shared.charts.common.barDescription",
  "shared.charts.forestPlot.caption",
  "shared.charts.forestPlot.columns.estimate",
  "shared.charts.forestPlot.columns.intervalLower",
  "shared.charts.forestPlot.columns.intervalUpper",
  "shared.charts.forestPlot.columns.reportedLevel",
  "shared.charts.forestPlot.columns.weight",
  "shared.charts.forestPlot.descriptionWithReference",
  "shared.charts.forestPlot.descriptionWithoutReference",
  "shared.charts.uncertaintyBand.scalarDescription",
  "shared.ui.authorshipTimeline.heading",
  "shared.ui.authorshipTimeline.hide",
  "shared.ui.authorshipTimeline.show",
  "shared.ui.authorshipTimeline.title",
  "shared.ui.quantity.aria.availableProvenanceStatus",
  "shared.ui.quantity.aria.estimateDisputed",
  "shared.ui.quantity.aria.reportedProvenanceStatus",
  "shared.ui.reasoningChain.collapseAll",
  "shared.ui.reasoningChain.expandAll",
  "features.dashboard.widgets.moveEarlier",
  "features.dashboard.widgets.moveLater",
  "features.dashboard.widgets.movedEarlier",
  "features.dashboard.widgets.movedLater",
  "shell.header.noRunsRequireReviewInSample",
  "shell.header.reviewSampleUnknown",
  "shell.header.runsInReviewSample",
  "panels.workflow.dependencyTableLabel",
  "panels.workflow.diagramLabel",
  "policyRevision.basisEffectiveOn",
  "policyRevision.basisExactComparison",
  "policyRevision.basisHorizonOn",
  "policyRevision.basisKnownOn",
  "policyRevision.basisMeasure",
  "policyRevision.basisObservedThrough",
  "policyRevision.basisPreviousDays",
  "policyRevision.basisProjected",
  "policyRevision.basisRule",
  "policyRevision.basisSources.current_rule",
  "policyRevision.basisSources.delivery_journal",
  "policyRevision.basisSources.described_process",
  "policyRevision.basisSources.enactment_catalog",
  "policyRevision.basisSources.measurement_definition",
  "policyRevision.basisSources.source_population",
  "policyRevision.basisUnavailable",
  "policyRevision.basisVersion",
  "pages.runs.report.paper.capacity.limitCodes.snapshot_derivation_not_established",
  "pages.runs.modelInputUse.referencesWithheld",
  "pages.runs.modelInputUse.loadingPage",
  "pages.runs.modelInputUse.pageUnavailable",
  "pages.runs.modelInputUse.restartPage",
  "pages.runs.modelInputUse.nextPage",
  "pages.runs.modelInputUse.pageScanned",
  "pages.runs.modelInputUse.pageLimit",
  "pages.runs.modelInputUse.pageDisplayed",
  "pages.runs.modelInputUse.pageTotal",
  "pages.runs.modelInputUse.observationsTitle",
  "pages.runs.modelInputUse.observationsScope",
  "pages.runs.modelInputUse.observationsSourceJob",
  "pages.runs.modelInputUse.observationsLimited",
  "pages.runs.modelInputUse.noObservations",
  "pages.runs.modelInputUse.noObservationsLimited",
  "pages.runs.modelInputUse.observationSource",
  "pages.runs.modelInputUse.observationOriginLabel",
  "pages.runs.modelInputUse.executionJobLabel",
  "pages.runs.modelInputUse.actualRunLabel",
  "pages.runs.modelInputUse.replayStatusLabel",
  "pages.runs.modelInputUse.currentnessLabel",
  "pages.runs.modelInputUse.observationCandidateOnly",
  "pages.runs.modelInputUse.observationAuthority",
  "pages.runs.modelInputUse.observationLimitations",
  "pages.runs.modelInputUse.observationClosureResiduals",
  "pages.runs.policyDiff.comparatorPageScope",
  "pages.runs.policyDiff.loadingComparators",
  "pages.runs.policyDiff.comparatorPageUnavailable",
  "pages.runs.policyDiff.restartComparators",
  "pages.runs.policyDiff.nextComparatorPage",
  "pages.runs.policyDiff.noComparators",
]);
// PolicyOS local-plan surfaces are additive to the last fully checked catalog.
const V32_ACTIVE_LOCALE_ROOTS = [
  "clerk.contextCandidate",
  "pages.artifacts.bureaucratic.csvDownload",
  "pages.artifacts.bureaucratic.docxDownload",
  "pages.artifacts.bureaucratic.docxError",
  "pages.artifacts.bureaucratic.docxPreparing",
  "pages.artifacts.bureaucratic.exportError",
  "pages.artifacts.bureaucratic.manifestProfile",
  "pages.artifacts.temporaryDownload",
  "pages.artifacts.temporaryDownloadRefused",
  "pages.artifacts.temporaryGrant",
  "pages.artifacts.temporaryPurpose",
  "pages.artifacts.temporarySelectionRequired",
  "pages.cycleBoard.acquisition.route.currentRouteChecking",
  "pages.cycleBoard.acquisition.route.currentRouteUnavailable",
  "pages.cycleBoard.acquisition.route.measurement",
  "pages.evidence.sourceSearch",
  "pages.runs.designWorkspace",
  "pages.runs.openDecisionSuccessor",
  "pages.runs.tabs.causal",
  "phase32.disputes.localSaveFailed",
  "phase32.disputes.localSaved",
  "phase32.disputes.statusOpen",
  "phase32.disputes.statusResolved",
  "phase32.disputes.statusUnderReview",
  "phase32.disputes.targetDecision",
  "phase35.viewer.governed.downloadDocument",
  "phase35.viewer.governed.downloadUnavailable",
  "phase35.viewer.governed.localDataOnly",
  "phase35.viewer.governed.machineVerification",
  "phase35.viewer.governed.signatureReview",
  "policyRevision",
] as const;
// These keys were already in the catalogs but outside the original frozen base.
// Keep their established feature surfaces as an explicit intervening cohort.
const INTERVENING_BASE_ACTIVE_LOCALE_KEYS = new Set([
  "common.decisionGradeSource",
  "common.unknownDecisionGrade",
  "pages.artifacts.decisionGradeExport.actionPermission",
  "pages.artifacts.decisionGradeExport.actionPermissionUnestablished",
  "pages.artifacts.decisionGradeExport.audience",
  "pages.artifacts.decisionGradeExport.authorityScope",
  "pages.artifacts.decisionGradeExport.freshness",
  "pages.artifacts.decisionGradeExport.internalStatus",
  "pages.artifacts.decisionGradeExport.internalUseNotice",
  "pages.artifacts.decisionGradeExport.nextStep",
  "pages.artifacts.decisionGradeExport.noActionPermission",
  "pages.artifacts.decisionGradeExport.noWarningsRecorded",
  "pages.artifacts.decisionGradeExport.statusSource",
  "pages.artifacts.decisionGradeExport.suitability",
  "pages.artifacts.decisionGradeExport.title",
  "pages.artifacts.decisionGradeExport.unknown",
  "pages.artifacts.decisionGradeExport.version",
  "pages.artifacts.decisionGradeExport.versionSource",
  "pages.artifacts.decisionGradeExport.warnings",
  "pages.artifacts.translationCheck.affectedFields",
  "pages.artifacts.translationCheck.audience",
  "pages.artifacts.translationCheck.authorityPurpose",
  "pages.artifacts.translationCheck.basisDisclaimer",
  "pages.artifacts.translationCheck.benefiting",
  "pages.artifacts.translationCheck.blocked",
  "pages.artifacts.translationCheck.candidateHash",
  "pages.artifacts.translationCheck.candidateId",
  "pages.artifacts.translationCheck.candidateOnly",
  "pages.artifacts.translationCheck.candidateText",
  "pages.artifacts.translationCheck.claimBasis",
  "pages.artifacts.translationCheck.code",
  "pages.artifacts.translationCheck.conflictReason",
  "pages.artifacts.translationCheck.constraints",
  "pages.artifacts.translationCheck.direction",
  "pages.artifacts.translationCheck.fallbackVariants",
  "pages.artifacts.translationCheck.feasibleFrontier",
  "pages.artifacts.translationCheck.fields.audience",
  "pages.artifacts.translationCheck.fields.executive_summary",
  "pages.artifacts.translationCheck.fields.hard_constraint_notes",
  "pages.artifacts.translationCheck.fields.readiness_level",
  "pages.artifacts.translationCheck.fields.recommended_actions",
  "pages.artifacts.translationCheck.fields.risks",
  "pages.artifacts.translationCheck.fields.subgroup_harms",
  "pages.artifacts.translationCheck.fields.surfaced_assumptions",
  "pages.artifacts.translationCheck.fields.title",
  "pages.artifacts.translationCheck.fields.tradeoffs",
  "pages.artifacts.translationCheck.fields.uncertainty_highlights",
  "pages.artifacts.translationCheck.findingMetadata",
  "pages.artifacts.translationCheck.findings",
  "pages.artifacts.translationCheck.frontier",
  "pages.artifacts.translationCheck.group",
  "pages.artifacts.translationCheck.harmed",
  "pages.artifacts.translationCheck.invalidSummary",
  "pages.artifacts.translationCheck.item",
  "pages.artifacts.translationCheck.kind",
  "pages.artifacts.translationCheck.limitation",
  "pages.artifacts.translationCheck.metadata",
  "pages.artifacts.translationCheck.modality",
  "pages.artifacts.translationCheck.noBasis",
  "pages.artifacts.translationCheck.noFindings",
  "pages.artifacts.translationCheck.noSections",
  "pages.artifacts.translationCheck.noSourceRefs",
  "pages.artifacts.translationCheck.noneReported",
  "pages.artifacts.translationCheck.notReported",
  "pages.artifacts.translationCheck.observedValue",
  "pages.artifacts.translationCheck.promotionEffect",
  "pages.artifacts.translationCheck.publicationStatus",
  "pages.artifacts.translationCheck.referenceId",
  "pages.artifacts.translationCheck.referenceKind",
  "pages.artifacts.translationCheck.referenceMediaType",
  "pages.artifacts.translationCheck.referenceProfile",
  "pages.artifacts.translationCheck.reportedStatus",
  "pages.artifacts.translationCheck.runId",
  "pages.artifacts.translationCheck.scopeNotice",
  "pages.artifacts.translationCheck.sections",
  "pages.artifacts.translationCheck.severity",
  "pages.artifacts.translationCheck.source",
  "pages.artifacts.translationCheck.sourceField",
  "pages.artifacts.translationCheck.sourceRefs",
  "pages.artifacts.translationCheck.sourceSchemaVersion",
  "pages.artifacts.translationCheck.status",
  "pages.artifacts.translationCheck.structuredReports",
  "pages.artifacts.translationCheck.subject",
  "pages.artifacts.translationCheck.threshold",
  "pages.artifacts.translationCheck.timeScope",
  "pages.artifacts.translationCheck.title",
  "pages.artifacts.translationCheck.uncertainties",
  "pages.artifacts.translationCheck.unit",
  "pages.artifacts.translationCheck.unresolvedDimensions",
  "pages.artifacts.translationCheck.variant",
  "pages.artifacts.translationCheck.withheld",
  "pages.artifacts.translationCheck.withheldText",
  "pages.artifacts.viewers.loadingTranslationCheck",
  "pages.runs.report.paper.capacity.alternative",
  "pages.runs.report.paper.capacity.assumptions",
  "pages.runs.report.paper.capacity.candidateOnly",
  "pages.runs.report.paper.capacity.frameScope",
  "pages.runs.report.paper.capacity.knownAt",
  "pages.runs.report.paper.capacity.limitCodes.conditional_model_capacity",
  "pages.runs.report.paper.capacity.limitCodes.no_causal_effect",
  "pages.runs.report.paper.capacity.limitCodes.no_completion_forecast",
  "pages.runs.report.paper.capacity.limitCodes.no_decision_or_publication_authority",
  "pages.runs.report.paper.capacity.limitCodes.no_implementation_cost",
  "pages.runs.report.paper.capacity.limits",
  "pages.runs.report.paper.capacity.minimum",
  "pages.runs.report.paper.capacity.minimumMet",
  "pages.runs.report.paper.capacity.minimumMissed",
  "pages.runs.report.paper.capacity.modelUnits",
  "pages.runs.report.paper.capacity.nextStep",
  "pages.runs.report.paper.capacity.overall",
  "pages.runs.report.paper.capacity.period",
  "pages.runs.report.paper.capacity.protected",
  "pages.runs.report.paper.capacity.revision",
  "pages.runs.report.paper.capacity.revisionProfile",
  "pages.runs.report.paper.capacity.selected",
  "pages.runs.report.paper.capacity.source",
  "pages.runs.report.paper.capacity.sourceProfile",
  "pages.runs.report.paper.capacity.title",
  "pages.runs.report.paper.capacity.worldScope",
  "sourceClaims.applicability",
  "sourceClaims.close",
  "sourceClaims.currentness",
  "sourceClaims.empty",
  "sourceClaims.loading",
  "sourceClaims.noResult",
  "sourceClaims.open",
  "sourceClaims.publication",
  "sourceClaims.recheck",
  "sourceClaims.revision",
  "sourceClaims.select",
  "sourceClaims.selectPrompt",
  "sourceClaims.status.contested",
  "sourceClaims.status.not_evaluable",
  "sourceClaims.status.refuted",
  "sourceClaims.status.supported",
  "sourceClaims.status.unsupported",
  "sourceClaims.status.weakly_supported",
  "sourceClaims.support",
  "sourceClaims.title",
  "sourceClaims.unavailable",
]);

// These two later leaves sit under the V32 root but are outside its frozen cohort.
const V32_ACTIVE_LOCALE_ADDITIONS = new Set([
  "policyRevision.offlineAuthorityUnavailable",
  "policyRevision.retryOffline",
]);

// New block 07 copy remains separate from both the original base and V32 cohorts.
const R07_ACTIVE_LOCALE_ADDITIONS = new Set([
  "pages.artifacts.inspectionEvidence",
  "pages.artifacts.inspectionScope",
  "pages.artifacts.inspectionSubject",
  "pages.artifacts.inspectionUnavailable",
  "pages.artifacts.technicalInspection",
  "pages.runs.report.humanDecision.gate.actionFailed",
  "pages.runs.report.exportStatusMarkdown",
  "pages.runs.report.paper.statusProjection",
  "pages.runs.report.paper.statusProjectionBoundary",
  "pages.runs.report.humanDecision.gate.decisionModeOption.blocking",
  "pages.runs.report.humanDecision.gate.decisionModeOption.ordinary",
  "pages.runs.report.humanDecision.gate.decisionModeOption.override",
  "pages.runs.report.humanDecision.gate.actionOutcomeUnconfirmed",
  "pages.artifacts.monograph.legalBasisMapCaveat",
  "pages.artifacts.monograph.legalBasisMapped",
  "pages.artifacts.monograph.legalBasisNoMap",
  "pages.artifacts.monograph.legalClaimCountOnly",
  "pages.artifacts.monograph.legalCountsComplete",
  "pages.artifacts.monograph.legalCountsUnestablished",
  "pages.artifacts.monograph.legalCycleCountOnly",
  "pages.artifacts.monograph.legalVerificationScope",
  "pages.artifacts.monograph.legalVerificationUnavailable",
  "pages.artifacts.monograph.missingEvidence",
  "pages.artifacts.monograph.hypotheses",
  "pages.artifacts.monograph.assumptions",
  "pages.artifacts.monograph.unresolvedGaps",
  "pages.artifacts.monograph.missingReplay",
  "pages.artifacts.monograph.degradedPaths",
  "pages.artifacts.monograph.invalidLimitation",
  "pages.artifacts.monograph.diagnostics",
  "pages.artifacts.monograph.otherMetrics",
  "pages.artifacts.profileComparison.candidateAction",
  "pages.artifacts.profileComparison.candidateActionUnavailable",
  "pages.artifacts.profileComparison.disagreementReason",
  "pages.artifacts.monograph.decisionLabel",
  "pages.artifacts.monograph.confidenceLabel",
  "pages.artifacts.monograph.degradedUnknown",
  "pages.artifacts.monograph.degradedTrue",
  "pages.artifacts.monograph.degradedFalse",
  "pages.artifacts.monograph.diagnosticScope",
  "pages.artifacts.monograph.humanReviewOnly",
  "pages.artifacts.monograph.humanReviewRequired",
  "pages.artifacts.monograph.reviewNotEstablished",
  "pages.artifacts.monograph.reviewNotRecorded",
  "pages.artifacts.monograph.reviewRequired",
  "panels.governance.blockerStatus.blocked",
  "panels.governance.blockerStatus.blockedFromPacket",
  "panels.governance.blockerStatus.countNotReported",
  "panels.governance.blockerStatus.noBlockersReported",
  "panels.governance.blockerStatus.packetCountNotReported",
  "panels.governance.blockerStatus.reportUnavailable",
  "trust.audienceCodesLabel",
  "trust.audienceMachine",
  "trust.audiencesLabel",
  "trust.basisCurrentnessUnknown",
  "trust.claimIdLabel",
  "trust.claimNotDescribed",
  "trust.claimStateLabel",
  "trust.claimTopicLabel",
  "trust.currentnessLabel",
  "trust.publicSummary",
  "trust.reasonClosureMissing",
  "trust.reasonCodesLabel",
  "trust.reasonConditionsIncomplete",
  "trust.reasonEvidenceNotIndependent",
  "trust.reasonGateNotEstablished",
  "trust.reasonIdentityUnknown",
  "trust.reasonJurisdictionUnknown",
  "trust.reasonOwnerUnknown",
  "trust.reasonReviewMissing",
  "trust.reasonReviewStale",
  "trust.reasonRuntimeBound",
  "trust.reasonSourceBlocked",
  "trust.reasonSourceNotBound",
  "trust.reasonSourcesDisagree",
  "trust.reasonUseNotAllowed",
  "trust.reviewerDetails",
  "trust.sourceTopicCodeLabel",
  "trust.stateBlocked",
  "trust.stateCodeLabel",
  "trust.statePlanned",
  "trust.stateSupported",
  "trust.subjectCurrentAccessibility",
  "trust.subjectExternalAccessibility",
  "trust.subjectFutureProviderSelection",
  "trust.subjectGroundedPerformance",
  "trust.subjectHistoricalAccessibility",
  "trust.subjectSystemIdentity",
  "trust.subjectUniversalCustody",
  "trust.technicalDetailsLabel",
  "trust.timeReasonCodeLabel",
  "trust.unknownReasonCode",
]);

const MIGRATION_HISTORY_LOCALE_ADDITIONS = new Set([
  "pages.artifacts.metadataOnlyTemporaryRestricted",
  "pages.artifacts.migrationHistory.currentAuthority",
  "pages.artifacts.migrationHistory.eventTime",
  "pages.artifacts.migrationHistory.exactProfileUnavailable",
  "pages.artifacts.migrationHistory.family",
  "pages.artifacts.migrationHistory.historyOnlyNotice",
  "pages.artifacts.migrationHistory.notEstablished",
  "pages.artifacts.migrationHistory.outcomes.blocked",
  "pages.artifacts.migrationHistory.outcomes.converted",
  "pages.artifacts.migrationHistory.outcomes.error",
  "pages.artifacts.migrationHistory.purpose",
  "pages.artifacts.migrationHistory.purposeValue",
  "pages.artifacts.migrationHistory.reason",
  "pages.artifacts.migrationHistory.recordTime",
  "pages.artifacts.migrationHistory.ruleVersion",
  "pages.artifacts.migrationHistory.source",
  "pages.artifacts.migrationHistory.sourceVersion",
  "pages.artifacts.migrationHistory.target",
  "pages.artifacts.migrationHistory.targetVersion",
  "pages.artifacts.migrationHistory.title",
  "pages.artifacts.migrationHistory.unavailable",
]);
const MIGRATION_HISTORY_LOCALE_VALUE_SHA256 =
  "4a63cb76b2a07f4e03e0c6c343ab6a432f2ce3a6b43d5ea9aacf3cae185a43b4";
const MIGRATION_HISTORY_GOVERNANCE_KEYS = new Set([
  "pages.artifacts.metadataOnlyTemporaryRestricted",
  "pages.artifacts.migrationHistory.currentAuthority",
  "pages.artifacts.migrationHistory.exactProfileUnavailable",
  "pages.artifacts.migrationHistory.historyOnlyNotice",
  "pages.artifacts.migrationHistory.notEstablished",
  "pages.artifacts.migrationHistory.outcomes.blocked",
  "pages.artifacts.migrationHistory.outcomes.converted",
  "pages.artifacts.migrationHistory.outcomes.error",
  "pages.artifacts.migrationHistory.purposeValue",
  "pages.artifacts.migrationHistory.unavailable",
]);

const ACQUISITION_ROUTE_SELECTION_KEYS = new Set([
  "pages.cycleBoard.acquisition.route.chooseRoute",
  "pages.cycleBoard.acquisition.route.chooseRoutePlaceholder",
  "pages.cycleBoard.acquisition.route.missingBasis",
  "pages.cycleBoard.acquisition.route.nativeLeaf",
  "pages.cycleBoard.acquisition.route.nativeTarget",
  "pages.cycleBoard.acquisition.route.noCurrentRoutes",
  "pages.cycleBoard.acquisition.route.routeListChecking",
  "pages.cycleBoard.acquisition.route.routeListUnavailable",
  "pages.cycleBoard.acquisition.route.selectionChanged",
]);

const PRESENTATION_ADDITIONS = new Set([
  "pages.cycleBoard.acquisition.action.globalHistoryScope",
  "common.openWithoutTime",
  "common.replayTimeUnsupported",
  "common.latestValidTime",
  "common.temporalCursor",
  "pages.cycleBoard.acquisition.action.checkOwner",
  "pages.cycleBoard.acquisition.action.waitingOwner",
  "pages.runs.genericCycleSimulation.frontierStopScope",
  "pages.composer.measuredReplay.leave",
  "pages.composer.measuredReplay.limit",
  "pages.composer.measuredReplay.loading",
  "pages.composer.measuredReplay.review",
  "pages.composer.measuredReplay.selected",
  "pages.composer.measuredReplay.title",
  "pages.composer.measuredReplay.unavailable",
  "pages.composer.measuredReplay.use",
  "pages.runs.report.paper.capacity.reopenMeasured",
  ...MIGRATION_HISTORY_LOCALE_ADDITIONS,
  "pages.runs.report.paper.capacity.measurementBasis.assumedInputs",
  "pages.runs.report.paper.capacity.measurementBasis.assumptionsOnly",
  "pages.runs.report.paper.capacity.measurementBasis.authorAssignment",
  "pages.runs.report.paper.capacity.measurementBasis.declaredInputsMatched",
  "pages.runs.report.paper.capacity.measurementBasis.equationDerivation",
  "pages.runs.report.paper.capacity.measurementBasis.notEstablished",
  "pages.runs.report.paper.capacity.measurementBasis.replayedInputs",
  "pages.runs.report.paper.capacity.measurementBasis.sourceCurrentness",
  "pages.runs.report.paper.capacity.measurementBasis.title",
  "causal.canvas.canvas2dAccessibleName",
  "causal.canvas.nodeList",
  "causal.canvas.selectNode",
  "causal.canvas.svgAccessibleName",
  "clerk.diff.localEditNotice",
  "clerk.diff.useEditedText",
  "clerk.downloadConversationJson",
  "clerk.downloadConversationMarkdown",
  "clerk.downloadConversationPlainText",
  "clerk.downloadConversationTitle",
  "clerk.localHistoryNotice",
  "epochChrome.asOfReason.epoch_projection_not_established",
  "epochChrome.asOfReason.epoch_scope_unresolved",
  "epochChrome.asOfReason.owner_time_not_established",
  "epochChrome.decisionValidityStatus.active",
  "epochChrome.decisionValidityStatus.reissued",
  "epochChrome.decisionValidityStatus.requires_human_review",
  "epochChrome.decisionValidityStatus.review_required",
  "epochChrome.decisionValidityStatus.revoked",
  "epochChrome.decisionValidityStatus.stale",
  "epochChrome.decisionValidityStatus.superseded",
  "epochChrome.decisionValidityStatus.warning",
  "epochChrome.decisionValidityStatus.withdrawn",
  "epochChrome.reportedSourceTime",
  "epochChrome.sourceFileModifiedAt",
  "epochChrome.sourceTimeBasis",
  "epochChrome.sourceTimeBasisValue.filesystem_mtime",
  "epochChrome.sourceTimeBasisValue.request_observation",
  "epochChrome.sourceTimeBasisValue.source_timestamp",
  "epochChrome.unrecognizedDecisionValidityStatus",
  "epochChrome.valueUnknown",
  "labels.runStatuses.cancelled",
  "labels.runStatuses.paused",
  "pages.artifacts.bureaucratic.appendices",
  "pages.artifacts.bureaucratic.blockOrigin",
  "pages.artifacts.bureaucratic.manifestProfileNotEstablished",
  "pages.artifacts.bureaucratic.supplementaryMaterials",
  "pages.artifacts.bureaucratic.templateReviewStatus.approved",
  "pages.artifacts.bureaucratic.templateReviewStatus.pending_external_review",
  "pages.artifacts.bureaucratic.templateReviewStatus.rejected",
  "pages.artifacts.bureaucratic.templateReviewStatus.unrecognized",
  "pages.artifacts.bureaucratic.templateReviewStatusLabel",
  "pages.artifacts.decisionCard.levelUnknown",
  "pages.artifacts.translationCheck.constraintStatus.feasible",
  "pages.artifacts.translationCheck.constraintStatus.near_binding",
  "pages.artifacts.translationCheck.constraintStatus.not_assessed",
  "pages.artifacts.translationCheck.constraintStatus.unknown",
  "pages.artifacts.translationCheck.constraintStatus.unrecognized",
  "pages.artifacts.translationCheck.constraintStatus.violated",
  "pages.composer.policySearchObjectError",
  "pages.composer.policySearchObjectField",
  "pages.composer.policySearchObjectPlaceholder",
  "pages.cycleBoard.health.uncertaintyMessages.not_established",
  "pages.evidence.degraded.artifactProfileAmbiguous",
  "pages.lex.columns.extractedClaim",
  "pages.lex.columns.extractionConfidence",
  "pages.lex.csvRefusalNotice",
  "pages.lex.downloadExtractedClaimsTableCsv",
  "pages.lex.downloadLegalSearchSourceDetailsJson",
  "pages.lex.extractionConfidenceNotice",
  "panels.agentPipeline.verdictWarning",
  "shared.ui.counterfactual.baselineValueUnavailable",
  "shared.ui.counterfactual.draftComparison",
  "shared.ui.counterfactual.draftNoEstimate",
  "shared.ui.counterfactual.metricsLoadError",
  "shared.ui.counterfactual.metricsResponseMismatch",
  "shared.ui.counterfactual.scenarioInventory",
  "shared.ui.counterfactual.scenarioInventoryAvailable",
  "shared.ui.counterfactual.scenarioStatus",
  "shared.ui.counterfactual.scenarioValueUnavailable",
  "shared.ui.counterfactual.sensitivityPreview",
  "shared.ui.counterfactual.validationUnavailable",
  "shared.ui.trustView.toggleLabel",
  "sourceClaims.publishability.blocked",
  "sourceClaims.publishability.draft",
  "sourceClaims.publishability.internal_only",
  "sourceClaims.publishability.publishable",
  "sourceClaims.publishability.review_required",
  "sourceClaims.publishability.unknown",
]);

// Later profile, framing and measurement labels must not enlarge the V32 cohort.
const FRAMING_AND_MEASUREMENT_KEYS = new Set([
  "clerk.contextCandidate.billedUsd",
  "clerk.contextCandidate.billedUsdUnknown",
  "clerk.contextCandidate.billingSettled",
  "clerk.contextCandidate.billingStatus",
  "clerk.contextCandidate.billingUnknown",
  "clerk.contextCandidate.cancel",
  "clerk.contextCandidate.cancelAccepted",
  "clerk.contextCandidate.cancelLimit",
  "clerk.contextCandidate.cancelPending",
  "clerk.contextCandidate.cancelUnconfirmed",
  "clerk.contextCandidate.capUsd",
  "clerk.contextCandidate.caseId",
  "clerk.contextCandidate.confirmAndSend",
  "clerk.contextCandidate.contextDigest",
  "clerk.contextCandidate.endpoint",
  "clerk.contextCandidate.exactConfirmation",
  "clerk.contextCandidate.expiresAt",
  "clerk.contextCandidate.finiteBasis",
  "clerk.contextCandidate.finiteBasisDigest",
  "clerk.contextCandidate.finiteBudget",
  "clerk.contextCandidate.finiteChoice",
  "clerk.contextCandidate.finiteComparison",
  "clerk.contextCandidate.finiteComparisonLimit",
  "clerk.contextCandidate.finiteCost",
  "clerk.contextCandidate.finiteDenominator",
  "clerk.contextCandidate.finiteMenu",
  "clerk.contextCandidate.finiteNoChoice",
  "clerk.contextCandidate.finiteReach",
  "clerk.contextCandidate.finiteShortfall",
  "clerk.contextCandidate.finiteTarget",
  "clerk.contextCandidate.gatewayRequestId",
  "clerk.contextCandidate.grantDigest",
  "clerk.contextCandidate.inputDigest",
  "clerk.contextCandidate.invalidProposalTerms",
  "clerk.contextCandidate.maxRequestUsd",
  "clerk.contextCandidate.model",
  "clerk.contextCandidate.noHiddenRetry",
  "clerk.contextCandidate.noneReported",
  "clerk.contextCandidate.operationBindingDigest",
  "clerk.contextCandidate.operationBindingStatus",
  "clerk.contextCandidate.physicalAttemptId",
  "clerk.contextCandidate.previewDataLimit",
  "clerk.contextCandidate.producerEventId",
  "clerk.contextCandidate.profileId",
  "clerk.contextCandidate.proposalDigest",
  "clerk.contextCandidate.proposalExpired",
  "clerk.contextCandidate.proposalId",
  "clerk.contextCandidate.proposalLoading",
  "clerk.contextCandidate.proposalTitle",
  "clerk.contextCandidate.provider",
  "clerk.contextCandidate.providerResponseId",
  "clerk.contextCandidate.purpose",
  "clerk.contextCandidate.refreshProposal",
  "clerk.contextCandidate.ruleVersion",
  "clerk.contextCandidate.sending",
  "clerk.contextCandidate.sourceClasses",
  "clerk.contextCandidate.tariffDigest",
  "clerk.contextCandidate.tools",
  "clerk.contextCandidate.unexpectedTools",
  "clerk.contextCandidate.unknownProcessingTerms",
  "clerk.framing.admissibilityEffect",
  "clerk.framing.answerBeforeLaunch",
  "clerk.framing.answerMismatch",
  "clerk.framing.answerRecorded",
  "clerk.framing.answerScopeUnavailable",
  "clerk.framing.asOf",
  "clerk.framing.baseRate",
  "clerk.framing.baselineExcerpt",
  "clerk.framing.candidateAndCost",
  "clerk.framing.candidateFrame",
  "clerk.framing.candidateNotice",
  "clerk.framing.gatewayCandidateNotice",
  "clerk.framing.gatewayBillingUnconfirmed",
  "clerk.framing.liveEvidenceRef",
  "clerk.framing.gatewayCandidateAndCost",
  "clerk.framing.billingState",
  "clerk.framing.candidateTargets",
  "clerk.framing.caseId",
  "clerk.framing.changeExcerpt",
  "clerk.framing.compiler",
  "clerk.framing.confirmFrame",
  "clerk.framing.constraints",
  "clerk.framing.costEffect",
  "clerk.framing.costUnknown",
  "clerk.framing.currentInterpretation",
  "clerk.framing.currentQuestion",
  "clerk.framing.currentRevision",
  "clerk.framing.dataTime",
  "clerk.framing.declineChoice",
  "clerk.framing.declined",
  "clerk.framing.domain",
  "clerk.framing.domainNotInProtocol",
  "clerk.framing.draftChanged",
  "clerk.framing.editQuestion",
  "clerk.framing.evidenceLeads",
  "clerk.framing.evidenceNeeds",
  "clerk.framing.externalFact",
  "clerk.framing.frame",
  "clerk.framing.frameRemoved",
  "clerk.framing.groupEffect",
  "clerk.framing.hardConstraint",
  "clerk.framing.launch",
  "clerk.framing.loading",
  "clerk.framing.localPreview",
  "clerk.framing.measurementUnit",
  "clerk.framing.nextWork",
  "clerk.framing.noFrames",
  "clerk.framing.noHiddenRetry",
  "clerk.framing.objectives",
  "clerk.framing.optIn",
  "clerk.framing.outcome",
  "clerk.framing.policyTime",
  "clerk.framing.population",
  "clerk.framing.previousInterpretation",
  "clerk.framing.previousQuestion",
  "clerk.framing.previousRevision",
  "clerk.framing.profileOptionalForPreview",
  "clerk.framing.proposalMismatch",
  "clerk.framing.questionChanged",
  "clerk.framing.replayExact",
  "clerk.framing.request",
  "clerk.framing.requiredFor",
  "clerk.framing.restoreExactQuestion",
  "clerk.framing.revision",
  "clerk.framing.revisionChanges",
  "clerk.framing.savedReferenceMismatch",
  "clerk.framing.scopeChanged",
  "clerk.framing.scopeRef",
  "clerk.framing.selectFrame",
  "clerk.framing.selectedFrame",
  "clerk.framing.selectionRecorded",
  "clerk.framing.softConstraint",
  "clerk.framing.sourceExcerpt",
  "clerk.framing.statusUnverified",
  "clerk.framing.targetRate",
  "clerk.framing.timeScope",
  "clerk.framing.title",
  "clerk.framing.unavailable",
  "clerk.framing.unknowns",
  "clerk.framing.unspecifiedUnknown",
  "clerk.framing.validTime",
  "clerk.modelProfileLabel",
  "clerk.modelProfilePlaceholder",
  "clerk.modelProfileRequired",
  "clerk.modelProfilesLoading",
  "pages.composer.inputCostUnknown",
  "pages.composer.modelOutputCandidate",
  "pages.composer.outputCostUnknown",
  "pages.composer.profileIdPlaceholder",
  "pages.composer.profileRecipient",
  "pages.composer.profileRecipientUnavailable",
  "pages.composer.profileSelectionUnavailable",
  "pages.composer.selectProfile",
  "pages.composer.totalCostCapNotEnforced",
  "pages.composer.historicalQualityTitle",
  "pages.composer.historicalQualityNotEstablished",
  "pages.composer.historicalQualitySourceRun",
  "pages.composer.historicalQualityLoading",
  "pages.composer.historicalQualityUnavailable",
  "pages.composer.historicalQualityAmbiguous",
  "pages.composer.historicalQualityNoLedger",
  "pages.composer.historicalQualityReadbackIncomplete",
  "pages.composer.historicalQualitySelectProfile",
  "pages.composer.historicalQualityNoMatchingModel",
  "pages.composer.historicalQualitySamples",
  "pages.composer.historicalQualityScore",
  "pages.composer.historicalQualityLatency",
  "pages.composer.historicalQualityUnknown",
  "pages.composer.historicalQualityLimit",
  "pages.cycleBoard.acquisition.route.measurement.action.blocked",
  "pages.cycleBoard.acquisition.route.measurement.action.not_applicable",
  "pages.cycleBoard.acquisition.route.measurement.action.review_required",
  "pages.cycleBoard.acquisition.route.measurement.choiceEffect",
  "pages.cycleBoard.acquisition.route.measurement.choiceMayChange",
  "pages.cycleBoard.acquisition.route.measurement.choiceStable",
  "pages.cycleBoard.acquisition.route.measurement.currentRecommendation",
  "pages.cycleBoard.acquisition.route.measurement.currentWorldReadback",
  "pages.cycleBoard.acquisition.route.measurement.days",
  "pages.cycleBoard.acquisition.route.measurement.denominator",
  "pages.cycleBoard.acquisition.route.measurement.estimand",
  "pages.cycleBoard.acquisition.route.measurement.grossValue",
  "pages.cycleBoard.acquisition.route.measurement.handlingReview",
  "pages.cycleBoard.acquisition.route.measurement.horizon",
  "pages.cycleBoard.acquisition.route.measurement.measurementCostCapExceeded",
  "pages.cycleBoard.acquisition.route.measurement.measurementDeadlineElapsed",
  "pages.cycleBoard.acquisition.route.measurement.measurementEvidenceUnverified",
  "pages.cycleBoard.acquisition.route.measurement.measurementRecommendationNotPositive",
  "pages.cycleBoard.acquisition.route.measurement.measurementScopeOrSupplierMismatch",
  "pages.cycleBoard.acquisition.route.measurement.methodPlanReview",
  "pages.cycleBoard.acquisition.route.measurement.netValue",
  "pages.cycleBoard.acquisition.route.measurement.nextStep",
  "pages.cycleBoard.acquisition.route.measurement.noMeasurementRequest",
  "pages.cycleBoard.acquisition.route.measurement.noResponse",
  "pages.cycleBoard.acquisition.route.measurement.requestOriginReview",
  "pages.cycleBoard.acquisition.route.measurement.requiredPrecision",
  "pages.cycleBoard.acquisition.route.measurement.sourceBasisReview",
  "pages.cycleBoard.acquisition.route.measurement.sourceComparisonReview",
  "pages.cycleBoard.acquisition.route.measurement.status.blocked",
  "pages.cycleBoard.acquisition.route.measurement.status.candidate",
  "pages.cycleBoard.acquisition.route.measurement.status.current",
  "pages.cycleBoard.acquisition.route.measurement.status.not_applicable",
  "pages.cycleBoard.acquisition.route.measurement.status.review_required",
  "pages.cycleBoard.acquisition.route.measurement.status.stale",
]);
const RU_FRAMING_AND_MEASUREMENT_KEYS = new Set([
  ...FRAMING_AND_MEASUREMENT_KEYS,
  "clerk.contextCandidate.audit",
  "clerk.contextCandidate.blocked",
  "clerk.contextCandidate.calculation",
  "clerk.contextCandidate.complete",
  "clerk.contextCandidate.contextAudit",
  "clerk.contextCandidate.contextLimit",
  "clerk.contextCandidate.excluded",
  "clerk.contextCandidate.loading",
  "clerk.contextCandidate.materialOmission",
  "clerk.contextCandidate.nextStep",
  "clerk.contextCandidate.partial",
  "clerk.contextCandidate.request",
  "clerk.contextCandidate.selectedExcerpt",
  "clerk.contextCandidate.source",
  "clerk.contextCandidate.sources",
  "clerk.contextCandidate.title",
  "clerk.contextCandidate.unavailable",
  "clerk.contextCandidate.unverified",
]);

const PROGRAM_PLANNING_KEYS = new Set([
  "common.admissionRecovery.program.all_of",
  "common.admissionRecovery.program.choose",
  "common.admissionRecovery.program.exact",
  "common.admissionRecovery.program.limited",
  "common.admissionRecovery.program.mismatch",
  "common.admissionRecovery.program.one_of",
  "common.admissionRecovery.program.one_of_bundles",
  "common.admissionRecovery.program.parent",
  "common.admissionRecovery.program.pendingChoice",
  "common.admissionRecovery.program.profile",
  "common.admissionRecovery.program.review",
  "common.admissionRecovery.program.selected",
  "common.admissionRecovery.program.source",
  "common.admissionRecovery.program.unresolved",
]);

const RECONCILED_ACTIVE_LOCALE_KEYS = new Set([
  ...PROGRAM_PLANNING_KEYS,
  ...FRAMING_AND_MEASUREMENT_KEYS,
  ...INTERVENING_BASE_ACTIVE_LOCALE_KEYS,
  ...V32_ACTIVE_LOCALE_ADDITIONS,
  ...V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS_SET,
  ...R07_ACTIVE_LOCALE_ADDITIONS,
  ...ACQUISITION_ROUTE_SELECTION_KEYS,
  ...PRESENTATION_ADDITIONS,
]);

const V32_ACTIVE_LOCALE_LEAF_COUNT = 292;
const V32_ACTIVE_LOCALE_KEY_SET_SHA256 =
  "2f5469466de374330622247f30f254820167c42881bb51a81ede1a1255aac056";
const V32_RU_LOCALE_LEAF_COUNT = 44;
const V32_RU_LEAF_VALUE_SHA256 =
  "2ddf42dd531277322633bef5a0d860ecbbb306f55ffafe0834583b96bb5f9005";

function isV32ActiveLocalePath(path: string): boolean {
  return V32_ACTIVE_LOCALE_ROOTS.some(
    (root) => path === root || path.startsWith(`${root}.`),
  );
}

const ACTIVE_LOCALE_LEAF_COUNT =
  BASE_ACTIVE_LOCALE_LEAF_COUNT +
  FRAMING_AND_MEASUREMENT_KEYS.size +
  ADDITIVE_ACTIVE_LOCALE_KEYS.size +
  V32_ACTIVE_LOCALE_LEAF_COUNT +
  INTERVENING_BASE_ACTIVE_LOCALE_KEYS.size +
  V32_ACTIVE_LOCALE_ADDITIONS.size +
  V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS_SET.size +
  R07_ACTIVE_LOCALE_ADDITIONS.size +
  PROGRAM_PLANNING_KEYS.size +
  ACQUISITION_ROUTE_SELECTION_KEYS.size +
  PRESENTATION_ADDITIONS.size;
const BASE_NON_COUNT_MESSAGE_COUNT = 351;
const MODEL_INPUT_CONTINUATION_MESSAGE_PATHS = [
  "pages.runs.candidateSimulation.modelInputContinuationBoundary",
  "pages.runs.candidateSimulation.modelInputContinuationResultRef",
  "pages.runs.candidateSimulation.modelInputContinuationSimulation",
];
// Keep the base interpolation census pinned separately; each admitted extension
// is enumerated below so the historical digest remains stable and reviewable.
const BASE_VARIABLE_USE_COUNT = 528;
const BASE_VARIABLE_USE_KEY_SET_SHA256 =
  "35954c6a308071c887f8e2080b6061741ee11aa28b677f69bbb9c971272e9cd1";

const MODEL_INPUT_USE_VARIABLE_NAMES = new Set([
  "actionJobId",
  "jobState",
  "sourceJobId",
]);
const MODEL_INPUT_USE_VARIABLE_IDENTITIES = [
  "pages.runs.modelInputUse.action#{actionJobId}",
  "pages.runs.modelInputUse.actionStatus#{status}",
  "pages.runs.modelInputUse.basisComparison#{provenance}",
  "pages.runs.modelInputUse.basisComparison#{result}",
  "pages.runs.modelInputUse.currentness#{status}",
  "pages.runs.modelInputUse.frontier#{revision}",
  "pages.runs.modelInputUse.frontier#{status}",
  "pages.runs.modelInputUse.provenance#{provenance}",
  "pages.runs.modelInputUse.resultStatus#{status}",
  "pages.runs.modelInputUse.resultUnavailable#{actionJobId}",
  "pages.runs.modelInputUse.resultUnavailable#{jobState}",
  "pages.runs.modelInputUse.runSource#{runId}",
  "pages.runs.modelInputUse.runSource#{sourceJobId}",
];
const MODEL_INPUT_CONTINUATION_VARIABLE_NAMES = new Set([
  "currentness",
  "publication",
  "purpose",
]);
const MODEL_INPUT_CONTINUATION_VARIABLE_IDENTITIES = [
  "pages.runs.candidateSimulation.modelInputContinuationBoundary#{currentness}",
  "pages.runs.candidateSimulation.modelInputContinuationBoundary#{publication}",
  "pages.runs.candidateSimulation.modelInputContinuationBoundary#{purpose}",
  "pages.runs.candidateSimulation.modelInputContinuationResultRef#{ref}",
  "pages.runs.candidateSimulation.modelInputContinuationSimulation#{status}",
];
const E02_CLOSEOUT_VARIABLE_USE_IDENTITIES = [
  "pages.artifacts.bureaucratic.confidenceInterval#{level}",
  "pages.artifacts.bureaucratic.confidenceInterval#{lower}",
  "pages.artifacts.bureaucratic.confidenceInterval#{upper}",
  "pages.runs.causal.candidateReport.confidenceInterval#{level}",
  "pages.runs.causal.candidateReport.sourceDeclaredUnit#{scale}",
  "pages.runs.causal.candidateReport.sourceDeclaredUnit#{unit}",
  "pages.artifacts.bureaucratic.htmlValidationStatus#{ast}",
  "pages.artifacts.bureaucratic.htmlValidationStatus#{parity}",
  "pages.artifacts.decisionCard.causalReportEstimate#{value}",
  "pages.artifacts.decisionCard.causalReportStatus#{status}",
  "pages.artifacts.readingView.cohortCounts#{losers}",
  "pages.artifacts.readingView.cohortCounts#{winners}",
  "pages.artifacts.readingView.populationShares#{losers}",
  "pages.artifacts.readingView.populationShares#{winners}",
  "pages.artifacts.simulation.distributionalPanel.outcomeBasis#{dimension}",
  "pages.artifacts.simulation.distributionalPanel.outcomeBasis#{metric}",
  "pages.dashboard.sampleScopePartial#{total}",
  "pages.evidence.estimatedDatasets#{value}",
  "pages.evidence.knownDatasets#{value}",
  "pages.runs.predictiveCalibration.holdoutYears#{years}",
  "pages.runs.predictiveCalibration.selectedOutcomeLevel#{observed}",
  "pages.runs.predictiveCalibration.selectedOutcomeLevel#{target}",
  "pages.runs.predictiveCalibration.selectedOutcomeLevel#{unit}",
  "panels.dataIntelligence.previewActualSource#{connector}",
  "panels.dataIntelligence.previewActualSource#{dataset}",
  "panels.dataIntelligence.previewAttemptedSource#{connector}",
  "panels.dataIntelligence.previewAttemptedSource#{dataset}",
  "panels.dataIntelligence.useMetricCandidate#{metric}",
  "shared.a11y.contrastEnforcer.missingExemptionReason#{attribute}",
  "shared.a11y.contrastEnforcer.truncation#{shown}",
  "shared.a11y.contrastEnforcer.truncation#{total}",
  "shared.charts.common.barDescription#{name}",
  "shared.charts.common.barDescription#{title}",
  "shared.charts.common.barDescription#{value}",
  "shared.charts.forestPlot.descriptionWithReference#{above}",
  "shared.charts.forestPlot.descriptionWithReference#{atOrBelow}",
  "shared.charts.uncertaintyBand.reportedBounds#{lower}",
  "shared.charts.uncertaintyBand.reportedBounds#{type}",
  "shared.charts.uncertaintyBand.reportedBounds#{upper}",
  "shared.charts.uncertaintyBand.scalarDescription#{label}",
  "shared.charts.uncertaintyBand.scalarDescription#{level}",
  "shared.charts.uncertaintyBand.scalarDescription#{lower}",
  "shared.charts.uncertaintyBand.scalarDescription#{type}",
  "shared.charts.uncertaintyBand.scalarDescription#{unit}",
  "shared.charts.uncertaintyBand.scalarDescription#{upper}",
  "shared.charts.uncertaintyBand.scalarDescription#{value}",
  "shared.ui.quantity.aria.availableProvenanceStatus#{status}",
  "shared.ui.quantity.aria.reportedProvenanceStatus#{status}",
  "shell.liveUpdates.statusChanged#{runId}",
  "shell.liveUpdates.statusChanged#{status}",
  "shell.liveUpdates.waitingForDecision#{runId}",
];
const E02_CLOSEOUT_VARIABLE_MESSAGE_PATHS = new Set(
  E02_CLOSEOUT_VARIABLE_USE_IDENTITIES.map((identity) =>
    identity.slice(0, identity.lastIndexOf("#{")),
  ),
);
const V32_NUMERIC_USE_DECLARATIONS = [
  [
    "pages.artifacts.decisionCard.conditionalModelRange#{lower}",
    "Lower endpoint of the conditional model range, independent of noun agreement.",
  ],
  [
    "pages.artifacts.decisionCard.conditionalModelRange#{upper}",
    "Upper endpoint of the same conditional range, without a counted noun.",
  ],
  [
    "pages.evidence.sourceSearch.countObserved#{limit}",
    "Displays the configured record limit beside a fixed label.",
  ],
  [
    "pages.evidence.sourceSearch.variant#{number}",
    "The number identifies the local query variant by its order.",
  ],
  [
    "policyRevision.currentEdition#{edition}",
    "The number identifies a single current policy edition.",
  ],
  [
    "policyRevision.historicalEdition#{edition}",
    "The number identifies a single historical policy edition.",
  ],
  [
    "policyRevision.keepDecision#{edition}",
    "The number identifies the single edition retained by this decision.",
  ],
  [
    "policyRevision.waitChange#{after}",
    "Displays the new endpoint of the selected wait-limit metric in days.",
  ],
  [
    "policyRevision.waitChange#{before}",
    "Displays the old endpoint of the selected wait-limit metric in days.",
  ],
] as const;
const V32_VARIABLE_USE_IDENTITIES = [
  ...V32_NUMERIC_USE_DECLARATIONS.map(([identity]) => identity),
  "policyRevision.keepDecision#{actor}",
  "policyRevision.selection#{actor}",
];

type NumericUseClassification = "pluralized" | "invariant";

type NumericUseDeclaration = {
  classification: NumericUseClassification;
  reason: string;
};

const POLICY_REVISION_BASIS_NUMERIC_USE_DECLARATIONS = new Map<
  string,
  NumericUseDeclaration
>([
  [
    "policyRevision.basisProjected#{completed}",
    {
      classification: "invariant",
      reason: "Projected completions are the numerator in the case ratio.",
    },
  ],
  [
    "policyRevision.basisProjected#{selected}",
    {
      classification: "pluralized",
      reason: "The selected-case denominator controls the case noun.",
    },
  ],
]);
const POLICY_REVISION_RULE_REVISION_USE = "policyRevision.basisRule#{revision}";
const POLICY_REVISION_BASIS_VARIABLE_USE_IDENTITIES = [
  ...POLICY_REVISION_BASIS_NUMERIC_USE_DECLARATIONS.keys(),
  POLICY_REVISION_RULE_REVISION_USE,
  "policyRevision.basisRule#{title}",
];
const LOCAL_PLAN_VARIABLE_MESSAGE_PATHS = new Set(
  [
    ...V32_VARIABLE_USE_IDENTITIES,
    ...POLICY_REVISION_BASIS_VARIABLE_USE_IDENTITIES,
  ].map((identity) => identity.slice(0, identity.lastIndexOf("#{"))),
);
const MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES = [
  "pages.artifacts.monograph.legalCountsComplete#{claim_count}",
  "pages.artifacts.monograph.legalCountsComplete#{cycle_count}",
  "pages.artifacts.monograph.legalClaimCountOnly#{claim_count}",
  "pages.artifacts.monograph.legalCycleCountOnly#{cycle_count}",
] as const;
const SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES = [
  "sourceClaims.revision#{revision}",
] as const;
const SOURCE_CLAIMS_NON_NUMERIC_VARIABLE_USE_IDENTITIES = [
  "sourceClaims.applicability#{scope}",
  "sourceClaims.publication#{status}",
  "sourceClaims.support#{status}",
] as const;
const MONOGRAPH_NON_COUNT_VARIABLE_MESSAGE_PATHS = new Set([
  "pages.artifacts.monograph.legalCountsComplete",
  "pages.artifacts.monograph.legalClaimCountOnly",
  "pages.artifacts.monograph.legalCycleCountOnly",
]);
const SOURCE_CLAIMS_NON_COUNT_VARIABLE_MESSAGE_PATHS = new Set([
  "sourceClaims.revision",
]);
const PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS = [
  "pages.runs.pageScope",
  "pages.runs.policyDiff.comparatorPageScope",
  "phase35.explanations.range",
] as const;
const PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS_SET = new Set<string>(
  PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS,
);
const PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES = [
  "pages.runs.pageScope#{limit}",
  "pages.runs.policyDiff.comparatorPageScope#{total}",
  "phase35.explanations.range#{end}",
  "phase35.explanations.range#{start}",
  "phase35.explanations.range#{total}",
] as const;
const NON_COUNT_MESSAGE_COUNT =
  BASE_NON_COUNT_MESSAGE_COUNT +
  LOCAL_PLAN_VARIABLE_MESSAGE_PATHS.size +
  MODEL_INPUT_CONTINUATION_MESSAGE_PATHS.length +
  E02_CLOSEOUT_VARIABLE_MESSAGE_PATHS.size +
  MONOGRAPH_NON_COUNT_VARIABLE_MESSAGE_PATHS.size +
  SOURCE_CLAIMS_NON_COUNT_VARIABLE_MESSAGE_PATHS.size +
  PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS_SET.size +
  new Set([
    "pages.artifacts.bureaucratic.draftSaved",
    "pages.artifacts.bureaucratic.draftVersion",
    "pages.composer.profileRecipient",
    "pages.evidence.degraded.artifactProfileAmbiguous",
    "sourceClaims.publishability.unknown",
    "causal.canvas.svgAccessibleName",
    "causal.canvas.selectNode",
    "shared.ui.trustView.toggleLabel",
    "pages.artifacts.distributionalHistogram.chartLabel",
    "pages.artifacts.distributionalHistogram.nominalYear",
    "pages.artifacts.distributionalHistogram.priceBase",
    "pages.artifacts.distributionalHistogram.xAxis",
    "pages.artifacts.readingView.cohortShareBasis",
    "pages.artifacts.readingView.cohortShareBasisUnknown",
    "pages.artifacts.readingView.populationSharesBasis",
    "pages.artifacts.readingView.populationSharesBasisUnknown",
    "pages.artifacts.simulation.distributionalPanel.populationShareBasis",
    "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown",
    "features.dashboard.widgets.moveEarlier",
    "features.dashboard.widgets.moveLater",
    "features.dashboard.widgets.movedEarlier",
    "features.dashboard.widgets.movedLater",
    "phase32.disputes.reportedCount",
    "phase32.disputes.openedAt",
    "phase32.disputes.reportedAt",
  ]).size +
  new Set([
    "pages.cycleBoard.acquisition.backlog.scoreCoverage",
    "pages.cycleBoard.acquisition.backlog.tiedScoreGroups",
  ]).size;
const ADDITIVE_VARIABLE_NAMES = new Set([
  "endpoint",
  "id",
  ...MODEL_INPUT_USE_VARIABLE_NAMES,
  ...MODEL_INPUT_CONTINUATION_VARIABLE_NAMES,
  ...ADDITIVE_NUMERIC_VARIABLE_NAMES,
  "attribute",
  "cohort",
  "dimension",
  "members",
  "role",
  "shown",
  "year",
  "years",
]);
const ADDITIVE_VARIABLE_USE_IDENTITIES = new Set([
  "pages.artifacts.bureaucratic.draftSaved#{version}",
  "pages.artifacts.bureaucratic.draftVersion#{version}",
  "pages.composer.profileRecipient#{endpoint}",
  "causal.canvas.svgAccessibleName#{edges}",
  "causal.canvas.selectNode#{id}",
  "causal.canvas.selectNode#{label}",
  "pages.evidence.degraded.artifactProfileAmbiguous#{artifactId}",
  "sourceClaims.publishability.unknown#{status}",
  "shared.ui.trustView.toggleLabel#{mode}",
  ...MODEL_INPUT_USE_VARIABLE_IDENTITIES,
  ...MODEL_INPUT_CONTINUATION_VARIABLE_IDENTITIES,
  ...E02_CLOSEOUT_VARIABLE_USE_IDENTITIES,
  ...V32_VARIABLE_USE_IDENTITIES,
  ...POLICY_REVISION_BASIS_VARIABLE_USE_IDENTITIES,
  ...MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES,
  ...SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES,
  ...SOURCE_CLAIMS_NON_NUMERIC_VARIABLE_USE_IDENTITIES,
  "pages.cycleBoard.acquisition.backlog.scoreCoverage#{scored}",
  "pages.cycleBoard.acquisition.backlog.scoreCoverage#{total}",
  "pages.cycleBoard.acquisition.backlog.scoreCoverage#{unavailable}",
  "pages.cycleBoard.acquisition.backlog.tiedScoreGroups#{tiedGroupCount}",
  "phase32.disputes.reportedCount#{value}",
  "phase32.disputes.openedAt#{date}",
  "phase32.disputes.reportedAt#{date}",
  "pages.artifacts.distributionalHistogram.chartLabel#{role}",
  "pages.artifacts.distributionalHistogram.chartLabel#{unit}",
  "pages.artifacts.distributionalHistogram.nominalYear#{year}",
  "pages.artifacts.distributionalHistogram.priceBase#{value}",
  "pages.artifacts.distributionalHistogram.xAxis#{unit}",
  "pages.artifacts.readingView.cohortShareBasis#{cohort}",
  "pages.artifacts.readingView.cohortShareBasis#{members}",
  "pages.artifacts.readingView.cohortShareBasis#{denominator}",
  "pages.artifacts.readingView.cohortShareBasis#{share}",
  "pages.artifacts.readingView.cohortShareBasisUnknown#{cohort}",
  "pages.artifacts.readingView.cohortShareBasisUnknown#{share}",
  "pages.artifacts.readingView.populationSharesBasis#{denominator}",
  "pages.artifacts.readingView.populationSharesBasis#{winners}",
  "pages.artifacts.readingView.populationSharesBasis#{losers}",
  "pages.artifacts.readingView.populationSharesBasisUnknown#{winners}",
  "pages.artifacts.readingView.populationSharesBasisUnknown#{losers}",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{denominator}",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{winners}",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{losers}",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown#{winners}",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown#{losers}",
  "features.dashboard.widgets.moveEarlier#{title}",
  "features.dashboard.widgets.moveLater#{title}",
  "features.dashboard.widgets.movedEarlier#{title}",
  "features.dashboard.widgets.movedEarlier#{position}",
  "features.dashboard.widgets.movedLater#{title}",
  "features.dashboard.widgets.movedLater#{position}",
  ...PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES,
]);
const ACTIVE_VARIABLE_USE_COUNT =
  BASE_VARIABLE_USE_COUNT + ADDITIVE_VARIABLE_USE_IDENTITIES.size;
const MODEL_INPUT_USE_NUMERIC_INVARIANT_IDENTITIES = [
  "pages.runs.modelInputUse.frontier#{revision}",
];

const NUMERIC_INVARIANT_USE_DECLARATIONS = new Map<
  string,
  NumericUseDeclaration
>(
  `causal.edgeDetail.confidenceInterval#{level}
causal.edgeDetail.confidenceInterval#{lower}
causal.edgeDetail.confidenceInterval#{upper}
causal.interference.patternSummary#{strength}
causal.nodeDetail.confidenceInterval#{level}
causal.nodeDetail.confidenceInterval#{lower}
causal.nodeDetail.confidenceInterval#{upper}
causal.pipeline.stageProgress#{completed}
clerk.diff.acceptedSummary#{accepted}
clerk.diff.acceptedSummary#{total}
clerk.diff.section#{index}
common.freshness.updated#{value}
common.lineageGraph.threshold#{maxNodes}
controlJob.humanReviewAgreement#{value}
controlJob.humanReviewBurden#{value}
controlJob.humanReviewOverrideRate#{value}
controlJob.observedBudget#{budget}
controlJob.observedBudget#{observed}
features.dashboard.systemHealth.latencyMs#{latency}
pages.artifacts.corruptedArtifacts#{artifacts}
pages.artifacts.decisionCard.metaIssuesSummary#{blockers}
pages.artifacts.decisionCard.metaIssuesSummary#{info}
pages.artifacts.decisionCard.metaIssuesSummary#{warnings}
pages.artifacts.metricValidation.alpha#{alpha}
pages.artifacts.metricValidation.stat#{value}
pages.artifacts.missingArtifacts#{artifacts}
pages.artifacts.readingView.noteLabel#{index}
pages.artifacts.distributionalHistogram.nominalYear#{year}
pages.artifacts.readingView.cohortShareBasis#{members}
pages.artifacts.readingView.cohortShareBasis#{denominator}
pages.artifacts.readingView.populationSharesBasis#{denominator}
pages.artifacts.simulation.distributionalPanel.populationShareBasis#{denominator}
pages.artifacts.simulation.calibrationReport.totalLoss#{value}
pages.artifacts.simulation.distributionalPanel.delta#{value}
pages.artifacts.simulation.distributionalPanel.giniRange#{after}
pages.artifacts.simulation.distributionalPanel.giniRange#{before}
pages.artifacts.simulation.distributionalPanel.populationShare#{losers}
pages.artifacts.simulation.distributionalPanel.populationShare#{winners}
pages.artifacts.simulation.metricsPanel.ciRange#{lower}
pages.artifacts.simulation.metricsPanel.ciRange#{upper}
pages.artifacts.trinity.calibrationRef#{value}
pages.artifacts.trinity.dataSnapshotRef#{value}
pages.artifacts.trinity.interventionPriority#{priority}
pages.artifacts.trinity.notes#{value}
pages.artifacts.trinity.objectiveMeta#{target}
pages.artifacts.trinity.registryBundleRef#{value}
pages.composer.inputCostPerMillion#{cost}
pages.composer.outputCostPerMillion#{cost}
pages.composer.selectedProfiles#{available}
pages.composer.selectedProfiles#{selected}
pages.dashboard.durationArtifacts#{duration}
pages.dashboard.promotionMeta#{confidence}
pages.dashboard.runCardMeta#{artifacts}
pages.dashboard.runCardMeta#{duration}
pages.dashboard.sampledRuns#{duration}
pages.dashboard.successRate#{rate}
pages.runs.activeRunAnnouncement#{position}
pages.runs.candidateSimulation.acquisitionRoute#{generation}
pages.runs.confidenceIntervalShort#{confidence}
pages.runs.missingArtifacts#{artifacts}
pages.runs.narrative.ciRange#{level}
pages.runs.narrative.ciRange#{lower}
pages.runs.narrative.ciRange#{upper}
pages.runs.pageCountWithTotal#{total}
pages.runs.pageScope#{limit}
pages.runs.policyDiff.comparatorPageScope#{total}
phase35.explanations.range#{end}
phase35.explanations.range#{start}
phase35.explanations.range#{total}
pages.runs.promotionMeta#{confidence}
pages.runs.qualityFloor#{score}
pages.runs.score#{score}
pages.runs.timelineIndex#{index}
panels.agentPipeline.attempt#{attempt}
panels.dataIntelligence.catalogCandidateMeta#{confidence}
panels.dataIntelligence.discoverCandidateMeta#{confidence}
panels.dataIntelligence.previewMeta#{completeness}
panels.dataIntelligence.previewMeta#{rows}
panels.dataIntelligence.promotionCandidateMeta#{confidence}
panels.dataIntelligence.resolvePlanMeta#{fallbacks}
panels.dataIntelligence.resolvePlanMeta#{quality}
panels.governance.durationMs#{duration}
panels.governance.summaryValues#{blockers}
panels.governance.summaryValues#{info}
panels.governance.summaryValues#{warnings}
panels.reviewCollaboration.activeTarget#{target}
panels.workflow.depthValue#{depth}
phase32.choreography.laneMeta#{duration}
phase32.disputes.meta#{target}
phase32.disputes.openCount#{value}
phase32.disputes.reportedCount#{value}
phase32.freshness.governingLag#{lag}
phase32.freshness.volume#{value}
phase32.telemetry.flagCount#{value}
phase33.cohort.filter#{value}
phase33.cohort.flow#{share}
phase33.identifiability.interval#{lower}
phase33.identifiability.interval#{upper}
phase33.identifiability.weakest#{value}
phase33.sensitivity.eValue#{value}
phase33.sensitivity.explanation.below_threshold#{eValue}
phase33.sensitivity.explanation.below_threshold#{threshold}
phase33.sensitivity.explanation.survives_threshold#{eValue}
phase33.sensitivity.explanation.survives_threshold#{threshold}
phase33.stress.act#{act}
phase34.blockers.embargo#{target}
phase34.blockers.fairness#{target}
phase34.blockers.harm#{target}
phase34.blockers.objection#{target}
phase34.blockers.revocation#{target}
phase34.fairness.calibration#{value}
phase34.fairness.ci#{lower}
phase34.fairness.ci#{upper}
phase34.fairness.ratio#{value}
phase34.fairness.sentinelBody#{ratio}
phase34.fairness.sentinelBody#{threshold}
phase34.fairness.threshold#{value}
phase34.slowReview.dwell#{actual}
phase34.slowReview.dwell#{required}
phase34.slowReview.progress#{completed}
phase34.slowReview.progress#{total}
phase36.onboarding.progress#{completed}
phase36.onboarding.progress#{total}
phase36.onboarding.ttv#{seconds}
shared.a11y.contrastEnforcer.ratioNeeds#{minimum}
shared.a11y.contrastEnforcer.ratioNeeds#{ratio}
shared.charts.common.confidenceIntervalBracketed#{confidence}
shared.charts.common.confidenceIntervalBracketed#{lower}
shared.charts.common.confidenceIntervalBracketed#{upper}
shared.charts.common.confidenceIntervalShort#{confidence}
shared.charts.frequencyDots.outOf#{total}
shared.charts.hypotheticalOutcomePlot.framesPerSecond#{fps}
shared.charts.metaLearner.ate#{value}
shared.charts.quantileDotplot.tailSummary#{p10}
shared.charts.quantileDotplot.tailSummary#{p90}
shared.charts.specificationCurve.summary#{positivePct}
shared.ui.counterfactual.ci95#{interval}
shared.ui.counterfactual.deltaAria#{value}
shared.ui.evidenceCoverageRadar.overall#{percent}
shared.ui.governancePassGrid.statusWithDuration#{durationMs}
shared.ui.lineageGraph.depthValue#{depth}
shared.ui.quantity.aria.withCi95#{lower}
shared.ui.quantity.aria.withCi95#{upper}
shared.ui.quantity.aria.withCi95#{value}
shared.ui.quantity.aria.withoutCi#{value}
shared.ui.quantity.popover.interval#{lower}
shared.ui.quantity.popover.interval#{upper}
shared.ui.reasoningChain.totalDuration#{duration}
shared.ui.trustCalibrationDisplay.actual#{actual}
shared.ui.trustCalibrationDisplay.intervalLabel#{level}
shared.ui.trustCalibrationDisplay.summary#{accuracy}
shared.uncertainty.defaultFraming.confidenceOnly#{confidence}
shared.uncertainty.defaultFraming.range#{confidence}
shared.uncertainty.defaultFraming.range#{lower}
shared.uncertainty.defaultFraming.range#{upper}
whatIf.impact.confidenceInterval#{lower}
whatIf.impact.confidenceInterval#{upper}
whatIf.impact.wasValue#{value}
whatIf.parameterSlider.defaultValue#{value}`
    .split("\n")
    .map((identity) => [
      identity,
      {
        classification: "invariant" as const,
        reason:
          "Adjudicated quantitative use whose wording does not require variable-selected agreement.",
      },
    ]),
);

for (const identity of [
  "features.dashboard.widgets.movedEarlier#{position}",
  "features.dashboard.widgets.movedLater#{position}",
]) {
  NUMERIC_INVARIANT_USE_DECLARATIONS.set(identity, {
    classification: "invariant",
    reason:
      "The live announcement gives the widget's one-based position after an accessible reorder.",
  });
}

NUMERIC_INVARIANT_USE_DECLARATIONS.set(
  "pages.runs.candidateSimulation.acquisitionRoute#{generation}",
  {
    classification: "invariant",
    reason:
      "OverviewTab verifies row.action_generation with Number.isInteger and renders it as an ordinal beside the fixed action-generation label.",
  },
);

for (const [identity, reason] of [
  [
    "pages.artifacts.hteOutcome.resource.estimator#{afterJobs}",
    "HTEOutcomeView renders the observed post-run n_jobs value beside a fixed technical label.",
  ],
  [
    "pages.artifacts.hteOutcome.resource.estimator#{beforeJobs}",
    "HTEOutcomeView renders the observed pre-run n_jobs value beside a fixed technical label.",
  ],
  [
    "pages.artifacts.hteOutcome.resource.joblib#{entryJobs}",
    "HTEOutcomeView renders the joblib entry worker count after the fixed effective-jobs label.",
  ],
  [
    "pages.artifacts.hteOutcome.resource.joblib#{exitJobs}",
    "HTEOutcomeView renders the joblib exit worker count after the fixed effective-jobs label.",
  ],
  [
    "pages.runs.candidateSimulation.acquisitionCurrentOccurrence#{cycle}",
    "OverviewTab renders the typed cycle_index as an ordinal beside its fixed label.",
  ],
  [
    "pages.runs.candidateSimulation.acquisitionNumericalProvenance#{cycle}",
    "OverviewTab renders the typed cycle_index as an ordinal beside its fixed label.",
  ],
  [
    "pages.runs.candidateSimulation.acquisitionRetainedOccurrence#{cycle}",
    "OverviewTab renders the typed cycle_index as an ordinal in an identifier tuple.",
  ],
  [
    "pages.runs.candidateSimulation.attemptSubject#{cycle}",
    "OverviewTab renders the typed cycle_index as an ordinal beside the candidate identifier.",
  ],
  [
    "pages.runs.candidateSimulation.candidateHistoryFrontier#{revision}",
    "OverviewTab renders the integer frontier revision in a fixed technical label.",
  ],
  [
    "pages.runs.candidateSimulation.occurrenceBasis#{cycle}",
    "OverviewTab renders the typed candidate_basis_cycle_index as an ordinal.",
  ],
  [
    "pages.runs.genericCycleSimulation.cycleHistoryEntry#{cycleIndex}",
    "OverviewTab renders the typed cycle_index as an ordinal beside the node reference.",
  ],
  [
    "pages.runs.genericCycleSimulation.effect#{value}",
    "OverviewTab formats the numeric N5 effect with a fixed effect label.",
  ],
  [
    "pages.runs.genericCycleSimulation.horizon#{end}",
    "OverviewTab renders the numeric horizon endpoint in a fixed technical range.",
  ],
  [
    "pages.runs.genericCycleSimulation.horizon#{start}",
    "OverviewTab renders the numeric horizon start in a fixed technical range.",
  ],
  [
    "pages.runs.genericCycleSimulation.horizon#{step}",
    "OverviewTab renders the numeric horizon step after a fixed technical label.",
  ],
  [
    "pages.runs.genericCycleSimulation.jointParentOrders#{orders}",
    "OverviewTab joins checked interaction-order indices in a fixed technical list.",
  ],
  [
    "pages.runs.genericCycleSimulation.jointParentResidual#{step}",
    "OverviewTab renders the numeric N5 step index in a fixed technical label.",
  ],
  [
    "pages.runs.genericCycleSimulation.jointParentResidual#{value}",
    "OverviewTab formats the numeric higher-order residual without a count phrase.",
  ],
  [
    "pages.runs.genericCycleSimulation.outcome#{value}",
    "OverviewTab formats a numeric N5 outcome under its named outcome label.",
  ],
  [
    "pages.runs.genericCycleSimulation.step#{step}",
    "OverviewTab renders the numeric N5 step index beside a fixed label.",
  ],
  [
    "pages.runs.predictiveCalibration.coverageCount#{denominator}",
    "OverviewTab renders the observed denominator as one side of a numeric ratio.",
  ],
  [
    "pages.runs.predictiveCalibration.coverageCount#{numerator}",
    "OverviewTab renders the observed numerator as one side of a numeric ratio.",
  ],
  [
    "panels.agentPipeline.ownerAttemptScope#{attempt}",
    "AgentPipelinePanel renders the numeric ControlJob lease-attempt ordinal.",
  ],
] as const) {
  NUMERIC_INVARIANT_USE_DECLARATIONS.set(identity, {
    classification: "invariant",
    reason,
  });
}

NUMERIC_INVARIANT_USE_DECLARATIONS.set(
  "pages.runs.modelInputUse.frontier#{revision}",
  {
    classification: "invariant",
    reason:
      "RunModelInputUse renders the validated integer frontier_revision beside the fixed revision label.",
  },
);

const E02_CLOSEOUT_NUMERIC_USE_DECLARATIONS = [
  [
    "pages.runs.causal.candidateReport.sourceDeclaredUnit#{scale}",
    "The candidate view renders the validated source-declared scale factor as a numeric value without converting or inferring a unit.",
  ],
  [
    "pages.artifacts.bureaucratic.confidenceInterval#{level}",
    "The export renders the 80 or 95 percent interval level with its percentage sign and fixed label.",
  ],
  [
    "pages.artifacts.readingView.cohortCounts#{losers}",
    "The reading view formats the modeled loser cohort count beside a fixed label.",
  ],
  [
    "pages.artifacts.readingView.cohortCounts#{winners}",
    "The reading view formats the modeled winner cohort count beside a fixed label.",
  ],
  [
    "pages.artifacts.readingView.populationShares#{losers}",
    "The reading view formats the modeled population share in losing cohorts as a percentage beside a fixed label.",
  ],
  [
    "pages.artifacts.readingView.populationShares#{winners}",
    "The reading view formats the modeled population share in winning cohorts as a percentage beside a fixed label.",
  ],
  [
    "pages.dashboard.sampleScopePartial#{total}",
    "DashboardPage displays the reported total as a denominator. The displayed run noun agrees with the sample count.",
  ],
  [
    "pages.evidence.estimatedDatasets#{value}",
    "The connector table shows the localized estimated count beside a fixed inventory label.",
  ],
  [
    "pages.evidence.knownDatasets#{value}",
    "The connector table shows the localized observed count beside a fixed inventory label.",
  ],
  [
    "pages.runs.predictiveCalibration.selectedOutcomeLevel#{observed}",
    "OverviewTab interpolates the observed outcome metric scalar in a fixed label.",
  ],
  [
    "shared.a11y.contrastEnforcer.truncation#{shown}",
    "ContrastEnforcer displays the checked count of visible findings before truncation.",
  ],
  [
    "shared.a11y.contrastEnforcer.truncation#{total}",
    "ContrastEnforcer displays the total finding count in the fixed truncation summary.",
  ],
  [
    "shared.charts.common.barDescription#{value}",
    "BarChart reports the largest finite value with the same three decimals as its accessible table.",
  ],
  [
    "shared.charts.forestPlot.descriptionWithReference#{above}",
    "ForestPlot presents the count above the supplied reference next to a fixed comparison label.",
  ],
  [
    "shared.charts.forestPlot.descriptionWithReference#{atOrBelow}",
    "ForestPlot presents the count at or below the supplied reference next to a fixed comparison label.",
  ],
  [
    "shared.charts.uncertaintyBand.scalarDescription#{level}",
    "The scalar chart reports the supplied interval level as a localized percentage, with no inferred level.",
  ],
  [
    "shared.charts.uncertaintyBand.scalarDescription#{lower}",
    "The scalar chart uses the displayed lower bound and its precision in the accessible interval.",
  ],
  [
    "shared.charts.uncertaintyBand.scalarDescription#{upper}",
    "The scalar chart uses the displayed upper bound and its precision in the accessible interval.",
  ],
  [
    "shared.charts.uncertaintyBand.scalarDescription#{value}",
    "The scalar chart uses the displayed point estimate and its precision in the accessible interval.",
  ],
] as const;
for (const [identity, reason] of [
  ...E02_CLOSEOUT_NUMERIC_USE_DECLARATIONS,
  ...V32_NUMERIC_USE_DECLARATIONS,
]) {
  NUMERIC_INVARIANT_USE_DECLARATIONS.set(identity, {
    classification: "invariant",
    reason,
  });
}

const NUMERIC_INVARIANT_USE_KEY_SET_SHA256 =
  "097a86845f71728c5a1c5169949e3ffbd71825d2c13faaa641e3de14214ec9a4";

const NUMERIC_AGREEMENT_COHORT_DECLARATIONS = new Map<
  string,
  NumericUseDeclaration
>([
  [
    "pages.runs.causal.candidateReport.confidenceInterval#{level}",
    {
      classification: "invariant",
      reason:
        "Reported confidence level is a numeric label, not a counted noun.",
    },
  ],
  [
    "causal.pipeline.stageProgress#{total}",
    {
      classification: "invariant",
      reason:
        "Progress numerator and denominator each use a separate stage label.",
    },
  ],
  [
    "common.lineageGraph.threshold#{nodes}",
    {
      classification: "pluralized",
      reason: "Node count selects both noun and Ukrainian verb agreement.",
    },
  ],
  [
    "pages.artifacts.trinity.bindingSummary#{bindings}",
    {
      classification: "invariant",
      reason: "Independent binding and parameter axes use compact labels.",
    },
  ],
  [
    "pages.artifacts.trinity.bindingSummary#{parameters}",
    {
      classification: "invariant",
      reason: "Independent binding and parameter axes use compact labels.",
    },
  ],
  [
    "pages.dashboard.narrativeAttentionBody#{blocked}",
    {
      classification: "pluralized",
      reason:
        "Blocked count selects the packet agreement independently of the run count.",
    },
  ],
  [
    "pages.dashboard.narrativeEvidenceBody#{docs}",
    {
      classification: "invariant",
      reason: "Independent document and promotion quantities use labels.",
    },
  ],
  [
    "pages.dashboard.narrativeEvidenceBody#{promotions}",
    {
      classification: "invariant",
      reason: "Independent document and promotion quantities use labels.",
    },
  ],
  [
    "pages.dashboard.narrativeThroughputBody#{success}",
    {
      classification: "invariant",
      reason:
        "Independent success and total axes use metric labels instead of a plural cross-product.",
    },
  ],
  [
    "pages.dashboard.narrativeThroughputBody#{total}",
    {
      classification: "invariant",
      reason:
        "Independent success and total axes use metric labels instead of a plural cross-product.",
    },
  ],
  [
    "pages.evidence.runContextSummary#{needs}",
    {
      classification: "invariant",
      reason: "Four independent run-context quantities use compact labels.",
    },
  ],
  [
    "pages.evidence.runContextSummary#{plans}",
    {
      classification: "invariant",
      reason: "Four independent run-context quantities use compact labels.",
    },
  ],
  [
    "pages.evidence.runContextSummary#{promotions}",
    {
      classification: "invariant",
      reason: "Four independent run-context quantities use compact labels.",
    },
  ],
  [
    "pages.evidence.runContextSummary#{artifacts}",
    {
      classification: "invariant",
      reason: "Four independent run-context quantities use compact labels.",
    },
  ],
  [
    "pages.runs.evidenceSummary#{plans}",
    {
      classification: "invariant",
      reason: "Independent plan and promotion counts use labels.",
    },
  ],
  [
    "pages.runs.evidenceSummary#{promotions}",
    {
      classification: "invariant",
      reason: "Independent plan and promotion counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.focusSummary#{needs}",
    {
      classification: "invariant",
      reason: "Three independent focus-summary counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.focusSummary#{plans}",
    {
      classification: "invariant",
      reason: "Three independent focus-summary counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.focusSummary#{promotions}",
    {
      classification: "invariant",
      reason: "Three independent focus-summary counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.lastDiscoverSummary#{docs}",
    {
      classification: "invariant",
      reason: "Independent document and candidate counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.lastDiscoverSummary#{candidates}",
    {
      classification: "invariant",
      reason: "Independent document and candidate counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.resolvedSummary#{plans}",
    {
      classification: "invariant",
      reason: "Independent plan and candidate counts use labels.",
    },
  ],
  [
    "panels.dataIntelligence.resolvedSummary#{candidates}",
    {
      classification: "invariant",
      reason: "Independent plan and candidate counts use labels.",
    },
  ],
  [
    "phase32.choreography.artifacts#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after an artifact label.",
    },
  ],
  [
    "phase32.choreography.laneMeta#{events}",
    {
      classification: "invariant",
      reason: "Event count is compact metadata beside a preformatted duration.",
    },
  ],
  [
    "phase32.connectors.datasets#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after a dataset label.",
    },
  ],
  [
    "phase32.connectors.facts#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after a connector-facts label.",
    },
  ],
  [
    "phase32.connectors.profiles#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after a profiles label.",
    },
  ],
  [
    "phase32.freshness.derivedFacts#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after a derived-facts label.",
    },
  ],
  [
    "phase33.identifiability.impactMeta#{quantities}",
    {
      classification: "invariant",
      reason: "Independent quantity and policy axes use labels.",
    },
  ],
  [
    "phase33.identifiability.impactMeta#{policies}",
    {
      classification: "invariant",
      reason: "Independent quantity and policy axes use labels.",
    },
  ],
  [
    "phase33.stress.summary#{blocked}",
    {
      classification: "invariant",
      reason: "Independent block and warning tallies use labels.",
    },
  ],
  [
    "phase33.stress.summary#{warned}",
    {
      classification: "invariant",
      reason: "Independent block and warning tallies use labels.",
    },
  ],
  [
    "phase34.approval.blocked#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after an approval-block label.",
    },
  ],
  [
    "phase34.auditTrail#{value}",
    {
      classification: "invariant",
      reason: "Generic value is rendered after an audit-event label.",
    },
  ],
  [
    "phase34.blockers.slowReview#{target}",
    {
      classification: "pluralized",
      reason: "This target use is a section count and selects noun agreement.",
    },
  ],
  [
    "shared.charts.quantileDotplot.tailSummary#{bins}",
    {
      classification: "pluralized",
      reason: "Bin count selects the equal-probability-dot noun form.",
    },
  ],
]);

for (const [identity, reason] of [
  [
    "pages.artifacts.monograph.legalCountsComplete#{claim_count}",
    "The verified-claim count follows a fixed report metric label and does not select noun agreement.",
  ],
  [
    "pages.artifacts.monograph.legalCountsComplete#{cycle_count}",
    "The completed-cycle count follows a fixed report metric label and does not select noun agreement.",
  ],
  [
    "pages.artifacts.monograph.legalClaimCountOnly#{claim_count}",
    "The verified-claim count follows a fixed report metric label and does not select noun agreement.",
  ],
  [
    "pages.artifacts.monograph.legalCycleCountOnly#{cycle_count}",
    "The completed-cycle count follows a fixed report metric label and does not select noun agreement.",
  ],
  [
    "sourceClaims.revision#{revision}",
    "SourceClaimsPanel displays a validated positive source revision after a fixed label, not as a counted noun.",
  ],
] as const) {
  NUMERIC_INVARIANT_USE_DECLARATIONS.set(identity, {
    classification: "invariant",
    reason,
  });
}

// These acquisition axes come from the owner projection, independently of
// their wording: each agreeing variable must own its own cardinal selector.
for (const [identity, classification, reason] of [
  [
    "pages.cycleBoard.acquisition.backlog.scoreCoverage#{scored}",
    "invariant",
    "Reported-score numerator is displayed as a numeral in a fixed coverage label.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.scoreCoverage#{total}",
    "invariant",
    "Queue denominator is displayed as a numeral in a fixed coverage label.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.scoreCoverage#{unavailable}",
    "invariant",
    "Unavailable-score count is displayed as a numeral in a fixed coverage label.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.tiedScoreGroups#{tiedGroupCount}",
    "pluralized",
    "Tie-group count selects the singular or plural equal-score-group noun phrase.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.zeroScoreBasis#{confidenceCount}",
    "pluralized",
    "Zero binding-confidence numerator selects the predicate independently of total.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.zeroScoreBasis#{scoreCount}",
    "pluralized",
    "Zero ranking-score numerator selects the predicate independently of total.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.zeroScoreBasis#{total}",
    "pluralized",
    "Backlog denominator selects both counted metric nouns independently of the numerators.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.demandSplit#{demandOne}",
    "pluralized",
    "Count of route-demand-1.0 rows selects the row noun.",
  ],
  [
    "pages.cycleBoard.acquisition.backlog.demandSplit#{demandTwo}",
    "pluralized",
    "Count of route-demand-2.0 rows selects the row noun independently.",
  ],
  [
    "pages.cycleBoard.acquisition.quarantine.counts#{admitted}",
    "invariant",
    "Admitted is a status predicate without a counted noun in either active locale.",
  ],
  [
    "pages.cycleBoard.acquisition.quarantine.counts#{raw}",
    "pluralized",
    "Raw-response cardinality selects the response noun.",
  ],
] as const) {
  NUMERIC_AGREEMENT_COHORT_DECLARATIONS.set(identity, {
    classification,
    reason,
  });
}

const NUMERIC_AGREEMENT_COHORT_KEY_SET_SHA256 =
  "050280d9b23b938ff7ff7304b574c8bb2e1495380cc5692436e7bf11844de61f";

function mergeNumericUseDeclarations(
  ...declarationSets: ReadonlyMap<string, NumericUseDeclaration>[]
): Map<string, NumericUseDeclaration> {
  const declarations = new Map<string, NumericUseDeclaration>();

  for (const declarationSet of declarationSets) {
    for (const [identity, declaration] of declarationSet) {
      if (declarations.has(identity)) {
        throw new Error(`Duplicate quantitative-use declaration: ${identity}`);
      }
      declarations.set(identity, declaration);
    }
  }

  return declarations;
}

NUMERIC_INVARIANT_USE_DECLARATIONS.set(
  "causal.canvas.svgAccessibleName#{edges}",
  {
    classification: "invariant",
    reason:
      "The edge tally follows a fixed label, independent of the node count.",
  },
);

const QUANTITATIVE_USE_DECLARATIONS = mergeNumericUseDeclarations(
  NUMERIC_AGREEMENT_COHORT_DECLARATIONS,
  NUMERIC_INVARIANT_USE_DECLARATIONS,
  POLICY_REVISION_BASIS_NUMERIC_USE_DECLARATIONS,
);

const QUANTITATIVE_USE_DECLARATION_KEY_SET_SHA256 =
  "df529e4776999101e58076cd5aaa9ca36930dba47e596565d417ba1665c83153";

const RU_HTML_ADDITIONS = new Set([
  "epochChrome.decisionValidityStatus.active",
  "epochChrome.decisionValidityStatus.reissued",
  "epochChrome.decisionValidityStatus.requires_human_review",
  "epochChrome.decisionValidityStatus.review_required",
  "epochChrome.decisionValidityStatus.revoked",
  "epochChrome.decisionValidityStatus.stale",
  "epochChrome.decisionValidityStatus.superseded",
  "epochChrome.decisionValidityStatus.warning",
  "epochChrome.decisionValidityStatus.withdrawn",
  "epochChrome.unrecognizedDecisionValidityStatus",
  "pages.artifacts.bureaucratic.appendices",
  "pages.artifacts.bureaucratic.blockOrigin",
  "pages.artifacts.bureaucratic.manifestProfileNotEstablished",
  "pages.artifacts.bureaucratic.supplementaryMaterials",
  "pages.artifacts.bureaucratic.templateReviewStatus.approved",
  "pages.artifacts.bureaucratic.templateReviewStatus.pending_external_review",
  "pages.artifacts.bureaucratic.templateReviewStatus.rejected",
  "pages.artifacts.bureaucratic.templateReviewStatus.unrecognized",
  "pages.artifacts.bureaucratic.templateReviewStatusLabel",
]);
const RU_HTML_ADDITION_VALUES =
  "bd94a7b0daaba50643545015ae5bf3ddbd2b4f1a3ea12a150c784ade64d258b2";

const LEGACY_CONTINUITY_RU_KEY_COUNT = 2485;
const LEGACY_CONTINUITY_RU_KEY_SET_SHA256 =
  "246672ca2e2a483b99142b0b00b6918ff66519b16a5963a0cdc52c9b55a88de0";
// Russian run, report, and dispute wording is pinned with the legacy value cohort.
const LEGACY_CONTINUITY_RU_LEAF_VALUE_SHA256 =
  "1aac6726447b034f7378ec775351a828e5326b09c8b7f5e46b7881a044e097c9";
const RU_E02_EXTENSION_ROOTS = [
  "common.admissionRecovery",
  "pages.composer.dataSource.profileSha256",
  "pages.composer.dataSource.profileSelectorLegacy",
  "pages.composer.dataSource.profileSelectorInvalid",
  "pages.composer.dataSource.profileSelectorRequiresView",
  "pages.composer.placeholders.manifestProfile",
  "pages.composer.predictiveInputs",
  "pages.composer.candidateExperiment",
  "pages.composer.runBudgetScope",
  "pages.runs.genericCycleSimulation",
  "pages.runs.report.paper.fields.startedAt",
  "pages.runs.report.paper.fields.finishedAt",
  "pages.runs.predictiveCalibration",
  "pages.runs.candidateSimulation.candidateHistoryBasis",
  "pages.runs.candidateSimulation.candidateHistoryFrontier",
  "pages.runs.candidateSimulation.candidateHistoryComparison",
  "pages.runs.candidateSimulation.candidateHistoryProvenance",
  "pages.runs.candidateSimulation.candidateHistoryCheap",
  "pages.runs.candidateSimulation.candidateHistoryScope",
  "pages.runs.candidateSimulation.candidateHistorySimulation",
  "pages.runs.candidateSimulation.candidateCurrentTitle",
  "pages.runs.candidateSimulation.candidateCurrentScope",
  "pages.runs.candidateSimulation.candidateCurrentUnavailable",
  "pages.runs.candidateSimulation.candidateCurrentHash",
  "pages.runs.candidateSimulation.occurrenceBasis",
  "pages.runs.candidateSimulation.occurrenceHistorical",
  "pages.runs.candidateSimulation.occurrenceCurrent",
  "pages.runs.candidateSimulation.attemptHistoryTitle",
  "pages.runs.candidateSimulation.attemptHistoryScope",
  "pages.runs.candidateSimulation.attemptSubject",
  "pages.runs.candidateSimulation.attemptStatuses",
  "pages.runs.candidateSimulation.attemptBasis",
  "pages.runs.candidateSimulation.retainedAfterFailure",
  "pages.runs.candidateSimulation.capacityStop",
  "pages.runs.candidateSimulation.cycleIncomplete",
  "pages.runs.candidateSimulation.failedStage",
  "pages.runs.candidateSimulation.valueProjectionStage",
  "pages.runs.candidateSimulation.revisionStage",
  "pages.runs.candidateSimulation.acquisitionRetainedExplanation",
  "pages.runs.candidateSimulation.acquisitionAdmittedSource",
  "pages.runs.candidateSimulation.acquisitionRetainedSource",
  "pages.runs.candidateSimulation.acquisitionRetainedCandidate",
  "pages.runs.candidateSimulation.acquisitionRetainedOccurrence",
  "pages.runs.candidateSimulation.acquisitionRetentionDecision",
  "pages.runs.candidateSimulation.acquisitionSourceReaction",
  "pages.runs.candidateSimulation.acquisitionOriginObserved",
  "pages.runs.candidateSimulation.acquisitionOriginVerified",
  "pages.runs.candidateSimulation.acquisitionJoinStatus",
  "pages.runs.candidateSimulation.acquisitionCurrentOccurrence",
  "pages.runs.candidateSimulation.acquisitionSelectedSimulation",
  "pages.runs.candidateSimulation.acquisitionCheapConsequences",
  "pages.runs.candidateSimulation.acquisitionCheapGrounding",
  "pages.runs.candidateSimulation.acquisitionCheapValue",
  "pages.runs.candidateSimulation.acquisitionCheapAction",
  "pages.runs.candidateSimulation.acquisitionNumericalProvenance",
  "pages.runs.candidateSimulation.acquisitionModelRevision",
  "pages.runs.candidateSimulation.acquisitionModelDecision",
  "pages.runs.candidateSimulation.acquisitionOutcomeRevision",
  "pages.runs.candidateSimulation.acquisitionHistoryLimited",
  "pages.runs.candidateSimulation.acquisitionHistoryPartial",
  "pages.runs.modelInputUse",
  "pages.runs.workflowTimelineFallback",
  "pages.runs.workflowLimitationStatusNotReported",
  "pages.runs.profileLineage",
  "pages.evidence.profileSelection",
  "pages.artifacts.contentFields.canonReadStatus",
  "pages.artifacts.distributionalHistogram",
  "pages.artifacts.predictiveCoverage",
  "pages.artifacts.readingView.cohortCounts",
  "pages.artifacts.readingView.cohortShareBasis",
  "pages.artifacts.readingView.cohortShareBasisUnknown",
  "pages.artifacts.readingView.populationShares",
  "pages.artifacts.readingView.populationSharesBasis",
  "pages.artifacts.readingView.populationSharesBasisUnknown",
  "pages.artifacts.schemaFields.canonReadStatus",
  "pages.artifacts.bureaucratic.templateReviewCurrentness",
  "pages.artifacts.viewers.reportedLegalStatus",
  "pages.artifacts.hteOutcome",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasis",
  "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown",
  "panels.agentPipeline.reportedCost",
  "panels.agentPipeline.estimatedCost",
  "panels.agentPipeline.reuseEvents",
  "panels.agentPipeline.ownerAttemptScope",
  "panels.agentPipeline.eventCostNotAttributed",
  "panels.agentPipeline.ownerAttemptUnknown",
  "panels.agentPipeline.unattributedCostEvents",
  "panels.agentPipeline.unassignedAttemptScope",
  "panels.agentPipeline.unattributedCostScalars",
  "panels.agentPipeline.unassignedScalarScope",
  "panels.agentPipeline.preAdmissionAttempt",
  "panels.agentPipeline.controlJobAttempt",
  "panels.agentPipeline.rawDetailsNotEstablished",
  "shared.ui.trustView.profileBindingNotEstablished",
  "shared.ui.trustView.genericBindingNotice",
  "shared.ui.trustView.selectedProfile",
  "shared.ui.trustView.selectedArtifact",
  "shared.ui.trustView.profileOrigin",
  "shared.ui.trustView.sourceRun",
  "shared.ui.trustView.profileBindingStatus",
  "shared.ui.trustView.profileLineage",
  "shared.ui.trustView.profileBindingFollowOnGeneric",
  "shared.ui.trustView.profileBindingExportGeneric",
  "conditionalTransport",
  "runHte",
  // Additive UI keys are pinned as E02 extensions. Keep flat Native continuation
  // roots exact so unrelated legacy labels remain in the continuity digest.
  "pages.cycleBoard.acquisition.action.requestAdmissionReview",
  "pages.cycleBoard.acquisition.route.costBasisRecord",
  "pages.cycleBoard.acquisition.route.historicalCostBasis",
  "pages.cycleBoard.acquisition.route.historicalCostDisclosure",
  "pages.cycleBoard.acquisition.route.historicalEstimate",
  "pages.cycleBoard.acquisition.route.historicalNotOffer",
  "pages.cycleBoard.acquisition.route.priorPaidInput",
  "pages.cycleBoard.acquisition.route.statusNotEstablished",
  "pages.runs.report.humanDecision.submission",
  "pages.runs.candidateSimulation.modelInputContinuationBlockers",
  "pages.runs.candidateSimulation.modelInputContinuationBoundary",
  "pages.runs.candidateSimulation.modelInputContinuationLimitations",
  "pages.runs.candidateSimulation.modelInputContinuationNoBlockers",
  "pages.runs.candidateSimulation.modelInputContinuationResultRef",
  "pages.runs.candidateSimulation.modelInputContinuationScope",
  "pages.runs.candidateSimulation.modelInputContinuationSimulation",
  "pages.runs.candidateSimulation.modelInputContinuationTitle",
  "phase32.disputes.reportedCount",
  "phase32.disputes.openedAt",
  "phase32.disputes.reportedAt",
] as const;
const RU_E02_EXTENSION_KEY_COUNT = 484;
const RU_E02_EXTENSION_KEY_SET_SHA256 =
  "138fa009bbef773e4fd420a4360b4e636129dcc905efcbbbfa9c261b5da33fd6";
const RU_E02_EXTENSION_VALUE_SHA256 =
  "ab9c44b401ce97009c19ffffe19e9effeaeef443de3b190ec5f5c6092dd9c742";

function isBaselineRuE02ExtensionPath(path: string): boolean {
  return (
    !isV32ActiveLocalePath(path) &&
    !E02_CLOSEOUT_LOCALE_KEYS.has(path) &&
    !PROGRAM_PLANNING_KEYS.has(path) &&
    RU_E02_EXTENSION_ROOTS.some(
      (root) => path === root || path.startsWith(`${root}.`),
    )
  );
}

function collectCountMessages(
  value: unknown,
  prefix = "",
): Array<[path: string, message: string]> {
  if (typeof value !== "object" || value == null || Array.isArray(value)) {
    return [];
  }

  return Object.entries(value as Catalog).flatMap(([key, nested]) => {
    const path = prefix ? `${prefix}.${key}` : key;

    if (typeof nested === "string") {
      return nested.includes("{count") ? [[path, nested]] : [];
    }

    return collectCountMessages(nested, path);
  });
}

function collectLeafPairs(
  value: unknown,
  prefix = "",
): Array<[path: string, value: unknown]> {
  if (typeof value !== "object" || value == null || Array.isArray(value)) {
    return prefix ? [[prefix, value]] : [];
  }

  return Object.entries(value as Catalog).flatMap(([key, nested]) =>
    collectLeafPairs(nested, prefix ? `${prefix}.${key}` : key),
  );
}

function isValidPluralMessage(message: string): boolean {
  if (!isPluralMessage(message)) {
    return false;
  }

  try {
    new IntlMessageFormat(message, "en-US");
    return true;
  } catch {
    return false;
  }
}

function collectUnjustifiedCountMessages(
  catalog: unknown,
  exemptions: ReadonlyMap<string, string> = COUNT_MESSAGE_ALLOWLIST,
): string[] {
  return collectCountMessages(catalog)
    .filter(([path, message]) =>
      isPluralMessage(message)
        ? !isValidPluralMessage(message)
        : !exemptions.get(path)?.trim(),
    )
    .map(([path]) => path)
    .sort(comparePaths);
}

function getMessage(catalog: Catalog, path: string): string {
  const message = path.split(".").reduce<unknown>((value, key) => {
    return typeof value === "object" && value != null && !Array.isArray(value)
      ? (value as Catalog)[key]
      : undefined;
  }, catalog);

  if (typeof message !== "string") {
    throw new Error(`Expected ${path} to resolve to a message.`);
  }

  return message;
}

type MessageAstElement = ReturnType<IntlMessageFormat["getAst"]>[number];
const NUMBER_ARGUMENT_AST_TYPE: MessageAstElement["type"] = 2;
const VARIABLE_VALUE_AST_TYPES = new Set<MessageAstElement["type"]>([
  1, 2, 3, 4,
]);

type MessageVariableScan = {
  uses: Array<[path: string, variable: string]>;
  explicitNumericUseKeys: string[];
  parseFailurePaths: string[];
};

function collectAstVariables(
  elements: MessageAstElement[],
  variables = new Set<string>(),
  explicitNumericVariables = new Set<string>(),
): Set<string> {
  for (const element of elements) {
    if (VARIABLE_VALUE_AST_TYPES.has(element.type) && "value" in element) {
      variables.add(element.value);
      if (element.type === NUMBER_ARGUMENT_AST_TYPE) {
        explicitNumericVariables.add(element.value);
      }
      continue;
    }
    if ("options" in element) {
      variables.add(element.value);
      if ("pluralType" in element) {
        explicitNumericVariables.add(element.value);
      }
      for (const option of Object.values(element.options)) {
        collectAstVariables(option.value, variables, explicitNumericVariables);
      }
      continue;
    }
    if ("children" in element) {
      collectAstVariables(
        element.children,
        variables,
        explicitNumericVariables,
      );
    }
  }

  return variables;
}

function collectMessageVariables(
  catalog: unknown,
  intlLocale: string,
): MessageVariableScan {
  const uses: Array<[path: string, variable: string]> = [];
  const explicitNumericUseKeys: string[] = [];
  const parseFailurePaths: string[] = [];

  for (const [path, message] of collectLeafPairs(catalog)) {
    if (typeof message !== "string" || !message.includes("{")) {
      continue;
    }
    try {
      const ast = new IntlMessageFormat(message, intlLocale).getAst();
      const explicitNumericVariables = new Set<string>();
      for (const variable of collectAstVariables(
        ast,
        new Set<string>(),
        explicitNumericVariables,
      )) {
        if (variable !== "count") {
          uses.push([path, variable]);
          if (explicitNumericVariables.has(variable)) {
            explicitNumericUseKeys.push(`${path}#{${variable}}`);
          }
        }
      }
    } catch {
      parseFailurePaths.push(path);
    }
  }

  return {
    uses: [
      ...new Map(uses.map((use) => [`${use[0]}#{${use[1]}}`, use])).values(),
    ].sort(([leftPath, leftVariable], [rightPath, rightVariable]) =>
      comparePaths(
        `${leftPath}#{${leftVariable}}`,
        `${rightPath}#{${rightVariable}}`,
      ),
    ),
    explicitNumericUseKeys: [...new Set(explicitNumericUseKeys)].sort(
      comparePaths,
    ),
    parseFailurePaths: [...new Set(parseFailurePaths)].sort(comparePaths),
  };
}

function collectVariableKindDeclarationFailures(
  catalog: unknown,
  locale: string,
  numericDeclarations: ReadonlyMap<string, string> = NUMERIC_VARIABLE_REASONS,
  nonNumericDeclarations: ReadonlyMap<
    string,
    string
  > = NON_NUMERIC_VARIABLE_REASONS,
): string[] {
  const intlLocale = locale === "uk" ? "uk-UA" : "en-US";
  const scan = collectMessageVariables(catalog, intlLocale);
  const explicitNumericUseKeySet = new Set(scan.explicitNumericUseKeys);

  return [
    ...scan.parseFailurePaths.map(
      (path) => `${locale}:${path}:message_parse_failed`,
    ),
    ...scan.uses.flatMap(([path, variable]) => {
      const identity = `${path}#{${variable}}`;
      const numericReason = numericDeclarations.get(variable);
      const nonNumericReason = nonNumericDeclarations.get(variable);
      const declaredNumeric = numericDeclarations.has(variable);
      const declaredNonNumeric = nonNumericDeclarations.has(variable);

      if (!declaredNumeric && !declaredNonNumeric) {
        return [`${locale}:${identity}:variable-kind-undeclared`];
      }
      if (declaredNumeric && declaredNonNumeric) {
        return [`${locale}:${identity}:variable-kind-conflict`];
      }
      if (!(numericReason ?? nonNumericReason)?.trim()) {
        return [`${locale}:${identity}:variable-kind-reason-missing`];
      }
      if (declaredNonNumeric && explicitNumericUseKeySet.has(identity)) {
        return [`${locale}:${identity}:numeric-kind-conflict`];
      }
      return [];
    }),
  ].sort(comparePaths);
}

type NumericVariableAstEvidence = {
  owningCardinalPluralSelectors: number;
  owningCardinalPluralCategories: string[][];
  rawOccurrences: Array<{ underOwningCardinalPlural: boolean }>;
};

function inspectNumericVariableAst(
  elements: MessageAstElement[],
  variable: string,
  underOwningCardinalPlural = false,
  evidence: NumericVariableAstEvidence = {
    owningCardinalPluralSelectors: 0,
    owningCardinalPluralCategories: [],
    rawOccurrences: [],
  },
): NumericVariableAstEvidence {
  elements.forEach((element) => {
    if ("options" in element && "pluralType" in element) {
      const ownsVariable =
        element.value === variable && element.pluralType === "cardinal";
      if (ownsVariable) {
        evidence.owningCardinalPluralSelectors += 1;
        evidence.owningCardinalPluralCategories.push(
          Object.keys(element.options),
        );
      } else if (element.value === variable) {
        evidence.rawOccurrences.push({ underOwningCardinalPlural });
      }
      for (const option of Object.values(element.options)) {
        inspectNumericVariableAst(
          option.value,
          variable,
          underOwningCardinalPlural || ownsVariable,
          evidence,
        );
      }
      return;
    }

    if ("options" in element) {
      if (element.value === variable) {
        evidence.rawOccurrences.push({ underOwningCardinalPlural });
      }
      for (const option of Object.values(element.options)) {
        inspectNumericVariableAst(
          option.value,
          variable,
          underOwningCardinalPlural,
          evidence,
        );
      }
      return;
    }

    if ("children" in element) {
      inspectNumericVariableAst(
        element.children,
        variable,
        underOwningCardinalPlural,
        evidence,
      );
      return;
    }

    if (
      VARIABLE_VALUE_AST_TYPES.has(element.type) &&
      "value" in element &&
      element.value === variable
    ) {
      evidence.rawOccurrences.push({
        underOwningCardinalPlural,
      });
    }
  });

  return evidence;
}

function parseNumericUseIdentity(
  identity: string,
): [path: string, variable: string] | undefined {
  const markerIndex = identity.lastIndexOf("#{");
  if (markerIndex < 1 || !identity.endsWith("}")) {
    return undefined;
  }

  const path = identity.slice(0, markerIndex);
  const variable = identity.slice(markerIndex + 2, -1);
  return variable ? [path, variable] : undefined;
}

const NON_NUMERIC_VARIABLE_USE_DECLARATIONS = new Map<string, string>([
  [
    POLICY_REVISION_RULE_REVISION_USE,
    "CalculationBasis displays the source rule_revision string as a revision label.",
  ],
  [
    "pages.runs.causal.candidateReport.sourceDeclaredUnit#{unit}",
    "The candidate view renders the exact source-declared outcome unit as display text.",
  ],
  [
    "pages.artifacts.distributionalHistogram.priceBase#{value}",
    "DistributionalHistogramPreview passes the schema-validated price-base label as display text.",
  ],
  [
    "pages.artifacts.readingView.cohortShareBasis#{share}",
    "MonographLayout passes the localized cohort share as a formatted display string.",
  ],
  [
    "pages.artifacts.readingView.cohortShareBasisUnknown#{share}",
    "MonographLayout passes the localized cohort share as a formatted display string.",
  ],
  [
    "pages.artifacts.readingView.populationSharesBasis#{winners}",
    "MonographLayout passes the formatted winner share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.readingView.populationSharesBasis#{losers}",
    "MonographLayout passes the formatted loser share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.readingView.populationSharesBasisUnknown#{winners}",
    "MonographLayout passes the formatted winner share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.readingView.populationSharesBasisUnknown#{losers}",
    "MonographLayout passes the formatted loser share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{winners}",
    "DistributionalPanel passes the formatted winner share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{losers}",
    "DistributionalPanel passes the formatted loser share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown#{winners}",
    "DistributionalPanel passes the formatted winner share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.simulation.distributionalPanel.populationShareBasisUnknown#{losers}",
    "DistributionalPanel passes the formatted loser share, not its underlying quantity.",
  ],
  [
    "pages.artifacts.bureaucratic.confidenceInterval#{lower}",
    "The bureaucratic export supplies a locale-formatted lower bound string.",
  ],
  [
    "pages.artifacts.bureaucratic.confidenceInterval#{upper}",
    "The bureaucratic export supplies a locale-formatted upper bound string.",
  ],
  [
    "pages.artifacts.decisionCard.causalReportEstimate#{value}",
    "DecisionCardView supplies the locale-formatted point estimate string.",
  ],
  [
    "pages.runs.candidateSimulation.attemptBasis#{attempt}",
    "OverviewTab supplies attempt_ref, an opaque reference rather than an ordinal attempt count.",
  ],
  [
    "pages.runs.candidateSimulation.attemptStatuses#{value}",
    "OverviewTab supplies value_status, a categorical status rather than a numeric value.",
  ],
  [
    "pages.runs.candidateSimulation.candidateHistoryBasis#{selected}",
    "OverviewTab supplies selected_basis_provenance, a provenance label rather than a selected-item count.",
  ],
  [
    "pages.runs.candidateSimulation.candidateHistoryCheap#{value}",
    "OverviewTab supplies value_status, a categorical status rather than a numeric value.",
  ],
  [
    "pages.runs.genericCycleSimulation.cycleHistorySignals#{blockers}",
    "OverviewTab joins blocker reason codes; the displayed list is not a blocker tally.",
  ],
  [
    "pages.runs.genericCycleSimulation.cycleHistorySignals#{value}",
    "OverviewTab supplies value_status, a categorical status rather than a numeric value.",
  ],
  [
    "pages.runs.genericCycleSimulation.jointParentAuthoredComposition#{selected}",
    "OverviewTab supplies n8_selected_member_relationship, a relationship label rather than a profile count.",
  ],
  [
    "pages.runs.predictiveCalibration.selectedOutcomeLevel#{target}",
    "OverviewTab supplies the model outcome variable identifier.",
  ],
  [
    "shared.charts.uncertaintyBand.reportedBounds#{lower}",
    "MetricsPanel supplies a locale-formatted lower bound string.",
  ],
  [
    "shared.charts.uncertaintyBand.reportedBounds#{upper}",
    "MetricsPanel supplies a locale-formatted upper bound string.",
  ],
]);

function collectNumericUseDeclarationFailures(
  catalog: unknown,
  locale: string,
  intlLocale: string,
  declarations: ReadonlyMap<
    string,
    NumericUseDeclaration
  > = QUANTITATIVE_USE_DECLARATIONS,
): string[] {
  const failures: string[] = [];
  const scan = collectMessageVariables(catalog, intlLocale);
  const parseFailurePathSet = new Set(scan.parseFailurePaths);
  const actualUseKeys = scan.uses
    .filter(
      ([path, variable]) =>
        NUMERIC_VARIABLE_REASONS.has(variable) &&
        !NON_NUMERIC_VARIABLE_USE_DECLARATIONS.has(`${path}#{${variable}}`),
    )
    .map(([path, variable]) => `${path}#{${variable}}`);
  const actualUseKeySet = new Set(actualUseKeys);

  for (const path of scan.parseFailurePaths) {
    failures.push(`${locale}:${path}:message_parse_failed`);
  }

  for (const identity of actualUseKeys) {
    if (!declarations.has(identity)) {
      failures.push(`${locale}:${identity}:declaration_missing`);
    }
  }

  for (const [identity, declaration] of declarations) {
    const parsedIdentity = parseNumericUseIdentity(identity);
    if (!parsedIdentity) {
      failures.push(`${locale}:${identity}:declaration_identity_invalid`);
      continue;
    }

    const [path, variable] = parsedIdentity;
    const failureIdentity = `${locale}:${identity}`;

    if (parseFailurePathSet.has(path)) {
      continue;
    }
    if (!NUMERIC_VARIABLE_REASONS.has(variable)) {
      failures.push(`${failureIdentity}:numeric_variable_undeclared`);
      continue;
    }
    if (!actualUseKeySet.has(identity)) {
      failures.push(`${failureIdentity}:declaration_stale`);
      continue;
    }
    if (typeof declaration.reason !== "string" || !declaration.reason.trim()) {
      failures.push(`${failureIdentity}:reason_missing`);
      continue;
    }
    if (declaration.classification === "invariant") {
      continue;
    }

    try {
      const message = getMessage(catalog as Catalog, path);
      const ast = new IntlMessageFormat(message, intlLocale).getAst();
      const evidence = inspectNumericVariableAst(ast, variable);
      const pluralSelectionComplete =
        evidence.owningCardinalPluralSelectors > 0 &&
        evidence.rawOccurrences.every(
          (occurrence) => occurrence.underOwningCardinalPlural,
        );
      if (!pluralSelectionComplete) {
        failures.push(`${failureIdentity}:plural_ownership_missing`);
        continue;
      }

      const requiredCategories =
        locale === "uk" ? ["one", "few", "many", "other"] : ["one", "other"];
      if (
        evidence.owningCardinalPluralCategories.some((categories) =>
          requiredCategories.some(
            (requiredCategory) => !categories.includes(requiredCategory),
          ),
        )
      ) {
        failures.push(`${failureIdentity}:plural_categories_missing`);
      }
    } catch {
      failures.push(`${failureIdentity}:plural_ownership_missing`);
    }
  }

  return [...new Set(failures)].sort(comparePaths);
}

describe("locale catalogs", () => {
  it("uses locale-specific plural forms for selected HTE rows", () => {
    const path = "pages.artifacts.hteOutcome.selectedRows";
    expect(formatIcuMessage(getMessage(en, path), "en", { count: 1 })).toBe(
      "Computed over 1 selected evaluation row",
    );
    expect(formatIcuMessage(getMessage(en, path), "en", { count: 2 })).toBe(
      "Computed over 2 selected evaluation rows",
    );
    expect(formatIcuMessage(getMessage(uk, path), "uk", { count: 1 })).toBe(
      "Обчислено за 1 відібраним рядком",
    );
    expect(formatIcuMessage(getMessage(uk, path), "uk", { count: 2 })).toBe(
      "Обчислено за 2 відібраними рядками",
    );
    expect(formatIcuMessage(getMessage(uk, path), "uk", { count: 5 })).toBe(
      "Обчислено за 5 відібраними рядками",
    );
    expect(formatIcuMessage(getMessage(ru, path), "ru", { count: 1 })).toBe(
      "Вычислено по 1 выбранной строке оценки",
    );
    expect(formatIcuMessage(getMessage(ru, path), "ru", { count: 2 })).toBe(
      "Вычислено по 2 выбранным строкам оценки",
    );
    expect(formatIcuMessage(getMessage(ru, path), "ru", { count: 5 })).toBe(
      "Вычислено по 5 выбранным строкам оценки",
    );
  });

  it("preserves Russian legacy continuity alongside explicit E02 extensions", () => {
    const productCatalogs = { en, uk } as const;
    const authoredKeys = collectPaths(productCatalogs[PRIMARY_LOCALE]).sort(
      comparePaths,
    );
    const ukKeys = collectPaths(uk).sort(comparePaths);
    const allRuLeaves = collectLeafPairs(ru).sort(([left], [right]) =>
      comparePaths(left, right),
    );
    const added = allRuLeaves.filter(([path]) =>
      RU_FRAMING_AND_MEASUREMENT_KEYS.has(path),
    );
    expect(added.map(([path]) => path)).toEqual(
      [...RU_FRAMING_AND_MEASUREMENT_KEYS].sort(comparePaths),
    );
    expect(
      crypto.createHash("sha256").update(JSON.stringify(added)).digest("hex"),
    ).toBe("90113a90fab0a95927793f1214f3590099efdde4ffccd594e782db6d0e7efe1d");
    const planning = allRuLeaves.filter(([path]) =>
      PROGRAM_PLANNING_KEYS.has(path),
    );
    expect(planning.map(([path]) => path)).toEqual(
      [...PROGRAM_PLANNING_KEYS].sort(comparePaths),
    );
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(planning))
        .digest("hex"),
    ).toBe("6fecf87684ec666110199152ec8c1244d258fa88a7be930cc243d0402daec124");
    const ruLeaves = allRuLeaves.filter(
      ([path]) =>
        !RU_FRAMING_AND_MEASUREMENT_KEYS.has(path) &&
        !PROGRAM_PLANNING_KEYS.has(path),
    );
    const htmlAdditions = ruLeaves.filter(([path]) =>
      RU_HTML_ADDITIONS.has(path),
    );
    expect(htmlAdditions.map(([path]) => path)).toEqual(
      [...RU_HTML_ADDITIONS].sort(comparePaths),
    );
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(htmlAdditions))
        .digest("hex"),
    ).toBe(RU_HTML_ADDITION_VALUES);
    expect(
      ruLeaves.filter(([path]) => CONDITIONAL_MODEL_COPY_RU.has(path)),
    ).toEqual([...CONDITIONAL_MODEL_COPY_RU]);
    const ruLegacyLeaves = ruLeaves.filter(
      ([path]) =>
        !CONDITIONAL_MODEL_COPY_RU.has(path) &&
        !isV32ActiveLocalePath(path) &&
        !RU_HTML_ADDITIONS.has(path) &&
        !isBaselineRuE02ExtensionPath(path) &&
        !E02_CLOSEOUT_LOCALE_KEYS.has(path),
    );
    const ruLegacyKeys = ruLegacyLeaves.map(([path]) => path);
    const ruExtensionLeaves = ruLeaves.filter(([path]) =>
      isBaselineRuE02ExtensionPath(path),
    );
    const ruExtensionKeys = ruExtensionLeaves.map(([path]) => path);
    const ruCloseoutLeaves = ruLeaves.filter(([path]) =>
      E02_CLOSEOUT_LOCALE_KEYS.has(path),
    );
    const ruV32Leaves = ruLeaves.filter(([path]) =>
      isV32ActiveLocalePath(path),
    );

    expect(PRIMARY_LOCALE).toBe("en");
    expect(new Set(RU_E02_EXTENSION_ROOTS).size).toBe(
      RU_E02_EXTENSION_ROOTS.length,
    );
    expect(ukKeys).toEqual(authoredKeys);
    expect(
      ruLeaves.filter(([path]) => MIGRATION_HISTORY_LOCALE_ADDITIONS.has(path)),
    ).toEqual([]);
    expect(ruV32Leaves).toHaveLength(V32_RU_LOCALE_LEAF_COUNT);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruV32Leaves))
        .digest("hex"),
    ).toBe(V32_RU_LEAF_VALUE_SHA256);
    expect(ruCloseoutLeaves.map(([path]) => path)).toEqual(
      [...E02_CLOSEOUT_LOCALE_KEYS].sort(comparePaths),
    );
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruCloseoutLeaves))
        .digest("hex"),
    ).toBe(E02_CLOSEOUT_RU_LEAF_VALUE_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruLegacyKeys))
        .digest("hex"),
    ).toBe(LEGACY_CONTINUITY_RU_KEY_SET_SHA256);
    expect(ruLegacyKeys).toHaveLength(LEGACY_CONTINUITY_RU_KEY_COUNT);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruLegacyLeaves))
        .digest("hex"),
    ).toBe(LEGACY_CONTINUITY_RU_LEAF_VALUE_SHA256);
    expect(ruExtensionKeys).toHaveLength(RU_E02_EXTENSION_KEY_COUNT);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruExtensionKeys))
        .digest("hex"),
    ).toBe(RU_E02_EXTENSION_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(ruExtensionLeaves))
        .digest("hex"),
    ).toBe(RU_E02_EXTENSION_VALUE_SHA256);
    expect(ruExtensionKeys.every((path) => authoredKeys.includes(path))).toBe(
      true,
    );
  });

  it("detects removal of an additive Russian Native continuation key", () => {
    const catalog = structuredClone(ru) as Catalog;
    const pages = catalog.pages as Catalog;
    const runs = pages.runs as Catalog;
    const candidateSimulation = runs.candidateSimulation as Catalog;
    Reflect.deleteProperty(candidateSimulation, "modelInputContinuationTitle");

    const extensionKeys = collectPaths(catalog)
      .filter(isBaselineRuE02ExtensionPath)
      .sort(comparePaths);
    expect(extensionKeys).toHaveLength(RU_E02_EXTENSION_KEY_COUNT - 1);
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(extensionKeys))
        .digest("hex"),
    ).not.toBe(RU_E02_EXTENSION_KEY_SET_SHA256);
  });

  it("justifies exactly every active non-ICU count-message identity", () => {
    const activeNonIcuCountPaths = [
      ...new Set(
        [en, uk]
          .flatMap((catalog) => collectCountMessages(catalog))
          .filter(([, message]) => !isPluralMessage(message))
          .map(([path]) => path),
      ),
    ].sort(comparePaths);

    expect([...COUNT_MESSAGE_ALLOWLIST.keys()].sort(comparePaths)).toEqual(
      activeNonIcuCountPaths,
    );
    for (const [path, reason] of COUNT_MESSAGE_ALLOWLIST) {
      expect(
        reason.trim(),
        `${path} needs a non-empty exemption reason`,
      ).not.toBe("");
    }
  });

  it.each([
    ["en", en],
    ["uk", uk],
  ] as const)(
    "requires every active %s count message to be ICU plural or justified",
    (_locale, catalog) => {
      expect(collectUnjustifiedCountMessages(catalog)).toEqual([]);
    },
  );

  it.each([
    [
      "pages.dashboard.narrativeAttentionBody",
      { blocked: "7" },
      [
        "1 active run needs immediate review posture; blocked packets: 7.",
        "2 active runs need immediate review posture; blocked packets: 7.",
      ],
      [
        "1 активний запуск уже вимагає review posture; 7 заблокованих packet.",
        "2 активні запуски уже вимагають review posture; 7 заблокованих packet.",
        "5 активних запусків уже вимагають review posture; 7 заблокованих packet.",
      ],
      {
        grouped:
          "Активні запуски: 1 001; уже потрібна review posture; 7 заблокованих packet.",
        unavailable:
          "Активні запуски: unavailable; уже потрібна review posture; 7 заблокованих packet.",
      },
    ],
    [
      "pages.dashboard.narrativeQueueBody",
      {},
      [
        "1 run with artifacts is in this sample.",
        "2 runs with artifacts are in this sample.",
      ],
      [
        "У цій вибірці є 1 запуск з артефактами.",
        "У цій вибірці є 2 запуски з артефактами.",
        "У цій вибірці є 5 запусків з артефактами.",
      ],
      undefined,
    ],
    [
      "pages.runs.planMatches",
      {},
      ["1 matched need", "2 matched needs"],
      ["1 пов'язаний need", "2 пов'язані needs", "5 пов'язаних needs"],
      {
        grouped: "Пов'язані needs: 1 001",
        unavailable: "Пов'язані needs: unavailable",
      },
    ],
    [
      "controlJob.scientistEvents",
      {},
      ["1 event", "2 events"],
      ["1 подія", "2 події", "5 подій"],
      {
        grouped: "Події: 1 001",
        unavailable: "Події: unavailable",
      },
    ],
    [
      "pages.composer.curatedConstraints",
      {},
      ["1 curated constraint", "2 curated constraints"],
      [
        "1 curated constraint",
        "2 curated constraints",
        "5 curated constraints",
      ],
      undefined,
    ],
    [
      "pages.composer.capabilitiesVisible",
      {},
      ["1 runtime capability visible", "2 runtime capabilities visible"],
      [
        "1 runtime capability видно",
        "2 runtime capabilities видно",
        "5 runtime capabilities видно",
      ],
      undefined,
    ],
    [
      "pages.evidence.totalProfiles",
      {},
      ["1 total curated profile", "2 total curated profiles"],
      [
        "1 curated profile загалом",
        "2 curated profiles загалом",
        "5 curated profiles загалом",
      ],
      undefined,
    ],
    [
      "panels.agentPipeline.variants",
      {},
      ["1 variant", "2 variants"],
      ["1 variant", "2 variants", "5 variants"],
      undefined,
    ],
  ] as const)(
    "formats repaired plural message %s with locale-specific count forms",
    (
      path,
      values,
      englishExpected,
      ukrainianExpected,
      ukrainianOtherWitness,
    ) => {
      expect(
        [1, 2].map((count) =>
          formatIcuMessage(getMessage(en, path), "en", { ...values, count }),
        ),
      ).toEqual(englishExpected);
      expect(
        [1, 2, 5].map((count) =>
          formatIcuMessage(getMessage(uk, path), "uk", { ...values, count }),
        ),
      ).toEqual(ukrainianExpected);

      const ukrainianOtherActual = ukrainianOtherWitness
        ? {
            grouped: formatIcuMessage(getMessage(uk, path), "uk", {
              ...values,
              count: new Intl.NumberFormat("uk-UA").format(1001),
            }),
            unavailable: formatIcuMessage(getMessage(uk, path), "uk", {
              ...values,
              count: "unavailable",
            }),
          }
        : undefined;
      expect(ukrainianOtherActual).toEqual(ukrainianOtherWitness);
    },
  );

  it("groups raw dashboard counts and preserves sample noun agreement", () => {
    const queuePath = "pages.dashboard.narrativeQueueBody";
    const partialScopePath = "pages.dashboard.sampleScopePartial";

    expect(
      formatIcuMessage(getMessage(en, queuePath), "en", { count: 1001 }),
    ).toBe("1,001 runs with artifacts are in this sample.");
    expect(
      formatIcuMessage(getMessage(uk, queuePath), "uk", { count: 1001 }),
    ).toBe("У цій вибірці є 1 001 запуск з артефактами.");
    expect(
      formatIcuMessage(getMessage(en, partialScopePath), "en", {
        count: 1,
        total: 1001,
      }),
    ).toBe(
      "Showing 1 run from a total of 1,001. Run statistics below cover this sample only.",
    );
    expect(
      formatIcuMessage(getMessage(uk, partialScopePath), "uk", {
        count: 2,
        total: 1001,
      }),
    ).toBe(
      "Показано 2 запуски із загальної кількості 1 001. Статистика запусків нижче охоплює лише цю вибірку.",
    );
  });

  it.each([
    [
      "en",
      en,
      [
        "The census covers 1 connector family; this card shows the selected carrier’s live disposition.",
        "The census covers 2 connector families; this card shows the selected carrier’s live disposition.",
        "The census covers 5 connector families; this card shows the selected carrier’s live disposition.",
      ],
    ],
    [
      "uk",
      uk,
      [
        "Перепис охоплює 1 сімейство конекторів; ця картка показує поточний стан вибраного носія.",
        "Перепис охоплює 2 сімейства конекторів; ця картка показує поточний стан вибраного носія.",
        "Перепис охоплює 5 сімейств конекторів; ця картка показує поточний стан вибраного носія.",
      ],
    ],
  ] as const)(
    "renders connector family counts with %s agreement",
    (locale, catalog, expected) => {
      expect(
        [1, 2, 5].map((count) =>
          formatIcuMessage(
            getMessage(
              catalog,
              "pages.cycleBoard.acquisition.connector.familyCount",
            ),
            locale,
            { count },
          ),
        ),
      ).toEqual(expected);
    },
  );

  it.each([
    [
      "backlog.zeroScoreBasis",
      { scoreCount: 1, confidenceCount: 1, total: 1 },
      "Among rows with established scores: 1 of 1 ranking score is 0.0; 1 of 1 binding-confidence value is 0.0.",
      "Серед рядків із встановленою оцінкою ранжування: 1 з 1 оцінки ранжування дорівнює 0.0; 1 з 1 значення впевненості прив’язки дорівнює 0.0.",
    ],
    [
      "backlog.zeroScoreBasis",
      { scoreCount: 5, confidenceCount: 5, total: 5 },
      "Among rows with established scores: 5 of 5 ranking scores are 0.0; 5 of 5 binding-confidence values are 0.0.",
      "Серед рядків із встановленою оцінкою ранжування: 5 з 5 оцінок ранжування дорівнюють 0.0; 5 з 5 значень впевненості прив’язки дорівнюють 0.0.",
    ],
    [
      "backlog.zeroScoreBasis",
      { scoreCount: 1, confidenceCount: 2, total: 5 },
      "Among rows with established scores: 1 of 5 ranking scores is 0.0; 2 of 5 binding-confidence values are 0.0.",
      "Серед рядків із встановленою оцінкою ранжування: 1 з 5 оцінок ранжування дорівнює 0.0; 2 з 5 значень впевненості прив’язки дорівнюють 0.0.",
    ],
    [
      "backlog.demandSplit",
      { demandOne: 2, demandTwo: 2 },
      "Route demand is 2.0 on 2 rows and 1.0 on 2 rows.",
      "Route demand дорівнює 2.0 для 2 рядків і 1.0 для 2 рядків.",
    ],
    [
      "backlog.demandSplit",
      { demandOne: 1, demandTwo: 5 },
      "Route demand is 2.0 on 5 rows and 1.0 on 1 row.",
      "Route demand дорівнює 2.0 для 5 рядків і 1.0 для 1 рядка.",
    ],
    [
      "quarantine.counts",
      { raw: 1, admitted: 1 },
      "1 raw response · 1 admitted",
      "1 необроблена відповідь · 1 допущено",
    ],
    [
      "quarantine.counts",
      { raw: 2, admitted: 0 },
      "2 raw responses · 0 admitted",
      "2 необроблені відповіді · 0 допущено",
    ],
    [
      "quarantine.counts",
      { raw: 5, admitted: 1 },
      "5 raw responses · 1 admitted",
      "5 необроблених відповідей · 1 допущено",
    ],
  ] as const)(
    "renders independent acquisition quantities for %s with %j",
    (path, values, english, ukrainian) => {
      expect(
        formatIcuMessage(
          getMessage(en, `pages.cycleBoard.acquisition.${path}`),
          "en",
          values,
        ),
      ).toBe(english);
      expect(
        formatIcuMessage(
          getMessage(uk, `pages.cycleBoard.acquisition.${path}`),
          "uk",
          values,
        ),
      ).toBe(ukrainian);
    },
  );

  it("renders the blocked axis with its own locale-specific agreement", () => {
    expect(
      [1, 2].map((blocked) =>
        formatIcuMessage(
          getMessage(en, "pages.dashboard.narrativeAttentionBody"),
          "en",
          { blocked, count: 1 },
        ),
      ),
    ).toEqual([
      "1 active run needs immediate review posture; 1 blocked packet.",
      "1 active run needs immediate review posture; blocked packets: 2.",
    ]);
    expect(
      [1, 2, 5].map((blocked) =>
        formatIcuMessage(
          getMessage(uk, "pages.dashboard.narrativeAttentionBody"),
          "uk",
          { blocked, count: 1 },
        ),
      ),
    ).toEqual([
      "1 активний запуск уже вимагає review posture; 1 заблокований packet.",
      "1 активний запуск уже вимагає review posture; 2 заблоковані packet.",
      "1 активний запуск уже вимагає review posture; 5 заблокованих packet.",
    ]);
    expect([
      formatIcuMessage(
        getMessage(en, "pages.dashboard.narrativeAttentionBody"),
        "en",
        { blocked: "unavailable", count: "unavailable" },
      ),
      formatIcuMessage(
        getMessage(uk, "pages.dashboard.narrativeAttentionBody"),
        "uk",
        { blocked: "unavailable", count: "unavailable" },
      ),
    ]).toEqual([
      "unavailable active runs need immediate review posture; blocked packets: unavailable.",
      "Активні запуски: unavailable; уже потрібна review posture; Заблоковані packet: unavailable.",
    ]);
  });

  it.each([
    [
      "en",
      "en-US",
      en,
      "{count, plural, one {{count} active run needs immediate review posture; blocked packets: {blocked}.} other {{count} active runs need immediate review posture; blocked packets: {blocked}.}}",
    ],
    [
      "uk",
      "uk-UA",
      uk,
      "{count, plural, one {{count} активний запуск уже вимагає review posture; заблоковані packet: {blocked}.} few {{count} активні запуски уже вимагають review posture; заблоковані packet: {blocked}.} many {{count} активних запусків уже вимагають review posture; заблоковані packet: {blocked}.} other {Активні запуски: {count}; заблоковані packet: {blocked}; уже потрібна review posture.}}",
    ],
  ] as const)(
    "rejects the certified wrong %s blocked output at the gate boundary",
    (locale, intlLocale, sourceCatalog, wrongMessage) => {
      const catalog = structuredClone(sourceCatalog) as Catalog;
      const pages = catalog.pages as Catalog;
      const dashboard = pages.dashboard as Catalog;
      dashboard.narrativeAttentionBody = wrongMessage;

      expect(
        collectNumericUseDeclarationFailures(catalog, locale, intlLocale),
      ).toEqual([
        `${locale}:pages.dashboard.narrativeAttentionBody#{blocked}:plural_ownership_missing`,
      ]);
    },
  );

  it("renders both throughput quantities as independent label values", () => {
    const pairs = [
      [1, 1],
      [1, 2],
      [2, 1],
      [2, 2],
    ] as const;

    expect(
      pairs.map(([success, total]) =>
        formatIcuMessage(
          getMessage(en, "pages.dashboard.narrativeThroughputBody"),
          "en",
          { success, total },
        ),
      ),
    ).toEqual([
      "Current sample · successful outcomes: 1 · total runs: 1",
      "Current sample · successful outcomes: 1 · total runs: 2",
      "Current sample · successful outcomes: 2 · total runs: 1",
      "Current sample · successful outcomes: 2 · total runs: 2",
    ]);
    expect(
      [
        [1, 5],
        [5, 1],
        ["1 001", "unavailable"],
      ].map(([success, total]) =>
        formatIcuMessage(
          getMessage(uk, "pages.dashboard.narrativeThroughputBody"),
          "uk",
          { success, total },
        ),
      ),
    ).toEqual([
      "Поточна вибірка · успішні результати: 1 · усі запуски: 5",
      "Поточна вибірка · успішні результати: 5 · усі запуски: 1",
      "Поточна вибірка · успішні результати: 1 001 · усі запуски: unavailable",
    ]);
  });

  it.each([
    [
      "common.lineageGraph.threshold",
      { maxNodes: 500 },
      [
        "Graph has 1 node, which is above render threshold (500).",
        "Graph nodes: 2; render threshold: 500.",
      ],
      [
        "У графі 1 вузол, що перевищує поріг рендерингу (500).",
        "У графі 2 вузли, що перевищують поріг рендерингу (500).",
        "У графі 5 вузлів, що перевищують поріг рендерингу (500).",
      ],
    ],
    [
      "phase34.blockers.slowReview",
      {},
      [
        "Review attention is incomplete: 1 section is done.",
        "Review attention is incomplete; sections done: 2.",
      ],
      [
        "Review attention incomplete: завершено 1 секцію.",
        "Review attention incomplete: завершено 2 секції.",
        "Review attention incomplete: завершено 5 секцій.",
      ],
    ],
    [
      "shared.charts.quantileDotplot.tailSummary",
      { p10: "0.1", p90: "0.9" },
      [
        "p10 0.1 · p90 0.9 · 1 equal-probability dot.",
        "p10 0.1 · p90 0.9 · Equal-probability dots: 2.",
      ],
      [
        "p10 0.1 · p90 0.9 · 1 точка рівної ймовірності.",
        "p10 0.1 · p90 0.9 · 2 точки рівної ймовірності.",
        "p10 0.1 · p90 0.9 · 5 точок рівної ймовірності.",
      ],
    ],
  ] as const)(
    "renders numeric agreement message %s through the live formatter",
    (path, values, englishExpected, ukrainianExpected) => {
      expect(
        [1, 2].map((numericValue) =>
          formatIcuMessage(getMessage(en, path), "en", {
            ...values,
            [path.endsWith("threshold")
              ? "nodes"
              : path.endsWith("slowReview")
                ? "target"
                : "bins"]: numericValue,
          }),
        ),
      ).toEqual(englishExpected);
      expect(
        [1, 2, 5].map((numericValue) =>
          formatIcuMessage(getMessage(uk, path), "uk", {
            ...values,
            [path.endsWith("threshold")
              ? "nodes"
              : path.endsWith("slowReview")
                ? "target"
                : "bins"]: numericValue,
          }),
        ),
      ).toEqual(ukrainianExpected);
    },
  );

  it("rejects omitted and whitespace-only count-message exemption reasons", () => {
    const message = { synthetic: { count: "{count} synthetic records" } };

    expect(collectUnjustifiedCountMessages(message)).toEqual([
      "synthetic.count",
    ]);
    expect(
      collectUnjustifiedCountMessages(
        message,
        new Map([["synthetic.count", "   "]]),
      ),
    ).toEqual(["synthetic.count"]);
  });

  it("rejects a new active count-message identity until it has a reason", () => {
    const message = { synthetic: { newCount: "{count} new records" } };

    expect(collectUnjustifiedCountMessages(message)).toEqual([
      "synthetic.newCount",
    ]);
    expect(
      collectUnjustifiedCountMessages(
        message,
        new Map([
          ["synthetic.newCount", "Synthetic metric with an invariant label."],
        ]),
      ),
    ).toEqual([]);
  });

  it("rejects malformed ICU plural syntax despite an exemption reason", () => {
    const message = { synthetic: { malformed: "{count, plural,}" } };
    const exemptions = new Map([
      ["synthetic.malformed", "Synthetic malformed-ICU admission probe."],
    ]);

    expect(collectUnjustifiedCountMessages(message, exemptions)).toEqual([
      "synthetic.malformed",
    ]);
  });

  it("fails closed for an invented interpolation variable without name inference", () => {
    for (const metric of [
      "Synthetic measure: {inventedAxis}",
      "Synthetic measure: {inventedAxis, number}",
    ]) {
      expect(
        collectVariableKindDeclarationFailures({ synthetic: { metric } }, "en"),
      ).toEqual([
        "en:synthetic.metric#{inventedAxis}:variable-kind-undeclared",
      ]);
    }

    expect(
      collectVariableKindDeclarationFailures(
        { synthetic: { metric: "Synthetic measure: {inventedAxis, number}" } },
        "en",
        new Map(),
        new Map([
          [
            "inventedAxis",
            "Synthetic variable is deliberately misdeclared nonnumeric.",
          ],
        ]),
      ),
    ).toEqual(["en:synthetic.metric#{inventedAxis}:numeric-kind-conflict"]);
  });

  it("accepts numeric variables that control no agreeing word", () => {
    const message = {
      synthetic: { progress: "Step {position} of {total}" },
    };
    const declarations = new Map<string, NumericUseDeclaration>([
      [
        "synthetic.progress#{position}",
        {
          classification: "invariant",
          reason: "Position is an ordinal value; no word agrees with it.",
        },
      ],
      [
        "synthetic.progress#{total}",
        {
          classification: "invariant",
          reason: "Total is a denominator value; no word agrees with it.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(
        message,
        "en",
        "en-US",
        declarations,
      ),
    ).toEqual([]);
  });

  it("does not use text shape to gate an invariant declaration", () => {
    const catalogWithInvariantCopy = structuredClone(en) as Catalog;
    const phase32 = catalogWithInvariantCopy.phase32 as Catalog;
    const choreography = phase32.choreography as Catalog;
    choreography.laneMeta = "{events} online · {duration}";

    expect(
      collectNumericUseDeclarationFailures(
        catalogWithInvariantCopy,
        "en",
        "en-US",
        QUANTITATIVE_USE_DECLARATIONS,
      ),
    ).toEqual([]);
  });

  it("rejects a real new active-catalog numeric use until it is declared", () => {
    const catalogWithNewUse = structuredClone(en) as Catalog;
    const pages = catalogWithNewUse.pages as Catalog;
    const dashboard = pages.dashboard as Catalog;
    dashboard.c15R1NewQuantitativeUse = "Events: {events}; events";

    expect(
      collectVariableKindDeclarationFailures(catalogWithNewUse, "en"),
    ).toEqual([]);
    expect(
      collectNumericUseDeclarationFailures(catalogWithNewUse, "en", "en-US"),
    ).toEqual([
      "en:pages.dashboard.c15R1NewQuantitativeUse#{events}:declaration_missing",
    ]);

    const declarationsWithNewUse = new Map(QUANTITATIVE_USE_DECLARATIONS);
    declarationsWithNewUse.set(
      "pages.dashboard.c15R1NewQuantitativeUse#{events}",
      {
        classification: "invariant",
        reason: "New event metric was reviewed and declared invariant.",
      },
    );
    expect(
      collectNumericUseDeclarationFailures(
        catalogWithNewUse,
        "en",
        "en-US",
        declarationsWithNewUse,
      ),
    ).toEqual([]);
  });

  it("rejects a stale declaration in one active locale independently", () => {
    const ukWithoutEventUse = structuredClone(uk) as Catalog;
    const phase32 = ukWithoutEventUse.phase32 as Catalog;
    const choreography = phase32.choreography as Catalog;
    choreography.laneMeta = "Тривалість: {duration}";

    expect(
      collectNumericUseDeclarationFailures(ukWithoutEventUse, "uk", "uk-UA"),
    ).toEqual(["uk:phase32.choreography.laneMeta#{events}:declaration_stale"]);
    expect(collectNumericUseDeclarationFailures(en, "en", "en-US")).toEqual([]);
  });

  it("derives point-use membership from ICU semantics, not brace markers", () => {
    const enWithQuotedMarker = structuredClone(en) as Catalog;
    const phase32 = enWithQuotedMarker.phase32 as Catalog;
    const choreography = phase32.choreography as Catalog;
    choreography.laneMeta = "Events: '{events}' · {duration}";

    expect(
      collectNumericUseDeclarationFailures(enWithQuotedMarker, "en", "en-US"),
    ).toEqual(["en:phase32.choreography.laneMeta#{events}:declaration_stale"]);
  });

  it("does not let a plural for one variable protect a different agreeing variable", () => {
    const message = {
      synthetic: {
        nested:
          "{count, plural, one {{count} batch has {events} events.} other {{count} batches have {events} events.}}",
      },
    };
    const rules = new Map([
      [
        "synthetic.nested#{events}",
        {
          classification: "pluralized" as const,
          reason:
            "`events` selects the agreeing noun independently of `count`.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(message, "en", "en-US", rules),
    ).toEqual(["en:synthetic.nested#{events}:plural_ownership_missing"]);
  });

  it("requires same-variable plural protection in every sibling branch", () => {
    const partial = {
      synthetic: {
        partial:
          "{count, plural, one {{events, plural, one {{events} event} other {{events} events}}} other {{events} events}}",
      },
    };
    const complete = {
      synthetic: {
        complete:
          "{count, plural, one {{events, plural, one {{events} event} other {{events} events}}} other {{events, plural, one {{events} event} other {{events} events}}}}",
      },
    };
    const partialRules = new Map([
      [
        "synthetic.partial#{events}",
        {
          classification: "pluralized" as const,
          reason: "Every occurrence must be owned by the `events` plural.",
        },
      ],
    ]);
    const completeRules = new Map([
      [
        "synthetic.complete#{events}",
        {
          classification: "pluralized" as const,
          reason: "Every occurrence is owned by the `events` plural.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(
        partial,
        "en",
        "en-US",
        partialRules,
      ),
    ).toEqual(["en:synthetic.partial#{events}:plural_ownership_missing"]);
    expect(
      collectNumericUseDeclarationFailures(
        complete,
        "en",
        "en-US",
        completeRules,
      ),
    ).toEqual([]);
  });

  it("does not treat selectordinal as cardinal plural ownership", () => {
    const ordinal = {
      synthetic: {
        ordinal:
          "{events, selectordinal, one {{events}st event} other {{events}th events}}",
      },
    };
    const declarations = new Map([
      [
        "synthetic.ordinal#{events}",
        {
          classification: "pluralized" as const,
          reason: "Cardinal event agreement cannot be selected by an ordinal.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(
        ordinal,
        "en",
        "en-US",
        declarations,
      ),
    ).toEqual(["en:synthetic.ordinal#{events}:plural_ownership_missing"]);
  });

  it("requires each locale's cardinal agreement categories independently", () => {
    const message = {
      synthetic: {
        agreement:
          "{events, plural, one {{events} event} other {{events} events}}",
      },
    };
    const declarations = new Map([
      [
        "synthetic.agreement#{events}",
        {
          classification: "pluralized" as const,
          reason: "Event count selects the agreeing noun.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(
        message,
        "en",
        "en-US",
        declarations,
      ),
    ).toEqual([]);
    expect(
      collectNumericUseDeclarationFailures(
        message,
        "uk",
        "uk-UA",
        declarations,
      ),
    ).toEqual(["uk:synthetic.agreement#{events}:plural_categories_missing"]);
  });

  it("does not let same-variable select or ordinal selectors launder ownership", () => {
    const declarations = new Map([
      [
        "synthetic.selector#{events}",
        {
          classification: "pluralized" as const,
          reason: "Every event selector must be beneath cardinal ownership.",
        },
      ],
    ]);

    for (const selector of ["select", "selectordinal"] as const) {
      const message = {
        synthetic: {
          selector: `{events, ${selector}, special {{events, plural, one {{events} event} other {{events} events}}} other {No event metric}}`,
        },
      };
      expect(
        collectNumericUseDeclarationFailures(
          message,
          "en",
          "en-US",
          declarations,
        ),
      ).toEqual(["en:synthetic.selector#{events}:plural_ownership_missing"]);
    }
  });

  it("rejects an invariant declaration with a missing or empty reason", () => {
    const message = { synthetic: { agreement: "{events} events" } };
    const missingReason = new Map<string, NumericUseDeclaration>([
      [
        "synthetic.agreement#{events}",
        { classification: "invariant" } as NumericUseDeclaration,
      ],
    ]);
    const absentReason = new Map([
      [
        "synthetic.agreement#{events}",
        { classification: "invariant" as const, reason: "" },
      ],
    ]);
    const whitespaceReason = new Map([
      [
        "synthetic.agreement#{events}",
        { classification: "invariant" as const, reason: "   " },
      ],
    ]);

    for (const declarations of [
      missingReason,
      absentReason,
      whitespaceReason,
    ]) {
      expect(
        collectNumericUseDeclarationFailures(
          message,
          "en",
          "en-US",
          declarations,
        ),
      ).toEqual(["en:synthetic.agreement#{events}:reason_missing"]);
    }
  });

  it("rejects malformed ICU for a pluralized declaration", () => {
    const message = {
      synthetic: { malformed: "{events, plural,}" },
    };
    const rules = new Map([
      [
        "synthetic.malformed#{events}",
        {
          classification: "pluralized" as const,
          reason: "Synthetic parser-failure witness.",
        },
      ],
    ]);

    expect(
      collectNumericUseDeclarationFailures(message, "en", "en-US", rules),
    ).toEqual(["en:synthetic.malformed:message_parse_failed"]);
  });

  it("inflects the selected-case denominator in each active locale", () => {
    const path = "policyRevision.basisProjected";
    for (const [selected, englishNoun, ukrainianNoun] of [
      [1, "case", "справи"],
      [2, "cases", "справ"],
      [5, "cases", "справ"],
    ] as const) {
      const values = { completed: 0, selected };
      expect(formatIcuMessage(getMessage(en, path), "en", values)).toBe(
        `0 out of ${selected} ${englishNoun} projected to complete`,
      );
      expect(formatIcuMessage(getMessage(uk, path), "uk", values)).toBe(
        `Прогнозоване завершення для 0 із ${selected} ${ukrainianNoun}`,
      );
    }
  });

  it("checks both catalogs against the read-only governance claims before any fallback", () => {
    const catalogs = {
      en: new Map(collectLeafPairs(en)),
      uk: new Map(collectLeafPairs(uk)),
    };
    expect(Object.keys(governanceCopy).sort()).toEqual(
      [
        "pages.runs.report.humanDecision.positions.denominatorNote",
        "pages.runs.report.humanDecision.positions.inventoryNotEstablished",
        "pages.runs.report.humanDecision.positions.noAuthority",
        "pages.runs.report.humanDecision.positions.noSupport",
        "pages.runs.report.humanDecision.review.title",
        ...MIGRATION_HISTORY_GOVERNANCE_KEYS,
        ...Object.keys(en.panels.governance.blockerStatus).map(
          (key) => "panels.governance.blockerStatus." + key,
        ),
      ].sort(),
    );
    for (const [path, expected] of Object.entries(governanceCopy)) {
      expect({ path, value: catalogs.en.get(path) }).toEqual({
        path,
        value: expected.en,
      });
      expect({ path, value: catalogs.uk.get(path) }).toEqual({
        path,
        value: expected.uk,
      });
    }
  });

  it("freezes the active keyset and quantitative-use declaration set", () => {
    const activeScans = [
      collectMessageVariables(en, "en-US"),
      collectMessageVariables(uk, "uk-UA"),
    ];
    const activeLocaleKeys = collectPaths(en).sort(comparePaths);
    // Keep the original base and V32 digests intact. Reconcile later additions
    // as separate cohorts.
    const historicalActiveLocaleKeys = activeLocaleKeys.filter(
      (path) =>
        !ADDITIVE_ACTIVE_LOCALE_KEYS.has(path) &&
        !RECONCILED_ACTIVE_LOCALE_KEYS.has(path),
    );
    const baseActiveLocaleKeys = historicalActiveLocaleKeys.filter(
      (path) => !isV32ActiveLocalePath(path),
    );
    const v32ActiveLocaleKeys = historicalActiveLocaleKeys.filter(
      isV32ActiveLocalePath,
    );
    const activeNumericUseKeys = [
      ...new Set(
        activeScans
          .flatMap((scan) => scan.uses)
          .filter(
            ([path, variable]) =>
              NUMERIC_VARIABLE_REASONS.has(variable) &&
              !NON_NUMERIC_VARIABLE_USE_DECLARATIONS.has(
                `${path}#{${variable}}`,
              ),
          )
          .map(([path, variable]) => `${path}#{${variable}}`),
      ),
    ].sort(comparePaths);
    const activeVariableNames = [
      ...new Set(
        activeScans
          .flatMap((scan) => scan.uses)
          .map(([, variable]) => variable),
      ),
    ].sort(comparePaths);
    const declaredVariableNames = [
      ...NUMERIC_VARIABLE_REASONS.keys(),
      ...NON_NUMERIC_VARIABLE_REASONS.keys(),
    ].sort(comparePaths);
    const activeUseKeySets = activeScans.map((scan) =>
      scan.uses.map(([path, variable]) => `${path}#{${variable}}`),
    );
    const baseUseKeySets = activeUseKeySets.map((keys) =>
      keys.filter(
        (identity) => !ADDITIVE_VARIABLE_USE_IDENTITIES.has(identity),
      ),
    );
    const modelInputUseIdentitySets = activeUseKeySets.map((keys) =>
      keys.filter((identity) =>
        identity.startsWith("pages.runs.modelInputUse."),
      ),
    );
    const modelInputContinuationIdentitySets = activeUseKeySets.map((keys) =>
      keys.filter((identity) =>
        identity.startsWith(
          "pages.runs.candidateSimulation.modelInputContinuation",
        ),
      ),
    );
    const baseDeclaredVariableNames = declaredVariableNames.filter(
      (variable) => !ADDITIVE_VARIABLE_NAMES.has(variable),
    );
    const baseNumericVariableNames = [...NUMERIC_VARIABLE_REASONS.keys()]
      .filter((variable) => !ADDITIVE_NUMERIC_VARIABLE_NAMES.has(variable))
      .sort(comparePaths);
    const baseNonNumericVariableNames = [...NON_NUMERIC_VARIABLE_REASONS.keys()]
      .filter((variable) => !ADDITIVE_VARIABLE_NAMES.has(variable))
      .sort(comparePaths);
    const additiveNumericUseIdentities = new Set([
      "causal.canvas.svgAccessibleName#{edges}",
      ...MODEL_INPUT_USE_NUMERIC_INVARIANT_IDENTITIES,
      ...E02_CLOSEOUT_NUMERIC_USE_DECLARATIONS.map(([identity]) => identity),
      ...V32_NUMERIC_USE_DECLARATIONS.map(([identity]) => identity),
      ...POLICY_REVISION_BASIS_NUMERIC_USE_DECLARATIONS.keys(),
      ...MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES,
      ...SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES,
      ...PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES,
      "pages.cycleBoard.acquisition.backlog.scoreCoverage#{scored}",
      "pages.cycleBoard.acquisition.backlog.scoreCoverage#{total}",
      "pages.cycleBoard.acquisition.backlog.scoreCoverage#{unavailable}",
      "pages.cycleBoard.acquisition.backlog.tiedScoreGroups#{tiedGroupCount}",
      "pages.artifacts.distributionalHistogram.nominalYear#{year}",
      "pages.artifacts.readingView.cohortShareBasis#{members}",
      "pages.artifacts.readingView.cohortShareBasis#{denominator}",
      "pages.artifacts.readingView.populationSharesBasis#{denominator}",
      "pages.artifacts.simulation.distributionalPanel.populationShareBasis#{denominator}",
      "features.dashboard.widgets.movedEarlier#{position}",
      "features.dashboard.widgets.movedLater#{position}",
      "phase32.disputes.reportedCount#{value}",
    ]);
    const baseNumericInvariantUseKeys = [
      ...NUMERIC_INVARIANT_USE_DECLARATIONS.keys(),
    ]
      .filter((identity) => !additiveNumericUseIdentities.has(identity))
      .sort(comparePaths);
    const activeMessagePathSets = activeScans.map(
      (scan) => new Set(scan.uses.map(([path]) => path)),
    );
    const modelInputContinuationMessagePathSets = activeScans.map((scan) =>
      [
        ...new Set(
          scan.uses
            .filter(([path]) =>
              path.startsWith(
                "pages.runs.candidateSimulation.modelInputContinuation",
              ),
            )
            .map(([path]) => path),
        ),
      ].sort(comparePaths),
    );
    const adjudicatedNumericUseKeys = [
      ...QUANTITATIVE_USE_DECLARATIONS.keys(),
    ].sort(comparePaths);
    const baseAdjudicatedNumericUseKeys = adjudicatedNumericUseKeys.filter(
      (identity) => !additiveNumericUseIdentities.has(identity),
    );
    const paths = new Set(
      [...NUMERIC_AGREEMENT_COHORT_DECLARATIONS.keys()].map((identity) =>
        identity.slice(0, identity.lastIndexOf("#{")),
      ),
    );
    const cohortClassifications = [
      ...NUMERIC_AGREEMENT_COHORT_DECLARATIONS.values(),
    ].reduce(
      (counts, declaration) => ({
        ...counts,
        [declaration.classification]: counts[declaration.classification] + 1,
      }),
      { pluralized: 0, invariant: 0 },
    );
    const allClassifications = [
      ...QUANTITATIVE_USE_DECLARATIONS.values(),
    ].reduce(
      (counts, declaration) => ({
        ...counts,
        [declaration.classification]: counts[declaration.classification] + 1,
      }),
      { pluralized: 0, invariant: 0 },
    );
    const labelGuidedPaths = new Set(
      [...NUMERIC_AGREEMENT_COHORT_DECLARATIONS]
        .filter(([, declaration]) => declaration.classification === "invariant")
        .map(([identity]) => identity.slice(0, identity.lastIndexOf("#{"))),
    );

    expect(paths.size).toBe(29);
    expect(NUMERIC_AGREEMENT_COHORT_DECLARATIONS.size).toBe(48);
    expect(NUMERIC_VARIABLE_REASONS.size).toBe(106);
    expect(NON_NUMERIC_VARIABLE_REASONS.size).toBe(141);
    expect(
      [...MODEL_INPUT_USE_VARIABLE_NAMES].every((variable) =>
        NON_NUMERIC_VARIABLE_REASONS.has(variable),
      ),
    ).toBe(true);
    expect(
      [...MODEL_INPUT_CONTINUATION_VARIABLE_NAMES].every((variable) =>
        NON_NUMERIC_VARIABLE_REASONS.has(variable),
      ),
    ).toBe(true);
    expect(declaredVariableNames).toHaveLength(247);
    expect(new Set(declaredVariableNames).size).toBe(247);
    expect(baseDeclaredVariableNames).toHaveLength(219);
    expect(activeLocaleKeys).toHaveLength(ACTIVE_LOCALE_LEAF_COUNT);
    expect(v32ActiveLocaleKeys).toHaveLength(V32_ACTIVE_LOCALE_LEAF_COUNT);
    expect(
      crypto
        .createHash("sha256")
        .update(v32ActiveLocaleKeys.join("\n"))
        .digest("hex"),
    ).toBe(V32_ACTIVE_LOCALE_KEY_SET_SHA256);
    expect(baseActiveLocaleKeys).toHaveLength(BASE_ACTIVE_LOCALE_LEAF_COUNT);
    expect(RECONCILED_ACTIVE_LOCALE_KEYS.size).toBe(
      FRAMING_AND_MEASUREMENT_KEYS.size +
        INTERVENING_BASE_ACTIVE_LOCALE_KEYS.size +
        V32_ACTIVE_LOCALE_ADDITIONS.size +
        V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS_SET.size +
        R07_ACTIVE_LOCALE_ADDITIONS.size +
        PROGRAM_PLANNING_KEYS.size +
        ACQUISITION_ROUTE_SELECTION_KEYS.size +
        PRESENTATION_ADDITIONS.size,
    );
    expect(
      activeLocaleKeys.filter((path) =>
        RECONCILED_ACTIVE_LOCALE_KEYS.has(path),
      ),
    ).toEqual([...RECONCILED_ACTIVE_LOCALE_KEYS].sort(comparePaths));
    const hashPathSet = (paths: Iterable<string>) =>
      crypto
        .createHash("sha256")
        .update([...paths].sort(comparePaths).join("\n"))
        .digest("hex");
    expect(PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS).toHaveLength(3);
    expect(new Set(PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS).size).toBe(
      PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS.length,
    );
    expect(PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES).toHaveLength(5);
    expect(new Set(PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES).size).toBe(
      PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES.length,
    );
    expect(hashPathSet(PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES)).toBe(
      "469280a3419ea3d9b8a502ecda2ee42f5e2aaed4d3d9f51962df22a557c94666",
    );
    expect(hashPathSet(PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS)).toBe(
      "1c8883597a7049f25d4fc47817a53a5bb44ec20fb2498918e41f2d9a49fe77b1",
    );
    expect(
      activeMessagePathSets.map((paths) =>
        [...paths]
          .filter((path) =>
            PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS_SET.has(path),
          )
          .sort(comparePaths),
      ),
    ).toEqual([
      [...PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS].sort(comparePaths),
      [...PAGED_AND_RANGE_VARIABLE_MESSAGE_PATHS].sort(comparePaths),
    ]);
    expect(RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS).toHaveLength(15);
    expect(new Set(RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS).size).toBe(
      RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS.length,
    );
    expect(hashPathSet(RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS)).toBe(
      "8e554bb6f0e5b5a79648e58e978ace54d358be36a9eb7fcdd986853d90d48732",
    );
    expect(V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS).toHaveLength(15);
    expect(new Set(V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS).size).toBe(
      V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS.length,
    );
    expect(hashPathSet(V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS)).toBe(
      "fb2f46e8401f1f477ab6f4f9365a2194339947a9684c4deac05f8d4103b6a56d",
    );
    expect(
      new Set([
        ...RUN_AND_DOCUMENT_SCOPE_LOCALE_ADDITIONS,
        ...V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS,
      ]).size,
    ).toBe(30);
    const migrationHistoryLeaves = [...MIGRATION_HISTORY_LOCALE_ADDITIONS]
      .sort(comparePaths)
      .map((path) => [path, getMessage(en, path), getMessage(uk, path)]);
    expect(MIGRATION_HISTORY_LOCALE_ADDITIONS.size).toBe(21);
    expect(hashPathSet(MIGRATION_HISTORY_LOCALE_ADDITIONS)).toBe(
      "679f4f167d8d63c3510edfba97d62a98546efdbb4384852e148c480291692d13",
    );
    expect(
      activeLocaleKeys.filter((path) =>
        MIGRATION_HISTORY_LOCALE_ADDITIONS.has(path),
      ),
    ).toEqual([...MIGRATION_HISTORY_LOCALE_ADDITIONS].sort(comparePaths));
    expect(
      crypto
        .createHash("sha256")
        .update(JSON.stringify(migrationHistoryLeaves))
        .digest("hex"),
    ).toBe(MIGRATION_HISTORY_LOCALE_VALUE_SHA256);
    expect(
      activeLocaleKeys.filter((path) =>
        INTERVENING_BASE_ACTIVE_LOCALE_KEYS.has(path),
      ),
    ).toEqual([...INTERVENING_BASE_ACTIVE_LOCALE_KEYS].sort(comparePaths));
    expect(hashPathSet(INTERVENING_BASE_ACTIVE_LOCALE_KEYS)).toBe(
      "5a5386671cb0a13fbc5af4a0b4d450eebaa967392345017d7f1924b06dd3183c",
    );
    expect(
      activeLocaleKeys.filter((path) => V32_ACTIVE_LOCALE_ADDITIONS.has(path)),
    ).toEqual([...V32_ACTIVE_LOCALE_ADDITIONS].sort(comparePaths));
    expect([...V32_ACTIVE_LOCALE_ADDITIONS].every(isV32ActiveLocalePath)).toBe(
      true,
    );
    expect(hashPathSet(V32_ACTIVE_LOCALE_ADDITIONS)).toBe(
      "e4f1d8a190de0d09ea4e3a9360b760400015005264627e00d3fc7040c874180f",
    );
    expect(
      activeLocaleKeys.filter((path) =>
        V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS_SET.has(path),
      ),
    ).toEqual(
      [...V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS].sort(comparePaths),
    );
    expect(
      V32_GENERATION_BOUND_COMPLETION_LOCALE_ADDITIONS.every(
        isV32ActiveLocalePath,
      ),
    ).toBe(true);
    expect(
      activeLocaleKeys.filter((path) => R07_ACTIVE_LOCALE_ADDITIONS.has(path)),
    ).toEqual([...R07_ACTIVE_LOCALE_ADDITIONS].sort(comparePaths));
    expect(hashPathSet(ACQUISITION_ROUTE_SELECTION_KEYS)).toBe(
      "e974b423f108832539b376d382d6ed7f6d52350cf5699b4001cb136014681473",
    );
    expect(hashPathSet(PRESENTATION_ADDITIONS)).toBe(
      "131c99e93f707abd85f3bfba1d795a975e80737495439895a6ce4d0999d1d393",
    );
    expect(hashPathSet(R07_ACTIVE_LOCALE_ADDITIONS)).toBe(
      "63262d90e5ae118be5541c7432f492618537f9ac21d81222e74a9a7b39e03213",
    );
    expect(
      activeLocaleKeys.filter((path) => ADDITIVE_ACTIVE_LOCALE_KEYS.has(path)),
    ).toEqual([...ADDITIVE_ACTIVE_LOCALE_KEYS].sort(comparePaths));
    expect(
      crypto
        .createHash("sha256")
        .update(baseActiveLocaleKeys.join("\n"))
        .digest("hex"),
    ).toBe(ACTIVE_LOCALE_KEY_SET_SHA256);
    expect([collectLeafPairs(en).length, collectLeafPairs(uk).length]).toEqual([
      ACTIVE_LOCALE_LEAF_COUNT,
      ACTIVE_LOCALE_LEAF_COUNT,
    ]);
    expect(activeMessagePathSets.map((paths) => paths.size)).toEqual([
      NON_COUNT_MESSAGE_COUNT,
      NON_COUNT_MESSAGE_COUNT,
    ]);
    expect(modelInputContinuationMessagePathSets).toEqual([
      MODEL_INPUT_CONTINUATION_MESSAGE_PATHS,
      MODEL_INPUT_CONTINUATION_MESSAGE_PATHS,
    ]);
    expect(activeUseKeySets.map((keys) => keys.length)).toEqual([
      ACTIVE_VARIABLE_USE_COUNT,
      ACTIVE_VARIABLE_USE_COUNT,
    ]);
    expect(baseUseKeySets.map((keys) => keys.length)).toEqual([
      BASE_VARIABLE_USE_COUNT,
      BASE_VARIABLE_USE_COUNT,
    ]);
    expect(modelInputUseIdentitySets).toEqual([
      MODEL_INPUT_USE_VARIABLE_IDENTITIES,
      MODEL_INPUT_USE_VARIABLE_IDENTITIES,
    ]);
    expect(modelInputContinuationIdentitySets).toEqual([
      MODEL_INPUT_CONTINUATION_VARIABLE_IDENTITIES,
      MODEL_INPUT_CONTINUATION_VARIABLE_IDENTITIES,
    ]);
    for (const useKeys of activeUseKeySets) {
      expect(
        useKeys.filter((identity) =>
          ADDITIVE_VARIABLE_USE_IDENTITIES.has(identity),
        ),
      ).toEqual([...ADDITIVE_VARIABLE_USE_IDENTITIES].sort(comparePaths));
    }
    expect(activeUseKeySets[0]).toEqual(activeUseKeySets[1]);
    expect(
      crypto
        .createHash("sha256")
        .update(baseUseKeySets[0].join("\n"))
        .digest("hex"),
    ).toBe(BASE_VARIABLE_USE_KEY_SET_SHA256);
    expect(
      [...NUMERIC_INVARIANT_USE_DECLARATIONS.keys()].filter((identity) =>
        identity.startsWith("pages.runs.modelInputUse."),
      ),
    ).toEqual(MODEL_INPUT_USE_NUMERIC_INVARIANT_IDENTITIES);
    expect(NUMERIC_INVARIANT_USE_DECLARATIONS.size).toBe(
      198 +
        5 + // Bounded dashboard paging uses and the existing range projection.
        1 + // Reported issue count is shown beside a fixed label.
        1 + // Graph edge tally.
        MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        V32_NUMERIC_USE_DECLARATIONS.length,
    );
    expect(QUANTITATIVE_USE_DECLARATIONS.size).toBe(
      246 +
        5 + // Bounded dashboard paging uses and the existing range projection.
        1 + // Reported issue count is shown beside a fixed label.
        1 + // Graph edge tally.
        MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        V32_NUMERIC_USE_DECLARATIONS.length +
        POLICY_REVISION_BASIS_NUMERIC_USE_DECLARATIONS.size,
    );
    expect(activeScans.flatMap((scan) => scan.parseFailurePaths)).toEqual([]);
    expect(declaredVariableNames).toEqual(activeVariableNames);
    expect(adjudicatedNumericUseKeys).toEqual(activeNumericUseKeys);
    for (const [identity, reason] of NON_NUMERIC_VARIABLE_USE_DECLARATIONS) {
      expect(reason.trim(), `${identity} needs a use-level reason`).not.toBe(
        "",
      );
      expect(activeUseKeySets.every((keys) => keys.includes(identity))).toBe(
        true,
      );
      expect(QUANTITATIVE_USE_DECLARATIONS.has(identity)).toBe(false);
    }
    expect(
      crypto
        .createHash("sha256")
        .update(baseNumericVariableNames.join("\n"))
        .digest("hex"),
    ).toBe(NUMERIC_VARIABLE_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(baseNonNumericVariableNames.join("\n"))
        .digest("hex"),
    ).toBe(NON_NUMERIC_VARIABLE_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(baseDeclaredVariableNames.join("\n"))
        .digest("hex"),
    ).toBe(INTERPOLATION_VARIABLE_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(
          [...NUMERIC_AGREEMENT_COHORT_DECLARATIONS.keys()]
            .map((identity) => identity.replace("#{", "\t").slice(0, -1))
            .sort(comparePaths)
            .join("\n"),
        )
        .digest("hex"),
    ).toBe(NUMERIC_AGREEMENT_COHORT_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(baseNumericInvariantUseKeys.join("\n"))
        .digest("hex"),
    ).toBe(NUMERIC_INVARIANT_USE_KEY_SET_SHA256);
    expect(
      crypto
        .createHash("sha256")
        .update(baseAdjudicatedNumericUseKeys.join("\n"))
        .digest("hex"),
    ).toBe(QUANTITATIVE_USE_DECLARATION_KEY_SET_SHA256);
    expect(cohortClassifications).toEqual({ pluralized: 11, invariant: 37 });
    expect(allClassifications).toEqual({
      pluralized: 12,
      invariant:
        236 +
        1 + // Reported issue count uses a fixed label.
        PAGED_AND_RANGE_VARIABLE_USE_IDENTITIES.length +
        1 + // Graph edge tally.
        MONOGRAPH_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        SOURCE_CLAIMS_NUMERIC_VARIABLE_USE_IDENTITIES.length +
        V32_NUMERIC_USE_DECLARATIONS.length,
    });
    expect(labelGuidedPaths.size).toBe(22);
    for (const identity of NUMERIC_AGREEMENT_COHORT_DECLARATIONS.keys()) {
      const parsedIdentity = parseNumericUseIdentity(identity);
      expect(
        parsedIdentity,
        `${identity} must be a valid point-of-use key`,
      ).toBeDefined();
      expect(
        NUMERIC_VARIABLE_REASONS.has(parsedIdentity![1]),
        `${identity} must use a declared numeric variable`,
      ).toBe(true);
    }
    for (const [identity, declaration] of QUANTITATIVE_USE_DECLARATIONS) {
      expect(
        declaration.reason.trim(),
        `${identity} needs a declaration reason`,
      ).not.toBe("");
    }
    for (const [variable, reason] of NUMERIC_VARIABLE_REASONS) {
      expect(
        reason.trim(),
        `${variable} needs a numeric-variable reason`,
      ).not.toBe("");
    }
    for (const [variable, reason] of NON_NUMERIC_VARIABLE_REASONS) {
      expect(
        reason.trim(),
        `${variable} needs a nonnumeric-variable reason`,
      ).not.toBe("");
    }
    for (const [identity, declaration] of NUMERIC_INVARIANT_USE_DECLARATIONS) {
      const parsedIdentity = parseNumericUseIdentity(identity);
      expect(
        parsedIdentity,
        `${identity} must be a valid point-of-use key`,
      ).toBeDefined();
      expect(
        NUMERIC_VARIABLE_REASONS.has(parsedIdentity![1]),
        `${identity} must use a declared numeric variable`,
      ).toBe(true);
      expect(
        declaration.reason.trim(),
        `${identity} needs an invariant-use reason`,
      ).not.toBe("");
      expect(declaration.classification).toBe("invariant");
    }
  });

  it.each([
    ["en", "en-US", en],
    ["uk", "uk-UA", uk],
  ] as const)(
    "requires complete active %s quantitative-use declarations",
    (locale, intlLocale, catalog) => {
      expect(
        collectNumericUseDeclarationFailures(
          catalog,
          locale,
          intlLocale,
          QUANTITATIVE_USE_DECLARATIONS,
        ),
      ).toEqual([]);
    },
  );

  it.each([
    ["en", en],
    ["ru", ru],
    ["uk", uk],
  ] as const)(
    "requires declared interpolation kinds for every present %s message",
    (locale, catalog) => {
      expect(collectVariableKindDeclarationFailures(catalog, locale)).toEqual(
        [],
      );
    },
  );

  it.each([
    ["en", en],
    ["ru", ru],
    ["uk", uk],
  ] as const)(
    "rejects removal of Native authority-boundary variable kinds in %s",
    (locale, catalog) => {
      const declarations = new Map(NON_NUMERIC_VARIABLE_REASONS);
      const variables = ["currentness", "publication", "purpose"];
      variables.forEach((variable) => declarations.delete(variable));

      expect(
        collectVariableKindDeclarationFailures(
          catalog,
          locale,
          NUMERIC_VARIABLE_REASONS,
          declarations,
        ),
      ).toEqual(
        variables
          .map(
            (variable) =>
              `${locale}:pages.runs.candidateSimulation.modelInputContinuationBoundary#{${variable}}:variable-kind-undeclared`,
          )
          .sort(comparePaths),
      );
    },
  );
});
