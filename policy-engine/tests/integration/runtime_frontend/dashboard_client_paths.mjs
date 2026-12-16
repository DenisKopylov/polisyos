// Resolve the typed client's literal OpenAPI routes without executing dashboard code.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const ts = createRequire(resolve("package.json"))("typescript");
const sources = JSON.parse(readFileSync(0, "utf8"));
const program = ts.createProgram(sources, {
  noLib: true,
  noResolve: true,
  jsx: ts.JsxEmit.Preserve,
  moduleDetection: ts.ModuleDetectionKind.Force,
  target: ts.ScriptTarget.Latest,
});
const checker = program.getTypeChecker();

function pathsFor(node, seen = new Set()) {
  if (seen.has(node)) throw new Error("Circular client route");
  const next = (child) => pathsFor(child, new Set([...seen, node]));
  if (ts.isStringLiteralLike(node)) return [node.text];
  if (ts.isParenthesizedExpression(node) || ts.isAsExpression(node)) {
    return next(node.expression);
  }
  if (ts.isConditionalExpression(node)) {
    return [...next(node.whenTrue), ...next(node.whenFalse)];
  }
  if (ts.isTemplateExpression(node)) {
    let prefixes = [node.head.text];
    for (const span of node.templateSpans) {
      const choices = next(span.expression);
      prefixes = prefixes.flatMap((prefix) =>
        choices.map((part) => prefix + part + span.literal.text),
      );
    }
    return prefixes;
  }
  if (ts.isIdentifier(node)) {
    const bindings = checker.getSymbolAtLocation(node)?.declarations ?? [];
    const [decl] = bindings;
    if (
      bindings.length === 1 &&
      ts.isVariableDeclaration(decl) &&
      ts.isVariableDeclarationList(decl.parent) &&
      decl.parent.flags & ts.NodeFlags.Const &&
      decl.initializer
    ) {
      return next(decl.initializer);
    }
  }
  throw new Error(
    `Unresolved client route in ${node.getSourceFile().fileName}: ${node.getText()}`,
  );
}

const calls = [];
for (const path of sources) {
  const file = program.getSourceFile(path);
  if (!file || program.getSyntacticDiagnostics(file).length) {
    throw new Error(`Cannot parse client source: ${path}`);
  }
  function visit(node) {
    if (ts.isCallExpression(node)) {
      const member = node.expression;
      if (
        (ts.isPropertyAccessExpression(member) ||
          ts.isElementAccessExpression(member)) &&
        ts.isIdentifier(member.expression) &&
        member.expression.text === "runtimeApiClient"
      ) {
        const methods = ts.isPropertyAccessExpression(member)
          ? [member.name.text]
          : pathsFor(member.argumentExpression);
        for (const method of methods) {
          // openapi-fetch middleware registration carries no operation path.
          if (method === "use" || method === "eject") continue;
          for (const route of pathsFor(node.arguments[0])) {
            calls.push([method, route, path]);
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(file);
}
process.stdout.write(JSON.stringify(calls));
