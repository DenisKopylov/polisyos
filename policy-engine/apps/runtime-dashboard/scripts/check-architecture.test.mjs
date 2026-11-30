import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test, { after, before } from "node:test";

import { scanFileImports, scanSourceTree } from "./check-architecture.mjs";

let fixtureRoot;
let sourceRoot;

before(async () => {
  fixtureRoot = await fs.mkdtemp(path.join(os.tmpdir(), "policyos-ui03-"));
  sourceRoot = path.join(fixtureRoot, "src");

  for (const relativePath of [
    "api",
    "features/artifacts",
    "features/runs/__tests__",
    "features/runs/domain",
    "shared/lib/domain",
  ]) {
    await fs.mkdir(path.join(sourceRoot, relativePath), { recursive: true });
  }

  await Promise.all([
    fs.writeFile(
      path.join(sourceRoot, "features/runs/index.ts"),
      "export type Run = { id: string };\n",
    ),
    fs.writeFile(
      path.join(sourceRoot, "features/runs/__tests__/fixture.ts"),
      "export const fixture = true;\n",
    ),
    fs.writeFile(
      path.join(sourceRoot, "features/runs/domain/runExecutionHte.ts"),
      "export type RunExecutionHte = { id: string };\n",
    ),
    fs.writeFile(
      path.join(sourceRoot, "shared/lib/domain/runExecutionHte.ts"),
      "export type RunExecutionHte = { id: string };\n",
    ),
    fs.writeFile(
      path.join(sourceRoot, "api/validators.ts"),
      'import "./validators.test";\n',
    ),
    fs.writeFile(
      path.join(sourceRoot, "api/validators.test.ts"),
      'import { Run } from "@/features/runs";\n',
    ),
    fs.writeFile(
      path.join(sourceRoot, "features/artifacts/BureaucraticArtifactView.tsx"),
      'import { testOnly } from "@/api/validators.test";\n',
    ),
  ]);
});

after(async () => {
  if (fixtureRoot) await fs.rm(fixtureRoot, { recursive: true, force: true });
});

function scan(relativePath, sourceText) {
  return scanFileImports(path.join(fixtureRoot, relativePath), sourceText, {
    projectRoot: fixtureRoot,
    srcRoot: sourceRoot,
  });
}

const violatingProductionImports = [
  ["static imports", 'import type { Run } from "@/features/runs";'],
  ["import type nodes", 'type Run = import("@/features/runs").Run;'],
  [
    "typeof import type nodes",
    'type FeatureModule = typeof import("@/features/runs");',
  ],
  [
    "dynamic imports with a no-substitution template literal",
    "void import(`@/features/runs`, {});",
  ],
  [
    "TypeScript import-equals require declarations",
    'import feature = require("@/features/runs");',
  ],
  [
    "static CommonJS require calls",
    'const feature = require("@/features/runs");',
  ],
];

for (const [syntax, sourceText] of violatingProductionImports) {
  test(`production API scan rejects feature ${syntax}`, () => {
    const violations = scan("src/api/hooks/probe.ts", sourceText);

    assert.equal(violations.length, 1);
    assert.equal(violations[0].rule_id, "api-no-features");
    assert.equal(
      violations[0].resolved_target_path,
      "apps/runtime-dashboard/src/features/runs/index.ts",
    );
  });
}

test("production API scan accepts a canonical shared owner", () => {
  assert.deepEqual(
    scan(
      "src/api/hooks/probe.ts",
      'import type { RunExecutionHte } from "@/shared/lib/domain/runExecutionHte";',
    ),
    [],
  );
});

test("configured API integration tests may mount a feature consumer", () => {
  assert.deepEqual(
    scan(
      "src/api/hooks/runDetailsHteActualGet.test.tsx",
      'import { Run } from "@/features/runs";',
    ),
    [],
  );
});

test("Vitest-supported API spec modules are recognized by the unit glob", () => {
  assert.deepEqual(
    scan(
      "src/api/hooks/runDetailsHteActualGet.spec.ts",
      'import { Run } from "@/features/runs";',
    ),
    [],
  );
});

test("an __tests__ directory alone does not grant API test scope", () => {
  const violations = scan(
    "src/api/hooks/__tests__/fixture.ts",
    'import { Run } from "@/features/runs";',
  );

  assert.equal(violations.length, 1);
  assert.equal(violations[0].rule_id, "api-no-features");
});

test("API browser tests are not exempt outside the configured browser project", () => {
  const violations = scan(
    "src/api/hooks/probe.browser.test.tsx",
    'import { Run } from "@/features/runs";',
  );

  assert.equal(violations.length, 1);
  assert.equal(violations[0].rule_id, "api-no-features");
});

test("the stock tree scan blocks production importers but permits test fixtures", async () => {
  const result = await scanSourceTree({ projectRoot: fixtureRoot });

  assert.deepEqual(
    result.violations
      .map(({ source_path, resolved_target_path, rule_id }) => ({
        rule_id,
        source_path,
        resolved_target_path,
      }))
      .sort((left, right) => left.source_path.localeCompare(right.source_path)),
    [
      {
        rule_id: "api-no-test-imports",
        source_path: "apps/runtime-dashboard/src/api/validators.ts",
        resolved_target_path:
          "apps/runtime-dashboard/src/api/validators.test.ts",
      },
      {
        rule_id: "api-no-test-imports",
        source_path:
          "apps/runtime-dashboard/src/features/artifacts/BureaucraticArtifactView.tsx",
        resolved_target_path:
          "apps/runtime-dashboard/src/api/validators.test.ts",
      },
    ],
  );
});

test("production API scan fails closed on computed dynamic imports", () => {
  const violations = scan(
    "src/api/hooks/probe.ts",
    'const feature = "runs"; void import(`@/features/${feature}`);',
  );

  assert.equal(violations.length, 1);
  assert.equal(violations[0].rule_id, "api-unresolved-module-specifier");
  assert.equal(violations[0].specifier, null);
});

test("configured API tests may use computed dynamic import fixtures", () => {
  assert.deepEqual(
    scan(
      "src/api/hooks/probe.test.ts",
      'const modulePath = "@/features/runs"; void import(modulePath);',
    ),
    [],
  );
});

test("a production API module cannot import a feature __tests__ source", () => {
  const violations = scan(
    "src/api/hooks/probe.ts",
    'import { fixture } from "@/features/runs/__tests__/fixture";',
  );

  assert.equal(violations.length, 1);
  assert.equal(violations[0].rule_id, "api-no-features");
  assert.equal(
    violations[0].resolved_target_path,
    "apps/runtime-dashboard/src/features/runs/__tests__/fixture.ts",
  );
});

test("feature code may use another feature's public entry", () => {
  assert.deepEqual(
    scan(
      "src/features/artifacts/BureaucraticArtifactView.tsx",
      'import { Run } from "@/features/runs";',
    ),
    [],
  );
});

test("existing private cross-feature imports remain refused", () => {
  const violations = scan(
    "src/features/artifacts/BureaucraticArtifactView.tsx",
    'import { Run } from "@/features/runs/domain/runExecutionHte";',
  );

  assert.equal(violations.length, 1);
  assert.equal(violations[0].rule_id, "feature-no-cross-feature-internals");
});
