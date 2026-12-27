const REPLAY_CONTEXT_KEYS = [
  "mode",
  "fromRun",
  "reopenMeasured",
  "manifest_artifact_id",
  "manifest_schema_version",
  "paper_projection_rule_version",
  "paper_projection_hash",
] as const;
const REPLAY_CONTEXT_KEY_SET = new Set<string>(REPLAY_CONTEXT_KEYS);

const SHA256_REFERENCE = /^sha256:[0-9a-f]{64}$/u;
const RUN_PAPER_MANIFEST_SCHEMA_VERSION = "0.1.0";
const RUN_PAPER_PROJECTION_RULE_VERSION = "policyos.runtime.run_paper.v1";

/**
 * Carry one current run-paper selection into a measured-capacity reopen.
 *
 * The returned query contains only the four validated run-paper replay pins.
 * Every other launch pointer is rejected so Runtime can reopen the selected
 * handoff against the current authenticated request and source scope.
 */
export function measuredReplaySearch(
  rawSearch: string,
  fromRunId: string | null | undefined,
): string | null {
  if (
    typeof fromRunId !== "string" ||
    fromRunId.length === 0 ||
    fromRunId.trim() !== fromRunId ||
    !rawSearch.startsWith("?") ||
    rawSearch.length < 2 ||
    rawSearch.includes("#")
  ) {
    return null;
  }

  try {
    decodeURIComponent(rawSearch.slice(1).replace(/\+/gu, " "));
  } catch {
    return null;
  }

  const params = new URLSearchParams(rawSearch);
  const actualKeys = Array.from(params.keys());
  if (
    actualKeys.length !== REPLAY_CONTEXT_KEYS.length ||
    actualKeys.some((key) => !REPLAY_CONTEXT_KEY_SET.has(key)) ||
    REPLAY_CONTEXT_KEYS.some((key) => params.getAll(key).length !== 1)
  ) {
    return null;
  }

  if (
    params.get("mode") !== "nl" ||
    params.get("fromRun") !== fromRunId ||
    params.get("reopenMeasured") !== "1"
  ) {
    return null;
  }

  const manifestArtifactId = params.get("manifest_artifact_id");
  const manifestSchemaVersion = params.get("manifest_schema_version");
  const projectionRuleVersion = params.get("paper_projection_rule_version");
  const projectionHash = params.get("paper_projection_hash");
  if (
    manifestArtifactId === null ||
    !SHA256_REFERENCE.test(manifestArtifactId) ||
    manifestSchemaVersion !== RUN_PAPER_MANIFEST_SCHEMA_VERSION ||
    projectionRuleVersion !== RUN_PAPER_PROJECTION_RULE_VERSION ||
    projectionHash === null ||
    !SHA256_REFERENCE.test(projectionHash)
  ) {
    return null;
  }

  const replayPins = new URLSearchParams();
  replayPins.set("manifest_artifact_id", manifestArtifactId);
  replayPins.set("manifest_schema_version", manifestSchemaVersion);
  replayPins.set("paper_projection_rule_version", projectionRuleVersion);
  replayPins.set("paper_projection_hash", projectionHash);
  return `?${replayPins.toString()}`;
}
