import fs from "node:fs/promises";
import path from "node:path";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const projectRoot = process.cwd();
const srcRoot = path.join(projectRoot, "src");
const supportedExtensions = [".ts", ".tsx", ".js", ".jsx", ".mjs"];

async function listFiles(directory) {
  const entries = (await fs.readdir(directory, { withFileTypes: true })).sort(
    (left, right) => left.name.localeCompare(right.name),
  );
  const files = await Promise.all(
    entries.map(async (entry) => {
      const resolved = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        return listFiles(resolved);
      }
      if (!supportedExtensions.includes(path.extname(entry.name))) {
        return [];
      }
      return [resolved];
    }),
  );

  return files.flat();
}

function tryResolveLocalImport(importPath) {
  const candidates = [
    importPath,
    ...supportedExtensions.map((extension) => `${importPath}${extension}`),
    ...supportedExtensions.map((extension) =>
      path.join(importPath, `index${extension}`),
    ),
  ];

  return (
    candidates.find((candidate) => {
      try {
        return ts.sys.fileExists(candidate);
      } catch {
        return false;
      }
    }) ?? null
  );
}

function resolveImport(fromFile, specifier, sourceRoot = srcRoot) {
  if (specifier.startsWith("@/")) {
    return tryResolveLocalImport(path.join(sourceRoot, specifier.slice(2)));
  }
  if (specifier.startsWith(".")) {
    return tryResolveLocalImport(
      path.resolve(path.dirname(fromFile), specifier),
    );
  }
  return null;
}

function relativePath(filePath, root = projectRoot) {
  return path.relative(root, filePath).replaceAll(path.sep, "/");
}

function repositoryPath(filePath, root = projectRoot) {
  return `apps/runtime-dashboard/${relativePath(filePath, root)}`;
}

function classifyModule(filePath, root = projectRoot) {
  const relative = relativePath(filePath, root);

  if (relative.startsWith("src/features/")) {
    const [, , featureName] = relative.split("/");
    return {
      featureName,
      kind: "feature",
      relative,
    };
  }

  if (relative.startsWith("src/app/state/")) {
    return { kind: "app-state", relative };
  }
  if (relative.startsWith("src/app/providers/")) {
    return { kind: "app-provider", relative };
  }
  if (relative.startsWith("src/app/")) {
    return { kind: "app", relative };
  }
  if (relative.startsWith("src/api/")) {
    return { kind: "api", relative };
  }
  if (relative.startsWith("src/shared/lib/")) {
    return { kind: "shared-lib", relative };
  }
  if (relative.startsWith("src/shared/i18n/")) {
    return { kind: "shared-i18n", relative };
  }
  if (relative.startsWith("src/lib/")) {
    return { kind: "legacy-lib", relative };
  }
  if (relative.startsWith("src/i18n/")) {
    return { kind: "legacy-i18n", relative };
  }
  if (relative.startsWith("src/shared/")) {
    return { kind: "shared", relative };
  }
  if (relative.startsWith("src/pages/")) {
    return { kind: "legacy-pages", relative };
  }
  if (relative.startsWith("src/components/")) {
    return { kind: "legacy-components", relative };
  }

  return { kind: "other", relative };
}

function isFeaturePublicEntry(filePath, root = projectRoot) {
  const relative = relativePath(filePath, root);
  return (
    relative === "src/features/runs/workspaces.public.ts" ||
    /^src\/features\/[^/]+\/index\.ts$/.test(relative) ||
    /^src\/features\/[^/]+\/index\.tsx$/.test(relative) ||
    /^src\/features\/[^/]+\/routes\.public\.ts$/.test(relative) ||
    /^src\/features\/[^/]+\/routes\.public\.tsx$/.test(relative)
  );
}

function isConfiguredApiTestModule(filePath, root = projectRoot) {
  const relative = relativePath(filePath, root);
  // API authoring prefers colocated *.test.* files. Vitest's default unit glob
  // also recognizes *.spec.*; browser tests are a separate explicit list.
  return (
    /^src\/api\/.+\.(?:test|spec)\.[cm]?[jt]sx?$/.test(relative) &&
    !/\.browser\.test\.[jt]sx?$/.test(relative)
  );
}

function collectImportRecords(filePath, sourceText) {
  const sourceFile = ts.createSourceFile(
    filePath,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
  );
  const records = [];

  function recordSpecifier(specifierNode) {
    if (
      !ts.isStringLiteral(specifierNode) &&
      !ts.isNoSubstitutionTemplateLiteral(specifierNode)
    ) {
      const { line } = sourceFile.getLineAndCharacterOfPosition(
        specifierNode.getStart(),
      );
      records.push({
        line: line + 1,
        unresolved: true,
      });
      return;
    }
    const { line } = sourceFile.getLineAndCharacterOfPosition(
      specifierNode.getStart(),
    );
    records.push({
      line: line + 1,
      specifier: specifierNode.text,
    });
  }

  function visit(node) {
    if (
      (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) &&
      node.moduleSpecifier
    ) {
      recordSpecifier(node.moduleSpecifier);
    }

    if (
      ts.isCallExpression(node) &&
      (node.expression.kind === ts.SyntaxKind.ImportKeyword ||
        (ts.isIdentifier(node.expression) &&
          node.expression.text === "require")) &&
      node.arguments.length > 0
    ) {
      recordSpecifier(node.arguments[0]);
    }

    if (ts.isImportTypeNode(node) && ts.isLiteralTypeNode(node.argument)) {
      recordSpecifier(node.argument.literal);
    }

    if (
      ts.isImportEqualsDeclaration(node) &&
      ts.isExternalModuleReference(node.moduleReference) &&
      node.moduleReference.expression
    ) {
      recordSpecifier(node.moduleReference.expression);
    }

    ts.forEachChild(node, visit);
  }

  visit(sourceFile);
  return records;
}

function validateImport(
  fromFile,
  toFile,
  { projectRoot: root = projectRoot } = {},
) {
  const from = classifyModule(fromFile, root);
  const to = classifyModule(toFile, root);
  const fromAppLayer =
    from.kind === "app" ||
    from.kind === "app-provider" ||
    from.kind === "app-state";
  const toAppLayer =
    to.kind === "app" || to.kind === "app-provider" || to.kind === "app-state";

  if (to.kind === "legacy-pages" || to.kind === "legacy-components") {
    return {
      ruleId: "no-legacy-page-or-component-imports",
      message:
        "Legacy src/pages and src/components modules cannot be imported.",
    };
  }

  if (from.kind === "app-state" && to.kind === "app-provider") {
    return {
      ruleId: "app-state-no-app-providers",
      message:
        "app/state stores cannot depend on app/providers; providers may read stores.",
    };
  }

  if (
    from.kind === "api" &&
    to.kind === "feature" &&
    !isConfiguredApiTestModule(fromFile, root)
  ) {
    return {
      ruleId: "api-no-features",
      message: "API transport code cannot depend on feature modules.",
    };
  }

  if (
    to.kind === "api" &&
    isConfiguredApiTestModule(toFile, root) &&
    !isConfiguredApiTestModule(fromFile, root)
  ) {
    return {
      ruleId: "api-no-test-imports",
      message: "Non-test modules cannot depend on API test modules.",
    };
  }

  if (
    (from.kind === "shared" ||
      from.kind === "shared-lib" ||
      from.kind === "shared-i18n") &&
    (toAppLayer || to.kind === "feature")
  ) {
    return {
      ruleId: "shared-no-app-or-features",
      message: "shared layer cannot depend on app or features.",
    };
  }

  if (
    from.kind === "shared-lib" &&
    (toAppLayer || to.kind === "feature" || to.kind === "shared")
  ) {
    return {
      ruleId: "shared-lib-boundary",
      message: "shared/lib layer cannot depend on app, features, or shared UI.",
    };
  }

  if (
    from.kind === "feature" &&
    to.kind === "feature" &&
    from.featureName !== to.featureName &&
    !isFeaturePublicEntry(toFile, root)
  ) {
    return {
      ruleId: "feature-no-cross-feature-internals",
      message: `feature "${from.featureName}" can import feature "${to.featureName}" only via its public index.ts barrel.`,
    };
  }

  if (
    fromAppLayer &&
    to.kind === "feature" &&
    !isFeaturePublicEntry(toFile, root)
  ) {
    return {
      ruleId: "app-no-feature-internals",
      message:
        "app layer can import features only through their public index.ts barrel.",
    };
  }

  return null;
}

function validateFileLocation(filePath, root = projectRoot) {
  const module = classifyModule(filePath, root);

  if (module.kind === "legacy-pages" || module.kind === "legacy-components") {
    return {
      ruleId: "no-legacy-page-or-component-files",
      message:
        "Legacy src/pages and src/components modules must not exist on disk.",
    };
  }

  if (module.kind === "legacy-lib" || module.kind === "legacy-i18n") {
    return {
      ruleId: "no-legacy-lib-or-i18n-files",
      message:
        "Legacy src/lib and src/i18n modules must live under src/shared.",
    };
  }

  return null;
}

function sourceSha256(sourceText) {
  return createHash("sha256").update(sourceText).digest("hex");
}

export function scanFileImports(
  filePath,
  sourceText,
  { projectRoot: root = projectRoot, srcRoot: sourceRoot = srcRoot } = {},
) {
  const sourcePath = relativePath(filePath, root);
  const sourceContentSha256 = sourceSha256(sourceText);
  const violations = [];
  const source = classifyModule(filePath, root);
  const isProductionApiModule =
    source.kind === "api" && !isConfiguredApiTestModule(filePath, root);

  for (const record of collectImportRecords(filePath, sourceText)) {
    if (record.unresolved) {
      if (isProductionApiModule) {
        const message =
          "Production API modules cannot use a non-static module specifier whose target cannot be checked.";
        violations.push({
          source_path: repositoryPath(filePath, root),
          source_content_sha256: sourceContentSha256,
          line: record.line,
          specifier: null,
          resolved_target_path: null,
          rule_id: "api-unresolved-module-specifier",
          message,
          display: `${sourcePath}:${record.line} :: ${message}`,
        });
      }
      continue;
    }
    const resolved = resolveImport(filePath, record.specifier, sourceRoot);
    if (!resolved) continue;
    const violation = validateImport(filePath, resolved, { projectRoot: root });
    if (!violation) continue;
    const display = `${sourcePath}:${record.line} -> ${record.specifier} :: ${violation.message}`;
    violations.push({
      source_path: repositoryPath(filePath, root),
      source_content_sha256: sourceContentSha256,
      line: record.line,
      specifier: record.specifier,
      resolved_target_path: repositoryPath(resolved, root),
      rule_id: violation.ruleId,
      message: violation.message,
      display,
    });
  }

  return violations;
}

export async function scanSourceTree({ projectRoot: root = projectRoot } = {}) {
  const sourceRoot = path.join(root, "src");
  const files = await listFiles(sourceRoot);
  const violations = [];

  for (const filePath of files) {
    const sourceText = await fs.readFile(filePath, "utf8");
    const sourcePath = relativePath(filePath, root);
    const contentSha256 = sourceSha256(sourceText);
    const locationError = validateFileLocation(filePath, root);
    if (locationError) {
      const display = `${sourcePath} :: ${locationError.message}`;
      violations.push({
        source_path: repositoryPath(filePath, root),
        source_content_sha256: contentSha256,
        line: null,
        specifier: null,
        resolved_target_path: null,
        rule_id: locationError.ruleId,
        message: locationError.message,
        display,
      });
    }

    violations.push(
      ...scanFileImports(filePath, sourceText, {
        projectRoot: root,
        srcRoot: sourceRoot,
      }),
    );
  }

  return { sourceFiles: files.length, violations };
}

async function main() {
  const { sourceFiles, violations } = await scanSourceTree();
  const jsonOutput = process.argv.includes("--format=json");

  if (jsonOutput) {
    console.log(
      JSON.stringify({
        producer: "runtime-dashboard-custom-import-boundary",
        sourceFiles,
        violations,
      }),
    );
    process.exitCode = violations.length > 0 ? 1 : 0;
    return;
  }

  if (violations.length > 0) {
    console.error("Architecture violations detected:");
    for (const violation of violations) {
      console.error(`- ${violation.display}`);
    }
    process.exitCode = 1;
    return;
  }

  console.log("Architecture checks passed.");
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  await main();
}
