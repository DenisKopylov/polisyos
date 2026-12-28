import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const scriptPath = fileURLToPath(
  new URL("./generate-human-decision.mjs", import.meta.url),
);
const scriptsDirectory = path.dirname(fileURLToPath(import.meta.url));
const dashboardRoot = path.resolve(scriptsDirectory, "..");
const repositoryRoot = path.resolve(scriptsDirectory, "../../..");
const canonicalOpenApiPath = path.join(
  repositoryRoot,
  "schemas/runtime_api_v1.openapi.json",
);
const humanDecisionFixturePath = path.join(
  dashboardRoot,
  "src/test/fixtures/humanDecision.ts",
);

async function withDashboardTemp(run) {
  const directory = await fs.mkdtemp(
    path.join(dashboardRoot, ".tmp-human-decision-"),
  );
  try {
    return await run(directory);
  } finally {
    await fs.rm(directory, { recursive: true, force: true });
  }
}

async function canonicalDocument() {
  return JSON.parse(await fs.readFile(canonicalOpenApiPath, "utf8"));
}

async function writeDocument(directory, document, name) {
  const filePath = path.join(directory, name);
  await fs.writeFile(filePath, JSON.stringify(document), {
    encoding: "utf8",
    mode: 0o600,
  });
  return filePath;
}

function runGenerator(inputPath, outputPath) {
  return spawnSync(
    process.execPath,
    [scriptPath, "--openapi", inputPath, "--output", outputPath],
    { cwd: repositoryRoot, encoding: "utf8" },
  );
}

function runRuntimeProbe(generatedPath) {
  const generatedUrl = pathToFileURL(generatedPath).href;
  const fixtureUrl = pathToFileURL(humanDecisionFixturePath).href;
  const source = [
    'import assert from "node:assert/strict";',
    "import { availableHumanDecisionGate, producerMissingHumanDecisionGate } from " +
      JSON.stringify(fixtureUrl) +
      ";",
    "import * as generated from " + JSON.stringify(generatedUrl) + ";",
    "const gate = generated.humanDecisionGateStructure;",
    "const available = availableHumanDecisionGate();",
    "assert.equal(gate.safeParse(available).success, true);",
    "const missingProfile = structuredClone(available);",
    "delete missingProfile.decision_request.framing_revision_ref.manifest_profile_sha256;",
    "assert.equal(gate.safeParse(missingProfile).success, false);",
    "const wrongKind = structuredClone(available);",
    'wrongKind.decision_request.framing_revision_ref.kind = "runtime.unrelated";',
    "assert.equal(gate.safeParse(wrongKind).success, false);",
    "assert.equal(gate.safeParse(producerMissingHumanDecisionGate()).success, true);",
    "assert.equal(generated.humanDecisionReplaySelectorStructure.safeParse(available.continuation).success, true);",
    "assert.equal(generated.humanDecisionReplaySelectorStructure.safeParse(null).success, false);",
    "const missingAuthority = { ...available }; delete missingAuthority.operational_authority;",
    "assert.equal(gate.safeParse(missingAuthority).success, false);",
    "assert.equal(gate.safeParse({ ...available, operational_authority: true }).success, false);",
    "assert.equal(gate.safeParse({ ...available, unexpected_wire_field: true }).success, false);",
    "const withoutOptionalSource = { ...available }; delete withoutOptionalSource.source_ref;",
    "assert.equal(gate.safeParse(withoutOptionalSource).success, true);",
    "const withoutContinuation = { ...available }; delete withoutContinuation.continuation;",
    "assert.equal(gate.safeParse(withoutContinuation).success, true);",
    'const badAction = structuredClone(available); badAction.continuation.action_kind = "Bad action"; badAction.submission.selector.action_kind = "Bad action";',
    "assert.equal(gate.safeParse(badAction).success, false);",
    "const badExposure = structuredClone(available); badExposure.exposure.unexpected = true;",
    "assert.equal(gate.safeParse(badExposure).success, false);",
    "const missingSelectorAuthority = structuredClone(available); delete missingSelectorAuthority.continuation.operational_authority; delete missingSelectorAuthority.submission.selector.operational_authority;",
    "assert.equal(gate.safeParse(missingSelectorAuthority).success, false);",
    'const componentExports = Object.keys(generated).filter((name) => name.endsWith("Structure") && name[0] === name[0].toUpperCase()).sort();',
    'assert.deepEqual(componentExports, ["FiveRightsRequirementStructure", "HumanDecisionAllowedDecisionStructure", "HumanDecisionContestabilitySurfaceStructure", "HumanDecisionExposureSurfaceStructure", "HumanDecisionFiveRightsBindingStructure", "HumanDecisionFramingRevisionReferenceSurfaceStructure", "HumanDecisionGateReasonStructure", "HumanDecisionMandateSurfaceStructure", "HumanDecisionPA2ReplaySelectorStructure", "HumanDecisionProductionReplaySelectorStructure", "HumanDecisionRequestSurfaceStructure", "HumanDecisionSubmissionSurfaceStructure"]);',
  ].join("\n");
  return spawnSync(
    process.execPath,
    ["--experimental-strip-types", "--input-type=module", "-e", source],
    { cwd: dashboardRoot, encoding: "utf8" },
  );
}

test("canonical OpenAPI closure generates executable strict schemas used by the real dashboard fixture", async () => {
  const document = await canonicalDocument();
  await withDashboardTemp(async (directory) => {
    const inputPath = await writeDocument(
      directory,
      document,
      "canonical.json",
    );
    const outputPath = path.join(directory, "generated.mjs");
    const generated = runGenerator(inputPath, outputPath);
    assert.equal(generated.status, 0, generated.stderr);
    const probe = runRuntimeProbe(outputPath);
    assert.equal(probe.status, 0, probe.stdout + probe.stderr);
  });
});

test("the v1 role contract refuses missing required authority before replacing output", async () => {
  const document = await canonicalDocument();
  const gate = document.components.schemas.HumanDecisionGateResponse;
  gate.required = gate.required.filter(
    (field) => field !== "operational_authority",
  );
  await withDashboardTemp(async (directory) => {
    const inputPath = await writeDocument(
      directory,
      document,
      "authority-missing.json",
    );
    const outputPath = path.join(directory, "preserve.mjs");
    await fs.writeFile(outputPath, "preserve this output", {
      encoding: "utf8",
      mode: 0o600,
    });
    const result = runGenerator(inputPath, outputPath);
    assert.notEqual(result.status, 0);
    assert.ok(result.stderr.toLowerCase().includes("authority"), result.stderr);
    assert.equal(await fs.readFile(outputPath, "utf8"), "preserve this output");
  });
});

test("a v1 provenance role cannot lose a declared required member", async () => {
  const document = await canonicalDocument();
  const metadata =
    document.components.schemas.HumanDecisionGateResponse["x-policyos"];
  metadata.provenance = metadata.provenance.filter(
    (field) => field !== "verifier_epoch",
  );
  await withDashboardTemp(async (directory) => {
    const inputPath = await writeDocument(
      directory,
      document,
      "provenance-missing.json",
    );
    const outputPath = path.join(directory, "unused.mjs");
    const result = runGenerator(inputPath, outputPath);
    assert.notEqual(result.status, 0);
    assert.ok(
      result.stderr.toLowerCase().includes("provenance"),
      result.stderr,
    );
    await assert.rejects(fs.lstat(outputPath), { code: "ENOENT" });
  });
});

test("unknown schema keywords fail closed", async () => {
  const document = await canonicalDocument();
  document.components.schemas.HumanDecisionGateResponse.properties.status.unrecognizedAssertion = true;
  await withDashboardTemp(async (directory) => {
    const inputPath = await writeDocument(
      directory,
      document,
      "unknown-keyword.json",
    );
    const outputPath = path.join(directory, "unused.mjs");
    const result = runGenerator(inputPath, outputPath);
    assert.notEqual(result.status, 0);
    assert.ok(
      result.stderr.includes("Unsupported OpenAPI keyword"),
      result.stderr,
    );
    await assert.rejects(fs.lstat(outputPath), { code: "ENOENT" });
  });
});
