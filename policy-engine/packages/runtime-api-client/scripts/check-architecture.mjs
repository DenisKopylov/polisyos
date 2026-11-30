import fs from "node:fs/promises";
import path from "node:path";
import ts from "typescript";

const projectRoot = process.cwd();
const allowedFiles = new Set([
  ".prettierignore",
  "README.md",
  "canonicalRuntimeApiClient.js",
  "canonicalRuntimeApiClient.ts",
  "eslint.config.mjs",
  "package.json",
  "runtimeApiClient.test.mjs",
  "runtimeApiClient.type-test.ts",
  "remediation.test.mjs",
  "scripts/canonicalize-runtime-client.mjs",
  "scripts/canonicalize-runtime-client.test.mjs",
  "scripts/check-architecture.mjs",
  "scripts/generate-openapi-types.mjs",
  "scripts/generate-openapi-types.test.mjs",
  "scripts/generate-runtime-api-client.sh",
  "scripts/normalize-recursive-openapi-types.mjs",
  "scripts/normalize-recursive-openapi-types.test.mjs",
  "tsconfig.json",
  "types.ts",
]);

const expectedImports = new Map([
  ["canonicalRuntimeApiClient.ts", ["./types.js"]],
  ["canonicalRuntimeApiClient.js", []],
  [
    "runtimeApiClient.type-test.ts",
    [
      "./canonicalRuntimeApiClient.js",
      "./types.js",
      "@polisyos/runtime-api-client",
    ],
  ],
  ["types.ts", []],
  ["eslint.config.mjs", ["@eslint/js", "globals", "typescript-eslint"]],
  [
    "runtimeApiClient.test.mjs",
    ["./canonicalRuntimeApiClient.js", "node:assert/strict", "node:test"],
  ],
  [
    "remediation.test.mjs",
    [
      "node:assert/strict",
      "node:child_process",
      "node:fs",
      "node:os",
      "node:path",
      "node:test",
      "node:url",
    ],
  ],
  [
    "scripts/canonicalize-runtime-client.mjs",
    ["node:fs/promises", "node:path", "node:util", "prettier", "typescript"],
  ],
  [
    "scripts/canonicalize-runtime-client.test.mjs",
    [
      "./canonicalize-runtime-client.mjs",
      "node:assert/strict",
      "node:path",
      "node:test",
      "typescript",
    ],
  ],
  [
    "scripts/normalize-recursive-openapi-types.mjs",
    ["node:fs/promises", "node:path", "typescript"],
  ],
  [
    "scripts/normalize-recursive-openapi-types.test.mjs",
    [
      "./normalize-recursive-openapi-types.mjs",
      "node:assert/strict",
      "node:test",
      "typescript",
    ],
  ],
  [
    "scripts/check-architecture.mjs",
    ["node:fs/promises", "node:path", "typescript"],
  ],
  [
    "scripts/generate-openapi-types.mjs",
    [
      "./normalize-recursive-openapi-types.mjs",
      "node:fs/promises",
      "node:path",
      "openapi-typescript",
      "typescript",
    ],
  ],
  [
    "scripts/generate-openapi-types.test.mjs",
    [
      "./generate-openapi-types.mjs",
      "./normalize-recursive-openapi-types.mjs",
      "node:assert/strict",
      "node:fs/promises",
      "node:path",
      "node:test",
      "node:url",
      "openapi-typescript",
      "typescript",
    ],
  ],
]);

async function listFiles(directory) {
  const entries = await fs.readdir(directory, { withFileTypes: true });
  const files = await Promise.all(
    entries.map(async (entry) => {
      if (directory === projectRoot && entry.name === "node_modules") {
        return [];
      }
      const resolved = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        return listFiles(resolved);
      }
      return [resolved];
    }),
  );

  return files.flat();
}

function toRelative(filePath) {
  return path.relative(projectRoot, filePath).replaceAll(path.sep, "/");
}

async function readImports(relativePath) {
  const file = path.join(projectRoot, relativePath);
  if (!(await fs.lstat(file)).isFile()) {
    throw new Error("expected a regular source file");
  }
  const source = await fs.readFile(file, "utf8");
  const ast = ts.createSourceFile(
    relativePath,
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  if (ast.parseDiagnostics.length > 0) {
    throw new Error(
      ts.flattenDiagnosticMessageText(ast.parseDiagnostics[0].messageText, " "),
    );
  }

  const imports = [];
  const violations = [];
  const record = (specifier, owner) => {
    if (specifier && ts.isStringLiteralLike(specifier)) {
      imports.push(specifier.text);
      return;
    }
    const { line, character } = ast.getLineAndCharacterOfPosition(
      owner.getStart(ast),
    );
    violations.push(
      relativePath +
        ":" +
        (line + 1) +
        ":" +
        (character + 1) +
        " has an unsupported nonliteral module specifier",
    );
  };
  const visit = (node) => {
    if (
      ts.isImportDeclaration(node) ||
      (ts.isExportDeclaration(node) && node.moduleSpecifier)
    ) {
      record(node.moduleSpecifier, node);
    } else if (
      ts.isImportEqualsDeclaration(node) &&
      ts.isExternalModuleReference(node.moduleReference)
    ) {
      record(node.moduleReference.expression, node);
    } else if (ts.isImportTypeNode(node)) {
      record(
        ts.isLiteralTypeNode(node.argument) ? node.argument.literal : undefined,
        node,
      );
    } else if (ts.isCallExpression(node)) {
      const isDynamicImport =
        node.expression.kind === ts.SyntaxKind.ImportKeyword;
      const isCommonJsRequire =
        ts.isIdentifier(node.expression) && node.expression.text === "require";
      if (isDynamicImport || isCommonJsRequire) {
        record(
          isCommonJsRequire && node.arguments.length !== 1
            ? undefined
            : node.arguments[0],
          node,
        );
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  return { imports: imports.sort(), violations };
}

async function main() {
  const files = (await listFiles(projectRoot)).map(toRelative).sort();
  const present = new Set(files);
  const violations = [];
  const parsedSources = [];
  const unreadSources = [];
  for (const file of files) {
    if (!allowedFiles.has(file)) {
      violations.push("Unexpected file in runtime-api-client surface: " + file);
    }
  }
  for (const file of allowedFiles) {
    if (!present.has(file)) {
      violations.push("Missing file in runtime-api-client surface: " + file);
    }
  }

  for (const [file, expected] of expectedImports) {
    try {
      const observed = await readImports(file);
      parsedSources.push(file);
      violations.push(...observed.violations);
      if (JSON.stringify(observed.imports) !== JSON.stringify(expected)) {
        violations.push(
          file +
            " has unexpected imports: expected " +
            JSON.stringify(expected) +
            ", received " +
            JSON.stringify(observed.imports),
        );
      }
    } catch (error) {
      unreadSources.push(file);
      violations.push("Could not parse " + file + ": " + error.message);
    }
  }

  console.log(
    "runtime-api-client architecture inputs: " +
      JSON.stringify({
        root: projectRoot,
        excluded: ["node_modules/"],
        files,
        parsedSources,
        unreadSources,
        unresolved_by_construction: [
          "external_dependency_contents",
          "runtime_indirect_module_loading",
        ],
      }),
  );

  if (violations.length > 0) {
    console.error("runtime-api-client architecture check failed:");
    for (const violation of violations) {
      console.error(`- ${violation}`);
    }
    process.exit(1);
  }

  console.log("runtime-api-client architecture checks passed.");
}

await main();
