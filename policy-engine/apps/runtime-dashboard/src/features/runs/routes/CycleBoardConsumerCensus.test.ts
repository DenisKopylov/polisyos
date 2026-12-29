import {
  evidenceFixtureWatchdog,
  PERSISTENCE_TEST_TIMEOUT_MS,
} from "@/test/evidence/persistenceProcessResult";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import ts from "typescript";

const sourceRoot = path.resolve(import.meta.dirname, "../../..");
const applicationRoot = path.dirname(sourceRoot);
const repositoryRoot = execFileSync("git", ["rev-parse", "--show-toplevel"], {
  cwd: applicationRoot,
  encoding: "utf8",
}).trim();

function isProductionTypeScript(file: string): boolean {
  const relative = path.relative(sourceRoot, file).split(path.sep).join("/");
  return (
    /\.(?:ts|tsx)$/.test(relative) &&
    !/\.(?:test|stories)\.(?:ts|tsx)$/.test(relative) &&
    !relative.startsWith("test/")
  );
}

function walk(directory: string): string[] {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const entryPath = path.join(directory, entry.name);
    return entry.isDirectory() ? walk(entryPath) : [entryPath];
  });
}

function productionPopulation(): string[] {
  const filesystem = walk(sourceRoot).filter(isProductionTypeScript).sort();
  const sourcePrefix = path.relative(repositoryRoot, sourceRoot);
  const tracked = execFileSync("git", ["ls-files", "--", sourcePrefix], {
    cwd: repositoryRoot,
    encoding: "utf8",
  })
    .split("\n")
    .filter(Boolean)
    .map((file) => path.join(repositoryRoot, file))
    .filter(isProductionTypeScript)
    .sort();

  expect(filesystem).toEqual(tracked);
  return filesystem;
}

type ConsumerCensus = {
  acquisitionClientCalls: string[];
  acquisitionHookCalls: string[];
  caseClientCalls: string[];
  caseDirectFetchCalls: string[];
  caseEndpointCalls: string[];
  caseHookCalls: string[];
  directClientCalls: string[];
  hookCalls: string[];
  legacyDeclarations: string[];
  legacyProps: string[];
  paperClientCalls: string[];
  paperDirectFetchCalls: string[];
  paperEndpointCalls: string[];
  paperHookCalls: string[];
  paperMachineExportCalls: string[];
  paperPayloadEmitters: string[];
  paperPresenterCalls: string[];
  paperRenderers: string[];
  paperStatusCalls: string[];
  renderers: string[];
  riskClientCalls: string[];
  riskDirectFetchCalls: string[];
  riskEndpointCalls: string[];
  riskHookCalls: string[];
  riskMachineExportCalls: string[];
  riskRenderers: string[];
};

function relativeSource(file: string): string {
  return path.relative(sourceRoot, file).split(path.sep).join("/");
}

function unalias(checker: ts.TypeChecker, symbol: ts.Symbol | undefined) {
  let current = symbol;
  const seen = new Set<ts.Symbol>();
  while (
    current &&
    (current.flags & ts.SymbolFlags.Alias) !== 0 &&
    !seen.has(current)
  ) {
    seen.add(current);
    current = checker.getAliasedSymbol(current);
  }
  return current;
}

function resolvedSymbol(checker: ts.TypeChecker, node: ts.Node) {
  const direct = checker.getSymbolAtLocation(node);
  if (direct) {
    return unalias(checker, direct);
  }
  if (ts.isPropertyAccessExpression(node)) {
    return unalias(checker, checker.getSymbolAtLocation(node.name));
  }
  return undefined;
}

function comesFrom(
  checker: ts.TypeChecker,
  node: ts.Node,
  exportName: string,
  sourceSuffix: string,
) {
  const symbol = resolvedSymbol(checker, node);
  return (
    symbol?.getName() === exportName &&
    (symbol.declarations ?? []).some((declaration) =>
      declaration
        .getSourceFile()
        .fileName.split(path.sep)
        .join("/")
        .endsWith(sourceSuffix),
    )
  );
}

type SymbolAliases = {
  acquisitionClient: Set<ts.Symbol>;
  acquisitionHook: Set<ts.Symbol>;
  caseFetch: Set<ts.Symbol>;
  caseHook: Set<ts.Symbol>;
  client: Set<ts.Symbol>;
  factory: Set<ts.Symbol>;
  hook: Set<ts.Symbol>;
  paperExport: Set<ts.Symbol>;
  paperFetch: Set<ts.Symbol>;
  paperHook: Set<ts.Symbol>;
  paperPresenter: Set<ts.Symbol>;
  paperRenderer: Set<ts.Symbol>;
  paperStatus: Set<ts.Symbol>;
  renderer: Set<ts.Symbol>;
  riskClient: Set<ts.Symbol>;
  riskExport: Set<ts.Symbol>;
  riskHook: Set<ts.Symbol>;
  riskRenderer: Set<ts.Symbol>;
};

const canonicalSymbols = {
  acquisitionClient: {
    exportName: "getGovernedProjection",
    sourceSuffix: "/packages/runtime-api-client/canonicalRuntimeApiClient.ts",
  },
  acquisitionHook: {
    exportName: "useAcquisitionGrowth",
    sourceSuffix: "/features/runs/api/useAcquisitionRoutes.ts",
  },
  caseFetch: {
    exportName: "fetchCaseInspection",
    sourceSuffix: "/features/runs/api/useCaseInspection.ts",
  },
  caseHook: {
    exportName: "useCaseInspection",
    sourceSuffix: "/features/runs/api/useCaseInspection.ts",
  },
  client: {
    exportName: "getDepthNCycleBoardProjection",
    sourceSuffix: "/packages/runtime-api-client/canonicalRuntimeApiClient.ts",
  },
  factory: {
    exportName: "createElement",
    sourceSuffix: "/node_modules/@types/react/index.d.ts",
  },
  hook: {
    exportName: "useDepthNCycleBoardProjection",
    sourceSuffix: "/features/runs/api/useDepthNCycleBoardProjection.ts",
  },
  paperExport: {
    exportName: "downloadRunPaperPacket",
    sourceSuffix: "/features/runs/components/runPaperExport.ts",
  },
  paperFetch: {
    exportName: "fetchRunPaper",
    sourceSuffix: "/features/runs/api/useRunPaper.ts",
  },
  paperHook: {
    exportName: "useRunPaper",
    sourceSuffix: "/features/runs/api/useRunPaper.ts",
  },
  paperPresenter: {
    exportName: "presentRunPaper",
    sourceSuffix: "/features/runs/domain/runPaperPresentation.ts",
  },
  paperStatus: {
    exportName: "buildRunPaperStatusProjection",
    sourceSuffix: "/features/runs/domain/runPaperStatusProjection.ts",
  },
  paperRenderer: {
    exportName: "RunPaperDocument",
    sourceSuffix: "/features/runs/routes/RunReportPage.tsx",
  },
  renderer: {
    exportName: "CycleBoard",
    sourceSuffix: "/features/runs/components/CycleBoard.tsx",
  },
  riskClient: {
    exportName: "getConfidenceLedgerRiskSpendProjection",
    sourceSuffix: "/packages/runtime-api-client/canonicalRuntimeApiClient.ts",
  },
  riskExport: {
    exportName: "exportCapturedResponseBytes",
    sourceSuffix: "/shared/ui/dataExport.ts",
  },
  riskHook: {
    exportName: "useConfidenceLedgerRiskSpend",
    sourceSuffix: "/features/runs/api/useConfidenceLedgerRiskSpend.ts",
  },
  riskRenderer: {
    exportName: "ConfidenceLedgerRiskSpend",
    sourceSuffix: "/features/runs/components/ConfidenceLedgerRiskSpend.tsx",
  },
} as const;

function matchesSymbol(
  checker: ts.TypeChecker,
  node: ts.Node,
  kind: keyof SymbolAliases,
  aliases: SymbolAliases,
) {
  const symbol = resolvedSymbol(checker, node);
  const canonical = canonicalSymbols[kind];
  return (
    (symbol !== undefined && aliases[kind].has(symbol)) ||
    comesFrom(checker, node, canonical.exportName, canonical.sourceSuffix)
  );
}

function collectLocalAliases(
  checker: ts.TypeChecker,
  sources: readonly ts.SourceFile[],
) {
  const aliases: SymbolAliases = {
    acquisitionClient: new Set(),
    acquisitionHook: new Set(),
    caseFetch: new Set(),
    caseHook: new Set(),
    client: new Set(),
    factory: new Set(),
    hook: new Set(),
    paperExport: new Set(),
    paperFetch: new Set(),
    paperHook: new Set(),
    paperPresenter: new Set(),
    paperRenderer: new Set(),
    paperStatus: new Set(),
    renderer: new Set(),
    riskClient: new Set(),
    riskExport: new Set(),
    riskHook: new Set(),
    riskRenderer: new Set(),
  };
  let changed = true;
  while (changed) {
    changed = false;
    const bind = (target: ts.Node, source: ts.Node) => {
      const targetSymbol = checker.getSymbolAtLocation(target);
      if (!targetSymbol) {
        return;
      }
      for (const kind of Object.keys(aliases) as (keyof SymbolAliases)[]) {
        if (
          matchesSymbol(checker, source, kind, aliases) &&
          !aliases[kind].has(targetSymbol)
        ) {
          aliases[kind].add(targetSymbol);
          changed = true;
        }
      }
    };
    const visit = (node: ts.Node) => {
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer
      ) {
        bind(node.name, node.initializer);
      }
      if (ts.isPropertyAssignment(node)) {
        bind(node.name, node.initializer);
      }
      if (ts.isPropertyDeclaration(node) && node.initializer) {
        bind(node.name, node.initializer);
      }
      if (ts.isShorthandPropertyAssignment(node)) {
        const targetSymbol = checker.getSymbolAtLocation(node.name);
        const valueSymbol = unalias(
          checker,
          checker.getShorthandAssignmentValueSymbol(node),
        );
        if (targetSymbol && valueSymbol) {
          for (const kind of Object.keys(aliases) as (keyof SymbolAliases)[]) {
            const canonical = canonicalSymbols[kind];
            const valueMatches =
              aliases[kind].has(valueSymbol) ||
              (valueSymbol.getName() === canonical.exportName &&
                (valueSymbol.declarations ?? []).some((declaration) =>
                  declaration
                    .getSourceFile()
                    .fileName.split(path.sep)
                    .join("/")
                    .endsWith(canonical.sourceSuffix),
                ));
            if (valueMatches && !aliases[kind].has(targetSymbol)) {
              aliases[kind].add(targetSymbol);
              changed = true;
            }
          }
        }
      }
      if (
        ts.isBindingElement(node) &&
        ts.isIdentifier(node.name) &&
        node.propertyName
      ) {
        bind(node.name, node.propertyName);
      }
      if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
        (ts.isIdentifier(node.left) || ts.isPropertyAccessExpression(node.left))
      ) {
        bind(node.left, node.right);
      }
      ts.forEachChild(node, visit);
    };
    for (const source of sources) {
      visit(source);
    }
  }
  return aliases;
}

function propertyName(node: ts.Node | undefined) {
  if (
    node &&
    (ts.isIdentifier(node) ||
      ts.isStringLiteral(node) ||
      ts.isNumericLiteral(node))
  ) {
    return node.text;
  }
  return null;
}

function literalString(checker: ts.TypeChecker, node: ts.Node | undefined) {
  if (!node) {
    return null;
  }
  if (ts.isStringLiteralLike(node)) {
    return node.text;
  }
  const type = checker.getTypeAtLocation(node);
  return type.isStringLiteral() ? type.value : null;
}

function inspectConsumers(files: string[]): ConsumerCensus {
  const configPath = path.join(applicationRoot, "tsconfig.app.json");
  const config = ts.readConfigFile(configPath, ts.sys.readFile);
  if (config.error) {
    throw new Error(
      ts.flattenDiagnosticMessageText(config.error.messageText, "\n"),
    );
  }
  const parsed = ts.parseJsonConfigFileContent(
    config.config,
    ts.sys,
    applicationRoot,
  );
  const program = ts.createProgram({
    rootNames: files,
    options: parsed.options,
  });
  const checker = program.getTypeChecker();
  const sources = files.map((file) => {
    const source = program.getSourceFile(file);
    if (!source) {
      throw new Error(`TypeScript program omitted production source ${file}`);
    }
    return source;
  });
  const aliases = collectLocalAliases(checker, sources);
  const census: ConsumerCensus = {
    acquisitionClientCalls: [],
    acquisitionHookCalls: [],
    caseClientCalls: [],
    caseDirectFetchCalls: [],
    caseEndpointCalls: [],
    caseHookCalls: [],
    directClientCalls: [],
    hookCalls: [],
    legacyDeclarations: [],
    legacyProps: [],
    paperClientCalls: [],
    paperDirectFetchCalls: [],
    paperEndpointCalls: [],
    paperHookCalls: [],
    paperMachineExportCalls: [],
    paperPayloadEmitters: [],
    paperPresenterCalls: [],
    paperRenderers: [],
    paperStatusCalls: [],
    renderers: [],
    riskClientCalls: [],
    riskDirectFetchCalls: [],
    riskEndpointCalls: [],
    riskHookCalls: [],
    riskMachineExportCalls: [],
    riskRenderers: [],
  };

  for (const source of sources) {
    const file = source.fileName;
    const owner = relativeSource(file);
    const visit = (node: ts.Node) => {
      if (ts.isCallExpression(node)) {
        if (
          matchesSymbol(checker, node.expression, "acquisitionClient", aliases)
        ) {
          census.acquisitionClientCalls.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "acquisitionHook", aliases)
        ) {
          census.acquisitionHookCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "caseFetch", aliases)) {
          census.caseDirectFetchCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "caseHook", aliases)) {
          census.caseHookCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "hook", aliases)) {
          census.hookCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "client", aliases)) {
          census.directClientCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "riskClient", aliases)) {
          census.riskClientCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "riskHook", aliases)) {
          census.riskHookCalls.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "riskExport", aliases) &&
          literalString(checker, node.arguments[0]) ===
            "confidence-ledger-risk-spend.machine.json"
        ) {
          census.riskMachineExportCalls.push(owner);
        }
        if (
          owner === "features/runs/api/useConfidenceLedgerRiskSpend.ts" &&
          ts.isIdentifier(node.expression) &&
          node.expression.text === "fetch"
        ) {
          census.riskDirectFetchCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "paperFetch", aliases)) {
          census.paperDirectFetchCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "paperHook", aliases)) {
          census.paperHookCalls.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "paperPresenter", aliases)
        ) {
          census.paperPresenterCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "paperStatus", aliases)) {
          census.paperStatusCalls.push(owner);
        }
        if (matchesSymbol(checker, node.expression, "paperExport", aliases)) {
          census.paperMachineExportCalls.push(owner);
        }
        if (
          ts.isPropertyAccessExpression(node.expression) &&
          comesFrom(
            checker,
            node.expression.name,
            "getRunPaper",
            "/features/runs/api/useRunPaper.ts",
          )
        ) {
          census.paperClientCalls.push(owner);
        }
        if (
          ts.isPropertyAccessExpression(node.expression) &&
          comesFrom(
            checker,
            node.expression.name,
            "getCaseInspection",
            "/features/runs/api/useCaseInspection.ts",
          )
        ) {
          census.caseClientCalls.push(owner);
        }
        if (
          literalString(checker, node.arguments[0]) ===
          "/api/v1/runs/{run_id}/paper"
        ) {
          census.paperEndpointCalls.push(owner);
        }
        if (
          literalString(checker, node.arguments[0]) ===
          "/api/v1/runs/{run_id}/case-inspection"
        ) {
          census.caseEndpointCalls.push(owner);
        }
        if (
          literalString(checker, node.arguments[0]) ===
          "/api/v1/exports/governed-projections/confidence-ledger-risk-spend"
        ) {
          census.riskEndpointCalls.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "factory", aliases) &&
          node.arguments[0] &&
          matchesSymbol(checker, node.arguments[0], "renderer", aliases)
        ) {
          census.renderers.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "factory", aliases) &&
          node.arguments[0] &&
          matchesSymbol(checker, node.arguments[0], "paperRenderer", aliases)
        ) {
          census.paperRenderers.push(owner);
        }
        if (
          matchesSymbol(checker, node.expression, "factory", aliases) &&
          node.arguments[0] &&
          matchesSymbol(checker, node.arguments[0], "riskRenderer", aliases)
        ) {
          census.riskRenderers.push(owner);
        }
      }
      if (
        (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) &&
        matchesSymbol(checker, node.tagName, "renderer", aliases)
      ) {
        census.renderers.push(owner);
      }
      if (
        (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) &&
        matchesSymbol(checker, node.tagName, "paperRenderer", aliases)
      ) {
        census.paperRenderers.push(owner);
      }
      if (
        (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) &&
        matchesSymbol(checker, node.tagName, "riskRenderer", aliases)
      ) {
        census.riskRenderers.push(owner);
      }
      if (
        ts.isJsxAttribute(node) &&
        propertyName(node.name) === "data-paper-payload" &&
        literalString(checker, node.initializer) === "run-paper"
      ) {
        census.paperPayloadEmitters.push(owner);
      }
      if (
        ts.isPropertyAssignment(node) &&
        propertyName(node.name) === "data-paper-payload" &&
        literalString(checker, node.initializer) === "run-paper"
      ) {
        census.paperPayloadEmitters.push(owner);
      }
      if (
        (ts.isFunctionDeclaration(node) ||
          ts.isClassDeclaration(node) ||
          ts.isVariableDeclaration(node)) &&
        propertyName(node.name) === "GovernedDepthProjection"
      ) {
        census.legacyDeclarations.push(owner);
      }
      if (
        ((ts.isJsxAttribute(node) ||
          (ts.isPropertyAssignment(node) &&
            owner.startsWith("features/runs/")) ||
          ts.isPropertySignature(node) ||
          ts.isPropertyDeclaration(node) ||
          ts.isBindingElement(node)) &&
          (propertyName(node.name) === "governedProjection" ||
            (ts.isBindingElement(node) &&
              propertyName(node.propertyName) === "governedProjection"))) ||
        (ts.isPropertyAccessExpression(node) &&
          node.name.text === "governedProjection")
      ) {
        census.legacyProps.push(owner);
      }
      ts.forEachChild(node, visit);
    };
    visit(source);
  }

  return census;
}

const watchdog = evidenceFixtureWatchdog();

describe("Cycle Board production consumer census", watchdog, () => {
  let census: ConsumerCensus;

  beforeAll(() => {
    census = inspectConsumers(productionPopulation());
  }, PERSISTENCE_TEST_TIMEOUT_MS);

  it("has one acquisition-growth intake shared by the approval flow and Cycle Board", () => {
    expect(census.acquisitionClientCalls).toEqual([
      "features/runs/api/useAcquisitionRoutes.ts",
    ]);
    expect(census.acquisitionHookCalls).toEqual([
      // fb06e4942 added the run-bound flow through this same admitted intake.
      "features/runs/components/AcquisitionApprovalFlow.tsx",
      "features/runs/components/CycleBoard.tsx",
    ]);
  }, 45_000);

  it("has one page that owns the sole resolved hook call and renderer", () => {
    expect(census.hookCalls).toEqual([
      "features/runs/routes/CycleBoardPage.tsx",
    ]);
    expect(census.renderers).toEqual([
      "features/runs/routes/CycleBoardPage.tsx",
    ]);
    expect(census.directClientCalls).toEqual([
      "features/runs/api/useDepthNCycleBoardProjection.ts",
    ]);
    expect(census.legacyDeclarations).toEqual([]);
    expect(census.legacyProps).toEqual([]);
  }, 45_000);

  it("has one generated risk-spend intake, one page host, and one exact-byte exporter", () => {
    expect(census.riskClientCalls).toEqual([
      "features/runs/api/useConfidenceLedgerRiskSpend.ts",
    ]);
    expect(census.riskDirectFetchCalls).toEqual([]);
    expect(census.riskEndpointCalls).toEqual([
      // The one app literal is strict stable-address admission; request routing
      // remains owned by the generated client operation above.
      "features/runs/domain/confidenceLedgerRiskSpend.ts",
    ]);
    expect(census.riskHookCalls).toEqual([
      "features/runs/routes/CycleBoardPage.tsx",
    ]);
    expect(census.riskRenderers).toEqual([
      "features/runs/routes/CycleBoardPage.tsx",
    ]);
    expect(census.riskMachineExportCalls).toEqual([
      "features/runs/components/ConfidenceLedgerRiskSpend.tsx",
    ]);
  }, 45_000);

  it("has one run-paper intake and one report-only emitter", () => {
    expect(census.paperEndpointCalls).toEqual([
      "features/runs/api/useRunPaper.ts",
    ]);
    expect(census.paperClientCalls).toEqual([
      "features/runs/api/useRunPaper.ts",
    ]);
    expect(census.paperDirectFetchCalls).toEqual([]);
    expect(census.paperHookCalls).toEqual([
      "features/composer/state/useMeasuredReplay.ts",
      "features/runs/routes/RunDeckPage.tsx",
      "features/runs/routes/RunReportPage.tsx",
    ]);
    expect(census.paperPresenterCalls).toEqual([
      "features/runs/domain/runPaperStatusProjection.ts",
      "features/runs/routes/CaseWorkspacePage.tsx",
      "features/runs/routes/RunReportPage.tsx",
    ]);
    expect(census.paperStatusCalls).toEqual([
      "features/runs/routes/CaseWorkspacePage.tsx",
      "features/runs/routes/CaseWorkspacePage.tsx",
      "features/runs/routes/RunDeckPage.tsx",
      "features/runs/routes/RunReportPage.tsx",
      "features/runs/routes/RunReportPage.tsx",
    ]);
    expect(census.paperMachineExportCalls).toEqual([
      "features/runs/routes/CaseWorkspacePage.tsx",
      "features/runs/routes/RunReportPage.tsx",
    ]);
    expect(census.paperRenderers).toEqual([
      "features/runs/routes/RunReportPage.tsx",
    ]);
    expect(census.paperPayloadEmitters).toEqual([
      "features/runs/routes/RunReportPage.tsx",
    ]);
  }, 45_000);

  it("has one case-inspection intake, workspace hook and exact-byte exporter", () => {
    expect(census.caseEndpointCalls).toEqual([
      "features/runs/api/useCaseInspection.ts",
    ]);
    expect(census.caseClientCalls).toEqual([
      "features/runs/api/useCaseInspection.ts",
    ]);
    expect(census.caseDirectFetchCalls).toEqual([]);
    expect(census.caseHookCalls).toEqual([
      "features/runs/routes/CaseWorkspacePage.tsx",
    ]);
  }, 45_000);
});
