import { spawnSync } from "node:child_process";
import { resolve } from "node:path";

import {
  parsePersistenceProcessResult,
  repositoryPythonExecutable,
} from "@/test/evidence/persistenceProcessResult";

import { normalizeWorkflow } from "@/shared/lib/domain/workflow";

describe("workflow domain", () => {
  it("source flips reject every C22d return vocabulary revival", () => {
    const repositoryRoot = resolve(process.cwd(), "../..");
    const script = String.raw`
import json
from pathlib import Path
from architecture.atlas_surfaces import check_status_retirement_inventory as checker

inventory = json.loads(Path("architecture/atlas_surfaces/status-retirement-inventory.json").read_text())
debt = json.loads(Path("architecture/atlas_surfaces/ds4-waist-debt-register.json").read_text())
paths = {
    "semantic-simulation-to-severity": [
        "apps/runtime-dashboard/src/shared/lib/domain/simulation.ts",
        "apps/runtime-dashboard/src/features/artifacts/components/simulation/MetricsPanel.tsx",
    ],
    "semantic-composer-resolve-launch-badge-kind": [
        "apps/runtime-dashboard/src/features/composer/domain/launchPresentation.ts",
        "apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx",
    ],
    "semantic-launch-run-resolve-status-kind": [
        "apps/runtime-dashboard/src/features/composer/domain/launchPresentation.ts",
        "apps/runtime-dashboard/src/features/composer/routes/LaunchRunPage.tsx",
    ],
    "semantic-workflow-dag-status-kind": [
        "apps/runtime-dashboard/src/features/runs/components/WorkflowDagPanel.tsx",
    ],
}
rows = {}
for row in inventory["semantic_exemptions"]:
    candidate_id = row["candidate_id"]
    if candidate_id in paths:
        row["current_definition_state"] = "retired"
        row["protected_source_paths"] = paths[candidate_id]
        rows[candidate_id] = row

failures = []
source_overrides = {}
expected_errors = {}
for index, (candidate_id, row) in enumerate(rows.items()):
    members = ", ".join(repr(member) for member in row["literal_members"])
    path = row["source_span"]["path"]
    source_overrides[path] = (
        source_overrides.get(path, "")
        + f"export const REVIVED_{index} = [{members}] as const;\n"
    )
    expected_errors[candidate_id] = (
        f"retired_semantic_definition_survives:{candidate_id}"
    )

errors = checker.validate_inventory(
    inventory,
    debt,
    source_overrides=source_overrides,
    live_probes=False,
)
for candidate_id, expected in expected_errors.items():
    if expected not in errors:
        failures.append(candidate_id + ": source flip escaped")

fake_owner = "apps/runtime-dashboard/src/features/composer/domain/launchPresentation.ts"
fake_consumer = "apps/runtime-dashboard/src/features/composer/routes/LaunchRunPage.tsx"
fake_sibling = "apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx"
lookalike_errors = checker.validate_inventory(
    inventory,
    debt,
    source_overrides={
        fake_owner: (
            "export interface RunLaunchResponse { status: 'accepted' | 'rejected' }\n"
            "export type BadgeTone = 'ok' | 'fail';\n"
            "export function launchStatusTone(status: RunLaunchResponse['status']): BadgeTone {\n"
            "  return status === 'accepted' ? 'ok' : 'fail';\n}\n"
        ),
        fake_consumer: (
            "import { launchStatusTone, type RunLaunchResponse } from '../domain/launchPresentation';\n"
            "import { Badge } from '@polisyos/atlas-ui';\n"
            "export const Probe = ({ status }: { status: RunLaunchResponse['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        ),
        fake_sibling: (
            "import { launchStatusTone, type RunLaunchResponse } from '../domain/launchPresentation';\n"
            "import { Badge } from '@polisyos/atlas-ui';\n"
            "export const SiblingProbe = ({ status }: { status: RunLaunchResponse['status'] }) => "
            "<Badge kind={launchStatusTone(status)}>x</Badge>;\n"
        ),
    },
    live_probes=False,
)
expected_lookalike_errors = {
    "retired_semantic_definition_survives:semantic-composer-resolve-launch-badge-kind",
    "retired_semantic_definition_survives:semantic-launch-run-resolve-status-kind",
}
missing_lookalike_errors = expected_lookalike_errors - set(lookalike_errors)
if missing_lookalike_errors:
    failures.append(
        "local generated-looking launch owner escaped symbol-origin guard: "
        + ", ".join(sorted(missing_lookalike_errors))
    )

print(json.dumps({"ok": not failures, "failures": failures}))
if failures:
    raise SystemExit(1)
`;
    const result = spawnSync(repositoryPythonExecutable(), ["-c", script], {
      cwd: repositoryRoot,
      encoding: "utf8",
      timeout: 60_000,
    });

    expect(parsePersistenceProcessResult(result)).toEqual({
      status: 0,
      stderr: "",
      value: { ok: true, failures: [] },
    });
  }, 65_000);

  it("normalizes workflow payloads and derives summary defaults", () => {
    const model = normalizeWorkflow({
      edges: [
        { from_alias: "alpha_node", to_alias: "beta_node" },
        { from_alias: "", to_alias: "skip" },
      ],
      nodes: [
        {
          alias: "beta_node",
          artifact_ids: ["artifact-1", null],
          depends_on: ["alpha_node", null],
          depth: "2",
          duration_ms: 200,
          error_code: "E_NODE",
          error_message: "Node failed",
          heat: "0.3",
          input_artifact_ids: ["input-1", false],
          node_id: 42,
          output_artifact_ids: ["output-1"],
          status: "skip",
        },
        {
          alias: "alpha_node",
          artifact_ids: [],
          depends_on: [""],
          depth: -1,
          duration_ms: -10,
          heat: -1,
          input_artifact_ids: [null, "input-a"],
          output_artifact_ids: ["output-a", 2],
          status: "PASS",
        },
        null,
      ],
      notes: ["first", null, 2],
      run_id: "run-42",
      summary: {
        critical_path_duration_ms: 200,
        edge_count: "4",
        error_policy: "halt",
        fail_count: "2",
        max_depth: "3",
        node_count: "9",
        ok_count: 1,
        skip_count: 1,
        status: "running",
        workflow_id: 123,
      },
    });

    expect(model.runId).toBe("run-42");
    expect(model.nodes).toEqual([
      expect.objectContaining({
        alias: "alpha_node",
        artifactIds: [],
        depth: 0,
        durationMs: null,
        heat: null,
        label: "Alpha Node",
        outputArtifactIds: ["output-a", "2"],
        status: "unknown",
      }),
      expect.objectContaining({
        alias: "beta_node",
        artifactIds: ["artifact-1"],
        dependsOn: ["alpha_node"],
        depth: 2,
        durationMs: 200,
        errorCode: "E_NODE",
        errorMessage: "Node failed",
        heat: 1,
        inputArtifactIds: ["input-1"],
        nodeId: "42",
        outputArtifactIds: ["output-1"],
        status: "skip",
      }),
    ]);
    expect(model.edges).toEqual([
      { fromAlias: "alpha_node", toAlias: "beta_node" },
    ]);
    expect(model.notes).toEqual(["first", "2"]);
    expect(model.summary).toEqual({
      criticalPathDurationMs: 200,
      edgeCount: 4,
      errorPolicy: "halt",
      failCount: 2,
      maxDepth: 3,
      nodeCount: 9,
      okCount: 1,
      skipCount: 1,
      status: "running",
      workflowId: "123",
    });
  });

  it("returns a safe empty model for invalid payloads", () => {
    expect(normalizeWorkflow(null)).toEqual({
      edges: [],
      nodes: [],
      notes: [],
      runId: "unknown",
      summary: {
        criticalPathDurationMs: null,
        edgeCount: 0,
        errorPolicy: null,
        failCount: 0,
        maxDepth: 0,
        nodeCount: 0,
        okCount: 0,
        skipCount: 0,
        status: null,
        workflowId: null,
      },
    });
  });

  it("distinguishes measured workflow timing from legacy and malformed zeroes", () => {
    const model = normalizeWorkflow({
      nodes: [
        {
          alias: "legacy_zero",
          depth: 0,
          duration_ms: 0,
          heat: 0,
          status: "ok",
        },
        {
          alias: "legacy_positive",
          depth: 0,
          duration_ms: 70,
          heat: 0,
          status: "ok",
        },
        {
          alias: "explicit_unknown",
          depth: 0,
          duration_ms: 70,
          observed_duration_ms: null,
          heat: 0,
          status: "ok",
        },
        {
          alias: "measured_zero",
          depth: 0,
          duration_ms: 0,
          observed_duration_ms: 0,
          heat: 0,
          status: "ok",
        },
        {
          alias: "measured_positive",
          depth: 0,
          duration_ms: 90,
          observed_duration_ms: 90,
          heat: 0,
          status: "ok",
        },
        {
          alias: "malformed_measurement",
          depth: 0,
          duration_ms: 100,
          observed_duration_ms: 1.5,
          heat: 0,
          status: "ok",
        },
        {
          alias: "malformed_legacy",
          depth: 0,
          duration_ms: -1,
          heat: 0,
          status: "ok",
        },
      ],
      summary: {
        critical_path_duration_ms: 0,
      },
    });

    expect(
      Object.fromEntries(
        model.nodes.map(({ alias, durationMs }) => [alias, durationMs]),
      ),
    ).toEqual({
      explicit_unknown: null,
      legacy_positive: 70,
      legacy_zero: null,
      malformed_legacy: null,
      malformed_measurement: null,
      measured_positive: 90,
      measured_zero: 0,
    });
    expect(
      Object.fromEntries(model.nodes.map(({ alias, heat }) => [alias, heat])),
    ).toMatchObject({
      explicit_unknown: null,
      legacy_zero: null,
      malformed_legacy: null,
      malformed_measurement: null,
      measured_positive: 1,
      measured_zero: 0,
    });
    expect(model.summary.criticalPathDurationMs).toBe(0);
  });
});
