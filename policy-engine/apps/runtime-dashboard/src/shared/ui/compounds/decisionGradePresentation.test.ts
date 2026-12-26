import fs from "node:fs";
import path from "node:path";
import * as ts from "typescript";

import type { components as DashboardApiComponents } from "@/api/types";
import {
  decisionGradeSchema,
  simulationGradeRequiresCalibration,
} from "@/shared/lib/domain/decisionGrade";
import type { DecisionGrade } from "@polisyos/runtime-api-client";
import * as decisionGradePresentation from "./decisionGradePresentation";
import type { DecisionGradePresentation } from "./decisionGradePresentation";

const dashboardSourceRoot = path.resolve(import.meta.dirname, "../../..");
const runtimeOpenApiPath = path.resolve(
  dashboardSourceRoot,
  "../../../schemas/runtime_api_v1.openapi.json",
);

function allTypeScriptSources(directory: string): string[] {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const absolutePath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      return allTypeScriptSources(absolutePath);
    }
    return entry.isFile() && /\.tsx?$/u.test(entry.name) ? [absolutePath] : [];
  });
}

function productionSources(directory: string): string[] {
  return allTypeScriptSources(directory).filter(
    (filename) => !/(?:\.test|\.a11y\.test|\.stories)\.tsx?$/u.test(filename),
  );
}

function ownerDecisionGradeValues(): string[] {
  const schema = JSON.parse(fs.readFileSync(runtimeOpenApiPath, "utf8")) as {
    components?: { schemas?: { DecisionGrade?: { enum?: unknown[] } } };
  };
  const values = schema.components?.schemas?.DecisionGrade?.enum;
  if (
    !Array.isArray(values) ||
    values.some((value) => typeof value !== "string")
  ) {
    throw new Error(
      "generated OpenAPI DecisionGrade enum is missing or malformed",
    );
  }
  return values as string[];
}

function decisionGradeVocabularyCopiesAcrossSources(
  sources: Readonly<Record<string, string>>,
  ownerValues: readonly string[],
): { authorizedRecordCount: number; findings: string[] } {
  const ownerSet = new Set(ownerValues);
  const authorizedFilename = "shared/lib/domain/decisionGrade.ts";
  const authorizedName = "decisionGradePolicyByGrade";
  const findings: string[] = [];
  let authorizedRecordCount = 0;

  const containsCompleteVocabulary = (
    node: ts.Node,
    variableInitializers: ReadonlyMap<string, ts.Expression>,
  ): boolean => {
    const observed = new Set<string>();
    const resolvedVariables = new Set<string>();
    const visit = (candidate: ts.Node) => {
      if (ts.isStringLiteralLike(candidate) && ownerSet.has(candidate.text)) {
        observed.add(candidate.text);
      }
      if (
        (ts.isPropertyAssignment(candidate) ||
          ts.isShorthandPropertyAssignment(candidate)) &&
        ts.isIdentifier(candidate.name) &&
        ownerSet.has(candidate.name.text)
      ) {
        observed.add(candidate.name.text);
      }
      if (
        ts.isIdentifier(candidate) &&
        !resolvedVariables.has(candidate.text)
      ) {
        const initializer = variableInitializers.get(candidate.text);
        if (initializer) {
          resolvedVariables.add(candidate.text);
          visit(initializer);
        }
      }
      candidate.forEachChild(visit);
    };
    visit(node);
    return ownerValues.every((value) => observed.has(value));
  };

  for (const [filename, source] of Object.entries(sources)) {
    const sourceFile = ts.createSourceFile(
      filename,
      source,
      ts.ScriptTarget.Latest,
      true,
      filename.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
    );
    const variableInitializers = new Map<string, ts.Expression>();
    const collectVariableInitializers = (node: ts.Node) => {
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer
      ) {
        variableInitializers.set(node.name.text, node.initializer);
      }
      node.forEachChild(collectVariableInitializers);
    };
    collectVariableInitializers(sourceFile);
    const addFinding = (node: ts.Node, kind: string) => {
      const line =
        sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile))
          .line + 1;
      findings.push(`${filename}:${line}:${kind}`);
    };
    const inspect = (node: ts.Node) => {
      if (
        ts.isUnionTypeNode(node) &&
        containsCompleteVocabulary(node, variableInitializers)
      ) {
        addFinding(node, "hand-written DecisionGrade union");
      }
      if (ts.isVariableStatement(node)) {
        const exported = Boolean(
          node.modifiers?.some(
            (modifier) => modifier.kind === ts.SyntaxKind.ExportKeyword,
          ),
        );
        for (const declaration of node.declarationList.declarations) {
          if (
            !declaration.initializer ||
            !containsCompleteVocabulary(
              declaration.initializer,
              variableInitializers,
            )
          ) {
            continue;
          }
          const name = ts.isIdentifier(declaration.name)
            ? declaration.name.text
            : "<binding>";
          if (
            filename === authorizedFilename &&
            name === authorizedName &&
            !exported
          ) {
            authorizedRecordCount += 1;
          } else {
            addFinding(declaration, "hand-written DecisionGrade constant");
          }
        }
      }
      node.forEachChild(inspect);
    };
    inspect(sourceFile);
  }

  return { authorizedRecordCount, findings };
}

function dashboardModuleCandidates(
  filename: string,
  moduleSpecifier: string,
): string[] {
  const unresolved = moduleSpecifier.startsWith("@/")
    ? path.normalize(moduleSpecifier.slice(2))
    : moduleSpecifier.startsWith(".")
      ? path.normalize(path.join(path.dirname(filename), moduleSpecifier))
      : null;
  if (!unresolved) return [];
  return [
    unresolved,
    `${unresolved}.ts`,
    `${unresolved}.tsx`,
    path.join(unresolved, "index.ts"),
    path.join(unresolved, "index.tsx"),
  ];
}

function decisionGradeRelevantSources(
  sources: Readonly<Record<string, string>>,
): Record<string, string> {
  const selected = new Set(
    Object.entries(sources)
      .filter(([, source]) =>
        /(?:verdict|decision.?grade|\bgrade\b|evaluatorVerdicts)/iu.test(
          source,
        ),
      )
      .map(([filename]) => filename),
  );
  let changed = true;
  while (changed) {
    changed = false;
    for (const filename of [...selected]) {
      const source = sources[filename];
      if (!source) continue;
      const sourceFile = ts.createSourceFile(
        filename,
        source,
        ts.ScriptTarget.Latest,
        true,
        filename.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
      );
      for (const statement of sourceFile.statements) {
        if (
          (!ts.isImportDeclaration(statement) &&
            !ts.isExportDeclaration(statement)) ||
          !statement.moduleSpecifier ||
          !ts.isStringLiteral(statement.moduleSpecifier)
        ) {
          continue;
        }
        const target = dashboardModuleCandidates(
          filename,
          statement.moduleSpecifier.text,
        ).find((candidate) => Object.hasOwn(sources, candidate));
        if (target && !selected.has(target)) {
          selected.add(target);
          changed = true;
        }
      }
    }
  }
  return Object.fromEntries(
    [...selected].sort().map((filename) => [filename, sources[filename] ?? ""]),
  );
}

type FunctionNode =
  | ts.ArrowFunction
  | ts.FunctionDeclaration
  | ts.FunctionExpression;

type FunctionDefinition = {
  filename: string;
  node: FunctionNode;
};

type ImportBinding = {
  importedName: string;
  targetFilename: string;
};

const equalityOperators = [
  ts.SyntaxKind.EqualsEqualsToken,
  ts.SyntaxKind.EqualsEqualsEqualsToken,
  ts.SyntaxKind.ExclamationEqualsToken,
  ts.SyntaxKind.ExclamationEqualsEqualsToken,
] as const;

const classificationMethods = new Set([
  "endsWith",
  "has",
  "includes",
  "startsWith",
  "toLocaleLowerCase",
  "toLocaleUpperCase",
  "toLowerCase",
  "toUpperCase",
]);

function decisionGradeBypasses(source: string, filename = "inline.ts") {
  return decisionGradeBypassesAcrossSources({ [filename]: source });
}

const assessmentOwner =
  "features/artifacts/components/useDecisionGradeAssessment.ts";

// Only the non-authorizing export reader has an opaque APPROVE/REVIEW vocabulary.
// Stop recognizing it if the scope or permission refusal is removed.
function isInternalExportCheck(
  file: ts.SourceFile,
  comparison: ts.BinaryExpression,
): boolean {
  if (
    file.fileName !== assessmentOwner ||
    comparison.left.getText(file) !== "card.verdict" ||
    !ts.isStringLiteral(comparison.right) ||
    !(
      (comparison.operatorToken.kind ===
        ts.SyntaxKind.EqualsEqualsEqualsToken &&
        comparison.right.text === "APPROVE") ||
      (comparison.operatorToken.kind ===
        ts.SyntaxKind.ExclamationEqualsEqualsToken &&
        comparison.right.text === "REVIEW")
    )
  )
    return false;
  const reader = file.statements.find(
    (node): node is ts.FunctionDeclaration =>
      ts.isFunctionDeclaration(node) &&
      node.name?.text === "readDecisionGradeAssessment",
  );
  const body = reader?.body;
  if (!body || comparison.pos < body.pos || comparison.end > body.end)
    return false;
  const guard = body.statements.find(ts.isIfStatement);
  if (!guard || guard.end > comparison.pos || !ts.isBlock(guard.thenStatement))
    return false;
  const [refusal] = guard.thenStatement.statements;
  if (
    !refusal ||
    !ts.isReturnStatement(refusal) ||
    refusal.expression?.kind !== ts.SyntaxKind.NullKeyword
  )
    return false;

  function conditions(expression: ts.Expression): string[] {
    if (
      ts.isBinaryExpression(expression) &&
      expression.operatorToken.kind === ts.SyntaxKind.BarBarToken
    ) {
      return [...conditions(expression.left), ...conditions(expression.right)];
    }
    return [expression.getText(file)];
  }
  const refusals = conditions(guard.expression);
  return (
    refusals.includes(
      'card.decision_authority_scope !== "internal_export_assessment_only"',
    ) && refusals.includes("card.decision_can_authorize_action !== false")
  );
}

function propertyAssignment(
  object: ts.ObjectLiteralExpression,
  name: string,
): ts.PropertyAssignment | undefined {
  return object.properties.find(
    (property): property is ts.PropertyAssignment =>
      ts.isPropertyAssignment(property) &&
      ((ts.isIdentifier(property.name) && property.name.text === name) ||
        (ts.isStringLiteralLike(property.name) && property.name.text === name)),
  );
}

function zodObjectShape(
  expression: ts.Expression,
): ts.ObjectLiteralExpression | null {
  if (
    !ts.isCallExpression(expression) ||
    !ts.isPropertyAccessExpression(expression.expression) ||
    expression.expression.name.text !== "object"
  )
    return null;
  const [shape] = expression.arguments;
  return shape && ts.isObjectLiteralExpression(shape) ? shape : null;
}

function zodLiteralValue(expression: ts.Expression): string | null {
  if (
    !ts.isCallExpression(expression) ||
    !ts.isPropertyAccessExpression(expression.expression) ||
    expression.expression.name.text !== "literal"
  )
    return null;
  const [value] = expression.arguments;
  return value && ts.isStringLiteralLike(value) ? value.text : null;
}

function zodPropertyLiteral(
  shape: ts.ObjectLiteralExpression,
  name: string,
  expected: string,
): boolean {
  const property = propertyAssignment(shape, name);
  if (!property) return false;
  const initializer = property.initializer;
  const literalInitializer =
    ts.isCallExpression(initializer) &&
    ts.isPropertyAccessExpression(initializer.expression) &&
    initializer.expression.name.text === "optional"
      ? initializer.expression.expression
      : initializer;
  return zodLiteralValue(literalInitializer) === expected;
}

function isNonAuthoritativeModelReport(expression: ts.Expression): boolean {
  const report = zodObjectShape(expression);
  const profileComparisonProperty = report
    ? propertyAssignment(report, "profile_comparison")
    : null;
  const profileComparison = profileComparisonProperty
    ? zodObjectShape(profileComparisonProperty.initializer)
    : null;
  return Boolean(
    report &&
    zodPropertyLiteral(
      report,
      "schema_version",
      "policyos.scientist.llm_model_adjudication.v1",
    ) &&
    zodPropertyLiteral(report, "authority_effect", "none") &&
    propertyAssignment(report, "variant_claims") &&
    profileComparison &&
    zodPropertyLiteral(
      profileComparison,
      "schema_version",
      "polisyos.scientist.llm_profile_comparison.v1",
    ) &&
    zodPropertyLiteral(profileComparison, "authority_effect", "none") &&
    zodPropertyLiteral(
      profileComparison,
      "selection_basis",
      "explicit_user_selected_profiles",
    ) &&
    propertyAssignment(profileComparison, "profiles"),
  );
}

function propertyNameIs(node: ts.PropertyName, expected: string): boolean {
  return (
    (ts.isIdentifier(node) && node.text === expected) ||
    (ts.isStringLiteralLike(node) && node.text === expected)
  );
}

function unwrapParentheses(expression: ts.Expression): ts.Expression {
  let current = expression;
  while (ts.isParenthesizedExpression(current)) current = current.expression;
  return current;
}

function isPropertyPath(
  expression: ts.Expression,
  root: string,
  path: readonly string[],
): boolean {
  let current = expression;
  for (let index = path.length - 1; index >= 0; index -= 1) {
    if (
      !ts.isPropertyAccessExpression(current) ||
      current.name.text !== path[index]
    ) {
      return false;
    }
    current = current.expression;
  }
  return ts.isIdentifier(current) && current.text === root;
}

function isSimpleOutcomeProjection(
  expression: ts.Expression,
  root: string,
  path: readonly string[],
): boolean {
  if (
    !ts.isCallExpression(expression) ||
    !ts.isPropertyAccessExpression(expression.expression) ||
    expression.expression.name.text !== "map" ||
    expression.arguments.length !== 1 ||
    !isPropertyPath(expression.expression.expression, root, path)
  ) {
    return false;
  }
  const [mapper] = expression.arguments;
  if (
    !mapper ||
    !ts.isArrowFunction(mapper) ||
    ts.isBlock(mapper.body) ||
    mapper.parameters.length !== 1 ||
    mapper.parameters[0]!.initializer !== undefined ||
    !ts.isObjectBindingPattern(mapper.parameters[0]!.name)
  ) {
    return false;
  }
  const mapperBody = unwrapParentheses(mapper.body);
  if (!ts.isObjectLiteralExpression(mapperBody)) return false;
  const bindings = mapper.parameters[0]!.name.elements;
  const verdictBinding = bindings.find(
    (binding) =>
      binding.propertyName !== undefined &&
      propertyNameIs(binding.propertyName, "verdict"),
  );
  const restBinding = bindings.find((binding) => binding.dotDotDotToken);
  if (
    bindings.length !== 2 ||
    !verdictBinding ||
    verdictBinding.initializer !== undefined ||
    !ts.isIdentifier(verdictBinding.name) ||
    verdictBinding.name.text !== "evaluatorOutcome" ||
    !restBinding ||
    !ts.isIdentifier(restBinding.name)
  ) {
    return false;
  }
  const restName = restBinding.name.text;
  const restProjection = mapperBody.properties.find(
    (property): property is ts.SpreadAssignment =>
      ts.isSpreadAssignment(property) &&
      ts.isIdentifier(property.expression) &&
      property.expression.text === restName,
  );
  const outcomeProjection = mapperBody.properties.find(
    (property) =>
      (ts.isPropertyAssignment(property) &&
        propertyNameIs(property.name, "evaluatorOutcome")) ||
      (ts.isShorthandPropertyAssignment(property) &&
        property.name.text === "evaluatorOutcome"),
  );
  const outcomeIsDirectAlias = outcomeProjection
    ? ts.isPropertyAssignment(outcomeProjection)
      ? ts.isIdentifier(outcomeProjection.initializer) &&
        outcomeProjection.initializer.text === verdictBinding.name.text
      : ts.isShorthandPropertyAssignment(outcomeProjection) &&
        outcomeProjection.objectAssignmentInitializer === undefined &&
        outcomeProjection.name.text === verdictBinding.name.text
    : false;
  return Boolean(
    mapperBody.properties.length === 2 &&
    restProjection &&
    outcomeProjection &&
    outcomeIsDirectAlias,
  );
}

function isCandidateProjectionObject(
  expression: ts.Expression,
  objectName: string,
): boolean {
  if (!ts.isObjectLiteralExpression(expression)) return false;
  const spread = expression.properties.find(
    (property): property is ts.SpreadAssignment =>
      ts.isSpreadAssignment(property) &&
      ts.isPropertyAccessExpression(property.expression) &&
      ts.isIdentifier(property.expression.expression) &&
      property.expression.expression.text === objectName &&
      property.expression.name.text === "profile_comparison",
  );
  const projection = propertyAssignment(expression, "profiles");
  return Boolean(
    expression.properties.length === 2 &&
    spread &&
    projection &&
    isSimpleOutcomeProjection(projection.initializer, objectName, [
      "profile_comparison",
      "profiles",
    ]),
  );
}

function isPureNonAuthoritativeModelProjection(
  transform: ts.CallExpression,
): boolean {
  if (
    !ts.isPropertyAccessExpression(transform.expression) ||
    transform.expression.name.text !== "transform" ||
    !isNonAuthoritativeModelReport(transform.expression.expression) ||
    transform.arguments.length !== 1
  ) {
    return false;
  }
  const [projector] = transform.arguments;
  if (
    !projector ||
    !ts.isArrowFunction(projector) ||
    ts.isBlock(projector.body) ||
    projector.parameters.length !== 1 ||
    projector.parameters[0]!.initializer !== undefined ||
    !ts.isIdentifier(projector.parameters[0]!.name)
  ) {
    return false;
  }
  const projectorBody = unwrapParentheses(projector.body);
  if (!ts.isObjectLiteralExpression(projectorBody)) return false;
  const candidateName = projector.parameters[0]!.name.text;
  const variantClaims = propertyAssignment(projectorBody, "variant_claims");
  const profileComparison = propertyAssignment(
    projectorBody,
    "profile_comparison",
  );
  const rootSpread = projectorBody.properties.find(
    (property): property is ts.SpreadAssignment =>
      ts.isSpreadAssignment(property) &&
      ts.isIdentifier(property.expression) &&
      property.expression.text === candidateName,
  );
  return Boolean(
    projectorBody.properties.length === 3 &&
    rootSpread &&
    variantClaims &&
    isSimpleOutcomeProjection(variantClaims.initializer, candidateName, [
      "variant_claims",
    ]) &&
    profileComparison &&
    isCandidateProjectionObject(profileComparison.initializer, candidateName),
  );
}

function isNonAuthoritativeModelProjection(node: ts.Node): boolean {
  let current: ts.Node | undefined = node;
  while (current) {
    if (
      ts.isCallExpression(current) &&
      current.arguments.some(
        (argument) => argument.pos <= node.pos && argument.end >= node.end,
      ) &&
      isPureNonAuthoritativeModelProjection(current)
    ) {
      return true;
    }
    current = current.parent;
  }
  return false;
}

function decisionGradeBypassesAcrossSources(
  sources: Readonly<Record<string, string>>,
) {
  const sourceFiles = new Map(
    Object.entries(sources).map(([filename, source]) => [
      filename,
      ts.createSourceFile(
        filename,
        source,
        ts.ScriptTarget.Latest,
        true,
        filename.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
      ),
    ]),
  );
  const functionsByFile = new Map<string, Map<string, FunctionDefinition[]>>();
  const importsByFile = new Map<string, Map<string, ImportBinding>>();
  const namespaceImportsByFile = new Map<string, Map<string, string>>();
  const taintedNamesByFile = new Map<string, Set<string>>();
  const gradeName = (value: string) =>
    /(?:verdict$|^decision_?grade$|^grade$|^evaluatorVerdicts$)/iu.test(value);
  const isAbsenceCheck = (node: ts.Expression) =>
    node.kind === ts.SyntaxKind.NullKeyword ||
    (ts.isIdentifier(node) && node.text === "undefined");

  const resolveRelativeModule = (
    filename: string,
    moduleSpecifier: string,
  ): string | null => {
    return (
      dashboardModuleCandidates(filename, moduleSpecifier).find((candidate) =>
        sourceFiles.has(candidate),
      ) ?? null
    );
  };

  const addFunction = (filename: string, name: string, node: FunctionNode) => {
    const byName = functionsByFile.get(filename) ?? new Map();
    const definitions = byName.get(name) ?? [];
    definitions.push({ filename, node });
    byName.set(name, definitions);
    functionsByFile.set(filename, byName);
  };

  for (const [filename, sourceFile] of sourceFiles) {
    taintedNamesByFile.set(filename, new Set());
    const collect = (node: ts.Node) => {
      if (ts.isFunctionDeclaration(node) && node.name) {
        addFunction(filename, node.name.text, node);
      }
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer &&
        (ts.isArrowFunction(node.initializer) ||
          ts.isFunctionExpression(node.initializer))
      ) {
        addFunction(filename, node.name.text, node.initializer);
      }
      node.forEachChild(collect);
    };
    collect(sourceFile);

    const imports = new Map<string, ImportBinding>();
    const namespaceImports = new Map<string, string>();
    for (const statement of sourceFile.statements) {
      if (
        !ts.isImportDeclaration(statement) ||
        !ts.isStringLiteral(statement.moduleSpecifier)
      ) {
        continue;
      }
      const targetFilename = resolveRelativeModule(
        filename,
        statement.moduleSpecifier.text,
      );
      if (!targetFilename) continue;
      const clause = statement.importClause;
      if (clause?.name) {
        imports.set(clause.name.text, {
          importedName: "default",
          targetFilename,
        });
      }
      if (clause?.namedBindings && ts.isNamedImports(clause.namedBindings)) {
        for (const specifier of clause.namedBindings.elements) {
          imports.set(specifier.name.text, {
            importedName: specifier.propertyName?.text ?? specifier.name.text,
            targetFilename,
          });
        }
      }
      if (clause?.namedBindings && ts.isNamespaceImport(clause.namedBindings)) {
        namespaceImports.set(clause.namedBindings.name.text, targetFilename);
      }
    }
    importsByFile.set(filename, imports);
    namespaceImportsByFile.set(filename, namespaceImports);
  }

  const resolveFunctions = (
    filename: string,
    expression: ts.LeftHandSideExpression,
  ): { definitions: FunctionDefinition[]; imported: boolean } => {
    if (ts.isIdentifier(expression)) {
      const localDefinitions =
        functionsByFile.get(filename)?.get(expression.text) ?? [];
      const binding = importsByFile.get(filename)?.get(expression.text);
      const importedDefinitions = binding
        ? (functionsByFile
            .get(binding.targetFilename)
            ?.get(binding.importedName) ?? [])
        : [];
      return {
        definitions: [...localDefinitions, ...importedDefinitions],
        imported: importedDefinitions.length > 0,
      };
    }
    if (
      ts.isPropertyAccessExpression(expression) &&
      ts.isIdentifier(expression.expression)
    ) {
      const targetFilename = namespaceImportsByFile
        .get(filename)
        ?.get(expression.expression.text);
      if (targetFilename) {
        return {
          definitions:
            functionsByFile.get(targetFilename)?.get(expression.name.text) ??
            [],
          imported: true,
        };
      }
    }
    return { definitions: [], imported: false };
  };

  const expressionCarriesGrade = (
    filename: string,
    node: ts.Node | undefined,
  ): boolean => {
    if (!node) return false;
    if (ts.isIdentifier(node)) {
      const parent = node.parent;
      if (
        (ts.isPropertyAssignment(parent) && parent.name === node) ||
        (ts.isBindingElement(parent) && parent.propertyName === node) ||
        (ts.isPropertyAccessExpression(parent) && parent.name === node)
      ) {
        return false;
      }
      return (
        gradeName(node.text) ||
        Boolean(taintedNamesByFile.get(filename)?.has(node.text))
      );
    }
    if (ts.isPropertyAccessExpression(node) && gradeName(node.name.text)) {
      return !(
        node.name.text === "verdict" && isNonAuthoritativeModelProjection(node)
      );
    }
    if (
      ts.isElementAccessExpression(node) &&
      ts.isStringLiteralLike(node.argumentExpression) &&
      gradeName(node.argumentExpression.text)
    ) {
      return true;
    }
    let carriesGrade = false;
    node.forEachChild((child) => {
      carriesGrade ||= expressionCarriesGrade(filename, child);
    });
    return carriesGrade;
  };

  let changed = true;
  while (changed) {
    changed = false;
    for (const [filename, sourceFile] of sourceFiles) {
      const taintedNames = taintedNamesByFile.get(filename)!;
      const markIdentifier = (identifier: ts.Identifier) => {
        if (!taintedNames.has(identifier.text)) {
          taintedNames.add(identifier.text);
          changed = true;
        }
      };
      const markBinding = (
        binding: ts.BindingName,
        inheritedGrade: boolean,
        nonAuthoritativeModelProjection = false,
      ) => {
        if (ts.isIdentifier(binding)) {
          if (inheritedGrade || gradeName(binding.text)) {
            markIdentifier(binding);
          }
          return;
        }
        for (const element of binding.elements) {
          if (ts.isOmittedExpression(element)) continue;
          const propertyName = element.propertyName;
          const propertyCarriesGrade =
            (propertyName &&
              (ts.isIdentifier(propertyName) ||
                ts.isStringLiteralLike(propertyName)) &&
              gradeName(propertyName.text) &&
              !(
                nonAuthoritativeModelProjection &&
                propertyName.text === "verdict"
              )) ||
            (!propertyName &&
              ts.isIdentifier(element.name) &&
              gradeName(element.name.text));
          markBinding(
            element.name,
            inheritedGrade || Boolean(propertyCarriesGrade),
            nonAuthoritativeModelProjection,
          );
        }
      };
      const propagate = (node: ts.Node) => {
        if (ts.isVariableDeclaration(node)) {
          markBinding(
            node.name,
            expressionCarriesGrade(filename, node.initializer),
          );
        }
        if (ts.isParameter(node)) {
          markBinding(
            node.name,
            false,
            isNonAuthoritativeModelProjection(node),
          );
        }
        node.forEachChild(propagate);
      };
      propagate(sourceFile);
    }
  }

  const functionClassifiesParameter = (
    definition: FunctionDefinition,
    parameterIndex: number,
    visiting: Set<string>,
  ): boolean => {
    const parameter = definition.node.parameters[parameterIndex];
    if (!parameter || !ts.isIdentifier(parameter.name)) return false;
    const parameterName = parameter.name.text;
    const visitKey = `${definition.filename}:${definition.node.pos}:${parameterIndex}`;
    if (visiting.has(visitKey)) return false;
    const nextVisiting = new Set(visiting).add(visitKey);
    const referencesParameter = (candidate: ts.Node | undefined): boolean => {
      if (!candidate) return false;
      if (ts.isIdentifier(candidate) && candidate.text === parameterName) {
        return true;
      }
      let found = false;
      candidate.forEachChild((child) => {
        found ||= referencesParameter(child);
      });
      return found;
    };
    let classified = false;
    const visit = (candidate: ts.Node) => {
      if (
        ts.isBinaryExpression(candidate) &&
        equalityOperators.includes(
          candidate.operatorToken.kind as (typeof equalityOperators)[number],
        ) &&
        (referencesParameter(candidate.left) ||
          referencesParameter(candidate.right))
      ) {
        const parameterSide = referencesParameter(candidate.left)
          ? candidate.left
          : candidate.right;
        const other =
          parameterSide === candidate.left ? candidate.right : candidate.left;
        classified ||=
          !ts.isTypeOfExpression(parameterSide) && !isAbsenceCheck(other);
      }
      if (
        ts.isElementAccessExpression(candidate) &&
        referencesParameter(candidate.argumentExpression)
      ) {
        classified = true;
      }
      if (
        ts.isCallExpression(candidate) &&
        ts.isPropertyAccessExpression(candidate.expression) &&
        classificationMethods.has(candidate.expression.name.text) &&
        (referencesParameter(candidate.expression.expression) ||
          candidate.arguments.some(referencesParameter))
      ) {
        classified = true;
      }
      if (ts.isCallExpression(candidate)) {
        const resolved = resolveFunctions(
          definition.filename,
          candidate.expression,
        );
        for (const nestedDefinition of resolved.definitions) {
          candidate.arguments.forEach((argument, index) => {
            if (
              referencesParameter(argument) &&
              functionClassifiesParameter(nestedDefinition, index, nextVisiting)
            ) {
              classified = true;
            }
          });
        }
      }
      if (!classified) candidate.forEachChild(visit);
    };
    visit(definition.node);
    return classified;
  };

  const findings: string[] = [];
  const findingKeys = new Set<string>();
  const addFinding = (
    filename: string,
    sourceFile: ts.SourceFile,
    node: ts.Node,
    kind: string,
  ) => {
    const line =
      sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line +
      1;
    const finding = `${filename}:${line}:${kind}`;
    if (!findingKeys.has(finding)) {
      findingKeys.add(finding);
      findings.push(finding);
    }
  };

  for (const [filename, sourceFile] of sourceFiles) {
    const inspect = (node: ts.Node) => {
      if (
        ts.isBinaryExpression(node) &&
        equalityOperators.includes(
          node.operatorToken.kind as (typeof equalityOperators)[number],
        ) &&
        (expressionCarriesGrade(filename, node.left) ||
          expressionCarriesGrade(filename, node.right))
      ) {
        const gradeSide = expressionCarriesGrade(filename, node.left)
          ? node.left
          : node.right;
        const otherSide = gradeSide === node.left ? node.right : node.left;
        if (
          !isInternalExportCheck(sourceFile, node) &&
          !ts.isTypeOfExpression(gradeSide) &&
          !isAbsenceCheck(otherSide) &&
          !expressionCarriesGrade(filename, otherSide)
        ) {
          addFinding(filename, sourceFile, node, "literal-or-value comparison");
        }
      }
      if (
        ts.isSwitchStatement(node) &&
        expressionCarriesGrade(filename, node.expression)
      ) {
        addFinding(filename, sourceFile, node, "switch classifier");
      }
      if (
        ts.isElementAccessExpression(node) &&
        expressionCarriesGrade(filename, node.argumentExpression)
      ) {
        addFinding(filename, sourceFile, node, "grade-keyed map");
      }
      if (
        ts.isCallExpression(node) &&
        ts.isPropertyAccessExpression(node.expression)
      ) {
        const method = node.expression.name.text;
        if (
          classificationMethods.has(method) &&
          (expressionCarriesGrade(filename, node.expression.expression) ||
            node.arguments.some((argument) =>
              expressionCarriesGrade(filename, argument),
            ))
        ) {
          addFinding(filename, sourceFile, node, `${method} classifier`);
        }
      }
      if (ts.isCallExpression(node)) {
        const resolved = resolveFunctions(filename, node.expression);
        for (const definition of resolved.definitions) {
          definition.node.parameters.forEach((_parameter, index) => {
            const argument = node.arguments[index];
            if (
              argument &&
              expressionCarriesGrade(filename, argument) &&
              functionClassifiesParameter(definition, index, new Set())
            ) {
              addFinding(
                filename,
                sourceFile,
                node,
                resolved.imported
                  ? "imported helper classifier"
                  : "helper classifier",
              );
            }
          });
        }
      }
      node.forEachChild(inspect);
    };
    inspect(sourceFile);
  }
  return findings;
}

type RecognizedDecisionGradePresentation = Extract<
  DecisionGradePresentation,
  { classification: "recognized" }
>;
type DashboardDecisionGrade =
  DashboardApiComponents["schemas"]["DecisionGrade"];

describe("decision-grade presentation", () => {
  it("binds recognized presentation to both generated DecisionGrade surfaces", () => {
    expectTypeOf<
      RecognizedDecisionGradePresentation["ownerLabel"]
    >().toEqualTypeOf<DecisionGrade>();
    expectTypeOf<DecisionGrade>().toEqualTypeOf<DashboardDecisionGrade>();
    expect(
      decisionGradePresentation.presentDecisionGradeLabel("unsupported"),
    ).toEqual({
      classification: "recognized",
      ownerLabel: "unsupported",
      diagnosticValue: null,
    });
  });

  it("validates the generated vocabulary and keeps simulation calibration rules", () => {
    const ownerValues = ownerDecisionGradeValues();
    expect(
      ownerValues.every(
        (value) => decisionGradeSchema.safeParse(value).success,
      ),
    ).toBe(true);
    expect(decisionGradeSchema.safeParse("future-owner-grade").success).toBe(
      false,
    );
    expect(simulationGradeRequiresCalibration("unsupported")).toBe(false);
    expect(simulationGradeRequiresCalibration("advisory_admissible")).toBe(
      true,
    );
    expect(simulationGradeRequiresCalibration("decision_admissible")).toBe(
      true,
    );
    expect(simulationGradeRequiresCalibration("future-owner-grade")).toBe(
      false,
    );
  });

  it("renders a novel owner label as explicit unrecognized presentation", () => {
    expect(
      decisionGradePresentation.presentDecisionGradeLabel("future-owner-grade"),
    ).toEqual({
      classification: "unrecognized",
      ownerLabel: null,
      diagnosticValue: "future-owner-grade",
    });
  });

  it.each([
    " decision_admissible",
    "decision_admissible ",
    "\tdecision_admissible",
    "decision_admissible\n",
    "",
    "APPROVE",
    "\t",
    "\n",
    "withdrawn",
  ])("does not normalize an unrecognized grade %j", (value) => {
    expect(decisionGradePresentation.presentDecisionGradeLabel(value)).toEqual({
      classification: "unrecognized",
      ownerLabel: null,
      diagnosticValue: value,
    });
  });

  it("recognizes a canonical owner value without changing it", () => {
    expect(
      decisionGradePresentation.presentDecisionGradeLabel(
        "decision_admissible",
      ),
    ).toEqual({
      classification: "recognized",
      ownerLabel: "decision_admissible",
      diagnosticValue: null,
    });
  });

  it("exports no value-level vocabulary constants", () => {
    expect(Object.keys(decisionGradePresentation)).toEqual([
      "presentDecisionGradeLabel",
    ]);
  });

  it("permits one private exhaustive record and forbids a second vocabulary copy", () => {
    const sources = Object.fromEntries(
      allTypeScriptSources(dashboardSourceRoot)
        .filter(
          (file) => path.relative(dashboardSourceRoot, file) !== "api/types.ts",
        )
        .map((file) => [
          path.relative(dashboardSourceRoot, file),
          fs.readFileSync(file, "utf8"),
        ]),
    );

    expect(
      decisionGradeVocabularyCopiesAcrossSources(
        sources,
        ownerDecisionGradeValues(),
      ),
    ).toEqual({ authorizedRecordCount: 1, findings: [] });
  });

  it("catches hand-written unions and exported vocabulary constants", () => {
    const ownerValues = ownerDecisionGradeValues();
    const union = ownerValues.map((value) => JSON.stringify(value)).join(" | ");
    const tuple = ownerValues.map((value) => JSON.stringify(value)).join(", ");

    expect(
      decisionGradeVocabularyCopiesAcrossSources(
        {
          "union.ts": `type CopiedDecisionGrade = ${union};`,
          "parameter.ts": `function consumeCopiedDecisionGrade(value: ${union}): void { void value; }`,
          "constant.ts": `export const copiedDecisionGrades = [${tuple}] as const;`,
          "spread.ts": `const lowerDecisionGrades = [${ownerValues
            .slice(0, 2)
            .map((value) => JSON.stringify(value))
            .join(", ")}] as const;\nconst upperDecisionGrades = [${ownerValues
            .slice(2)
            .map((value) => JSON.stringify(value))
            .join(
              ", ",
            )}] as const;\nexport const spreadDecisionGrades = [...lowerDecisionGrades, ...upperDecisionGrades] as const;`,
        },
        ownerValues,
      ),
    ).toEqual({
      authorizedRecordCount: 0,
      findings: [
        "union.ts:1:hand-written DecisionGrade union",
        "parameter.ts:1:hand-written DecisionGrade union",
        "constant.ts:1:hand-written DecisionGrade constant",
        "spread.ts:3:hand-written DecisionGrade constant",
      ],
    });
  });

  it("forbids sibling decision-grade classifiers and localization maps", () => {
    const allProduction = Object.fromEntries(
      productionSources(dashboardSourceRoot)
        .filter(
          (file) =>
            file !==
              path.join(import.meta.dirname, "decisionGradePresentation.ts") &&
            file !==
              path.join(
                dashboardSourceRoot,
                "shared/lib/domain/decisionGrade.ts",
              ),
        )
        .map((file) => [
          path.relative(dashboardSourceRoot, file),
          fs.readFileSync(file, "utf8"),
        ]),
    );
    const production = decisionGradeRelevantSources(allProduction);
    const offenders = [
      ...Object.entries(production).flatMap(([relativePath, source]) =>
        source.includes("evaluatorVerdicts")
          ? [`${relativePath}: decision-grade localization map`]
          : [],
      ),
      ...decisionGradeBypassesAcrossSources(production),
    ];

    expect(offenders).toEqual([]);
  }, 30_000);

  it("requires the explicit non-authoritative model projection for evaluator outcomes", () => {
    const filename = "features/artifacts/components/ProfileComparisonView.tsx";
    const source = fs.readFileSync(
      path.join(dashboardSourceRoot, filename),
      "utf8",
    );
    expect(decisionGradeBypassesAcrossSources({ [filename]: source })).toEqual(
      [],
    );
    expect(
      decisionGradeBypassesAcrossSources({
        [filename]: source.replace(
          'authority_effect: z.literal("none")',
          'authority_effect: z.literal("review")',
        ),
      }),
    ).not.toEqual([]);
    expect(
      decisionGradeBypassesAcrossSources({
        [filename]: source.replace(
          'authority_effect: z.literal("none"),\n      selection_basis',
          'authority_effect: z.literal("review"),\n      selection_basis',
        ),
      }),
    ).not.toEqual([]);
    const inventedOutcome = source.replace(
      "verdict: evaluatorOutcome, ...claim",
      'verdict: evaluatorOutcome = "APPROVE", ...claim',
    );
    expect(inventedOutcome).not.toBe(source);
    expect(
      decisionGradeBypassesAcrossSources({ [filename]: inventedOutcome }),
    ).not.toEqual([]);
    const classifiedProjection = source.replace(
      "        evaluatorOutcome,\n      }),",
      '        evaluatorOutcome: evaluatorOutcome === "APPROVE" ? evaluatorOutcome : null,\n      }),',
    );
    expect(classifiedProjection).not.toBe(source);
    expect(
      decisionGradeBypassesAcrossSources({
        [filename]: classifiedProjection,
      }),
    ).not.toEqual([]);
    const reassignedOutcome = source.replace(
      "        evaluatorOutcome,\n      }),",
      '        evaluatorOutcome: evaluatorOutcome === "APPROVE" ? "REJECT" : evaluatorOutcome,\n      }),',
    );
    expect(reassignedOutcome).not.toBe(source);
    expect(
      decisionGradeBypassesAcrossSources({
        [filename]: reassignedOutcome,
      }),
    ).not.toEqual([]);
    expect(
      decisionGradeBypassesAcrossSources({
        [filename]: `${source}\nfunction classifyUntyped(packet: { verdict: string }) { return packet.verdict === "APPROVE"; }`,
      }),
    ).not.toEqual([]);
  });

  it("catches renamed and destructured aliases, maps, sets, and helper-hidden classifiers", () => {
    const adversarialSource = `
      const KNOWN = new Set(["APPROVE"]);
      const TONES = { APPROVE: "ok" };
      function hidden(value: string) { return KNOWN.has(value); }
      function classify(packet: { decision_grade: string }) {
        const ownerValue = packet.decision_grade;
        const grade = ownerValue;
        const { decision_grade: destructuredOwnerValue } = packet;
        return [
          grade === "APPROVE",
          TONES[ownerValue],
          hidden(ownerValue),
          destructuredOwnerValue === "REJECT",
        ];
      }
    `;

    expect(decisionGradeBypasses(adversarialSource)).toHaveLength(4);
  });

  it("does not treat a named agent-pipeline warning status as a decision grade", () => {
    const source = [
      "function renderAgentPipelineStatus(ownerStatus: string | null) {",
      '  const statusValue = typeof ownerStatus === "string" && ownerStatus.trim() ? ownerStatus : null;',
      '  return statusValue === "warn";',
      "}",
    ].join("\n");

    expect(decisionGradeBypasses(source)).toEqual([]);
  });

  it("tracks real grades even when the local alias is called verdict", () => {
    for (const binding of [
      "const verdict = packet.decision_grade",
      "const { decision_grade: verdict } = packet",
    ]) {
      const fixture = [
        "function render(packet: { decision_grade: string }, other: string) {",
        binding + ";",
        "return verdict === other;",
        "}",
      ].join("\n");
      expect(decisionGradeBypasses(fixture)).toHaveLength(1);
      expect(
        decisionGradeBypasses(
          fixture.replace("=== other", '=== "decision_admissible"'),
        ),
      ).toHaveLength(1);
    }
  });

  it("limits opaque verdict comparisons to the scoped export reader", () => {
    const source = fs.readFileSync(
      path.join(dashboardSourceRoot, assessmentOwner),
      "utf8",
    );
    const inspect = (text: string) =>
      decisionGradeBypassesAcrossSources({ [assessmentOwner]: text });
    expect(inspect(source)).toEqual([]);
    expect(
      inspect(
        source.replace("internal_export_assessment_only", "another_scope"),
      ),
    ).toHaveLength(2);
    expect(
      inspect(
        source.replace(
          "decision_can_authorize_action !== false",
          "decision_can_authorize_action !== true",
        ),
      ),
    ).toHaveLength(2);
    expect(
      inspect(
        source.replace(
          'card.verdict === "APPROVE"',
          'card.verdict === "decision_admissible"',
        ),
      ),
    ).toHaveLength(1);
    expect(
      decisionGradeBypasses(
        'function display(packet: { verdict: string }) { return packet.verdict === "APPROVE"; }',
      ),
    ).toHaveLength(1);
  });

  it("catches decision-grade classification hidden behind an imported helper", () => {
    const findings = decisionGradeBypassesAcrossSources({
      "classify.ts": `
        export function importedClassifier(ownerValue: string) {
          return ownerValue === "APPROVE";
        }
      `,
      "consumer.ts": `
        import { importedClassifier } from "./classify";
        export function render(packet: { decision_grade: string }) {
          return importedClassifier(packet.decision_grade);
        }
      `,
    });

    expect(findings).toEqual(["consumer.ts:4:imported helper classifier"]);
  });

  it("catches an imported helper classifier reached through the dashboard alias", () => {
    const sources = {
      "features/consumer.ts": `
        import { importedClassifier } from "@/shared/lib/classify";
        export function render(packet: { decision_grade: string }) {
          return importedClassifier(packet.decision_grade);
        }
      `,
      "shared/lib/classify.ts": `
        export function importedClassifier(ownerValue: string) {
          return ownerValue === "APPROVE";
        }
      `,
    };

    expect(
      decisionGradeBypassesAcrossSources(decisionGradeRelevantSources(sources)),
    ).toEqual(["features/consumer.ts:4:imported helper classifier"]);
  });
});
