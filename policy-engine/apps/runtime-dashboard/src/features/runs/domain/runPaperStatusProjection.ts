import type { RunPaperPacket } from "@/features/runs/api/useRunPaper";
import {
  buildRunPaperSemanticRoster,
  presentRunPaper,
  type RunPaperSemanticNode,
} from "./runPaperPresentation";

export type RunPaperStatusFact = Readonly<{
  path: string;
  value: string | number | boolean | null;
  shape?: "array" | "object";
}>;

export type RunPaperStatusProjection = Readonly<{
  packetSchemaVersion: RunPaperPacket["packet_schema_version"];
  projectionHash: string;
  projectionRuleVersion: RunPaperPacket["projection_rule_version"];
  runId: string;
  intendedAudiences: RunPaperPacket["intended_audiences"];
  facts: readonly RunPaperStatusFact[];
}>;

const presentationToPacketMember: Readonly<Record<string, string>> = {
  artifactLinks: "artifact_links",
  basisBinding: "basis_binding",
  caseRecord: "case_record",
  intendedAudiences: "intended_audiences",
  packetSchemaVersion: "packet_schema_version",
  projectionHash: "projection_hash",
  projectionRuleVersion: "projection_rule_version",
  replayAddress: "replay_address",
  replayPins: "replay_pins",
  reportHref: "report_href",
  stableAddress: "stable_address",
  stageTrace: "stage_trace",
};

const statusMembers = new Set([
  "abstentions",
  "availability",
  "authority_projection",
  "authority_purpose",
  "authority_state",
  "certified_for",
  "claim_bridge_pending",
  "claim_currentness",
  "claim_predicate_class",
  "closure_signal",
  "completed_batch_denominator_established",
  "blockers",
  "currentness",
  "decision_validity_review_required",
  "decision_validity_status",
  "denied_uses",
  "may_authorize",
  "may_not_use_for",
  "limitations",
  "not_certified_for",
  "objections",
  "posture",
  "reason_code",
  "source_authority",
  "state",
  "status",
  "uncertainty",
]);

const statusSuffixes = [
  "_authority_projection",
  "_authority_state",
  "_currentness",
  "_may_authorize",
  "_predicate_class",
  "_review_required",
  "_state",
  "_status",
  "_terminality",
  "_uncertainty",
];

const evidenceMembers = new Set([
  "as_of",
  "artifact_id",
  "kind",
  "media_type",
  "manifest_profile_sha256",
  "schema_name",
  "schema_version",
  "source_authority",
  "tx_at",
  "valid_at",
  "verified_at",
  "vocabulary_ref",
]);

function packetPath(presentationPath: string): string {
  if (!presentationPath) return "";
  const parts = presentationPath.slice(1).split("/");
  const presentationMember = parts[0] ?? "";
  const packetMember =
    presentationToPacketMember[presentationMember] ?? presentationMember;
  return (
    "/" +
    packetMember +
    (parts.length > 1 ? "/" + parts.slice(1).join("/") : "")
  );
}

function memberOf(path: string): string {
  return path.split("/").at(-1) ?? "";
}

function isStatusFactPath(path: string): boolean {
  const member = memberOf(path);
  return (
    statusMembers.has(member) ||
    statusSuffixes.some((suffix) => member.endsWith(suffix))
  );
}

function isEvidenceFactPath(path: string): boolean {
  const member = memberOf(path);
  return (
    evidenceMembers.has(member) ||
    member === "ref" ||
    member.endsWith("_ref") ||
    member.endsWith("_refs") ||
    member.endsWith("_content_hash") ||
    member.endsWith("_digest") ||
    member.endsWith("_at") ||
    member.endsWith("_as_of") ||
    member.endsWith("_sha256") ||
    member.endsWith("_schema_name") ||
    member.endsWith("_schema_version") ||
    member.endsWith("_rule_version")
  );
}

function factFromNode(node: RunPaperSemanticNode): RunPaperStatusFact {
  const path = packetPath(node.path);
  switch (node.kind) {
    case "array":
      return { path, value: node.length, shape: "array" };
    case "object":
      return { path, value: node.members.join(","), shape: "object" };
    case "null":
      return { path, value: null };
    case "boolean":
    case "number":
    case "string":
      return { path, value: node.value };
  }
}

/** Project exact status, authority and source-reference facts from one packet. */
export function buildRunPaperStatusProjection(
  packet: RunPaperPacket,
): RunPaperStatusProjection {
  const paper = presentRunPaper(packet);
  const roster = buildRunPaperSemanticRoster(paper);
  const roots = new Set(
    roster
      .map((node) => packetPath(node.path))
      .filter((path) => isStatusFactPath(path) || isEvidenceFactPath(path)),
  );
  const facts = roster
    .filter((node) => {
      // Inspect only this fact's ancestors. A packet can contain many
      // independent issues and references at the same depth.
      let path = packetPath(node.path);
      while (path) {
        if (roots.has(path)) return true;
        const separator = path.lastIndexOf("/");
        if (separator <= 0) break;
        path = path.slice(0, separator);
      }
      return false;
    })
    .map(factFromNode);
  return Object.freeze({
    packetSchemaVersion: paper.packetSchemaVersion,
    projectionHash: paper.projectionHash,
    projectionRuleVersion: paper.projectionRuleVersion,
    runId: paper.run.run_id,
    intendedAudiences: paper.intendedAudiences,
    facts: Object.freeze(facts),
  });
}

function markdownCell(value: string): string {
  return value
    .split("|")
    .join(String.fromCharCode(92) + "|")
    .split(String.fromCharCode(13))
    .join(" ")
    .split(String.fromCharCode(10))
    .join(" ");
}

function displayFact(fact: RunPaperStatusFact): string {
  if (fact.shape === "object") return "object fields: " + String(fact.value);
  if (fact.shape === "array") return "array length: " + String(fact.value);
  return JSON.stringify(fact.value);
}

/** Render a status-and-evidence sidecar from the same packet used by the screen. */
export function renderRunPaperStatusMarkdown(
  projection: RunPaperStatusProjection,
): string {
  const rows = projection.facts.map(
    (fact) =>
      "| " +
      markdownCell(fact.path || "/") +
      " | " +
      markdownCell(displayFact(fact)) +
      " |",
  );
  return [
    "# Run-paper status facts",
    "",
    "- Run ID: " + markdownCell(projection.runId),
    "- Packet schema: " + markdownCell(projection.packetSchemaVersion),
    "- Projection rule: " + markdownCell(projection.projectionRuleVersion),
    "- Projection hash: " + markdownCell(projection.projectionHash),
    "- Intended audiences: " +
      markdownCell(projection.intendedAudiences.join(", ")),
    "- This summary preserves reported values and does not grant authority; unknown or absent values remain as reported.",
    "",
    "## Status facets and supporting references",
    "",
    "| Packet path | Exact value or reference detail |",
    "| --- | --- |",
    ...rows,
    "",
  ].join(String.fromCharCode(10));
}
