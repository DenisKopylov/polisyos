import { measuredReplaySearch } from "./measuredReplay";

const runId = "core-run-42";
const replayPins = {
  manifest_artifact_id: `sha256:${"a".repeat(64)}`,
  manifest_schema_version: "0.1.0",
  paper_projection_rule_version: "policyos.runtime.run_paper.v1",
  paper_projection_hash: `sha256:${"b".repeat(64)}`,
};

function launchSearch(overrides: Record<string, string> = {}): string {
  const params = new URLSearchParams({
    mode: "nl",
    fromRun: runId,
    reopenMeasured: "1",
    ...replayPins,
    ...overrides,
  });
  return `?${params.toString()}`;
}

describe("measuredReplaySearch", () => {
  it("returns only the exact four run-paper pins for the selected NL run", () => {
    expect(measuredReplaySearch(launchSearch(), runId)).toBe(
      "?manifest_artifact_id=sha256%3A" +
        "a".repeat(64) +
        "&manifest_schema_version=0.1.0" +
        "&paper_projection_rule_version=policyos.runtime.run_paper.v1" +
        "&paper_projection_hash=sha256%3A" +
        "b".repeat(64),
    );
  });

  it.each([
    ["missing search", "", runId],
    ["missing selected run", launchSearch(), null],
    ["blank selected run", launchSearch(), " "],
    ["mismatched run", launchSearch(), "core-run-43"],
    ["workflow mode", launchSearch({ mode: "workflow" }), runId],
    ["missing explicit choice", launchSearch({ reopenMeasured: "0" }), runId],
    [
      "partial replay tuple",
      launchSearch().replace(/&paper_projection_hash=[^&]+/u, ""),
      runId,
    ],
    ["unknown input", `${launchSearch()}&selected_program_id=program-1`, runId],
    [
      "malformed escape",
      launchSearch().replace(
        /paper_projection_hash=[^&]+/u,
        "paper_projection_hash=%E0%A4%A",
      ),
      runId,
    ],
    [
      "invalid manifest id",
      launchSearch({ manifest_artifact_id: "manifest-1" }),
      runId,
    ],
    [
      "unsupported schema",
      launchSearch({ manifest_schema_version: "0.2.0" }),
      runId,
    ],
    [
      "unsupported projection rule",
      launchSearch({
        paper_projection_rule_version: "policyos.runtime.run_paper.v2",
      }),
      runId,
    ],
    [
      "invalid projection hash",
      launchSearch({ paper_projection_hash: "sha256:bad" }),
      runId,
    ],
  ] as const)("rejects %s", (_name, search, selectedRunId) => {
    expect(measuredReplaySearch(search, selectedRunId)).toBeNull();
  });

  it.each([
    ["mode", "workflow"],
    ["fromRun", runId],
    ["reopenMeasured", "1"],
    ["manifest_artifact_id", replayPins.manifest_artifact_id],
    ["manifest_schema_version", replayPins.manifest_schema_version],
    ["paper_projection_rule_version", replayPins.paper_projection_rule_version],
    ["paper_projection_hash", replayPins.paper_projection_hash],
  ] as const)("rejects a duplicate %s field", (key, value) => {
    expect(
      measuredReplaySearch(`${launchSearch()}&${key}=${value}`, runId),
    ).toBeNull();
  });
});
