#!/usr/bin/env node

import { createHash } from "node:crypto";
import { createRequire } from "node:module";
import path from "node:path";
import process from "node:process";

const dashboardRoot = path.resolve(process.cwd(), "apps/runtime-dashboard");
const atlasUiRoot = path.resolve(process.cwd(), "packages/atlas-ui");
const repoRoot = process.cwd();
const require = createRequire(path.join(dashboardRoot, "package.json"));
const ts = require("typescript");

const CAPABILITY_DISCOVERY_OWNER_PATH =
  "apps/runtime-dashboard/src/api/hooks/useCapabilities.ts";
const CAPABILITY_TYPES_PATH = "apps/runtime-dashboard/src/api/types.ts";
const QUERY_KEYS_OWNER_PATH = "apps/runtime-dashboard/src/api/queryKeys.ts";
const GOVERNED_QUERY_POLICY_PATH =
  "apps/runtime-dashboard/src/api/governedQueryPolicy.ts";
const DASHBOARD_SOURCE_PREFIX = "apps/runtime-dashboard/src/";
const TANSTACK_QUERY_CALLEES = new Set(["useQuery", "queryOptions"]);
const COMPOSER_DRAFT_DB_PATH =
  "apps/runtime-dashboard/src/app/offline/composerDraftDb.ts";
const COMPOSER_DRAFT_STORE = "composer-drafts";
const OFFLINE_DATABASE_PATH = "apps/runtime-dashboard/src/app/offline/db.ts";
const CONTROL_PRE_ADMISSION_RECOVERY_PATH = OFFLINE_DATABASE_PATH;
const CONTROL_PRE_ADMISSION_RECOVERY_STORE = "control-pre-admission-recovery";
const OPTIMISTIC_PROMOTION_OWNER_PATH =
  "apps/runtime-dashboard/src/api/hooks/usePromotionDecision.ts";
const OFFLINE_SERVICE_WORKER_PATH = "apps/runtime-dashboard/src/sw.ts";

function relativePath(fileName) {
  return path.relative(repoRoot, fileName).split(path.sep).join("/");
}

function sourceFileSetReceipt(sourceFiles) {
  const files = sourceFiles
    .map((sourceFile) => ({
      path: relativePath(sourceFile.fileName),
      file_type: path.extname(sourceFile.fileName).toLowerCase(),
    }))
    .sort((left, right) => left.path.localeCompare(right.path));
  const manifest = files
    .map((file) => `${file.path}\t${file.file_type}`)
    .join("\n");
  return {
    count: files.length,
    files,
    path_sha256: textSha256(manifest),
  };
}

function isGeneratedDefinitionSource(fileName) {
  return relativePath(fileName) === "apps/runtime-dashboard/src/api/types.ts";
}

function isDefinitionSource(fileName) {
  const relative = relativePath(fileName);
  return (
    (relative.startsWith("apps/runtime-dashboard/src/") ||
      relative.startsWith("packages/atlas-ui/src/")) &&
    !isGeneratedDefinitionSource(fileName) &&
    !/\.(?:a11y\.)?(?:test|spec)\.[cm]?tsx?$|\.stories\.[cm]?tsx?$/.test(
      relative,
    )
  );
}

function isOfflineQueueProductionSource(fileName) {
  const relative = relativePath(fileName);
  return (
    relative.startsWith(DASHBOARD_SOURCE_PREFIX) &&
    /\.tsx?$/.test(relative) &&
    isDefinitionSource(fileName)
  );
}

function isDashboardStatusInventorySource(fileName) {
  return (
    relativePath(fileName).startsWith(DASHBOARD_SOURCE_PREFIX) &&
    isDefinitionSource(fileName)
  );
}

function isDashboardPersistenceProductionSource(fileName) {
  const relative = relativePath(fileName);
  return (
    relative.startsWith(DASHBOARD_SOURCE_PREFIX) &&
    /\.tsx?$/.test(relative) &&
    !/(?:\.(?:a11y\.)?(?:test|spec)|\.stories)\.[cm]?tsx?$/.test(relative) &&
    !relative.includes("/src/test/")
  );
}

function lineOf(sourceFile, node) {
  return (
    sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line + 1
  );
}

function endLineOf(sourceFile, node) {
  return sourceFile.getLineAndCharacterOfPosition(node.getEnd()).line + 1;
}

function textSha256(value) {
  return `sha256:${createHash("sha256").update(value).digest("hex")}`;
}

function propertyNameText(name) {
  if (!name) return null;
  if (
    ts.isIdentifier(name) ||
    ts.isStringLiteral(name) ||
    ts.isNumericLiteral(name)
  ) {
    return name.text;
  }
  return null;
}

function stringUnionMembers(typeNode) {
  if (!typeNode || !ts.isUnionTypeNode(typeNode)) return null;
  const members = [];
  for (const member of typeNode.types) {
    if (ts.isLiteralTypeNode(member) && ts.isStringLiteral(member.literal)) {
      members.push(member.literal.text);
    }
  }
  const unique = [...new Set(members)].sort();
  return unique.length > 0 ? unique : null;
}

function stringLiteralTypeMembers(typeNode) {
  if (ts.isLiteralTypeNode(typeNode) && ts.isStringLiteral(typeNode.literal)) {
    return [typeNode.literal.text];
  }
  return stringUnionMembers(typeNode);
}

const INTERACTION_STATE_OWNER_PATH =
  "apps/runtime-dashboard/src/shared/lib/domain/statusOwnership.ts";

function isInteractionStateSymbol(symbol) {
  return Boolean(
    symbol?.getName() === "InteractionState" &&
      (symbol.declarations ?? []).some(
        (declaration) =>
          ts.isTypeAliasDeclaration(declaration) &&
          relativePath(declaration.getSourceFile().fileName) ===
            INTERACTION_STATE_OWNER_PATH,
      ),
  );
}

function typeNodeResolvesToInteractionState(
  typeNode,
  checker,
  seen = new Set(),
) {
  if (!typeNode || seen.has(typeNode)) return false;
  seen.add(typeNode);
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return typeNodeResolvesToInteractionState(typeNode.type, checker, seen);
  }
  if (ts.isUnionTypeNode(typeNode)) {
    const concreteArms = typeNode.types.filter(
      (arm) =>
        !(
          (ts.isLiteralTypeNode(arm) &&
            arm.literal.kind === ts.SyntaxKind.NullKeyword) ||
          arm.kind === ts.SyntaxKind.UndefinedKeyword
        ),
    );
    return (
      concreteArms.length > 0 &&
      concreteArms.every((arm) =>
        typeNodeResolvesToInteractionState(arm, checker, new Set(seen)),
      )
    );
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    if (isInteractionStateSymbol(symbol)) return true;
    if (!symbol) return false;
    return (symbol.declarations ?? []).some(
      (declaration) =>
        ts.isTypeAliasDeclaration(declaration) &&
        typeNodeResolvesToInteractionState(
          declaration.type,
          checker,
          new Set(seen),
        ),
    );
  }
  if (ts.isTypeOperatorNode(typeNode)) {
    return typeNodeResolvesToInteractionState(typeNode.type, checker, seen);
  }
  return false;
}

function isInteractionStateDeclaration(node, checker) {
  return (
    ts.isTypeAliasDeclaration(node) &&
    isInteractionStateSymbol(symbolIdentity(checker, node.name))
  );
}

function typeNodeReferencedSymbol(checker, typeNode) {
  if (!typeNode) return undefined;
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return typeNodeReferencedSymbol(checker, typeNode.type);
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    return symbolIdentity(checker, typeNode.typeName);
  }
  if (ts.isTypeQueryNode(typeNode)) {
    return symbolIdentity(checker, typeNode.exprName);
  }
  return typeRootSymbol(checker, typeNode);
}

function typeNodeResolvesToOwnerTypeRef(
  checker,
  typeNode,
  ownerTypeRefs,
  seen = new Set(),
) {
  if (!typeNode) return false;
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return typeNodeResolvesToOwnerTypeRef(
      checker,
      typeNode.type,
      ownerTypeRefs,
      seen,
    );
  }
  if (!ts.isTypeReferenceNode(typeNode)) return false;
  const symbol = symbolIdentity(checker, typeNode.typeName);
  if (!symbol) return false;
  if (symbolMatchesOwnerTypeRef(symbol, ownerTypeRefs)) return true;
  if (seen.has(symbol)) return false;
  seen.add(symbol);
  const aliases = (symbol.declarations ?? []).filter(
    ts.isTypeAliasDeclaration,
  );
  return (
    aliases.length > 0 &&
    aliases.every((declaration) =>
      typeNodeResolvesToOwnerTypeRef(
        checker,
        declaration.type,
        ownerTypeRefs,
        new Set(seen),
      ),
    )
  );
}

function typeNodeClaimsOwnerField(
  checker,
  typeNode,
  ownerFields,
  ownerTypeRefs,
  seen = new Set(),
) {
  if (!typeNode || seen.has(typeNode)) return false;
  seen.add(typeNode);
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    const indexType = checker.getTypeFromTypeNode(typeNode.indexType);
    const indexMembers = indexType.isUnion?.() ? indexType.types : [indexType];
    const selectsOwnerField = indexMembers.some(
      (member) =>
        (member.flags & ts.TypeFlags.StringLiteral) !== 0 &&
        ownerFields.includes(member.value),
    );
    const ownerSymbol = typeNodeReferencedSymbol(checker, typeNode.objectType);
    const expectedOwnerName = ownerTypeRefs.some(
      (reference) => ownerSymbol?.getName() === reference.symbol,
    );
    const unresolvedOwner = !ownerSymbol || (ownerSymbol.declarations ?? []).length === 0;
    if (selectsOwnerField && (expectedOwnerName || unresolvedOwner)) return true;
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    for (const declaration of symbol?.declarations ?? []) {
      if (
        ts.isTypeAliasDeclaration(declaration) &&
        typeNodeClaimsOwnerField(
          checker,
          declaration.type,
          ownerFields,
          ownerTypeRefs,
          new Set(seen),
        )
      ) {
        return true;
      }
    }
  }
  let found = false;
  ts.forEachChild(typeNode, (child) => {
    if (
      !found &&
      typeNodeClaimsOwnerField(
        checker,
        child,
        ownerFields,
        ownerTypeRefs,
        new Set(seen),
      )
    ) {
      found = true;
    }
  });
  return found;
}

function typeNodeClaimsNonCanonicalOwnerField(
  checker,
  typeNode,
  ownerFields,
  ownerTypeRefs,
  seen = new Set(),
) {
  if (!typeNode || seen.has(typeNode)) return false;
  seen.add(typeNode);
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    const indexType = checker.getTypeFromTypeNode(typeNode.indexType);
    const indexMembers = indexType.isUnion?.() ? indexType.types : [indexType];
    const selectsOwnerField = indexMembers.some(
      (member) =>
        (member.flags & ts.TypeFlags.StringLiteral) !== 0 &&
        ownerFields.includes(member.value),
    );
    const isCanonicalOwner = typeNodeResolvesToOwnerTypeRef(
      checker,
      typeNode.objectType,
      ownerTypeRefs,
    );
    if (selectsOwnerField && !isCanonicalOwner) return true;
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    for (const declaration of symbol?.declarations ?? []) {
      if (
        ts.isTypeAliasDeclaration(declaration) &&
        typeNodeClaimsNonCanonicalOwnerField(
          checker,
          declaration.type,
          ownerFields,
          ownerTypeRefs,
          new Set(seen),
        )
      ) {
        return true;
      }
    }
  }
  let found = false;
  ts.forEachChild(typeNode, (child) => {
    if (
      !found &&
      typeNodeClaimsNonCanonicalOwnerField(
        checker,
        child,
        ownerFields,
        ownerTypeRefs,
        new Set(seen),
      )
    ) {
      found = true;
    }
  });
  return found;
}

function checkerFiniteStringMembers(typeNode, checker) {
  let resolvedType;
  try {
    resolvedType = checker.getTypeFromTypeNode(typeNode);
  } catch {
    return null;
  }
  const members = [];
  let sawStringLiteral = false;
  const constituents = resolvedType.isUnion?.() ? resolvedType.types : [resolvedType];
  for (const constituent of constituents) {
    if (
      constituent.flags &
      (ts.TypeFlags.Null |
        ts.TypeFlags.Undefined |
        ts.TypeFlags.Void |
        ts.TypeFlags.Never)
    ) {
      continue;
    }
    if ((constituent.flags & ts.TypeFlags.StringLiteral) !== 0) {
      members.push(constituent.value);
      sawStringLiteral = true;
      continue;
    }
    return { members: [], unresolved: ["non_finite_checker_type"] };
  }
  return sawStringLiteral
    ? { members: [...new Set(members)].sort(), unresolved: [] }
    : null;
}

function resolvedStringUnionMembers(
  typeNode,
  checker,
  { localSource = null, seen = new Set(), unionArm = false } = {},
) {
  if (typeNodeResolvesToInteractionState(typeNode, checker)) return null;
  if (
    ts.isLiteralTypeNode(typeNode) &&
    typeNode.literal.kind === ts.SyntaxKind.NullKeyword
  ) {
    return unionArm ? { members: [], unresolved: [] } : null;
  }
  if (
    typeNode.kind === ts.SyntaxKind.UndefinedKeyword ||
    typeNode.kind === ts.SyntaxKind.VoidKeyword
  ) {
    return unionArm ? { members: [], unresolved: [] } : null;
  }
  if (
    ts.isLiteralTypeNode(typeNode) &&
    ts.isStringLiteral(typeNode.literal)
  ) {
    return { members: [typeNode.literal.text], unresolved: [] };
  }
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return resolvedStringUnionMembers(typeNode.type, checker, {
      localSource,
      seen,
      unionArm,
    });
  }
  if (ts.isUnionTypeNode(typeNode)) {
    const members = [];
    const unresolved = [];
    for (const arm of typeNode.types) {
      const resolved = resolvedStringUnionMembers(arm, checker, {
        localSource,
        seen: new Set(seen),
        unionArm: true,
      });
      if (!resolved) {
        unresolved.push("unresolved_union_arm");
        continue;
      }
      members.push(...resolved.members);
      unresolved.push(...resolved.unresolved);
    }
    return {
      members: [...new Set(members)].sort(),
      unresolved: [...new Set(unresolved)].sort(),
    };
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    if (!symbol) {
      return { members: [], unresolved: ["unresolved_type_reference"] };
    }
    if (seen.has(symbol)) {
      return { members: [], unresolved: ["cyclic_status_type_alias"] };
    }
    const aliases = (symbol.declarations ?? []).filter(ts.isTypeAliasDeclaration);
    if (aliases.length === 0) {
      const checkerResolved = checkerFiniteStringMembers(typeNode, checker);
      if (checkerResolved?.members.length) return checkerResolved;
      if (unionArm) {
        return checkerResolved ?? {
          members: [],
          unresolved: ["non_closed_union_reference"],
        };
      }
      return null;
    }
    if (
      localSource &&
      aliases.every((declaration) => declaration.getSourceFile() !== localSource)
    ) {
      return unionArm
        ? { members: [], unresolved: ["external_union_reference_unresolved"] }
        : null;
    }
    const nextSeen = new Set(seen);
    nextSeen.add(symbol);
    const outcomes = aliases.map((declaration) =>
      resolvedStringUnionMembers(declaration.type, checker, {
        localSource,
        seen: nextSeen,
        unionArm: false,
      }),
    );
    const resolvedOutcomes = outcomes.filter((outcome) => outcome !== null);
    if (resolvedOutcomes.length === 0) {
      return { members: [], unresolved: ["non_finite_status_type_alias"] };
    }
    return {
      members: [...new Set(resolvedOutcomes.flatMap((outcome) => outcome.members))].sort(),
      unresolved: [...new Set(resolvedOutcomes.flatMap((outcome) => outcome.unresolved))].sort(),
    };
  }
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    const checkerResolved = checkerFiniteStringMembers(typeNode, checker);
    if (
      checkerResolved &&
      (checkerResolved.members.length > 0 || unionArm)
    ) {
      return checkerResolved;
    }
    return null;
  }
  return unionArm
    ? { members: [], unresolved: ["non_string_union_arm"] }
    : null;
}
function importBindings(importDeclaration) {
  const bindings = [];
  const clause = importDeclaration.importClause;
  if (!clause) return bindings;
  if (clause.name) bindings.push(clause.name.text);
  if (clause.namedBindings && ts.isNamedImports(clause.namedBindings)) {
    for (const element of clause.namedBindings.elements) {
      bindings.push(element.name.text);
    }
  }
  return bindings.sort();
}

function declarationName(node) {
  if (
    (ts.isFunctionDeclaration(node) ||
      ts.isClassDeclaration(node) ||
      ts.isInterfaceDeclaration(node) ||
      ts.isTypeAliasDeclaration(node) ||
      ts.isEnumDeclaration(node)) &&
    node.name
  ) {
    return node.name.text;
  }
  return null;
}

function callName(node) {
  if (ts.isIdentifier(node)) return node.text;
  if (ts.isPropertyAccessExpression(node)) return node.name.text;
  return null;
}

function collectOfflineQueueFacts(sourceFiles, pathOf) {
  const facts = {
    authorityActionKinds: [],
    composerDbImports: [],
    mutationStores: [],
    optimisticAuthorityProjections: [],
    productionFiles: sourceFiles.length,
    recoveryStores: [],
    replayDeclarations: [],
  };
  const queueDeclaration = /(queue|replay|offline.*mutation)/i;
  const authorityDeclaration = /(authority|promotion|mutation|offline)/i;

  for (const sourceFile of sourceFiles) {
    const relative = pathOf(sourceFile);
    const stringBindings = new Map();
    const collectStringBindings = (node) => {
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer &&
        ts.isStringLiteral(node.initializer)
      ) {
        stringBindings.set(node.name.text, node.initializer.text);
      }
      ts.forEachChild(node, collectStringBindings);
    };
    collectStringBindings(sourceFile);
    const visit = (node) => {
      if (
        ts.isImportDeclaration(node) &&
        ts.isStringLiteral(node.moduleSpecifier) &&
        node.moduleSpecifier.text.endsWith("app/offline/composerDraftDb")
      ) {
        facts.composerDbImports.push({
          bindings: importBindings(node),
          path: relative,
          targetPath: COMPOSER_DRAFT_DB_PATH,
        });
      }

      if (ts.isTypeAliasDeclaration(node) || ts.isEnumDeclaration(node)) {
        const name = declarationName(node);
        const members = ts.isTypeAliasDeclaration(node)
          ? stringLiteralTypeMembers(node.type)
          : enumMembers(node);
        if (name && members && queueDeclaration.test(name)) {
          facts.authorityActionKinds.push({
            kind: members.join(" | "),
            name,
            path: relative,
          });
        }
      }

      if (ts.isCallExpression(node)) {
        if (callName(node.expression) === "createObjectStore") {
          const store = node.arguments[0];
          const storeName =
            store && ts.isStringLiteral(store)
              ? store.text
              : store && ts.isIdentifier(store)
                ? (stringBindings.get(store.text) ?? "<dynamic-store>")
                : "<dynamic-store>";
          if (
            relative === OFFLINE_DATABASE_PATH &&
            storeName === COMPOSER_DRAFT_STORE
          ) {
            // Composer-only drafts have no authority-action replay path.
          } else if (
            relative === CONTROL_PRE_ADMISSION_RECOVERY_PATH &&
            storeName === CONTROL_PRE_ADMISSION_RECOVERY_STORE
          ) {
            facts.recoveryStores.push({ path: relative, storeName });
          } else {
            facts.mutationStores.push({ path: relative, storeName });
          }
        }
        if (
          callName(node.expression) === "applyOptimisticPromotionDecision" &&
          relative !== OPTIMISTIC_PROMOTION_OWNER_PATH
        ) {
          facts.optimisticAuthorityProjections.push({ path: relative });
        }
      }

      const name = declarationName(node);
      if (
        name &&
        queueDeclaration.test(name) &&
        authorityDeclaration.test(name) &&
        relative !== OFFLINE_SERVICE_WORKER_PATH
      ) {
        facts.replayDeclarations.push({ name, path: relative });
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  const compare = (left, right) =>
    JSON.stringify(left).localeCompare(JSON.stringify(right));
  for (const table of Object.values(facts)) {
    if (Array.isArray(table)) table.sort(compare);
  }
  return facts;
}

function persistenceDeclarationChain(node) {
  const chain = [];
  for (let current = node.parent; current; current = current.parent) {
    if (ts.isFunctionDeclaration(current) && current.name) {
      chain.push(`function:${current.name.text}`);
    } else if (ts.isMethodDeclaration(current)) {
      chain.push(`method:${propertyNameText(current.name) ?? "<computed>"}`);
    } else if (ts.isConstructorDeclaration(current)) {
      chain.push("constructor");
    } else if (
      ts.isVariableDeclaration(current) &&
      ts.isIdentifier(current.name)
    ) {
      chain.push(`variable:${current.name.text}`);
    } else if (
      (ts.isPropertyDeclaration(current) ||
        ts.isPropertyAssignment(current) ||
        ts.isPropertySignature(current)) &&
      current.name
    ) {
      chain.push(`property:${propertyNameText(current.name) ?? "<computed>"}`);
    } else if (ts.isClassDeclaration(current) && current.name) {
      chain.push(`class:${current.name.text}`);
    }
  }
  return chain.reverse().join("/") || "module";
}

function persistenceDeclarationPaths(symbol) {
  return (symbol?.declarations ?? []).map((declaration) =>
    relativePath(declaration.getSourceFile().fileName),
  );
}

function persistenceDeclarationOwner(declaration) {
  for (let current = declaration?.parent; current; current = current.parent) {
    if (
      (ts.isInterfaceDeclaration(current) ||
        ts.isClassDeclaration(current) ||
        ts.isTypeAliasDeclaration(current)) &&
      current.name
    ) {
      return current.name.text;
    }
  }
  return null;
}

function persistenceApiForSymbol(symbol, operation) {
  const declarations = symbol?.declarations ?? [];
  const paths = persistenceDeclarationPaths(symbol);
  const isTypeScriptDom = paths.some(
    (candidate) =>
      candidate.endsWith("/typescript/lib/lib.dom.d.ts") ||
      candidate.endsWith("/@types/node/web-globals/storage.d.ts"),
  );
  const storageMember = declarations.some(
    (declaration) => persistenceDeclarationOwner(declaration) === "Storage",
  );
  if (
    isTypeScriptDom &&
    storageMember &&
    ["clear", "getItem", "key", "removeItem", "setItem"].includes(operation)
  ) {
    return {
      apiKind: "web_storage",
      resolvedApi: `typescript/lib/lib.dom.d.ts::Storage.${operation}`,
    };
  }
  if (
    paths.some(
      (candidate) =>
        candidate.includes("/zustand/") && candidate.includes("middleware"),
    ) &&
    ["createJSONStorage", "persist"].includes(operation)
  ) {
    return {
      apiKind: "zustand",
      resolvedApi: `zustand/middleware::${operation}`,
    };
  }
  if (
    paths.some(
      (candidate) =>
        candidate.includes("/idb/") && candidate.endsWith("/entry.d.ts"),
    ) &&
    ["createObjectStore", "delete", "get", "openDB", "put"].includes(operation)
  ) {
    return {
      apiKind: "indexed_db",
      resolvedApi: `idb::${operation}`,
    };
  }
  return null;
}

function localStorageApiForSymbol(symbol) {
  const declarations = symbol?.declarations ?? [];
  const paths = persistenceDeclarationPaths(symbol);
  const canonicalDeclaration = paths.some(
    (candidate) =>
      candidate.endsWith("/typescript/lib/lib.dom.d.ts") ||
      candidate.endsWith("/@types/node/web-globals/storage.d.ts"),
  );
  const localStorageDeclaration = declarations.some(
    (declaration) => propertyNameText(declaration.name) === "localStorage",
  );
  return canonicalDeclaration && localStorageDeclaration
    ? {
        apiKind: "web_storage",
        resolvedApi: "typescript/lib/lib.dom.d.ts::Window.localStorage",
      }
    : null;
}

function isAuthorityLocalStateFactorySymbol(symbol, operation) {
  if (
    ![
      "createAuthorityLocalStateEnvelopeFamily",
      "createAuthorityLocalStateFamily",
    ].includes(operation)
  ) {
    return false;
  }
  return persistenceDeclarationPaths(symbol).some(
    (candidate) =>
      candidate ===
      "apps/runtime-dashboard/src/app/offline/authorityLocalState.ts",
  );
}

function persistenceAccessName(expression) {
  if (ts.isIdentifier(expression)) return expression;
  if (ts.isPropertyAccessExpression(expression)) return expression.name;
  if (
    ts.isElementAccessExpression(expression) &&
    expression.argumentExpression &&
    ts.isStringLiteral(expression.argumentExpression)
  ) {
    return expression.argumentExpression;
  }
  return null;
}

function persistenceBindingSymbol(checker, binding, operation) {
  if (!ts.isBindingElement(binding)) return null;
  const pattern = binding.parent;
  if (!ts.isObjectBindingPattern(pattern)) return null;
  const declaration = pattern.parent;
  if (!ts.isVariableDeclaration(declaration) || !declaration.initializer) {
    return null;
  }
  const sourceType = checker.getTypeAtLocation(declaration.initializer);
  return checker.getPropertyOfType(sourceType, operation) ?? null;
}

function persistenceCalleeTarget(checker, expression, seen = new Set()) {
  const current = unwrapExpression(expression);
  if (seen.has(current)) return null;
  seen.add(current);

  if (ts.isCallExpression(current)) {
    const calledName = persistenceAccessName(current.expression)?.text ?? null;
    if (calledName === "bind") {
      const boundTarget =
        ts.isPropertyAccessExpression(current.expression) ||
        ts.isElementAccessExpression(current.expression)
          ? current.expression.expression
          : null;
      return boundTarget
        ? persistenceCalleeTarget(checker, boundTarget, seen)
        : null;
    }
    return null;
  }

  if (
    ts.isPropertyAccessExpression(current) ||
    ts.isElementAccessExpression(current)
  ) {
    const nameNode = persistenceAccessName(current);
    const operation = nameNode?.text ?? null;
    if (!operation) return null;
    if (["call", "apply"].includes(operation)) {
      return persistenceCalleeTarget(checker, current.expression, seen);
    }
    if (operation === "bind") return null;
    return {
      operation,
      symbol: resolvedSymbol(checker, nameNode),
    };
  }

  if (!ts.isIdentifier(current)) return null;
  const directSymbol = checker.getSymbolAtLocation(current);
  for (const declaration of directSymbol?.declarations ?? []) {
    if (ts.isVariableDeclaration(declaration) && declaration.initializer) {
      const target = persistenceCalleeTarget(
        checker,
        declaration.initializer,
        seen,
      );
      if (target) return target;
    }
    if (ts.isBindingElement(declaration)) {
      const operation =
        propertyNameText(declaration.propertyName) ??
        propertyNameText(declaration.name);
      const symbol = operation
        ? persistenceBindingSymbol(checker, declaration, operation)
        : null;
      if (operation && symbol) {
        return { operation, symbol };
      }
    }
  }
  return {
    operation: current.text,
    symbol: resolvedSymbol(checker, current),
  };
}

function isNestedPersistenceReceiver(node) {
  const parent = node.parent;
  if (
    (ts.isPropertyAccessExpression(parent) ||
      ts.isElementAccessExpression(parent)) &&
    parent.expression === node &&
    ts.isCallExpression(parent.parent) &&
    parent.parent.expression === parent
  ) {
    return true;
  }
  return false;
}

function collectPersistenceConstructionFacts(program, checker) {
  const productionSources = program
    .getSourceFiles()
    .filter((sourceFile) =>
      isDashboardPersistenceProductionSource(sourceFile.fileName),
    );
  const candidates = [];
  const authorityFactoryCandidates = [];
  for (const sourceFile of productionSources) {
    const pathOfSource = relativePath(sourceFile.fileName);
    const sourceSha256 = textSha256(sourceFile.text);
    const visit = (node) => {
      if (ts.isCallExpression(node)) {
        const target = persistenceCalleeTarget(checker, node.expression);
        const operation = target?.operation ?? null;
        const symbol = target?.symbol ?? null;
        const api = operation
          ? persistenceApiForSymbol(symbol, operation)
          : null;
        if (api) {
          candidates.push({
            node,
            operation,
            pathOfSource,
            sourceFile,
            sourceSha256,
            ...api,
          });
        }
        if (
          operation &&
          isAuthorityLocalStateFactorySymbol(symbol, operation)
        ) {
          authorityFactoryCandidates.push({
            node,
            operation,
            pathOfSource,
            sourceFile,
            sourceSha256,
          });
        }
      }

      const isLocalStorageAccess =
        (ts.isPropertyAccessExpression(node) ||
          ts.isElementAccessExpression(node)) &&
        persistenceAccessName(node)?.text === "localStorage";
      const isGlobalLocalStorageIdentifier =
        ts.isIdentifier(node) &&
        node.text === "localStorage" &&
        !(
          (ts.isPropertyAccessExpression(node.parent) ||
            ts.isElementAccessExpression(node.parent)) &&
          persistenceAccessName(node.parent) === node
        );
      if (
        (isLocalStorageAccess || isGlobalLocalStorageIdentifier) &&
        !isNestedPersistenceReceiver(node)
      ) {
        const nameNode = isLocalStorageAccess
          ? persistenceAccessName(node)
          : node;
        const api = localStorageApiForSymbol(resolvedSymbol(checker, nameNode));
        if (api) {
          candidates.push({
            node,
            operation: "acquire",
            pathOfSource,
            sourceFile,
            sourceSha256,
            ...api,
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  candidates.sort((left, right) =>
    `${left.pathOfSource}:${String(left.node.getStart(left.sourceFile)).padStart(12, "0")}`.localeCompare(
      `${right.pathOfSource}:${String(right.node.getStart(right.sourceFile)).padStart(12, "0")}`,
    ),
  );
  authorityFactoryCandidates.sort((left, right) =>
    `${left.pathOfSource}:${String(left.node.getStart(left.sourceFile)).padStart(12, "0")}`.localeCompare(
      `${right.pathOfSource}:${String(right.node.getStart(right.sourceFile)).padStart(12, "0")}`,
    ),
  );
  const factoryOrdinals = new Map();
  const authorityFactoryCalls = authorityFactoryCandidates.map((candidate) => {
    const declarationChain = persistenceDeclarationChain(candidate.node);
    const ordinalKey = [
      candidate.pathOfSource,
      declarationChain,
      candidate.operation,
    ].join("|");
    const ordinal = (factoryOrdinals.get(ordinalKey) ?? 0) + 1;
    factoryOrdinals.set(ordinalKey, ordinal);
    const stableKey = `${ordinalKey}|${ordinal}`;
    return {
      candidate,
      declarationChain,
      factory: candidate.operation,
      factorySiteId: `authority-factory-${createHash("sha256").update(stableKey).digest("hex")}`,
      path: candidate.pathOfSource,
      siteSha256: textSha256(candidate.node.getText(candidate.sourceFile)),
      sourceSha256: candidate.sourceSha256,
    };
  });

  const ordinals = new Map();
  const sites = candidates.map((candidate) => {
    const declarationChain = persistenceDeclarationChain(candidate.node);
    const ordinalKey = [
      candidate.pathOfSource,
      declarationChain,
      candidate.resolvedApi,
      candidate.operation,
    ].join("|");
    const ordinal = (ordinals.get(ordinalKey) ?? 0) + 1;
    ordinals.set(ordinalKey, ordinal);
    const stableKey = `${ordinalKey}|${ordinal}`;
    const location = candidate.sourceFile.getLineAndCharacterOfPosition(
      candidate.node.getStart(candidate.sourceFile),
    );
    const site = {
      apiKind: candidate.apiKind,
      column: location.character + 1,
      declarationChain,
      line: location.line + 1,
      operation: candidate.operation,
      path: candidate.pathOfSource,
      resolvedApi: candidate.resolvedApi,
      siteId: `storage-site-${createHash("sha256").update(stableKey).digest("hex")}`,
      siteSha256: textSha256(candidate.node.getText(candidate.sourceFile)),
      sourceSha256: candidate.sourceSha256,
    };
    return site;
  });
  const apiCounts = { indexed_db: 0, web_storage: 0, zustand: 0 };
  for (const site of sites) apiCounts[site.apiKind] += 1;
  return {
    apiCounts,
    authorityFactoryCalls: authorityFactoryCalls.map(
      ({ candidate: _candidate, ...receipt }) => receipt,
    ),
    productionSourceCount: productionSources.length,
    residual:
      "direct declaration-resolved calls, acquisitions, and local destructured/bound aliases only; indirect storage value-flow remains not_established",
    sites,
  };
}

const AUTHZ_PROVIDER_PATH =
  "apps/runtime-dashboard/src/app/authz/AuthzProvider.tsx";
const AUTHZ_DECISION_HOOKS = new Set(["useAuthzDecision", "useMaybeAuthz"]);
const AUTHZ_DECISION_PREDICATES = new Set(["can", "isWorkspaceAllowed"]);
const AUTHZ_DECISION_RESIDUAL =
  "canonical inline calls and one-step local decision aliases, predicate aliases, or object destructures only; arbitrary assignment, return, closure, callback, parameter, and interprocedural authorization value-flow remains not_established";

function canonicalAuthzDecisionHook(checker, expression) {
  const symbol = resolvedSymbol(checker, expression);
  for (const declaration of symbol?.declarations ?? []) {
    if (
      relativePath(declaration.getSourceFile().fileName) !== AUTHZ_PROVIDER_PATH
    ) {
      continue;
    }
    const name = propertyNameText(declaration.name);
    if (name && AUTHZ_DECISION_HOOKS.has(name)) return name;
  }
  return null;
}

function nodeReferencesAuthzDecision(
  checker,
  node,
  decisionSymbols,
  predicateSymbols,
) {
  let found = false;
  const visit = (current) => {
    if (found) return;
    if (
      ts.isIdentifier(current) &&
      (decisionSymbols.has(checker.getSymbolAtLocation(current)) ||
        predicateSymbols.has(checker.getSymbolAtLocation(current)))
    ) {
      found = true;
      return;
    }
    if (
      ts.isCallExpression(current) &&
      canonicalAuthzDecisionHook(checker, current.expression)
    ) {
      found = true;
      return;
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return found;
}

function directAuthzDecisionSource(checker, expression, decisionSymbols) {
  const current = unwrapExpression(expression);
  if (
    (ts.isPropertyAccessExpression(current) &&
      current.name.text === "decision") ||
    (ts.isElementAccessExpression(current) &&
      ts.isStringLiteral(current.argumentExpression) &&
      current.argumentExpression.text === "decision")
  ) {
    return directAuthzDecisionSource(
      checker,
      current.expression,
      decisionSymbols,
    );
  }
  if (
    ts.isIdentifier(current) &&
    decisionSymbols.has(checker.getSymbolAtLocation(current))
  ) {
    return true;
  }
  if (
    ts.isCallExpression(current) &&
    canonicalAuthzDecisionHook(checker, current.expression)
  ) {
    return true;
  }
  return (
    ts.isBinaryExpression(current) &&
    current.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken &&
    ts.isObjectLiteralExpression(unwrapExpression(current.right)) &&
    directAuthzDecisionSource(checker, current.left, decisionSymbols)
  );
}

function authzDecisionPredicateCall(
  checker,
  call,
  decisionSymbols,
  predicateSymbols,
) {
  const callee = unwrapExpression(call.expression);
  if (
    ts.isIdentifier(callee) &&
    predicateSymbols.has(checker.getSymbolAtLocation(callee))
  ) {
    return true;
  }
  if (
    !ts.isPropertyAccessExpression(callee) &&
    !ts.isElementAccessExpression(callee)
  ) {
    return false;
  }
  const predicate = persistenceAccessName(callee)?.text ?? null;
  return (
    AUTHZ_DECISION_PREDICATES.has(predicate) &&
    directAuthzDecisionSource(checker, callee.expression, decisionSymbols)
  );
}

function expressionHasAuthzDecisionPredicate(
  checker,
  node,
  decisionSymbols,
  predicateSymbols,
) {
  let found = false;
  const visit = (current) => {
    if (found) return;
    if (
      ts.isCallExpression(current) &&
      authzDecisionPredicateCall(
        checker,
        current,
        decisionSymbols,
        predicateSymbols,
      )
    ) {
      found = true;
      return;
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return found;
}

function collectAuthzDecisionFacts(program, checker) {
  const sourceFiles = program
    .getSourceFiles()
    .filter((sourceFile) =>
      isDashboardPersistenceProductionSource(sourceFile.fileName),
    );
  const hookCalls = [];
  const defaultAllowSites = [];

  for (const sourceFile of sourceFiles) {
    const directDecisionSymbols = new Set();
    const aliasedDecisionSymbols = new Set();
    const predicateSymbols = new Set();
    const path = relativePath(sourceFile.fileName);
    const collectHooks = (node) => {
      if (ts.isCallExpression(node)) {
        const hook = canonicalAuthzDecisionHook(checker, node.expression);
        if (hook) {
          hookCalls.push({
            hook,
            line: lineOf(sourceFile, node),
            path,
          });
        }
      }
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer
      ) {
        const initializer = unwrapExpression(node.initializer);
        if (ts.isCallExpression(initializer)) {
          const hook = canonicalAuthzDecisionHook(
            checker,
            initializer.expression,
          );
          if (hook) {
            const symbol = checker.getSymbolAtLocation(node.name);
            if (symbol) directDecisionSymbols.add(symbol);
          }
        }
      }
      ts.forEachChild(node, collectHooks);
    };
    collectHooks(sourceFile);

    const collectAliases = (node) => {
      if (!ts.isVariableDeclaration(node) || !node.initializer) {
        ts.forEachChild(node, collectAliases);
        return;
      }
      const initializer = unwrapExpression(node.initializer);
      if (ts.isIdentifier(node.name)) {
        const symbol = checker.getSymbolAtLocation(node.name);
        if (
          symbol &&
          ts.isIdentifier(initializer) &&
          directDecisionSymbols.has(checker.getSymbolAtLocation(initializer))
        ) {
          aliasedDecisionSymbols.add(symbol);
        }
        if (
          symbol &&
          (ts.isPropertyAccessExpression(initializer) ||
            ts.isElementAccessExpression(initializer)) &&
          AUTHZ_DECISION_PREDICATES.has(
            persistenceAccessName(initializer)?.text ?? null,
          ) &&
          directAuthzDecisionSource(
            checker,
            initializer.expression,
            directDecisionSymbols,
          )
        ) {
          predicateSymbols.add(symbol);
        }
      } else if (
        ts.isObjectBindingPattern(node.name) &&
        directAuthzDecisionSource(checker, initializer, directDecisionSymbols)
      ) {
        for (const element of node.name.elements) {
          const sourceName = propertyNameText(
            element.propertyName ?? element.name,
          );
          if (!AUTHZ_DECISION_PREDICATES.has(sourceName)) continue;
          for (const identifier of bindingNames(element.name)) {
            const symbol = checker.getSymbolAtLocation(identifier);
            if (symbol) predicateSymbols.add(symbol);
          }
        }
      }
      ts.forEachChild(node, collectAliases);
    };
    collectAliases(sourceFile);
    const decisionSymbols = new Set([
      ...directDecisionSymbols,
      ...aliasedDecisionSymbols,
    ]);

    const collectDefaults = (node) => {
      let kind = null;
      if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken &&
        node.right.kind === ts.SyntaxKind.TrueKeyword &&
        expressionHasAuthzDecisionPredicate(
          checker,
          node.left,
          decisionSymbols,
          predicateSymbols,
        )
      ) {
        kind = "nullish_true";
      } else if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.BarBarToken &&
        node.right.kind === ts.SyntaxKind.TrueKeyword &&
        expressionHasAuthzDecisionPredicate(
          checker,
          node.left,
          decisionSymbols,
          predicateSymbols,
        )
      ) {
        kind = "disjunction_true";
      } else if (
        ts.isConditionalExpression(node) &&
        ((node.whenFalse.kind === ts.SyntaxKind.TrueKeyword &&
          expressionHasAuthzDecisionPredicate(
            checker,
            node.whenTrue,
            decisionSymbols,
            predicateSymbols,
          )) ||
          (node.whenTrue.kind === ts.SyntaxKind.TrueKeyword &&
            expressionHasAuthzDecisionPredicate(
              checker,
              node.whenFalse,
              decisionSymbols,
              predicateSymbols,
            ))) &&
        nodeReferencesAuthzDecision(
          checker,
          node.condition,
          decisionSymbols,
          predicateSymbols,
        ) &&
        !expressionHasAuthzDecisionPredicate(
          checker,
          node.condition,
          decisionSymbols,
          predicateSymbols,
        )
      ) {
        kind = "conditional_true";
      }
      if (kind) {
        defaultAllowSites.push({
          kind,
          line: lineOf(sourceFile, node),
          path,
          siteFingerprint: textSha256(node.getText(sourceFile)),
        });
      }
      ts.forEachChild(node, collectDefaults);
    };
    collectDefaults(sourceFile);
  }

  const key = (item) =>
    `${item.path}:${String(item.line).padStart(8, "0")}:${item.hook ?? item.kind}`;
  return {
    defaultAllowSites: defaultAllowSites.sort((left, right) =>
      key(left).localeCompare(key(right)),
    ),
    hookCalls: hookCalls.sort((left, right) =>
      key(left).localeCompare(key(right)),
    ),
    residual: AUTHZ_DECISION_RESIDUAL,
  };
}

function enumMembers(node) {
  const members = [];
  for (const member of node.members) {
    if (!member.initializer || !ts.isStringLiteral(member.initializer))
      return [];
    members.push(member.initializer.text);
  }
  return [...new Set(members)].sort();
}

function containingDeclarationName(node) {
  for (let current = node.parent; current; current = current.parent) {
    if (
      ts.isTypeAliasDeclaration(current) ||
      ts.isInterfaceDeclaration(current) ||
      ts.isClassDeclaration(current) ||
      ts.isFunctionDeclaration(current) ||
      ts.isMethodDeclaration(current) ||
      ts.isGetAccessorDeclaration(current) ||
      ts.isVariableDeclaration(current)
    ) {
      return propertyNameText(current.name) ?? null;
    }
  }
  return null;
}

function enclosingTypeDeclaration(node) {
  for (let current = node.parent; current; current = current.parent) {
    if (
      ts.isTypeAliasDeclaration(current) ||
      ts.isInterfaceDeclaration(current)
    ) {
      return current;
    }
  }
  return null;
}

function associateUnionOwner(fact, declaration) {
  if (
    !declaration ||
    !ts.isTypeAliasDeclaration(declaration) ||
    !ts.isUnionTypeNode(declaration.type)
  ) {
    return fact;
  }
  Object.defineProperty(fact, "__unionOwner", {
    value: declaration,
    enumerable: false,
  });
  return fact;
}

function aggregateUnionOwnerFacts(facts, checker) {
  const direct = [];
  const grouped = new Map();
  for (const fact of facts) {
    const declaration = fact.__unionOwner;
    if (!declaration || !fact.fieldName) {
      direct.push(fact);
      continue;
    }
    const key = `${fact.path}:${fact.ownerName}:${fact.fieldName}`;
    const rows = grouped.get(key) ?? [];
    rows.push(fact);
    grouped.set(key, rows);
  }

  for (const rows of grouped.values()) {
    if (rows.length < 2) {
      direct.push(rows[0]);
      continue;
    }
    const first = rows[0];
    const declaration = first.__unionOwner;
    const sourceFile = declaration.getSourceFile();
    const members = [...new Set(rows.flatMap((row) => row.members ?? []))].sort();
    const unresolved = [
      ...new Set(rows.flatMap((row) => row.unresolved ?? [])),
    ].sort();
    const ownerType = checker.getTypeAtLocation(declaration.name);
    const property = checker.getPropertyOfType(ownerType, first.fieldName);
    const typeExpression = property
      ? checker.typeToString(
          checker.getTypeOfSymbolAtLocation(property, declaration.name),
          declaration,
          ts.TypeFormatFlags.NoTruncation,
        )
      : [...new Set(rows.map((row) => row.typeExpression))].join(" | ");
    const aggregate = {
      ...first,
      startLine: Math.min(...rows.map((row) => row.startLine)),
      endLine: Math.max(...rows.map((row) => row.endLine)),
      members,
      ...(unresolved.length > 0 ? { unresolved } : {}),
      typeExpression,
      ...(Object.hasOwn(first, "symbol")
        ? {
            symbol: symbolIdentity(checker, declaration.name),
            symbolNode: declaration.name,
          }
        : {}),
    };
    associateUnionOwner(aggregate, declaration);
    direct.push(aggregate);
  }

  return direct.sort((left, right) =>
    `${left.path}:${String(left.startLine).padStart(8, "0")}:${left.kind}:${left.ownerName}:${left.fieldName ?? ""}`.localeCompare(
      `${right.path}:${String(right.startLine).padStart(8, "0")}:${right.kind}:${right.ownerName}:${right.fieldName ?? ""}`,
    ),
  );
}

function inlineOwner(node) {
  const parent = node.parent;
  if (!parent) return null;
  if (
    (ts.isPropertySignature(parent) ||
      ts.isPropertyDeclaration(parent) ||
      ts.isParameter(parent)) &&
    parent.type === node
  ) {
    return {
      fieldName: propertyNameText(parent.name),
      declaration: parent,
      ownerName: containingDeclarationName(parent),
      typeDeclaration: enclosingTypeDeclaration(parent),
    };
  }
  return null;
}

function isInlineStatusField(name) {
  return (
    typeof name === "string" &&
    (name === "status" || name.endsWith("_status") || name.endsWith("Status"))
  );
}

function statusAliasReferenceSymbol(typeNode, checker) {
  let current = typeNode;
  while (ts.isParenthesizedTypeNode(current)) current = current.type;
  return ts.isTypeReferenceNode(current)
    ? symbolIdentity(checker, current.typeName)
    : null;
}

function statusFieldUsesOnlyNamedAliases(typeNode, checker, aliasSymbols) {
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return statusFieldUsesOnlyNamedAliases(typeNode.type, checker, aliasSymbols);
  }
  if (ts.isUnionTypeNode(typeNode)) {
    let sawAlias = false;
    for (const arm of typeNode.types) {
      if (
        (ts.isLiteralTypeNode(arm) && arm.literal.kind === ts.SyntaxKind.NullKeyword) ||
        arm.kind === ts.SyntaxKind.UndefinedKeyword
      ) {
        continue;
      }
      const symbol = statusAliasReferenceSymbol(arm, checker);
      if (!symbol || !aliasSymbols.has(symbol)) return false;
      sawAlias = true;
    }
    return sawAlias;
  }
  const symbol = statusAliasReferenceSymbol(typeNode, checker);
  return Boolean(symbol && aliasSymbols.has(symbol));
}

function collectReferencedStatusAliases(sourceFiles, checker) {
  const localSources = new Set(sourceFiles);
  const aliases = new Set();
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      const owner = inlineOwner(node);
      if (owner && isInlineStatusField(owner.fieldName)) {
        const symbol = statusAliasReferenceSymbol(node, checker);
        if (
          symbol &&
          (symbol.declarations ?? []).some(
            (declaration) =>
              ts.isTypeAliasDeclaration(declaration) &&
              localSources.has(declaration.getSourceFile()),
          )
        ) {
          aliases.add(symbol);
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return aliases;
}

function semanticName(name) {
  return /(?:status|state|verdict|grade|disposition|freshness|readiness|authority|closure|verification|dispute|evidence|terminal|admissib|publishab|support|confidence|severity|risk|trust|tone|intent|profile|level|badgekind)/iu.test(
    name,
  );
}

function isTransparentExpressionWrapper(node) {
  return (
    ts.isParenthesizedExpression(node) ||
    ts.isAsExpression(node) ||
    ts.isTypeAssertionExpression(node) ||
    ts.isNonNullExpression(node) ||
    ts.isSatisfiesExpression(node) ||
    ts.isPartiallyEmittedExpression(node)
  );
}

function unwrapExpression(node) {
  let current = node;
  while (isTransparentExpressionWrapper(current)) {
    current = current.expression;
  }
  return current;
}

function resolvedSymbol(checker, node) {
  let symbol = checker.getSymbolAtLocation(node);
  while (symbol && (symbol.flags & ts.SymbolFlags.Alias) !== 0) {
    const resolved = checker.getAliasedSymbol(symbol);
    if (!resolved || resolved === symbol) break;
    symbol = resolved;
  }
  return symbol;
}

function declarationIsNamedAtPath(node, name, expectedPath) {
  return (
    Boolean(node) &&
    relativePath(node.getSourceFile().fileName) === expectedPath &&
    ((node.name && propertyNameText(node.name) === name) ||
      (ts.isPropertySignature(node) && propertyNameText(node.name) === name))
  );
}

function symbolHasDeclaration(checker, symbol, predicate) {
  if (!symbol) return false;
  const candidates = [symbol];
  if ((symbol.flags & ts.SymbolFlags.Alias) !== 0) {
    candidates.push(checker.getAliasedSymbol(symbol));
  }
  return candidates.some((candidate) =>
    (candidate?.declarations ?? []).some(predicate),
  );
}

function typeHasDeclaration(checker, type, predicate) {
  if (!type) return false;
  const symbols = [type.getSymbol(), type.aliasSymbol];
  return symbols.some((symbol) =>
    symbolHasDeclaration(checker, symbol, predicate),
  );
}

function typeHasCanonicalCapabilityFeature(checker, type) {
  return typeHasDeclaration(checker, type, (declaration) => {
    let current = declaration;
    while (current) {
      if (
        declarationIsNamedAtPath(
          current,
          "CapabilityFeatureInfo",
          CAPABILITY_TYPES_PATH,
        )
      ) {
        return true;
      }
      current = current.parent;
    }
    return false;
  });
}

function typeHasCanonicalCapabilityManifest(checker, type) {
  const features = checker.getPropertyOfType(type, "features");
  return symbolHasDeclaration(
    checker,
    features,
    (declaration) =>
      declarationIsNamedAtPath(
        declaration,
        "features",
        CAPABILITY_TYPES_PATH,
      ) &&
      declaration.parent &&
      ts.isTypeLiteralNode(declaration.parent) &&
      declaration.parent.parent &&
      declarationIsNamedAtPath(
        declaration.parent.parent,
        "CapabilityManifestResponse",
        CAPABILITY_TYPES_PATH,
      ),
  );
}

function objectProperty(node, name) {
  if (!ts.isObjectLiteralExpression(node)) return null;
  return (
    node.properties.find(
      (property) =>
        ts.isPropertyAssignment(property) &&
        propertyNameText(property.name) === name,
    ) ?? null
  );
}

function enclosingFunction(node) {
  let current = node.parent;
  while (current && !ts.isFunctionLike(current)) current = current.parent;
  return current ?? null;
}

function directCanonicalCapabilityManifestArgument(checker, typeNode) {
  if (!ts.isTypeReferenceNode(typeNode)) return false;
  const symbol = resolvedSymbol(checker, typeNode.typeName);
  return symbolHasDeclaration(
    checker,
    symbol,
    (declaration) =>
      ts.isTypeAliasDeclaration(declaration) &&
      declarationIsNamedAtPath(
        declaration,
        "CapabilityManifestResponse",
        CAPABILITY_DISCOVERY_OWNER_PATH,
      ) &&
      ts.isIndexedAccessTypeNode(declaration.type) &&
      typeHasCanonicalCapabilityManifest(
        checker,
        checker.getTypeFromTypeNode(declaration.type),
      ),
  );
}

function isReactQueryUseQueryResultDeclaration(declaration) {
  const normalized = declaration
    .getSourceFile()
    .fileName.split(path.sep)
    .join("/");
  return (
    (ts.isTypeAliasDeclaration(declaration) ||
      ts.isInterfaceDeclaration(declaration)) &&
    propertyNameText(declaration.name) === "UseQueryResult" &&
    /(?:^|\/)node_modules\/(?:\.pnpm\/[^/]+\/node_modules\/)?@tanstack\/react-query\//u.test(
      normalized,
    )
  );
}

function directCapabilityQueryParameter(checker, functionNode) {
  if (
    !functionNode ||
    !functionNode.name ||
    propertyNameText(functionNode.name) !== "discoverCapabilities"
  ) {
    return null;
  }
  for (const parameter of functionNode.parameters) {
    if (!ts.isIdentifier(parameter.name) || !parameter.type) continue;
    if (!ts.isTypeReferenceNode(parameter.type)) continue;
    const queryResult = resolvedSymbol(checker, parameter.type.typeName);
    const manifestArgument = parameter.type.typeArguments?.[0];
    if (
      symbolHasDeclaration(
        checker,
        queryResult,
        isReactQueryUseQueryResultDeclaration,
      ) &&
      manifestArgument &&
      directCanonicalCapabilityManifestArgument(checker, manifestArgument)
    ) {
      return parameter;
    }
  }
  return null;
}

function directCapabilityQueryData(checker, expression, functionNode) {
  if (
    !ts.isPropertyAccessExpression(expression) ||
    expression.name.text !== "data"
  ) {
    return false;
  }
  if (!ts.isIdentifier(expression.expression)) return false;
  const parameter = directCapabilityQueryParameter(checker, functionNode);
  return (
    parameter !== null &&
    resolvedSymbol(checker, expression.expression) ===
      resolvedSymbol(checker, parameter.name)
  );
}

function conditionTouchesCapabilityLoading(node, checker, parameter) {
  let touches = false;
  const parameterSymbol = resolvedSymbol(checker, parameter.name);
  const visit = (current) => {
    if (current !== node && ts.isFunctionLike(current)) return;
    if (
      ts.isPropertyAccessExpression(current) &&
      ts.isIdentifier(current.expression) &&
      resolvedSymbol(checker, current.expression) === parameterSymbol &&
      ["data", "isError", "isLoading", "isPaused", "isPending"].includes(
        current.name.text,
      )
    ) {
      touches = true;
      return;
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return touches;
}

function availableCapabilityCallIsLoadingGuarded(checker, call, functionNode) {
  const parameter = directCapabilityQueryParameter(checker, functionNode);
  if (!parameter) return false;
  let current = call;
  while (current.parent && current.parent !== functionNode) {
    const parent = current.parent;
    if (
      ts.isIfStatement(parent) &&
      parent.thenStatement === current &&
      conditionTouchesCapabilityLoading(parent.expression, checker, parameter)
    ) {
      return true;
    }
    if (
      ts.isConditionalExpression(parent) &&
      parent.whenTrue === current &&
      conditionTouchesCapabilityLoading(parent.condition, checker, parameter)
    ) {
      return true;
    }
    current = parent;
  }
  return false;
}

function stringLiteralValue(node) {
  const current = unwrapExpression(node);
  return ts.isStringLiteral(current) ||
    ts.isNoSubstitutionTemplateLiteral(current)
    ? current.text
    : null;
}

function collectCapabilityDiscoveryFacts(sourceFiles, checker, pathOf) {
  const issuerCalls = [];
  const featureLiterals = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isCallExpression(node)) {
        const issuer = resolvedSymbol(checker, node.expression);
        const isIssuer = symbolHasDeclaration(checker, issuer, (declaration) =>
          declarationIsNamedAtPath(
            declaration,
            "issueCapabilityDiscovery",
            CAPABILITY_DISCOVERY_OWNER_PATH,
          ),
        );
        if (isIssuer) {
          const argument =
            node.arguments.length === 1
              ? unwrapExpression(node.arguments[0])
              : null;
          const state = argument ? objectProperty(argument, "state") : null;
          const reason = argument ? objectProperty(argument, "reason") : null;
          const manifest = argument
            ? objectProperty(argument, "manifest")
            : null;
          const functionNode = enclosingFunction(node);
          issuerCalls.push({
            path: pathOf(sourceFile),
            line: lineOf(sourceFile, node),
            argumentKind:
              argument && ts.isObjectLiteralExpression(argument)
                ? "object_literal"
                : "other",
            state:
              state && ts.isPropertyAssignment(state)
                ? stringLiteralValue(state.initializer)
                : null,
            reason:
              reason && ts.isPropertyAssignment(reason)
                ? stringLiteralValue(reason.initializer)
                : null,
            manifest:
              manifest && ts.isPropertyAssignment(manifest)
                ? {
                    kind: ts.isObjectLiteralExpression(
                      unwrapExpression(manifest.initializer),
                    )
                      ? "object_literal"
                      : "expression",
                    canonical: typeHasCanonicalCapabilityManifest(
                      checker,
                      checker.getTypeAtLocation(manifest.initializer),
                    ),
                    directQueryData: directCapabilityQueryData(
                      checker,
                      manifest.initializer,
                      functionNode,
                    ),
                    loadingGuarded: availableCapabilityCallIsLoadingGuarded(
                      checker,
                      node,
                      functionNode,
                    ),
                  }
                : null,
          });
        }
      }
      if (ts.isObjectLiteralExpression(node)) {
        const contextual = checker.getContextualType(node);
        if (typeHasCanonicalCapabilityFeature(checker, contextual)) {
          featureLiterals.push({
            path: pathOf(sourceFile),
            line: lineOf(sourceFile, node),
            properties: node.properties
              .filter(ts.isPropertyAssignment)
              .map((property) => propertyNameText(property.name))
              .filter((name) => name !== null)
              .sort(),
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  const sortRows = (left, right) =>
    `${left.path}:${String(left.line).padStart(8, "0")}`.localeCompare(
      `${right.path}:${String(right.line).padStart(8, "0")}`,
    );
  return {
    issuerCalls: issuerCalls.sort(sortRows),
    featureLiterals: featureLiterals.sort(sortRows),
  };
}

function sourceSha256(sourceFile, node) {
  return textSha256(node.getText(sourceFile));
}

function tanstackQueryCallee(checker, expression) {
  const symbol = resolvedSymbol(checker, expression);
  if (!symbol || !TANSTACK_QUERY_CALLEES.has(symbol.getName())) return null;
  const declaredByTanstack = (symbol.declarations ?? []).some((declaration) =>
    /(?:^|\/)node_modules\/(?:\.pnpm\/[^/]+\/node_modules\/)?@tanstack\/react-query\//u.test(
      declaration.getSourceFile().fileName.split(path.sep).join("/"),
    ),
  );
  return declaredByTanstack ? symbol.getName() : null;
}

function queryKeyOwners(sourceFiles, checker) {
  const owners = new Map();
  for (const sourceFile of sourceFiles) {
    if (relativePath(sourceFile.fileName) !== QUERY_KEYS_OWNER_PATH) continue;
    const visit = (node) => {
      if (
        (ts.isMethodDeclaration(node) || ts.isPropertyAssignment(node)) &&
        node.parent &&
        ts.isObjectLiteralExpression(node.parent) &&
        node.parent.parent &&
        ts.isVariableDeclaration(node.parent.parent) &&
        node.parent.parent.name.getText(sourceFile) === "queryKeys"
      ) {
        const name = propertyNameText(node.name);
        const symbol = resolvedSymbol(checker, node.name);
        if (name && symbol) {
          owners.set(symbol, {
            name,
            path: QUERY_KEYS_OWNER_PATH,
            line: lineOf(sourceFile, node),
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return owners;
}

function directQueryKeyOwner(checker, initializer, owners) {
  const current = unwrapExpression(initializer);
  if (!ts.isCallExpression(current)) return null;
  const symbol = resolvedSymbol(checker, current.expression);
  if (symbol && owners.has(symbol)) return owners.get(symbol);
  if (!ts.isPropertyAccessExpression(current.expression)) return null;
  const ownerSymbol = resolvedSymbol(checker, current.expression.expression);
  const isCanonicalOwner = symbolHasDeclaration(
    checker,
    ownerSymbol,
    (declaration) =>
      ts.isVariableDeclaration(declaration) &&
      propertyNameText(declaration.name) === "queryKeys" &&
      relativePath(declaration.getSourceFile().fileName) ===
        QUERY_KEYS_OWNER_PATH,
  );
  if (!isCanonicalOwner) return null;
  return (
    [...owners.values()].find(
      (owner) => owner.name === current.expression.name.text,
    ) ?? null
  );
}

function queryKeyOwnerAnalysis(checker, expression, owners) {
  const current = unwrapExpression(expression);
  const direct = directQueryKeyOwner(checker, current, owners);
  if (direct) {
    return { owners: new Map([[direct.name, direct]]), complete: true };
  }
  if (ts.isConditionalExpression(current)) {
    const whenTrue = queryKeyOwnerAnalysis(checker, current.whenTrue, owners);
    const whenFalse = queryKeyOwnerAnalysis(checker, current.whenFalse, owners);
    return {
      owners: new Map([...whenTrue.owners, ...whenFalse.owners]),
      complete: whenTrue.complete && whenFalse.complete,
    };
  }
  if (ts.isArrayLiteralExpression(current)) {
    const found = new Map();
    let complete = true;
    for (const element of current.elements) {
      if (ts.isSpreadElement(element)) {
        const spread = queryKeyOwnerAnalysis(checker, element.expression, owners);
        for (const [name, owner] of spread.owners) found.set(name, owner);
        complete = complete && spread.complete;
        continue;
      }
      const nestedOwner = directQueryKeyOwner(checker, element, owners);
      if (nestedOwner) {
        found.set(nestedOwner.name, nestedOwner);
        continue;
      }
      const nestedArray = unwrapExpression(element);
      if (ts.isArrayLiteralExpression(nestedArray)) {
        const nested = queryKeyOwnerAnalysis(checker, nestedArray, owners);
        for (const [name, owner] of nested.owners) found.set(name, owner);
        complete = complete && nested.complete;
        continue;
      }
      if (
        ts.isStringLiteralLike(nestedArray) ||
        ts.isNumericLiteral(nestedArray) ||
        nestedArray.kind === ts.SyntaxKind.TrueKeyword ||
        nestedArray.kind === ts.SyntaxKind.FalseKeyword ||
        nestedArray.kind === ts.SyntaxKind.NullKeyword ||
        ts.isObjectLiteralExpression(nestedArray)
      ) {
        continue;
      }
      complete = false;
    }
    return { owners: found, complete };
  }
  return { owners: new Map(), complete: false };
}

function queryKeyOwnerAnalysisForObject(checker, object, owners) {
  const property = objectProperty(object, "queryKey");
  if (!property || !ts.isPropertyAssignment(property)) {
    return { owners: new Map(), complete: false, hasQueryKey: false };
  }
  return {
    ...queryKeyOwnerAnalysis(checker, property.initializer, owners),
    hasQueryKey: true,
  };
}

function queryKeyOwnerForObject(checker, object, owners) {
  const analysis = queryKeyOwnerAnalysisForObject(checker, object, owners);
  return analysis.owners.size === 1 ? [...analysis.owners.values()][0] : null;
}

function isDirectlyReturnedObjectLiteral(object) {
  let current = object;
  while (
    current.parent &&
    isTransparentExpressionWrapper(current.parent) &&
    current.parent.expression === current
  ) {
    current = current.parent;
  }
  return (
    ts.isReturnStatement(current.parent) && current.parent.expression === current
  );
}

function canonicalGovernedQueryFunctionDeclaration(checker, call, name) {
  if (!ts.isCallExpression(call)) return null;
  const symbol = resolvedSymbol(checker, call.expression);
  return (
    symbol?.declarations?.find(
      (declaration) =>
        ts.isFunctionDeclaration(declaration) &&
        declaration.name?.text === name &&
        relativePath(declaration.getSourceFile().fileName) ===
          GOVERNED_QUERY_POLICY_PATH,
    ) ?? null
  );
}

function declarationFact(declaration) {
  return declaration && declaration.name
    ? {
        name: declaration.name.text,
        path: relativePath(declaration.getSourceFile().fileName),
        line: lineOf(declaration.getSourceFile(), declaration),
      }
    : null;
}

function producerForwardingContext(producerCall) {
  let carrier = producerCall;
  let parent = carrier.parent;
  while (
    parent &&
    isTransparentExpressionWrapper(parent) &&
    parent.expression === carrier
  ) {
    carrier = parent;
    parent = carrier.parent;
  }
  if (
    parent &&
    ts.isSpreadAssignment(parent) &&
    unwrapExpression(parent.expression) === producerCall &&
    ts.isObjectLiteralExpression(parent.parent)
  ) {
    carrier = parent.parent;
    parent = carrier.parent;
  }
  return { carrier, parent };
}

function firstArgumentForwardsProducer(call, carrier) {
  if (!ts.isCallExpression(call) || call.arguments.length === 0) return false;
  const argument = unwrapExpression(call.arguments[0]);
  if (argument === carrier) return true;
  return (
    ts.isObjectLiteralExpression(argument) &&
    argument.properties.some(
      (property) =>
        ts.isSpreadAssignment(property) &&
        unwrapExpression(property.expression) === carrier,
    )
  );
}

function queryPolicyFact(checker, expression) {
  const current = unwrapExpression(expression);
  if (ts.isObjectLiteralExpression(current)) {
    const kind = objectProperty(current, "kind");
    const value = kind && ts.isPropertyAssignment(kind)
      ? unwrapExpression(kind.initializer)
      : null;
    return {
      kind: value && ts.isStringLiteralLike(value) ? value.text : null,
      declaration: null,
      sourceSha256: sourceSha256(current.getSourceFile(), current),
    };
  }
  if (!ts.isCallExpression(current)) {
    return { kind: null, declaration: null, sourceSha256: null };
  }
  const symbol = resolvedSymbol(checker, current.expression);
  const declaration = symbol?.declarations?.find(
    (candidate) =>
      ts.isFunctionDeclaration(candidate) &&
      Boolean(candidate.body) &&
      relativePath(candidate.getSourceFile().fileName).startsWith(
        DASHBOARD_SOURCE_PREFIX,
      ),
  );
  if (!declaration?.body) {
    return { kind: null, declaration: null, sourceSha256: null };
  }
  const kinds = new Set();
  const visit = (node) => {
    if (
      ts.isReturnStatement(node) &&
      enclosingFunction(node) === declaration &&
      node.expression
    ) {
      const returned = unwrapExpression(node.expression);
      if (ts.isObjectLiteralExpression(returned)) {
        const kind = objectProperty(returned, "kind");
        const value = kind && ts.isPropertyAssignment(kind)
          ? unwrapExpression(kind.initializer)
          : null;
        if (value && ts.isStringLiteralLike(value)) kinds.add(value.text);
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(declaration.body);
  return {
    kind: kinds.size === 1 ? [...kinds][0] : null,
    declaration: declarationFact(declaration),
    sourceSha256: sourceSha256(declaration.getSourceFile(), declaration),
  };
}

function queryProducerConsumerSite(checker, producerCall, producerDeclaration, pathOf) {
  const { carrier, parent } = producerForwardingContext(producerCall);
  const directCall =
    parent &&
    ts.isCallExpression(parent) &&
    firstArgumentForwardsProducer(parent, carrier)
      ? parent
      : null;
  if (
    directCall &&
    canonicalGovernedQueryFunctionDeclaration(
      checker,
      directCall,
      "governedQueryOptions",
    )
  ) {
    const outerContext = producerForwardingContext(directCall);
    const outerCall =
      outerContext.parent &&
      ts.isCallExpression(outerContext.parent) &&
      firstArgumentForwardsProducer(outerContext.parent, outerContext.carrier)
        ? outerContext.parent
        : null;
    const hookDeclaration = outerCall
      ? canonicalGovernedQueryFunctionDeclaration(
          checker,
          outerCall,
          "useGovernedQuery",
        )
      : null;
    if (outerCall && hookDeclaration) {
      const policy = queryPolicyFact(checker, directCall.arguments[1]);
      return {
        producerDeclaration,
        path: pathOf(producerCall.getSourceFile()),
        producerCallLine: lineOf(producerCall.getSourceFile(), producerCall),
        line: lineOf(outerCall.getSourceFile(), outerCall),
        route: "governed_wrapper",
        sourceSha256: sourceSha256(outerCall.getSourceFile(), outerCall),
        governedHook: declarationFact(hookDeclaration),
        governedOptions: declarationFact(
          canonicalGovernedQueryFunctionDeclaration(
            checker,
            directCall,
            "governedQueryOptions",
          ),
        ),
        policyKind: policy.kind,
        policyDeclaration: policy.declaration,
        policySourceSha256: policy.sourceSha256,
        tanstackCallee: null,
      };
    }
  }
  const tanstackCallee = directCall
    ? tanstackQueryCallee(checker, directCall.expression)
    : null;
  return {
    producerDeclaration,
    path: pathOf(producerCall.getSourceFile()),
    producerCallLine: lineOf(producerCall.getSourceFile(), producerCall),
    line: lineOf(
      (directCall ?? producerCall).getSourceFile(),
      directCall ?? producerCall,
    ),
    route: tanstackCallee ? "direct_tanstack" : "unclassified",
    sourceSha256: sourceSha256(
      (directCall ?? producerCall).getSourceFile(),
      directCall ?? producerCall,
    ),
    governedHook: null,
    governedOptions: null,
    policyKind: null,
    policyDeclaration: null,
    policySourceSha256: null,
    tanstackCallee,
  };
}

function objectContainsSpreadAssignment(object) {
  return object.properties.some((property) => ts.isSpreadAssignment(property));
}

function optionsDeclarationFact(checker, options) {
  const current = unwrapExpression(options);
  if (!ts.isCallExpression(current)) return null;
  const symbol = resolvedSymbol(checker, current.expression);
  const declaration = symbol?.valueDeclaration ?? symbol?.declarations?.[0];
  if (!symbol || !declaration) return null;
  return {
    name: symbol.getName(),
    path: relativePath(declaration.getSourceFile().fileName),
    line: lineOf(declaration.getSourceFile(), declaration),
  };
}

function enclosingOptionsDeclarationNode(node) {
  let current = node.parent;
  while (current) {
    if (ts.isFunctionDeclaration(current) && current.name) {
      return current;
    }
    current = current.parent;
  }
  return null;
}

function enclosingOptionsDeclarationFact(node) {
  const declaration = enclosingOptionsDeclarationNode(node);
  if (!declaration || !declaration.name) return null;
  return {
    name: declaration.name.text,
    path: relativePath(declaration.getSourceFile().fileName),
    line: lineOf(declaration.getSourceFile(), declaration),
  };
}

function isDirectTanstackQueryOptionsObject(checker, object) {
  const parent = object.parent;
  return (
    ts.isCallExpression(parent) &&
    parent.arguments.some(
      (argument) => unwrapExpression(argument) === object,
    ) &&
    tanstackQueryCallee(checker, parent.expression) !== null
  );
}

function queryContract(checker, node) {
  return checker.typeToString(
    checker.getTypeAtLocation(node),
    node,
    ts.TypeFormatFlags.NoTruncation | ts.TypeFormatFlags.UseFullyQualifiedType,
  );
}

function collectQueryCachePolicyFacts(sourceFiles, checker, pathOf) {
  const dashboardSources = sourceFiles.filter(
    (sourceFile) =>
      pathOf(sourceFile).startsWith(DASHBOARD_SOURCE_PREFIX) &&
      isDefinitionSource(sourceFile.fileName),
  );
  const owners = queryKeyOwners(sourceFiles, checker);
  const queryKeyOwnersRows = [...owners.values()]
    .map((owner) => ({ ...owner }))
    .sort((left, right) => left.name.localeCompare(right.name));
  const constructions = [];
  const producers = [];
  const producerDeclarationsBySymbol = new Map();
  for (const sourceFile of dashboardSources) {
    const visit = (node) => {
      if (ts.isCallExpression(node)) {
        const callee = tanstackQueryCallee(checker, node.expression);
        if (callee) {
          const options =
            node.arguments.length === 1
              ? unwrapExpression(node.arguments[0])
              : null;
          const owner =
            options && ts.isObjectLiteralExpression(options)
              ? queryKeyOwnerForObject(checker, options, owners)
              : null;
          constructions.push({
            callee,
            path: pathOf(sourceFile),
            line: lineOf(sourceFile, node),
            sourceSha256: sourceSha256(sourceFile, node),
            queryKeyOwner: owner?.name ?? null,
            optionsDeclaration: options
              ? optionsDeclarationFact(checker, options)
              : null,
            optionsResolution:
              options &&
              ts.isObjectLiteralExpression(options) &&
              !objectContainsSpreadAssignment(options)
                ? "inline"
                : "referenced",
          });
        }
      }
      if (
        ts.isPropertyAssignment(node) &&
        propertyNameText(node.name) === "queryFn" &&
        ts.isObjectLiteralExpression(node.parent) &&
        !objectContainsSpreadAssignment(node.parent) &&
        (isDirectTanstackQueryOptionsObject(checker, node.parent) ||
          (isDirectlyReturnedObjectLiteral(node.parent) &&
            queryKeyOwnerAnalysisForObject(checker, node.parent, owners)
              .hasQueryKey))
      ) {
        const ownerAnalysis = queryKeyOwnerAnalysisForObject(
          checker,
          node.parent,
          owners,
        );
        const ownerNames = [...ownerAnalysis.owners.keys()].sort((a, b) =>
          a.localeCompare(b),
        );
        const optionsDeclarationNode = enclosingOptionsDeclarationNode(node);
        const optionsDeclaration = enclosingOptionsDeclarationFact(node);
        const returnedOptions = isDirectlyReturnedObjectLiteral(node.parent);
        const queryOptionsFactory =
          isDirectTanstackQueryOptionsObject(checker, node.parent) &&
          ts.isCallExpression(node.parent.parent) &&
          tanstackQueryCallee(checker, node.parent.parent.expression) ===
            "queryOptions";
        const producer = {
          path: pathOf(sourceFile),
          line: lineOf(sourceFile, node),
          sourceSha256: sourceSha256(sourceFile, node),
          queryKeyOwner: ownerNames.length === 1 ? ownerNames[0] : null,
          queryKeyOwners: ownerNames,
          queryKeyOwnerResolution:
            ownerNames.length === 0
              ? "unresolved"
              : ownerAnalysis.complete
                ? "resolved"
                : "partial",
          dtoContract: queryContract(checker, node.initializer),
          optionsDeclaration,
          consumerSites: [],
        };
        producers.push(producer);
        if (
          optionsDeclarationNode?.name &&
          (returnedOptions || queryOptionsFactory)
        ) {
          const symbol = resolvedSymbol(checker, optionsDeclarationNode.name);
          if (symbol) {
            const declaration = declarationFact(optionsDeclarationNode);
            const existing = producerDeclarationsBySymbol.get(symbol) ?? [];
            if (
              !existing.some(
                (candidate) =>
                  candidate.path === declaration.path &&
                  candidate.name === declaration.name &&
                  candidate.line === declaration.line,
              )
            ) {
              producerDeclarationsBySymbol.set(symbol, [
                ...existing,
                declaration,
              ]);
            }
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  const producerConsumers = new Map();
  for (const sourceFile of dashboardSources) {
    const visit = (node) => {
      if (ts.isCallExpression(node)) {
        const symbol = resolvedSymbol(checker, node.expression);
        const declarations = symbol
          ? producerDeclarationsBySymbol.get(symbol) ?? []
          : [];
        for (const producerDeclaration of declarations) {
          const site = queryProducerConsumerSite(
            checker,
            node,
            producerDeclaration,
            pathOf,
          );
          const key = JSON.stringify([
            producerDeclaration.path,
            producerDeclaration.name,
            producerDeclaration.line,
          ]);
          producerConsumers.set(key, [
            ...(producerConsumers.get(key) ?? []),
            site,
          ]);
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  for (const producer of producers) {
    const declaration = producer.optionsDeclaration;
    if (!declaration) continue;
    const key = JSON.stringify([
      declaration.path,
      declaration.name,
      declaration.line,
    ]);
    producer.consumerSites = (producerConsumers.get(key) ?? []).sort(
      (left, right) =>
        `${left.path}:${String(left.line).padStart(8, "0")}:${String(left.producerCallLine).padStart(8, "0")}`.localeCompare(
          `${right.path}:${String(right.line).padStart(8, "0")}:${String(right.producerCallLine).padStart(8, "0")}`,
        ),
    );
  }
  const sortRows = (left, right) =>
    `${left.path}:${String(left.line).padStart(8, "0")}`.localeCompare(
      `${right.path}:${String(right.line).padStart(8, "0")}`,
    );
  return {
    residual:
      "direct TanStack construction and named options-factory callsites only; indirect option-value aliases and other runtime value-flow remain not_established, and no call is excluded or exempted on that basis",
    queryKeyOwners: queryKeyOwnersRows,
    constructions: constructions.sort(sortRows),
    producers: producers.sort(sortRows),
  };
}

function constAssertionOperand(node, sourceFile) {
  let current = node;
  while (
    ts.isParenthesizedExpression(current) ||
    ts.isSatisfiesExpression(current)
  ) {
    current = current.expression;
  }
  if (
    (ts.isAsExpression(current) || ts.isTypeAssertionExpression(current)) &&
    current.type.getText(sourceFile) === "const"
  ) {
    return current.expression;
  }
  return null;
}

function generatedTokenPropertyLiteral(checker, expression) {
  if (!ts.isPropertyAccessExpression(expression)) return null;
  const symbol = symbolIdentity(checker, expression);
  const declarations = symbol?.declarations ?? [];
  if (
    declarations.length === 0 ||
    !declarations.every(
      (declaration) =>
        declarationPath(declaration) === "packages/atlas-ui/src/generated/tokens.ts" &&
        ts.isPropertyAssignment(declaration),
    )
  ) {
    return null;
  }
  for (const declaration of declarations) {
    let owner = declaration.parent;
    while (owner && !ts.isVariableDeclaration(owner)) owner = owner.parent;
    if (
      !owner ||
      !ts.isVariableDeclarationList(owner.parent) ||
      (owner.parent.flags & ts.NodeFlags.Const) === 0 ||
      !owner.initializer ||
      !constAssertionOperand(owner.initializer, owner.getSourceFile())
    ) {
      return null;
    }
  }
  const resolved = checker.getTypeAtLocation(expression);
  const members = resolved.isUnion?.() ? resolved.types : [resolved];
  const literalMembers = members.filter(
    (member) => (member.flags & ts.TypeFlags.StringLiteral) !== 0,
  );
  if (
    literalMembers.length !== 1 ||
    literalMembers.length !== members.length
  ) {
    return null;
  }
  return literalMembers[0].value;
}

function constVocabularyMembers(
  node,
  { statusFamily = false, checker = null } = {},
) {
  const members = [];
  const unresolved = [];
  const activeSymbols = new Set();
  let candidateShape = false;
  const addUnresolved = (reason) => unresolved.push(reason);
  const addString = (value) => {
    members.push(value);
    candidateShape = true;
  };

  const visit = (rawNode, mode) => {
    const current = unwrapExpression(rawNode);
    if (
      ts.isStringLiteral(current) ||
      ts.isNoSubstitutionTemplateLiteral(current)
    ) {
      addString(current.text);
      return;
    }

    if (
      ts.isIdentifier(current) ||
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      candidateShape = true;
      if (!checker) {
        addUnresolved("unresolved_reference");
        return;
      }
      const generatedLiteral = generatedTokenPropertyLiteral(checker, current);
      if (generatedLiteral !== null) {
        addString(generatedLiteral);
        return;
      }
      const symbol = symbolIdentity(checker, current);
      if (!symbol) {
        addUnresolved("unresolved_reference");
        return;
      }
      if (activeSymbols.has(symbol)) {
        addUnresolved("cyclic_reference");
        return;
      }
      const declaration =
        symbol.valueDeclaration ??
        symbol.declarations?.find((item) => ts.isVariableDeclaration(item));
      if (declaration && ts.isEnumMember(declaration)) {
        const constant = checker.getConstantValue(declaration);
        if (typeof constant === "string") addString(constant);
        else addUnresolved("non_string_enum_member");
        return;
      }
      if (!declaration || !ts.isVariableDeclaration(declaration)) {
        addUnresolved("unresolved_reference");
        return;
      }
      if ((declaration.parent.flags & ts.NodeFlags.Const) === 0) {
        addUnresolved("mutable_reference");
        return;
      }
      if (!declaration.initializer) {
        addUnresolved("uninitialized_reference");
        return;
      }
      activeSymbols.add(symbol);
      visit(declaration.initializer, mode);
      activeSymbols.delete(symbol);
      return;
    }

    if (ts.isArrayLiteralExpression(current)) {
      for (const element of current.elements) {
        if (ts.isSpreadElement(element)) {
          candidateShape = true;
          visit(element.expression, mode === "root" ? "root" : "domain");
        } else if (mode === "root") {
          const value = unwrapExpression(element);
          if (
            ts.isStringLiteral(value) ||
            ts.isNoSubstitutionTemplateLiteral(value)
          ) {
            addString(value.text);
          } else if (ts.isObjectLiteralExpression(value)) {
            visit(value, "root");
          } else if (
            ts.isIdentifier(value) ||
            ts.isPropertyAccessExpression(value) ||
            ts.isElementAccessExpression(value)
          ) {
            candidateShape = true;
            visit(value, "domain");
          } else {
            addUnresolved("unsupported_status_family_array_member");
          }
        } else if (mode === "plain") {
          const value = unwrapExpression(element);
          if (
            ts.isStringLiteral(value) ||
            ts.isNoSubstitutionTemplateLiteral(value)
          ) {
            addString(value.text);
          } else if (
            ts.isIdentifier(value) ||
            ts.isPropertyAccessExpression(value) ||
            ts.isElementAccessExpression(value)
          ) {
            candidateShape = true;
            visit(value, "domain");
          } else {
            addUnresolved("unsupported_flat_array_member");
          }
        } else {
          visit(element, "domain");
        }
      }
      return;
    }

    if (ts.isObjectLiteralExpression(current)) {
      if (mode === "root") {
        for (const property of current.properties) {
          if (ts.isSpreadAssignment(property)) {
            candidateShape = true;
            visit(property.expression, "root");
            continue;
          }
          if (!ts.isPropertyAssignment(property)) {
            addUnresolved("unsupported_status_family_property");
            continue;
          }
          const name = propertyNameText(property.name) ?? "";
          const value = unwrapExpression(property.initializer);
          if (
            ts.isStringLiteral(value) ||
            ts.isNoSubstitutionTemplateLiteral(value)
          ) {
            addString(value.text);
          } else if (/(?:status|state)/iu.test(name)) {
            candidateShape = true;
            visit(property.initializer, "domain");
          } else if (
            ts.isObjectLiteralExpression(value) ||
            ts.isNumericLiteral(value) ||
            value.kind === ts.SyntaxKind.TrueKeyword ||
            value.kind === ts.SyntaxKind.FalseKeyword
          ) {
            // Non-status object/primitive metadata cannot add finite status members.
            continue;
          } else {
            // An identifier, array, call, or other value might contribute members.
            candidateShape = true;
            visit(property.initializer, "domain");
          }
        }
        return;
      }
      if (mode === "plain") {
        for (const property of current.properties) {
          if (ts.isSpreadAssignment(property)) {
            candidateShape = true;
            visit(property.expression, "plain");
            continue;
          }
          if (!ts.isPropertyAssignment(property)) {
            addUnresolved("unsupported_flat_object_property");
            continue;
          }
          const value = unwrapExpression(property.initializer);
          if (
            ts.isStringLiteral(value) ||
            ts.isNoSubstitutionTemplateLiteral(value)
          ) {
            addString(value.text);
          } else if (
            ts.isIdentifier(value) ||
            ts.isPropertyAccessExpression(value) ||
            ts.isElementAccessExpression(value)
          ) {
            candidateShape = true;
            visit(value, "domain");
          } else {
            addUnresolved("unsupported_flat_object_value");
          }
        }
        return;
      }
      for (const property of current.properties) {
        if (ts.isSpreadAssignment(property)) {
          visit(property.expression, "domain");
        } else if (ts.isPropertyAssignment(property)) {
          visit(property.initializer, "domain");
        } else if (ts.isShorthandPropertyAssignment(property)) {
          visit(property.name, "domain");
        } else {
          addUnresolved("unsupported_status_domain_property");
        }
      }
      return;
    }

    addUnresolved("unsupported_status_vocabulary_value");
  };

  visit(node, statusFamily ? "root" : "plain");
  return {
    candidateShape,
    members: [...new Set(members)].sort(),
    unresolved: [...new Set(unresolved)].sort(),
  };
}

function semanticConstName(name) {
  if (
    /schema/iu.test(name) &&
    !/(?:status|state)/iu.test(name)
  ) {
    return false;
  }
  return /(?:status|state|verdict|grade|disposition|freshness|readiness|authority|closure|verification|dispute|terminal|admissib|publishab|support|confidence|severity|risk|trust|tone|intent|level|badgekind)/iu.test(
    name,
  );
}

function constVocabularyFact(node, sourceFile, pathName, checker) {
  if (
    !ts.isVariableDeclaration(node) ||
    !ts.isIdentifier(node.name) ||
    !semanticConstName(node.name.text) ||
    !node.initializer
  ) {
    return null;
  }
  const operand = constAssertionOperand(node.initializer, sourceFile);
  if (!operand) return null;
  const result = constVocabularyMembers(operand, {
    statusFamily: /(?:status|state)/iu.test(node.name.text),
    checker,
  });
  if (!result.candidateShape) return null;
  if (result.unresolved.length === 0 && result.members.length < 2) return null;
  return {
    kind: "const",
    path: pathName,
    startLine: lineOf(sourceFile, node),
    endLine: endLineOf(sourceFile, node),
    declarationName: node.name.text,
    ownerName: node.name.text,
    fieldName: null,
    members: result.unresolved.length === 0 ? result.members : [],
    unresolved: result.unresolved,
    typeExpression: node.initializer.getText(sourceFile),
  };
}

function functionLikeName(node) {
  if (node.name) {
    const declaredName = propertyNameText(node.name);
    if (declaredName) return declaredName;
  }
  const parent = node.parent;
  if (
    ts.isVariableDeclaration(parent) ||
    ts.isPropertyDeclaration(parent) ||
    ts.isPropertyAssignment(parent)
  ) {
    return propertyNameText(parent.name);
  }
  return null;
}

function semanticReturnFact(node, sourceFile, pathName) {
  if (
    !(
      ts.isFunctionDeclaration(node) ||
      ts.isFunctionExpression(node) ||
      ts.isArrowFunction(node) ||
      ts.isMethodDeclaration(node) ||
      ts.isMethodSignature(node) ||
      ts.isGetAccessorDeclaration(node)
    ) ||
    !node.type
  ) {
    return null;
  }
  const declarationName = functionLikeName(node);
  if (!declarationName || !semanticName(declarationName)) return null;
  const members = stringUnionMembers(node.type);
  if (!members) return null;
  return {
    kind: "return",
    path: pathName,
    startLine: lineOf(sourceFile, node),
    endLine: endLineOf(sourceFile, node),
    declarationName,
    ownerName: declarationName,
    fieldName: null,
    members,
    typeExpression: node.type.getText(sourceFile),
  };
}

function bindingNames(name) {
  if (ts.isIdentifier(name)) return [name];
  if (ts.isObjectBindingPattern(name) || ts.isArrayBindingPattern(name)) {
    return name.elements.flatMap((element) =>
      ts.isOmittedExpression(element) ? [] : bindingNames(element.name),
    );
  }
  return [];
}

function functionReturnExpressions(node) {
  if (!node.body) return [];
  if (!ts.isBlock(node.body)) return [node.body];
  const expressions = [];
  const visit = (current) => {
    if (current !== node && ts.isFunctionLike(current)) return;
    if (ts.isReturnStatement(current) && current.expression) {
      expressions.push(current.expression);
      return;
    }
    ts.forEachChild(current, visit);
  };
  visit(node.body);
  return expressions;
}

function returnedStringMembers(node) {
  if (!ts.isFunctionLike(node)) return null;
  const members = [];
  const collect = (current) => {
    current = unwrapExpression(current);
    if (
      ts.isStringLiteral(current) ||
      ts.isNoSubstitutionTemplateLiteral(current)
    ) {
      members.push(current.text);
      return;
    }
    if (ts.isConditionalExpression(current)) {
      collect(current.whenTrue);
      collect(current.whenFalse);
      return;
    }
    ts.forEachChild(current, collect);
  };
  for (const expression of functionReturnExpressions(node)) collect(expression);
  const unique = [...new Set(members)].sort();
  return unique.length > 1 ? unique : null;
}

function genericVocabularyMembers(node, sourceFile, checker) {
  if (ts.isUnionTypeNode(node)) return stringUnionMembers(node);
  if (ts.isEnumDeclaration(node)) return enumMembers(node);
  if (ts.isVariableDeclaration(node) && node.initializer) {
    const operand = constAssertionOperand(node.initializer, sourceFile);
    if (!operand) return null;
    const result = constVocabularyMembers(operand, {
      statusFamily: /(?:status|state)/iu.test(propertyNameText(node.name) ?? ""),
      checker,
    });
    return result.candidateShape &&
      result.unresolved.length === 0 &&
      result.members.length > 1
      ? result.members
      : null;
  }
  return returnedStringMembers(node);
}

const PRESENTATION_SINK_ATTRIBUTES = new Set([
  "badgeKind",
  "className",
  "color",
  "intent",
  "kind",
  "severity",
  "status",
  "style",
  "tone",
  "variant",
]);

const LAYOUT_ONLY_CLASS =
  /^(?:(?:[a-z0-9-]+):)*(?:(?:inline-)?grid|grid-(?:cols|rows)-\S+|(?:col|row)-(?:auto|span-\S+|start-\S+|end-\S+)|(?:inline-)?flex|block|inline|inline-block|hidden|contents|flow-root|items-\S+|justify-\S+|content-\S+|self-\S+|place-\S+|gap(?:-[xy])?-\S+|space-[xy]-\S+|order-\S+|basis-\S+|grow(?:-\S+)?|shrink(?:-\S+)?|[wh]-\S+|(?:min|max)-[wh]-\S+|[pm][trblxy]?-\S+|inset(?:-[xy])?-\S+|top-\S+|right-\S+|bottom-\S+|left-\S+|overflow(?:-[xy])?-\S+|static|fixed|absolute|relative|sticky)$/u;

function isLayoutOnlyClassVocabulary(members) {
  return [...members].every((member) => {
    const tokens = member.trim().split(/\s+/u).filter(Boolean);
    return (
      tokens.length > 0 &&
      tokens.every((token) => LAYOUT_ONLY_CLASS.test(token))
    );
  });
}

function containsThresholdComparison(node) {
  let found = false;
  const visit = (current) => {
    if (current !== node && ts.isFunctionLike(current)) return;
    if (
      ts.isBinaryExpression(current) &&
      [
        ts.SyntaxKind.GreaterThanToken,
        ts.SyntaxKind.GreaterThanEqualsToken,
        ts.SyntaxKind.LessThanToken,
        ts.SyntaxKind.LessThanEqualsToken,
      ].includes(current.operatorToken.kind)
    ) {
      found = true;
      return;
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return found;
}

function mergePresentationFacts(...facts) {
  const members = new Set();
  const thresholdMembers = new Set();
  for (const fact of facts) {
    if (!fact) continue;
    for (const member of fact.members) members.add(member);
    for (const member of fact.thresholdMembers) thresholdMembers.add(member);
  }
  return members.size > 0 ? { members, thresholdMembers } : null;
}

function samePresentationFact(left, right) {
  if (!left || !right) return left === right;
  if (
    left.members.size !== right.members.size ||
    left.thresholdMembers.size !== right.thresholdMembers.size
  ) {
    return false;
  }
  return (
    [...left.members].every((member) => right.members.has(member)) &&
    [...left.thresholdMembers].every((member) =>
      right.thresholdMembers.has(member),
    )
  );
}

function commonPresentationMembers(facts) {
  const common = new Set(facts[0]?.members ?? []);
  for (const fact of facts.slice(1)) {
    for (const member of common) {
      if (!fact.members.has(member)) common.delete(member);
    }
  }
  return common;
}

function collectThresholdPresentationRevivals(
  sourceFile,
  matching,
  relative,
  checker,
  runStatusEvidence,
  unverifiedStatusEvidence,
) {
  const staticFacts = new Map();
  const functionFacts = new Map();
  const valueFacts = new Map();
  const objectFacts = new Map();
  const functionNodes = [];
  const variableNodes = [];
  const assignmentNodes = [];
  const propertyNodes = [];

  const binding = (node) => {
    if (!node) return undefined;
    const symbol = symbolIdentity(checker, node);
    const declaration = symbol?.valueDeclaration ?? symbol?.declarations?.[0];
    return declaration
      ? `${declaration.getSourceFile().fileName}:${declaration.pos}:${declaration.end}:${symbol.name}`
      : undefined;
  };
  const functionBinding = (node) => {
    if (node.name) return binding(node.name);
    const parent = node.parent;
    if (
      ts.isVariableDeclaration(parent) ||
      ts.isPropertyAssignment(parent) ||
      ts.isPropertyDeclaration(parent)
    ) {
      return binding(parent.name);
    }
    return undefined;
  };
  const storeFact = (target, identity, fact) => {
    if (!identity || !fact) return false;
    const merged = mergePresentationFacts(target.get(identity), fact);
    if (samePresentationFact(target.get(identity), merged)) return false;
    target.set(identity, merged);
    return true;
  };

  const expressionFact = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return null;
    seen.add(current);
    if (
      ts.isStringLiteral(current) ||
      ts.isNoSubstitutionTemplateLiteral(current)
    ) {
      return {
        members: new Set([current.text]),
        thresholdMembers: new Set(),
      };
    }
    if (
      ts.isIdentifier(current) ||
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      const identity = binding(current);
      return identity
        ? (valueFacts.get(identity) ?? staticFacts.get(identity) ?? null)
        : null;
    }
    if (ts.isCallExpression(current)) {
      const callee = binding(current.expression);
      return mergePresentationFacts(
        callee ? functionFacts.get(callee) : null,
        ...current.arguments.map((argument) => expressionFact(argument, seen)),
      );
    }
    if (ts.isConditionalExpression(current)) {
      const branches = [
        expressionFact(current.whenTrue, seen),
        expressionFact(current.whenFalse, seen),
      ].filter(Boolean);
      const fact = mergePresentationFacts(...branches);
      if (fact && containsThresholdComparison(current.condition)) {
        const commonMembers = commonPresentationMembers(branches);
        const thresholdMembers = new Set(fact.thresholdMembers);
        for (const member of fact.members) {
          if (!commonMembers.has(member)) thresholdMembers.add(member);
        }
        return { ...fact, thresholdMembers };
      }
      return fact;
    }
    if (ts.isTemplateExpression(current)) {
      return mergePresentationFacts(
        ...current.templateSpans.map((span) =>
          expressionFact(span.expression, seen),
        ),
      );
    }
    if (
      ts.isAwaitExpression(current) ||
      ts.isYieldExpression(current) ||
      ts.isSpreadElement(current)
    ) {
      return current.expression
        ? expressionFact(current.expression, seen)
        : null;
    }
    if (ts.isBinaryExpression(current)) {
      if (
        [
          ts.SyntaxKind.EqualsEqualsToken,
          ts.SyntaxKind.EqualsEqualsEqualsToken,
          ts.SyntaxKind.ExclamationEqualsToken,
          ts.SyntaxKind.ExclamationEqualsEqualsToken,
          ts.SyntaxKind.GreaterThanToken,
          ts.SyntaxKind.GreaterThanEqualsToken,
          ts.SyntaxKind.LessThanToken,
          ts.SyntaxKind.LessThanEqualsToken,
        ].includes(current.operatorToken.kind)
      ) {
        return null;
      }
      return mergePresentationFacts(
        expressionFact(current.left, seen),
        expressionFact(current.right, seen),
      );
    }
    return null;
  };

  const discoverNodes = (node) => {
    if (ts.isFunctionLike(node)) functionNodes.push(node);
    if (ts.isVariableDeclaration(node)) variableNodes.push(node);
    if (
      ts.isBinaryExpression(node) &&
      node.operatorToken.kind === ts.SyntaxKind.EqualsToken
    ) {
      assignmentNodes.push(node);
    }
    if (ts.isPropertyAssignment(node)) propertyNodes.push(node);
    ts.forEachChild(node, discoverNodes);
  };
  discoverNodes(sourceFile);

  let staticChanged = true;
  while (staticChanged) {
    staticChanged = false;
    for (const node of [...variableNodes, ...propertyNodes]) {
      if (!node.initializer) continue;
      const fact = expressionFact(node.initializer);
      if (fact && fact.thresholdMembers.size === 0) {
        staticChanged =
          storeFact(staticFacts, binding(node.name), fact) || staticChanged;
      }
    }
  }

  let changed = true;
  while (changed) {
    changed = false;
    for (const node of functionNodes) {
      const returnFacts = functionReturnExpressions(node)
        .map((expression) => expressionFact(expression))
        .filter(Boolean);
      const returned = mergePresentationFacts(...returnFacts);
      if (returned) {
        const bodyHasThreshold = Boolean(
          node.body && containsThresholdComparison(node.body),
        );
        const commonMembers = commonPresentationMembers(returnFacts);
        const fact = {
          members: returned.members,
          thresholdMembers:
            returned.thresholdMembers.size > 0
              ? returned.thresholdMembers
              : bodyHasThreshold
                ? new Set(
                    [...returned.members].filter(
                      (member) => !commonMembers.has(member),
                    ),
                  )
                : new Set(),
        };
        if (fact.thresholdMembers.size > 0) {
          changed =
            storeFact(functionFacts, functionBinding(node), fact) || changed;
        }
      }
    }
    for (const node of variableNodes) {
      if (!node.initializer) continue;
      const fact = expressionFact(node.initializer);
      if (fact && fact.thresholdMembers.size > 0) {
        changed = storeFact(valueFacts, binding(node.name), fact) || changed;
      }
    }
    for (const node of propertyNodes) {
      const fact = expressionFact(node.initializer);
      if (fact && fact.thresholdMembers.size > 0) {
        changed = storeFact(valueFacts, binding(node.name), fact) || changed;
      }
    }
    for (const node of assignmentNodes) {
      const fact = expressionFact(node.right);
      if (fact && fact.thresholdMembers.size > 0) {
        changed = storeFact(valueFacts, binding(node.left), fact) || changed;
      }
    }
  }
  const mergeObjectEntries = (...entryGroups) => {
    const entries = new Map();
    for (const group of entryGroups) {
      for (const entry of group ?? []) {
        const key = `${entry.attributeName}:${[...entry.fact.members]
          .sort()
          .join("\0")}:${[...entry.fact.thresholdMembers].sort().join("\0")}`;
        entries.set(key, entry);
      }
    }
    return [...entries.values()];
  };
  const objectEntries = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return [];
    seen.add(current);
    if (
      ts.isIdentifier(current) ||
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      const identity = binding(current);
      return identity ? (objectFacts.get(identity) ?? []) : [];
    }
    if (!ts.isObjectLiteralExpression(current)) return [];
    const entries = [];
    for (const property of current.properties) {
      if (ts.isSpreadAssignment(property)) {
        entries.push(...objectEntries(property.expression, seen));
        continue;
      }
      if (ts.isPropertyAssignment(property)) {
        const attributeName = propertyNameText(property.name);
        const fact = expressionFact(property.initializer);
        if (attributeName && fact && fact.thresholdMembers.size > 0) {
          entries.push({ attributeName, fact, expression: property.initializer });
        }
        continue;
      }
      if (ts.isShorthandPropertyAssignment(property)) {
        const fact = expressionFact(property.name);
        if (fact && fact.thresholdMembers.size > 0) {
          entries.push({
            attributeName: property.name.text,
            fact,
            expression: property.name,
          });
        }
      }
    }
    return entries;
  };

  let objectChanged = true;
  while (objectChanged) {
    objectChanged = false;
    for (const node of [...variableNodes, ...propertyNodes]) {
      if (!node.initializer) continue;
      const entries = objectEntries(node.initializer);
      const identity = binding(node.name);
      if (!identity || entries.length === 0) continue;
      const merged = mergeObjectEntries(objectFacts.get(identity), entries);
      if (merged.length !== (objectFacts.get(identity)?.length ?? 0)) {
        objectFacts.set(identity, merged);
        objectChanged = true;
      }
    }
    for (const node of assignmentNodes) {
      const entries = objectEntries(node.right);
      const identity = binding(node.left);
      if (!identity || entries.length === 0) continue;
      const merged = mergeObjectEntries(objectFacts.get(identity), entries);
      if (merged.length !== (objectFacts.get(identity)?.length ?? 0)) {
        objectFacts.set(identity, merged);
        objectChanged = true;
      }
    }
  }

  const sinkFacts = [];
  const addSink = (attributeName, fact, node, expression) => {
    if (
      !PRESENTATION_SINK_ATTRIBUTES.has(attributeName) ||
      !fact ||
      fact.thresholdMembers.size < 2 ||
      (attributeName === "className" &&
        isLayoutOnlyClassVocabulary(fact.thresholdMembers))
    ) {
      return;
    }
    sinkFacts.push({
      fact,
      line: lineOf(sourceFile, node),
      node,
      attributeName,
      expression,
    });
  };
  const discoverSinks = (node) => {
    if (
      ts.isJsxAttribute(node) &&
      node.initializer &&
      ts.isJsxExpression(node.initializer) &&
      node.initializer.expression
    ) {
      const attributeName = propertyNameText(node.name);
      if (attributeName === "style") {
        for (const entry of objectEntries(node.initializer.expression)) {
          addSink(entry.attributeName, entry.fact, node, entry.expression);
        }
      }
      if (attributeName) {
        addSink(
          attributeName,
          expressionFact(node.initializer.expression),
          node,
          node.initializer.expression,
        );
      }
    }
    if (ts.isJsxSpreadAttribute(node)) {
      for (const entry of objectEntries(node.expression)) {
        addSink(entry.attributeName, entry.fact, node, entry.expression);
      }
    }
    ts.forEachChild(node, discoverSinks);
  };
  discoverSinks(sourceFile);

  return sinkFacts.flatMap(({ fact, line, node, attributeName, expression }) =>
    matching
      .filter((descriptor) => {
        if (
          !Array.isArray(descriptor.members) ||
          descriptor.members.length !== fact.thresholdMembers.size
        ) {
          return false;
        }
        const contract = descriptor.revivalContract;
        if (contract?.kind === "run_status_projection") {
          return runStatusEvidence(expression);
        }
        if (contract?.kind === "unverified_indexed_status_projection") {
          return unverifiedStatusEvidence(expression);
        }
        if (contract?.kind === "glyph_intent_sink") {
          return glyphIntentSink(contract, node, attributeName, checker, true);
        }
        return true;
      })
      .map((descriptor) => ({
        candidateId: descriptor.candidateId,
        path: relative,
        line,
      })),
  );
}

const LIFECYCLE_SINK_ATTRIBUTES = new Set(["aria-disabled", "disabled"]);
const LOGICAL_CONTROL_OPERATORS = new Set([
  ts.SyntaxKind.AmpersandAmpersandToken,
  ts.SyntaxKind.BarBarToken,
  ts.SyntaxKind.QuestionQuestionToken,
]);

function declarationPath(node) {
  return node ? relativePath(node.getSourceFile().fileName) : null;
}

function symbolDeclarationsResolveUnder(symbol, prefix) {
  const declarations = symbol?.declarations ?? [];
  return (
    declarations.length > 0 &&
    declarations.every((declaration) =>
      declarationPath(declaration)?.startsWith(prefix),
    )
  );
}

function typeRootSymbol(checker, typeNode, seen = new Set()) {
  if (!typeNode) return undefined;
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return typeRootSymbol(checker, typeNode.type, seen);
  }
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    return typeRootSymbol(checker, typeNode.objectType, seen);
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    if (!symbol || seen.has(symbol)) return symbol;
    seen.add(symbol);
    for (const declaration of symbol.declarations ?? []) {
      if (ts.isTypeAliasDeclaration(declaration)) {
        const nested = typeRootSymbol(checker, declaration.type, seen);
        if (nested) return nested;
      }
    }
    return symbol;
  }
  if (ts.isTypeQueryNode(typeNode)) {
    return symbolIdentity(checker, typeNode.exprName);
  }
  return undefined;
}

function isClosedStringLiteralType(type) {
  const members = type.isUnion?.() ? type.types : [type];
  return (
    members.length > 0 &&
    members.every((member) => (member.flags & ts.TypeFlags.StringLiteral) !== 0)
  );
}

function terminalTypeDeclarationPaths(checker, typeNode, seen = new Set()) {
  const incomplete = () => ({ paths: new Set(), complete: false });
  if (!typeNode) return incomplete();
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return terminalTypeDeclarationPaths(checker, typeNode.type, seen);
  }
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    return terminalTypeDeclarationPaths(checker, typeNode.objectType, seen);
  }
  if (ts.isUnionTypeNode(typeNode) || ts.isIntersectionTypeNode(typeNode)) {
    const paths = new Set();
    let complete = typeNode.types.length > 0;
    for (const member of typeNode.types) {
      const branch = terminalTypeDeclarationPaths(
        checker,
        member,
        new Set(seen),
      );
      complete = complete && branch.complete;
      for (const memberPath of branch.paths) {
        paths.add(memberPath);
      }
    }
    return { paths, complete };
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    if (!symbol || seen.has(symbol)) return incomplete();
    seen.add(symbol);
    const aliasDeclarations = (symbol.declarations ?? []).filter(
      (declaration) => ts.isTypeAliasDeclaration(declaration),
    );
    if (aliasDeclarations.length > 0) {
      const paths = new Set();
      let complete = true;
      for (const declaration of aliasDeclarations) {
        const branch = terminalTypeDeclarationPaths(
          checker,
          declaration.type,
          new Set(seen),
        );
        complete = complete && branch.complete;
        for (const nestedPath of branch.paths) {
          paths.add(nestedPath);
        }
      }
      return { paths, complete };
    }
    const declarations = symbol.declarations ?? [];
    const paths = new Set(
      declarations.map((declaration) => declarationPath(declaration)),
    );
    return {
      paths: new Set([...paths].filter(Boolean)),
      complete:
        declarations.length > 0 &&
        [...paths].every((declaration) => Boolean(declaration)),
    };
  }
  if (ts.isTypeQueryNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.exprName);
    const declarations = symbol?.declarations ?? [];
    const paths = new Set(
      declarations.map((declaration) => declarationPath(declaration)),
    );
    return {
      paths: new Set([...paths].filter(Boolean)),
      complete:
        declarations.length > 0 &&
        [...paths].every((declaration) => Boolean(declaration)),
    };
  }
  return incomplete();
}

function isGeneratedClosedInputType(checker, typeNode, governedPaths) {
  if (!isClosedStringLiteralType(checker.getTypeFromTypeNode(typeNode))) {
    return false;
  }
  if (governedPaths === undefined) {
    return symbolDeclarationsResolveUnder(
      typeRootSymbol(checker, typeNode),
      "packages/runtime-api-client/",
    );
  }
  const terminalProof = terminalTypeDeclarationPaths(checker, typeNode);
  return (
    terminalProof.complete &&
    terminalProof.paths.size > 0 &&
    [...terminalProof.paths].every((terminalPath) =>
      governedPaths.has(terminalPath),
    )
  );
}

function isAtlasBadgeToneType(checker, typeNode) {
  if (!typeNode) return false;
  const type = checker.getTypeFromTypeNode(typeNode);
  const alias = type.aliasSymbol;
  return (
    alias?.name === "BadgeTone" &&
    symbolDeclarationsResolveUnder(alias, "packages/atlas-ui/")
  );
}

function functionSymbol(checker, node) {
  if (node.name) return symbolIdentity(checker, node.name);
  const parent = node.parent;
  if (
    ts.isVariableDeclaration(parent) ||
    ts.isPropertyDeclaration(parent) ||
    ts.isPropertyAssignment(parent)
  ) {
    return symbolIdentity(checker, parent.name);
  }
  return undefined;
}

function addBindingSymbols(checker, name, target) {
  let changed = false;
  for (const identifier of bindingNames(name)) {
    const symbol = symbolIdentity(checker, identifier);
    if (symbol && !target.has(symbol)) {
      target.add(symbol);
      changed = true;
    }
  }
  return changed;
}

function sourceFunctionNodes(sourceFiles) {
  const functions = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isFunctionLike(node) && node.body) functions.push(node);
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return functions;
}

function nodesInsideFunction(node) {
  const variables = [];
  const assignments = [];
  const returns = [];
  const visit = (current) => {
    if (current !== node && ts.isFunctionLike(current)) return;
    if (ts.isVariableDeclaration(current)) variables.push(current);
    if (
      ts.isBinaryExpression(current) &&
      current.operatorToken.kind === ts.SyntaxKind.EqualsToken
    ) {
      assignments.push(current);
    }
    if (ts.isReturnStatement(current) && current.expression) {
      returns.push(current);
    }
    ts.forEachChild(current, visit);
  };
  visit(node.body);
  return { assignments, returns, variables };
}

function parameterDependencies(checker, node) {
  const parameters = new Map();
  const dependentBindings = new Map();
  for (const parameter of node.parameters) {
    for (const identifier of bindingNames(parameter.name)) {
      const symbol = symbolIdentity(checker, identifier);
      if (!symbol) continue;
      parameters.set(symbol, parameter);
      dependentBindings.set(symbol, new Set([symbol]));
    }
  }
  const { assignments, variables } = nodesInsideFunction(node);
  const dependenciesOf = (expression, seen = new Set()) => {
    const current = unwrapExpression(expression);
    if (seen.has(current)) return new Set();
    seen.add(current);
    const direct = symbolIdentity(checker, current);
    const dependencies = new Set(dependentBindings.get(direct) ?? []);
    ts.forEachChild(current, (child) => {
      for (const dependency of dependenciesOf(child, seen)) {
        dependencies.add(dependency);
      }
    });
    return dependencies;
  };
  const store = (name, dependencies) => {
    let changed = false;
    if (dependencies.size === 0) return changed;
    for (const identifier of bindingNames(name)) {
      const symbol = symbolIdentity(checker, identifier);
      if (!symbol) continue;
      const current = dependentBindings.get(symbol) ?? new Set();
      const next = new Set([...current, ...dependencies]);
      if (next.size !== current.size) {
        dependentBindings.set(symbol, next);
        changed = true;
      }
    }
    return changed;
  };
  let changed = true;
  while (changed) {
    changed = false;
    for (const variable of variables) {
      if (variable.initializer) {
        changed =
          store(variable.name, dependenciesOf(variable.initializer)) || changed;
      }
    }
    for (const assignment of assignments) {
      const left = unwrapExpression(assignment.left);
      if (ts.isIdentifier(left)) {
        changed = store(left, dependenciesOf(assignment.right)) || changed;
      }
    }
  }
  return { dependenciesOf, parameters };
}

function projectionControlsInExpression(node, dependenciesOf) {
  const controls = new Set();
  const addDependencies = (expression) => {
    for (const dependency of dependenciesOf(expression)) {
      controls.add(dependency);
    }
  };
  const visit = (current) => {
    current = unwrapExpression(current);
    if (ts.isConditionalExpression(current)) {
      addDependencies(current.condition);
    }
    if (ts.isElementAccessExpression(current) && current.argumentExpression) {
      addDependencies(current.argumentExpression);
    }
    if (
      ts.isBinaryExpression(current) &&
      (LOGICAL_CONTROL_OPERATORS.has(current.operatorToken.kind) ||
        [
          ts.SyntaxKind.EqualsEqualsToken,
          ts.SyntaxKind.EqualsEqualsEqualsToken,
          ts.SyntaxKind.ExclamationEqualsToken,
          ts.SyntaxKind.ExclamationEqualsEqualsToken,
          ts.SyntaxKind.GreaterThanToken,
          ts.SyntaxKind.GreaterThanEqualsToken,
          ts.SyntaxKind.LessThanToken,
          ts.SyntaxKind.LessThanEqualsToken,
        ].includes(current.operatorToken.kind))
    ) {
      addDependencies(current.left);
      addDependencies(current.right);
    }
    if (ts.isCallExpression(current)) {
      addDependencies(current.expression);
      for (const argument of current.arguments) addDependencies(argument);
    }
    if (
      ts.isPrefixUnaryExpression(current) ||
      ts.isPostfixUnaryExpression(current)
    ) {
      addDependencies(current.operand);
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return controls;
}

function controllingAncestors(returnNode, functionNode, dependenciesOf) {
  const controls = new Set();
  for (
    let current = returnNode.parent;
    current && current !== functionNode.body;
    current = current.parent
  ) {
    let condition;
    if (ts.isIfStatement(current)) condition = current.expression;
    if (ts.isSwitchStatement(current)) condition = current.expression;
    if (condition) {
      for (const dependency of dependenciesOf(condition)) {
        controls.add(dependency);
      }
    }
  }
  return controls;
}

function directProjectionControls(checker, node) {
  const { dependenciesOf, parameters } = parameterDependencies(checker, node);
  const controls = new Set();
  for (const returnNode of nodesInsideFunction(node).returns) {
    for (const dependency of projectionControlsInExpression(
      returnNode.expression,
      dependenciesOf,
    )) {
      controls.add(dependency);
    }
    for (const dependency of controllingAncestors(
      returnNode,
      node,
      dependenciesOf,
    )) {
      controls.add(dependency);
    }
  }
  if (node.body && !ts.isBlock(node.body)) {
    for (const dependency of projectionControlsInExpression(
      node.body,
      dependenciesOf,
    )) {
      controls.add(dependency);
    }
  }
  return {
    controls,
    parameters: [...controls]
      .map((symbol) => parameters.get(symbol))
      .filter(Boolean),
  };
}

function isAuthorizedBadgeToneProjection(
  checker,
  node,
  parameters,
  governedPaths,
) {
  return (
    parameters.length > 0 &&
    isAtlasBadgeToneType(checker, node.type) &&
    parameters.every(
      (parameter) =>
        parameter.type &&
        isGeneratedClosedInputType(checker, parameter.type, governedPaths),
    )
  );
}

function hasIndexedAccessType(checker, typeNode, seen = new Set()) {
  if (!typeNode) return false;
  if (ts.isIndexedAccessTypeNode(typeNode)) return true;
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    if (symbol && !seen.has(symbol)) {
      seen.add(symbol);
      for (const declaration of symbol.declarations ?? []) {
        if (
          ts.isTypeAliasDeclaration(declaration) &&
          hasIndexedAccessType(checker, declaration.type, seen)
        ) {
          return true;
        }
      }
    }
  }
  let found = false;
  ts.forEachChild(typeNode, (child) => {
    if (!found && hasIndexedAccessType(checker, child, seen)) found = true;
  });
  return found;
}

function declaredBindingTypeNode(checker, declaration, identifier) {
  if (ts.isIdentifier(declaration.name)) return declaration.type;
  if (!ts.isObjectBindingPattern(declaration.name) || !declaration.type) {
    return declaration.type;
  }
  const element = declaration.name.elements.find((candidate) =>
    bindingNames(candidate.name).includes(identifier),
  );
  if (!element) return undefined;
  const propertyName = propertyNameText(element.propertyName ?? element.name);
  if (!propertyName) return undefined;
  const property = checker
    .getTypeFromTypeNode(declaration.type)
    .getProperty(propertyName);
  for (const propertyDeclaration of property?.declarations ?? []) {
    if (
      (ts.isPropertySignature(propertyDeclaration) ||
        ts.isPropertyDeclaration(propertyDeclaration) ||
        ts.isParameter(propertyDeclaration)) &&
      propertyDeclaration.type
    ) {
      return propertyDeclaration.type;
    }
  }
  return undefined;
}

function typeCanCarryOpenLabel(type) {
  if (
    (type.flags &
      (ts.TypeFlags.Any | ts.TypeFlags.Unknown | ts.TypeFlags.StringLike)) !==
    0
  ) {
    return true;
  }
  return Boolean(
    type.isUnion?.() &&
    type.types.some((member) => typeCanCarryOpenLabel(member)),
  );
}

function expressionStringMembers(checker, node, seen = new Set()) {
  const current = unwrapExpression(node);
  if (seen.has(current)) return new Set();
  seen.add(current);
  if (
    ts.isStringLiteral(current) ||
    ts.isNoSubstitutionTemplateLiteral(current)
  ) {
    return new Set([current.text]);
  }
  if (ts.isConditionalExpression(current)) {
    return new Set([
      ...expressionStringMembers(checker, current.whenTrue, seen),
      ...expressionStringMembers(checker, current.whenFalse, seen),
    ]);
  }
  if (ts.isCallExpression(current)) {
    const symbol = symbolIdentity(checker, current.expression);
    const declaration = symbol?.valueDeclaration ?? symbol?.declarations?.[0];
    if (declaration && ts.isFunctionLike(declaration)) {
      return new Set(
        functionReturnExpressions(declaration).flatMap((expression) => [
          ...expressionStringMembers(checker, expression, seen),
        ]),
      );
    }
  }
  if (ts.isIdentifier(current)) {
    const symbol = symbolIdentity(checker, current);
    const declaration = symbol?.valueDeclaration;
    if (ts.isVariableDeclaration(declaration) && declaration.initializer) {
      return expressionStringMembers(checker, declaration.initializer, seen);
    }
  }
  return new Set();
}

function symbolMatchesOwnerTypeRef(symbol, ownerTypeRefs) {
  if (!symbol || !Array.isArray(ownerTypeRefs)) return false;
  return ownerTypeRefs.some(
    (reference) =>
      reference &&
      symbol.getName() === reference.symbol &&
      (symbol.declarations ?? []).some(
        (declaration) =>
          relativePath(declaration.getSourceFile().fileName) ===
          reference.module_path,
      ),
  );
}

function typeHasOwnerTypeRefs(checker, type, ownerTypeRefs) {
  if (!Array.isArray(ownerTypeRefs) || ownerTypeRefs.length === 0) return false;
  const constituents = type.isUnion?.() ? type.types : [type];
  const concrete = constituents.filter(
    (constituent) =>
      (constituent.flags &
        (ts.TypeFlags.Null | ts.TypeFlags.Undefined | ts.TypeFlags.Void | ts.TypeFlags.Never)) ===
      0,
  );
  return (
    concrete.length > 0 &&
    concrete.every((constituent) => {
      const symbols = [constituent.aliasSymbol, constituent.symbol];
      if (typeof constituent.getSymbol === "function") {
        symbols.push(constituent.getSymbol());
      }
      return symbols.some((symbol) =>
        symbolMatchesOwnerTypeRef(symbol, ownerTypeRefs),
      );
    })
  );
}

function runOwnerZodObjectFields(expression) {
  let current = unwrapExpression(expression);
  while (ts.isCallExpression(current)) {
    if (
      ts.isPropertyAccessExpression(current.expression) &&
      current.expression.name.text === "object"
    ) {
      const argument = current.arguments[0]
        ? unwrapExpression(current.arguments[0])
        : null;
      return argument && ts.isObjectLiteralExpression(argument)
        ? argument
        : null;
    }
    if (ts.isPropertyAccessExpression(current.expression)) {
      current = unwrapExpression(current.expression.expression);
      continue;
    }
    return null;
  }
  return null;
}

function runOwnerNamedVariable(sourceFile, name) {
  let result = null;
  const visit = (node) => {
    if (
      !result &&
      ts.isVariableDeclaration(node) &&
      ts.isIdentifier(node.name) &&
      node.name.text === name
    ) {
      result = node;
    }
    if (!result) ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return result;
}

function runOwnerArrayUsesSchema(checker, expression, schemaDeclaration) {
  const schemaSymbol = symbolIdentity(checker, schemaDeclaration.name);
  if (!schemaSymbol) return false;
  let found = false;
  const visit = (node) => {
    if (
      !found &&
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression) &&
      node.expression.name.text === "array" &&
      node.arguments.some(
        (argument) => symbolIdentity(checker, argument) === schemaSymbol,
      )
    ) {
      found = true;
    }
    if (!found) ts.forEachChild(node, visit);
  };
  visit(expression);
  return found;
}

function runOwnerPayloadQueriesList(checker, typeNode, listSchemaDeclaration) {
  const listSchemaSymbol = symbolIdentity(checker, listSchemaDeclaration.name);
  if (!listSchemaSymbol) return false;
  let found = false;
  const visit = (node) => {
    if (
      !found &&
      ts.isTypeQueryNode(node) &&
      ts.isIdentifier(node.exprName) &&
      symbolIdentity(checker, node.exprName) === listSchemaSymbol
    ) {
      found = true;
    }
    if (!found) ts.forEachChild(node, visit);
  };
  visit(typeNode);
  return found;
}

function runOwnerSchemaRefIsValid(sourceFiles, checker, reference) {
  if (
    !reference ||
    typeof reference.module_path !== "string" ||
    typeof reference.schema_symbol !== "string" ||
    typeof reference.list_schema_symbol !== "string" ||
    typeof reference.payload_symbol !== "string" ||
    typeof reference.collection_field !== "string" ||
    typeof reference.status_field !== "string"
  ) {
    return false;
  }
  const sourceFile = sourceFiles.find(
    (candidate) => relativePath(candidate.fileName) === reference.module_path,
  );
  if (!sourceFile) return false;
  const schemaDeclaration = runOwnerNamedVariable(
    sourceFile,
    reference.schema_symbol,
  );
  const listSchemaDeclaration = runOwnerNamedVariable(
    sourceFile,
    reference.list_schema_symbol,
  );
  let payloadDeclaration = null;
  const findPayload = (node) => {
    if (
      !payloadDeclaration &&
      ts.isTypeAliasDeclaration(node) &&
      node.name.text === reference.payload_symbol
    ) {
      payloadDeclaration = node;
    }
    if (!payloadDeclaration) ts.forEachChild(node, findPayload);
  };
  findPayload(sourceFile);
  if (
    !schemaDeclaration?.initializer ||
    !listSchemaDeclaration?.initializer ||
    !payloadDeclaration ||
    (schemaDeclaration.parent.flags & ts.NodeFlags.Const) === 0 ||
    (listSchemaDeclaration.parent.flags & ts.NodeFlags.Const) === 0
  ) {
    return false;
  }
  const schemaObject = runOwnerZodObjectFields(schemaDeclaration.initializer);
  const listObject = runOwnerZodObjectFields(listSchemaDeclaration.initializer);
  const statusProperty = schemaObject?.properties.find(
    (property) =>
      ts.isPropertyAssignment(property) &&
      propertyNameText(property.name) === reference.status_field,
  );
  const collectionProperty = listObject?.properties.find(
    (property) =>
      ts.isPropertyAssignment(property) &&
      propertyNameText(property.name) === reference.collection_field,
  );
  return Boolean(
    statusProperty &&
      collectionProperty &&
      runOwnerArrayUsesSchema(
        checker,
        collectionProperty.initializer,
        schemaDeclaration,
      ) &&
      runOwnerPayloadQueriesList(
        checker,
        payloadDeclaration.type,
        listSchemaDeclaration,
      ),
  );
}

function declarationWithinRunOwnerSchema(declaration, reference, schemaDeclaration) {
  if (
    !ts.isPropertyAssignment(declaration) ||
    propertyNameText(declaration.name) !== reference.status_field ||
    relativePath(declaration.getSourceFile().fileName) !== reference.module_path
  ) {
    return false;
  }
  let current = declaration.parent;
  while (current) {
    if (
      ts.isVariableDeclaration(current) &&
      ts.isIdentifier(current.name) &&
      current.name.text === reference.schema_symbol
    ) {
      return current === schemaDeclaration;
    }
    current = current.parent;
  }
  return false;
}

function typeHasRunOwnerSchemaStatus(
  sourceFiles,
  checker,
  type,
  ownerSchemaRefs,
  proofCache,
) {
  if (!Array.isArray(ownerSchemaRefs) || ownerSchemaRefs.length === 0) return false;
  const constituents = type.isUnion?.() ? type.types : [type];
  const concrete = constituents.filter(
    (constituent) =>
      (constituent.flags &
        (ts.TypeFlags.Null | ts.TypeFlags.Undefined | ts.TypeFlags.Void | ts.TypeFlags.Never)) ===
      0,
  );
  return (
    concrete.length > 0 &&
    concrete.every((constituent) =>
      ownerSchemaRefs.some((reference) => {
        const cacheKey = JSON.stringify(reference);
        let proof = proofCache.get(cacheKey);
        if (proof === undefined) {
          const sourceFile = sourceFiles.find(
            (candidate) =>
              relativePath(candidate.fileName) === reference.module_path,
          );
          const schemaDeclaration = sourceFile
            ? runOwnerNamedVariable(sourceFile, reference.schema_symbol)
            : null;
          proof = schemaDeclaration &&
            runOwnerSchemaRefIsValid(sourceFiles, checker, reference)
            ? schemaDeclaration
            : null;
          proofCache.set(cacheKey, proof);
        }
        if (!proof) return false;
        const property = checker.getPropertyOfType(
          constituent,
          reference.status_field,
        );
        const declarations =
          property?.declarations ??
          (property?.valueDeclaration ? [property.valueDeclaration] : []);
        return declarations.some((declaration) =>
          declarationWithinRunOwnerSchema(declaration, reference, proof),
        );
      }),
    )
  );
}

function typeNodeHasOwnerTypeRefs(checker, typeNode, ownerTypeRefs, seen = new Set()) {
  if (!typeNode || seen.has(typeNode)) return false;
  seen.add(typeNode);
  if (ts.isParenthesizedTypeNode(typeNode)) {
    return typeNodeHasOwnerTypeRefs(
      checker,
      typeNode.type,
      ownerTypeRefs,
      seen,
    );
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    return symbolMatchesOwnerTypeRef(
      symbolIdentity(checker, typeNode.typeName),
      ownerTypeRefs,
    );
  }
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    return typeNodeHasOwnerTypeRefs(
      checker,
      typeNode.objectType,
      ownerTypeRefs,
      seen,
    );
  }
  if (ts.isTypeOperatorNode(typeNode)) {
    return typeNodeHasOwnerTypeRefs(
      checker,
      typeNode.type,
      ownerTypeRefs,
      seen,
    );
  }
  if (ts.isUnionTypeNode(typeNode)) {
    const concreteArms = typeNode.types.filter(
      (arm) =>
        !(
          (ts.isLiteralTypeNode(arm) && arm.literal.kind === ts.SyntaxKind.NullKeyword) ||
          arm.kind === ts.SyntaxKind.UndefinedKeyword
        ),
    );
    return (
      concreteArms.length > 0 &&
      concreteArms.every((arm) =>
        typeNodeHasOwnerTypeRefs(checker, arm, ownerTypeRefs, new Set(seen)),
      )
    );
  }
  return false;
}

function typeNodeSelectsOwnerField(
  checker,
  typeNode,
  ownerFields,
  ownerTypeRefs,
  seen = new Set(),
) {
  if (!typeNode || seen.has(typeNode)) return false;
  seen.add(typeNode);
  if (ts.isIndexedAccessTypeNode(typeNode)) {
    const indexType = checker.getTypeFromTypeNode(typeNode.indexType);
    const indexMembers = indexType.isUnion?.() ? indexType.types : [indexType];
    const selectsOwnerField = indexMembers.some(
      (member) =>
        (member.flags & ts.TypeFlags.StringLiteral) !== 0 &&
        ownerFields.includes(member.value),
    );
    if (
      selectsOwnerField &&
      typeNodeHasOwnerTypeRefs(
        checker,
        typeNode.objectType,
        ownerTypeRefs,
      )
    ) {
      return true;
    }
  }
  if (ts.isTypeReferenceNode(typeNode)) {
    const symbol = symbolIdentity(checker, typeNode.typeName);
    for (const declaration of symbol?.declarations ?? []) {
      if (
        ts.isTypeAliasDeclaration(declaration) &&
        typeNodeSelectsOwnerField(
          checker,
          declaration.type,
          ownerFields,
          ownerTypeRefs,
          seen,
        )
      ) {
        return true;
      }
    }
  }
  let found = false;
  ts.forEachChild(typeNode, (child) => {
    if (
      !found &&
      typeNodeSelectsOwnerField(
        checker,
        child,
        ownerFields,
        ownerTypeRefs,
        seen,
      )
    ) {
      found = true;
    }
  });
  return found;
}
function createRunStatusEvidence(sourceFiles, checker, contract) {
  if (contract?.kind !== "run_status_projection") return () => false;
  const ownerFields = contract.owner_fields;
  const ownerTypeRefs = contract.owner_type_refs;
  const ownerSchemaRefs = contract.owner_schema_refs ?? [];
  const ownerSchemaProofCache = new Map();
  const values = new Set();
  const functions = new Map();
  const capturedFunctions = new Set();
  const objectEntries = new Map();
  const variables = [];
  const assignments = [];
  const functionNodes = sourceFunctionNodes(sourceFiles);

  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isVariableDeclaration(node) || ts.isParameter(node)) variables.push(node);
      if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.EqualsToken
      ) {
        assignments.push(node);
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  const runOwnerTypeAt = (node) => {
    if (!node) return false;
    const type = checker.getTypeAtLocation(node);
    return (
      typeHasOwnerTypeRefs(checker, type, ownerTypeRefs) ||
      typeHasRunOwnerSchemaStatus(
        sourceFiles,
        checker,
        type,
        ownerSchemaRefs,
        ownerSchemaProofCache,
      )
    );
  };
  const directSource = (node) => {
    const current = unwrapExpression(node);
    if (
      ts.isPropertyAccessExpression(current) &&
      ownerFields.includes(current.name.text) &&
      runOwnerTypeAt(current.expression) &&
      typeCanCarryOpenLabel(checker.getTypeAtLocation(current))
    ) {
      return true;
    }
    if (
      ts.isElementAccessExpression(current) &&
      current.argumentExpression &&
      (ts.isStringLiteral(current.argumentExpression) ||
        ts.isNoSubstitutionTemplateLiteral(current.argumentExpression)) &&
      ownerFields.includes(current.argumentExpression.text) &&
      runOwnerTypeAt(current.expression) &&
      typeCanCarryOpenLabel(checker.getTypeAtLocation(current))
    ) {
      return true;
    }
    return false;
  };
  const bindingHasOwnerStatusType = (declaration, identifier) => {
    const declaredType = declaredBindingTypeNode(checker, declaration, identifier);
    if (
      typeNodeSelectsOwnerField(
        checker,
        declaredType,
        ownerFields,
        ownerTypeRefs,
      ) ||
      // An indexed status claim with an unresolved or fake owner is still a
      // suspect revival input; it cannot establish a valid generated owner.
      typeNodeClaimsOwnerField(
        checker,
        declaredType,
        ownerFields,
        ownerTypeRefs,
      )
    ) {
      return true;
    }
    if (ts.isVariableDeclaration(declaration) && declaration.initializer) {
      if (directSource(declaration.initializer)) return true;
      if (
        ts.isObjectBindingPattern(declaration.name) &&
        runOwnerTypeAt(declaration.initializer)
      ) {
        const element = declaration.name.elements.find((candidate) =>
          bindingNames(candidate.name).includes(identifier),
        );
        const field = element
          ? propertyNameText(element.propertyName ?? element.name)
          : null;
        if (
          field &&
          ownerFields.includes(field) &&
          typeCanCarryOpenLabel(checker.getTypeAtLocation(identifier))
        ) {
          return true;
        }
      }
    }
    return false;
  };
  for (const declaration of variables) {
    for (const identifier of bindingNames(declaration.name)) {
      if (bindingHasOwnerStatusType(declaration, identifier)) {
        const symbol = symbolIdentity(checker, identifier);
        if (symbol) values.add(symbol);
      }
    }
  }

  const expressionHasRunStatus = (node, seen = new Set()) => {
    if (!node) return false;
    const current = unwrapExpression(node);
    if (seen.has(current)) return false;
    seen.add(current);
    if (directSource(current)) return true;
    const symbol = symbolIdentity(checker, current);
    if (symbol && values.has(symbol)) return true;
    if (ts.isIdentifier(current) && (objectEntries.get(symbol)?.size ?? 0) > 0) {
      return true;
    }
    if (ts.isPropertyAccessExpression(current) || ts.isElementAccessExpression(current)) {
      const object = symbolIdentity(checker, current.expression);
      const property = ts.isPropertyAccessExpression(current)
        ? current.name.text
        : current.argumentExpression &&
            (ts.isStringLiteral(current.argumentExpression) ||
              ts.isNoSubstitutionTemplateLiteral(current.argumentExpression))
          ? current.argumentExpression.text
          : null;
      if (property && objectEntries.get(object)?.has(property)) return true;
    }
    if (ts.isCallExpression(current)) {
      const callee = symbolIdentity(checker, unwrapExpression(current.expression));
      if (callee && capturedFunctions.has(callee)) return true;
      const controls = callee ? functions.get(callee) : undefined;
      if (
        controls &&
        [...controls].some(
          (index) =>
            index >= 0 &&
            current.arguments[index] &&
            expressionHasRunStatus(current.arguments[index], seen),
        )
      ) {
        return true;
      }
    }
    if (ts.isFunctionLike(current)) return false;
    let found = false;
    ts.forEachChild(current, (child) => {
      if (!found && expressionHasRunStatus(child, seen)) found = true;
    });
    return found;
  };

  const functionReturnsRunStatus = (node) => {
    for (const returnNode of nodesInsideFunction(node).returns) {
      if (expressionHasRunStatus(returnNode.expression)) return true;
      for (
        let current = returnNode.parent;
        current && current !== node.body;
        current = current.parent
      ) {
        if (
          (ts.isIfStatement(current) || ts.isSwitchStatement(current)) &&
          expressionHasRunStatus(current.expression)
        ) {
          return true;
        }
      }
    }
    return Boolean(node.body && !ts.isBlock(node.body) && expressionHasRunStatus(node.body));
  };

  let changed = true;
  while (changed) {
    changed = false;
    for (const node of functionNodes) {
      const symbol = functionSymbol(checker, node);
      if (!symbol) continue;
      const { dependenciesOf, parameters } = parameterDependencies(checker, node);
      const returnDependencies = new Set();
      for (const expression of functionReturnExpressions(node)) {
        for (const dependency of dependenciesOf(expression)) returnDependencies.add(dependency);
      }
      const controlledParameters = new Set(
        directProjectionControls(checker, node).parameters.map((parameter) =>
          symbolIdentity(checker, bindingNames(parameter.name)[0]),
        ),
      );
      const indexes = new Set();
      for (const [parameterSymbol, parameter] of parameters) {
        if (returnDependencies.has(parameterSymbol) || controlledParameters.has(parameterSymbol)) {
          const index = node.parameters.indexOf(parameter);
          if (index >= 0) indexes.add(index);
        }
      }
      if (indexes.size > 0) {
        const prior = functions.get(symbol) ?? new Set();
        const next = new Set([...prior, ...indexes]);
        if (next.size !== prior.size) {
          functions.set(symbol, next);
          changed = true;
        }
      }
      if (functionReturnsRunStatus(node) && !capturedFunctions.has(symbol)) {
        capturedFunctions.add(symbol);
        changed = true;
      }
    }
    for (const declaration of variables) {
      if (declaration.initializer && expressionHasRunStatus(declaration.initializer)) {
        changed = addBindingSymbols(checker, declaration.name, values) || changed;
      }
    }
    for (const assignment of assignments) {
      if (!expressionHasRunStatus(assignment.right)) continue;
      const left = unwrapExpression(assignment.left);
      if (ts.isIdentifier(left)) {
        changed = addBindingSymbols(checker, left, values) || changed;
      } else if (ts.isPropertyAccessExpression(left)) {
        const object = symbolIdentity(checker, left.expression);
        if (object) {
          const properties = objectEntries.get(object) ?? new Set();
          if (!properties.has(left.name.text)) {
            properties.add(left.name.text);
            objectEntries.set(object, properties);
            changed = true;
          }
        }
      } else if (
        ts.isElementAccessExpression(left) &&
        left.argumentExpression &&
        (ts.isStringLiteral(left.argumentExpression) ||
          ts.isNoSubstitutionTemplateLiteral(left.argumentExpression))
      ) {
        const object = symbolIdentity(checker, left.expression);
        if (object) {
          const properties = objectEntries.get(object) ?? new Set();
          if (!properties.has(left.argumentExpression.text)) {
            properties.add(left.argumentExpression.text);
            objectEntries.set(object, properties);
            changed = true;
          }
        }
      }
    }
  }
  expressionHasRunStatus.isDirectSource = directSource;
  expressionHasRunStatus.isOwnerTypeNode = (typeNode) =>
    typeNodeSelectsOwnerField(
      checker,
      typeNode,
      ownerFields,
      ownerTypeRefs,
    ) ||
    typeNodeClaimsOwnerField(
      checker,
      typeNode,
      ownerFields,
      ownerTypeRefs,
    );
  return expressionHasRunStatus;
}
function createUnverifiedIndexedStatusEvidence(sourceFiles, checker, contract) {
  if (contract?.kind !== "unverified_indexed_status_projection") return () => false;
  const ownerFields = contract.owner_fields;
  const ownerTypeRefs = contract.owner_type_refs;
  const values = new Set();
  const objectProperties = new Map();
  const variables = [];
  const assignments = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isVariableDeclaration(node) || ts.isParameter(node)) {
        variables.push(node);
        for (const identifier of bindingNames(node.name)) {
          const declaredType = declaredBindingTypeNode(checker, node, identifier);
          if (typeNodeClaimsNonCanonicalOwnerField(checker, declaredType, ownerFields, ownerTypeRefs)) {
            const symbol = symbolIdentity(checker, identifier);
            if (symbol) values.add(symbol);
          }
        }
      }
      if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) assignments.push(node);
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  const expressionIsUnverified = (node, seen = new Set()) => {
    if (!node) return false;
    const current = unwrapExpression(node);
    if (seen.has(current)) return false;
    seen.add(current);
    const symbol = symbolIdentity(checker, current);
    if (symbol && values.has(symbol)) return true;
    if (ts.isPropertyAccessExpression(current)) {
      const object = symbolIdentity(checker, current.expression);
      if (object && objectProperties.get(object)?.has(current.name.text)) return true;
    }
    if (ts.isElementAccessExpression(current) && current.argumentExpression &&
        (ts.isStringLiteral(current.argumentExpression) || ts.isNoSubstitutionTemplateLiteral(current.argumentExpression))) {
      const object = symbolIdentity(checker, current.expression);
      if (object && objectProperties.get(object)?.has(current.argumentExpression.text)) return true;
    }
    if (ts.isFunctionLike(current)) return false;
    let found=false;
    ts.forEachChild(current, (child) => {
      if (!found && expressionIsUnverified(child, seen)) found=true;
    });
    return found;
  };
  let changed=true;
  while (changed) {
    changed=false;
    for (const declaration of variables) {
      if (declaration.initializer && expressionIsUnverified(declaration.initializer)) {
        changed=addBindingSymbols(checker, declaration.name, values) || changed;
      }
    }
    for (const assignment of assignments) {
      if (!expressionIsUnverified(assignment.right)) continue;
      const left=unwrapExpression(assignment.left);
      if (ts.isIdentifier(left)) {
        changed=addBindingSymbols(checker, left, values) || changed;
      } else if (ts.isPropertyAccessExpression(left)) {
        const object=symbolIdentity(checker, left.expression);
        if (object) {
          const properties=objectProperties.get(object) ?? new Set();
          if (!properties.has(left.name.text)) {
            properties.add(left.name.text); objectProperties.set(object, properties); changed=true;
          }
        }
      } else if (ts.isElementAccessExpression(left) && left.argumentExpression &&
          (ts.isStringLiteral(left.argumentExpression) || ts.isNoSubstitutionTemplateLiteral(left.argumentExpression))) {
        const object=symbolIdentity(checker, left.expression);
        if (object) {
          const properties=objectProperties.get(object) ?? new Set();
          if (!properties.has(left.argumentExpression.text)) {
            properties.add(left.argumentExpression.text); objectProperties.set(object, properties); changed=true;
          }
        }
      }
    }
  }
  expressionIsUnverified.isOwnerTypeNode = (typeNode) =>
    typeNodeClaimsNonCanonicalOwnerField(
      checker,
      typeNode,
      ownerFields,
      ownerTypeRefs,
    );
  return expressionIsUnverified;
}

function isConstVariableDeclaration(declaration) {
  return (
    ts.isVariableDeclaration(declaration) &&
    ts.isVariableDeclarationList(declaration.parent) &&
    (declaration.parent.flags & ts.NodeFlags.Const) !== 0
  );
}

function valueSymbolThroughConstAliases(checker, node, seen = new Set()) {
  let symbol = symbolIdentity(checker, unwrapExpression(node));
  if (!symbol || seen.has(symbol)) return symbol;
  seen.add(symbol);
  const declaration = symbol.valueDeclaration ?? symbol.declarations?.[0];
  if (
    declaration &&
    isConstVariableDeclaration(declaration) &&
    declaration.initializer
  ) {
    const initializer = unwrapExpression(declaration.initializer);
    if (
      ts.isIdentifier(initializer) ||
      ts.isPropertyAccessExpression(initializer) ||
      ts.isElementAccessExpression(initializer)
    ) {
      const target = symbolIdentity(checker, initializer);
      if (target && target !== symbol) {
        symbol = valueSymbolThroughConstAliases(checker, initializer, seen);
      }
    }
  }
  return symbol;
}

function jsxTagName(checker, node) {
  let current = node;
  while (
    current &&
    !ts.isJsxOpeningElement(current) &&
    !ts.isJsxSelfClosingElement(current)
  ) {
    current = current.parent;
  }
  if (!current) return "";
  const symbol = valueSymbolThroughConstAliases(checker, current.tagName);
  return symbol?.name ?? current.tagName.getText(current.getSourceFile());
}

function resolvedObjectPropertyNames(checker, expression, seen = new Set()) {
  const current = unwrapExpression(expression);
  if (ts.isObjectLiteralExpression(current)) {
    const names = new Set();
    for (const property of current.properties) {
      if (ts.isSpreadAssignment(property)) {
        for (const name of resolvedObjectPropertyNames(
          checker,
          property.expression,
          seen,
        )) {
          names.add(name);
        }
      } else if (ts.isPropertyAssignment(property)) {
        const name = propertyNameText(property.name);
        if (name) names.add(name);
      } else if (ts.isShorthandPropertyAssignment(property)) {
        names.add(property.name.text);
      } else {
        const name = propertyNameText(property.name);
        if (name) names.add(name);
      }
    }
    return names;
  }
  if (
    !ts.isIdentifier(current) &&
    !ts.isPropertyAccessExpression(current) &&
    !ts.isElementAccessExpression(current)
  ) {
    return new Set();
  }
  const symbol = symbolIdentity(checker, current);
  if (!symbol || seen.has(symbol)) return new Set();
  seen.add(symbol);
  const names = new Set();
  for (const declaration of symbol.declarations ?? []) {
    if (isConstVariableDeclaration(declaration) && declaration.initializer) {
      for (const name of resolvedObjectPropertyNames(
        checker,
        declaration.initializer,
        seen,
      )) {
        names.add(name);
      }
    }
  }
  return names;
}

function glyphIntentSink(contract, node, attributeName, checker, projected) {
  if (jsxTagName(checker, node) !== contract.component) return false;
  if (contract.direct_props?.includes(attributeName)) return true;
  return projected && contract.projected_presentation_props?.includes(attributeName);
}

function glyphIntentPropType(checker, expression, contract) {
  const type = checker.getTypeAtLocation(expression);
  return (contract.direct_props ?? []).some((property) =>
    checker.getPropertyOfType(type, property),
  );
}

function collectAuthoredProjectionRevivals(
  sourceFiles,
  protectedDefinitions,
  pathOf,
  checker,
  governedPaths,
  runStatusEvidence,
  unverifiedStatusEvidence,
) {
  const descriptors = Array.isArray(protectedDefinitions)
    ? protectedDefinitions
    : [];
  const revivalDescriptors = descriptors.filter(
    (descriptor) => descriptor.revivalContract,
  );

  const functions = sourceFunctionNodes(sourceFiles);
  const projectedFunctions = new Map();
  const transparentFunctions = new Map();
  const authorizedFunctions = new Set();
  const projectedValues = new Set();
  const ownerValues = new Set();
  const objectEntries = new Map();
  const variableNodes = [];
  const assignmentNodes = [];
  const parameterNodes = [];
  const objectLiteralNodes = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isVariableDeclaration(node)) variableNodes.push(node);
      if (ts.isParameter(node)) parameterNodes.push(node);
      if (ts.isObjectLiteralExpression(node)) objectLiteralNodes.push(node);
      if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.EqualsToken
      ) {
        assignmentNodes.push(node);
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  for (const node of [...parameterNodes, ...variableNodes]) {
    for (const identifier of bindingNames(node.name)) {
      const bindingType = declaredBindingTypeNode(checker, node, identifier);
      if (!hasIndexedAccessType(checker, bindingType)) continue;
      const relative = relativePath(identifier.getSourceFile().fileName);
      const runOwnerType =
        typeof runStatusEvidence.isOwnerTypeNode === "function" &&
        runStatusEvidence.isOwnerTypeNode(bindingType);
      const unverifiedOwnerPath = revivalDescriptors.some(
        (descriptor) =>
          descriptor.revivalContract?.kind ===
            "unverified_indexed_status_projection" &&
          descriptor.paths.includes(relative),
      );
      const unverifiedOwnerType =
        unverifiedOwnerPath &&
        typeof unverifiedStatusEvidence.isOwnerTypeNode === "function" &&
        unverifiedStatusEvidence.isOwnerTypeNode(bindingType);
      if (!runOwnerType && !unverifiedOwnerType) continue;
      if (!typeCanCarryOpenLabel(checker.getTypeAtLocation(identifier))) {
        continue;
      }
      const symbol = symbolIdentity(checker, identifier);
      if (symbol) ownerValues.add(symbol);
    }
  }

  const expressionIsOwnerDerived = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (
      typeof runStatusEvidence.isDirectSource === "function" &&
      runStatusEvidence.isDirectSource(current)
    ) {
      return true;
    }
    if (seen.has(current)) return false;
    seen.add(current);
    const symbol = symbolIdentity(checker, current);
    if (symbol && ownerValues.has(symbol)) return true;
    if (ts.isPropertyAccessExpression(current)) {
      if (
        symbolDeclarationsResolveUnder(
          symbolIdentity(checker, current.name),
          "packages/runtime-api-client/",
        ) &&
        typeCanCarryOpenLabel(checker.getTypeAtLocation(current))
      ) {
        return true;
      }
      return expressionIsOwnerDerived(current.expression, seen);
    }
    if (ts.isElementAccessExpression(current)) {
      return (
        expressionIsOwnerDerived(current.expression, seen) ||
        Boolean(
          current.argumentExpression &&
          expressionIsOwnerDerived(current.argumentExpression, seen),
        )
      );
    }
    if (ts.isConditionalExpression(current)) {
      return (
        expressionIsOwnerDerived(current.condition, seen) ||
        expressionIsOwnerDerived(current.whenTrue, seen) ||
        expressionIsOwnerDerived(current.whenFalse, seen)
      );
    }
    if (ts.isBinaryExpression(current)) {
      return (
        expressionIsOwnerDerived(current.left, seen) ||
        expressionIsOwnerDerived(current.right, seen)
      );
    }
    if (
      ts.isPrefixUnaryExpression(current) ||
      ts.isPostfixUnaryExpression(current)
    ) {
      return expressionIsOwnerDerived(current.operand, seen);
    }
    if (
      ts.isAwaitExpression(current) ||
      ts.isYieldExpression(current) ||
      ts.isSpreadElement(current)
    ) {
      return Boolean(
        current.expression &&
        expressionIsOwnerDerived(current.expression, seen),
      );
    }
    if (ts.isArrayLiteralExpression(current)) {
      return current.elements.some((element) =>
        expressionIsOwnerDerived(element, seen),
      );
    }
    if (ts.isObjectLiteralExpression(current)) {
      return current.properties.some((property) => {
        if (ts.isPropertyAssignment(property)) {
          return expressionIsOwnerDerived(property.initializer, seen);
        }
        if (ts.isShorthandPropertyAssignment(property)) {
          return expressionIsOwnerDerived(property.name, seen);
        }
        if (ts.isSpreadAssignment(property)) {
          return expressionIsOwnerDerived(property.expression, seen);
        }
        return false;
      });
    }
    return false;
  };

  let ownerChanged = true;
  while (ownerChanged) {
    ownerChanged = false;
    for (const node of variableNodes) {
      if (node.initializer && expressionIsOwnerDerived(node.initializer)) {
        ownerChanged =
          addBindingSymbols(checker, node.name, ownerValues) || ownerChanged;
      }
    }
    for (const node of assignmentNodes) {
      const left = unwrapExpression(node.left);
      if (ts.isIdentifier(left) && expressionIsOwnerDerived(node.right)) {
        ownerChanged =
          addBindingSymbols(checker, left, ownerValues) || ownerChanged;
      }
      const property = objectPropertyTarget(left);
      if (
        property?.object &&
        expressionIsOwnerDerived(node.right) &&
        !ownerValues.has(property.object)
      ) {
        ownerValues.add(property.object);
        ownerChanged = true;
      }
    }
  }

  for (const node of functions) {
    const symbol = functionSymbol(checker, node);
    if (!symbol) continue;
    const parameterSymbols = node.parameters.map((parameter) => {
      const names = bindingNames(parameter.name);
      return names.length === 1 ? symbolIdentity(checker, names[0]) : undefined;
    });
    const returned = functionReturnExpressions(node).map((expression) =>
      unwrapExpression(expression),
    );
    if (returned.length > 0) {
      const index = parameterSymbols.findIndex(
        (parameterSymbol) =>
          parameterSymbol &&
          returned.every(
            (expression) =>
              ts.isIdentifier(expression) &&
              symbolIdentity(checker, expression) === parameterSymbol,
          ),
      );
      if (index >= 0) transparentFunctions.set(symbol, new Set([index]));
    }
    const { controls, parameters } = directProjectionControls(checker, node);
    const authorized =
      controls.size > 0 &&
      isAuthorizedBadgeToneProjection(checker, node, parameters, governedPaths);
    if (authorized) authorizedFunctions.add(symbol);
    if (controls.size > 0 && !authorized) {
      projectedFunctions.set(
        symbol,
        new Set(
          parameters
            .map((parameter) => node.parameters.indexOf(parameter))
            .filter((index) => index >= 0),
        ),
      );
    }
  }

  const copyFunctionSummarySymbols = (target, source) => {
    if (!target || !source || target === source) return false;
    if (authorizedFunctions.has(source) && !authorizedFunctions.has(target)) {
      authorizedFunctions.add(target);
      return true;
    }
    for (const summaries of [projectedFunctions, transparentFunctions]) {
      const sourceSummary = summaries.get(source);
      if (sourceSummary && !summaries.has(target)) {
        summaries.set(target, new Set(sourceSummary));
        return true;
      }
    }
    return false;
  };
  const copyFunctionSummary = (targetNode, sourceNode) =>
    copyFunctionSummarySymbols(
      symbolIdentity(checker, targetNode),
      symbolIdentity(checker, unwrapExpression(sourceNode)),
    );
  const stableBindingKey = (node) => {
    const symbol = symbolIdentity(checker, unwrapExpression(node));
    const declaration = symbol?.valueDeclaration ?? symbol?.declarations?.[0];
    return declaration
      ? `${declaration.getSourceFile().fileName}:${declaration.pos}:${declaration.end}:${symbol.name}`
      : undefined;
  };
  const objectFunctionSources = new Map();
  const propertySourceRelations = [];
  const spreadSourceRelations = [];
  const objectAliasRelations = [];
  const propertyReference = (node) => {
    const current = unwrapExpression(node);
    if (ts.isPropertyAccessExpression(current)) {
      return {
        name: current.name.text,
        object: stableBindingKey(current.expression),
      };
    }
    if (
      ts.isElementAccessExpression(current) &&
      current.argumentExpression &&
      (ts.isStringLiteral(current.argumentExpression) ||
        ts.isNoSubstitutionTemplateLiteral(current.argumentExpression))
    ) {
      return {
        name: current.argumentExpression.text,
        object: stableBindingKey(current.expression),
      };
    }
    return null;
  };
  const objectLiteralOwner = (objectLiteral) => {
    let current = objectLiteral;
    while (
      current.parent &&
      (ts.isParenthesizedExpression(current.parent) ||
        ts.isAsExpression(current.parent) ||
        ts.isSatisfiesExpression(current.parent))
    ) {
      current = current.parent;
    }
    return ts.isVariableDeclaration(current.parent) &&
      current.parent.initializer === current &&
      ts.isIdentifier(current.parent.name)
      ? stableBindingKey(current.parent.name)
      : undefined;
  };
  for (const objectLiteral of objectLiteralNodes) {
    const target = objectLiteralOwner(objectLiteral);
    if (!target) continue;
    for (const property of objectLiteral.properties) {
      if (ts.isShorthandPropertyAssignment(property)) {
        propertySourceRelations.push({
          name: property.name.text,
          sourceSymbol: checker.getShorthandAssignmentValueSymbol(property),
          target,
        });
      }
      if (ts.isPropertyAssignment(property)) {
        const name = propertyNameText(property.name);
        if (name) {
          propertySourceRelations.push({
            name,
            sourceExpression: property.initializer,
            target,
          });
        }
      }
      if (ts.isSpreadAssignment(property)) {
        spreadSourceRelations.push({
          source: stableBindingKey(property.expression),
          target,
        });
      }
    }
  }
  for (const variable of variableNodes) {
    if (!variable.initializer || !ts.isIdentifier(variable.name)) continue;
    objectAliasRelations.push({
      source: stableBindingKey(variable.initializer),
      target: stableBindingKey(variable.name),
    });
  }
  for (const assignment of assignmentNodes) {
    const left = unwrapExpression(assignment.left);
    const property = propertyReference(left);
    if (property?.object) {
      propertySourceRelations.push({
        name: property.name,
        sourceExpression: assignment.right,
        target: property.object,
      });
    }
  }
  const sourceFunctionSymbol = (node) => {
    const property = propertyReference(node);
    if (property?.object) {
      const source = objectFunctionSources
        .get(property.object)
        ?.get(property.name);
      if (source) return source;
    }
    return symbolIdentity(checker, unwrapExpression(node));
  };
  const setObjectFunctionSource = (target, name, source) => {
    if (!target || !source) return false;
    const entries = objectFunctionSources.get(target) ?? new Map();
    if (entries.has(name)) return false;
    entries.set(name, source);
    objectFunctionSources.set(target, entries);
    return true;
  };
  let objectSourceChanged = true;
  while (objectSourceChanged) {
    objectSourceChanged = false;
    for (const relation of propertySourceRelations) {
      objectSourceChanged =
        setObjectFunctionSource(
          relation.target,
          relation.name,
          relation.sourceSymbol ??
            sourceFunctionSymbol(relation.sourceExpression),
        ) || objectSourceChanged;
    }
    for (const relation of [
      ...spreadSourceRelations,
      ...objectAliasRelations,
    ]) {
      for (const [name, source] of objectFunctionSources.get(relation.source) ??
        []) {
        objectSourceChanged =
          setObjectFunctionSource(relation.target, name, source) ||
          objectSourceChanged;
      }
    }
  }
  let functionAliasChanged = true;
  while (functionAliasChanged) {
    functionAliasChanged = false;
    for (const node of variableNodes) {
      if (!node.initializer || !ts.isIdentifier(node.name)) continue;
      functionAliasChanged =
        copyFunctionSummary(node.name, node.initializer) ||
        functionAliasChanged;
    }
    for (const node of assignmentNodes) {
      const left = unwrapExpression(node.left);
      if (!ts.isIdentifier(left)) continue;
      functionAliasChanged =
        copyFunctionSummary(left, node.right) || functionAliasChanged;
    }
  }

  const hasOwnerControlledProjection = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return false;
    seen.add(current);
    if (
      ts.isConditionalExpression(current) &&
      expressionIsOwnerDerived(current.condition)
    ) {
      return true;
    }
    if (
      ts.isElementAccessExpression(current) &&
      current.argumentExpression &&
      expressionIsOwnerDerived(current.argumentExpression)
    ) {
      return true;
    }
    if (
      ts.isBinaryExpression(current) &&
      (LOGICAL_CONTROL_OPERATORS.has(current.operatorToken.kind) ||
        [
          ts.SyntaxKind.EqualsEqualsToken,
          ts.SyntaxKind.EqualsEqualsEqualsToken,
          ts.SyntaxKind.ExclamationEqualsToken,
          ts.SyntaxKind.ExclamationEqualsEqualsToken,
          ts.SyntaxKind.GreaterThanToken,
          ts.SyntaxKind.GreaterThanEqualsToken,
          ts.SyntaxKind.LessThanToken,
          ts.SyntaxKind.LessThanEqualsToken,
        ].includes(current.operatorToken.kind)) &&
      (expressionIsOwnerDerived(current.left) ||
        expressionIsOwnerDerived(current.right))
    ) {
      return true;
    }
    if (
      (ts.isPrefixUnaryExpression(current) ||
        ts.isPostfixUnaryExpression(current)) &&
      expressionIsOwnerDerived(current.operand)
    ) {
      return true;
    }
    if (
      ts.isCallExpression(current) &&
      !symbolIdentity(checker, current.expression) &&
      (expressionIsOwnerDerived(current.expression) ||
        current.arguments.some((argument) =>
          expressionIsOwnerDerived(argument),
        ))
    ) {
      return true;
    }
    let found = false;
    ts.forEachChild(current, (child) => {
      if (!found && hasOwnerControlledProjection(child, seen)) found = true;
    });
    return found;
  };

  function objectPropertyTarget(node) {
    const current = unwrapExpression(node);
    if (ts.isPropertyAccessExpression(current)) {
      return {
        name: current.name.text,
        object: symbolIdentity(checker, current.expression),
      };
    }
    if (
      ts.isElementAccessExpression(current) &&
      current.argumentExpression &&
      (ts.isStringLiteral(current.argumentExpression) ||
        ts.isNoSubstitutionTemplateLiteral(current.argumentExpression))
    ) {
      return {
        name: current.argumentExpression.text,
        object: symbolIdentity(checker, current.expression),
      };
    }
    return null;
  }

  const expressionIsProjected = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return false;
    seen.add(current);
    const symbol = symbolIdentity(checker, current);
    if (symbol && projectedValues.has(symbol)) return true;
    if (hasOwnerControlledProjection(current)) return true;
    if (ts.isCallExpression(current)) {
      const callee = sourceFunctionSymbol(current.expression);
      let controls =
        projectedFunctions.get(callee) ?? transparentFunctions.get(callee);
      if (
        !controls &&
        callee &&
        ["Boolean", "Number", "String"].includes(callee.name) &&
        (callee.declarations ?? []).length > 0 &&
        (callee.declarations ?? []).every((declaration) =>
          /\/typescript\/lib\/lib\.[^/]+\.d\.ts$/u.test(
            declaration.getSourceFile().fileName,
          ),
        )
      ) {
        controls = new Set([0]);
      }
      if (!controls) return false;
      if (controls.has(-1)) return true;
      return [...controls].some((index) => {
        const argument = current.arguments[index];
        return Boolean(
          argument &&
          (expressionIsOwnerDerived(argument) ||
            expressionIsProjected(argument, seen)),
        );
      });
    }
    if (
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      const property = objectPropertyTarget(current);
      if (
        property?.object &&
        objectEntries.get(property.object)?.has(property.name)
      ) {
        return true;
      }
      return (
        expressionIsProjected(current.expression, seen) ||
        (ts.isElementAccessExpression(current) &&
          Boolean(
            current.argumentExpression &&
            expressionIsProjected(current.argumentExpression, seen),
          ))
      );
    }
    if (ts.isConditionalExpression(current)) {
      return (
        expressionIsProjected(current.condition, seen) ||
        expressionIsProjected(current.whenTrue, seen) ||
        expressionIsProjected(current.whenFalse, seen)
      );
    }
    if (ts.isBinaryExpression(current)) {
      return (
        expressionIsProjected(current.left, seen) ||
        expressionIsProjected(current.right, seen)
      );
    }
    if (
      ts.isPrefixUnaryExpression(current) ||
      ts.isPostfixUnaryExpression(current)
    ) {
      return expressionIsProjected(current.operand, seen);
    }
    if (
      ts.isAwaitExpression(current) ||
      ts.isYieldExpression(current) ||
      ts.isSpreadElement(current)
    ) {
      return Boolean(
        current.expression && expressionIsProjected(current.expression, seen),
      );
    }
    if (ts.isArrayLiteralExpression(current)) {
      return current.elements.some((element) =>
        expressionIsProjected(element, seen),
      );
    }
    if (ts.isObjectLiteralExpression(current)) {
      return current.properties.some((property) => {
        if (ts.isPropertyAssignment(property)) {
          return expressionIsProjected(property.initializer, seen);
        }
        if (ts.isShorthandPropertyAssignment(property)) {
          return expressionIsProjected(property.name, seen);
        }
        if (ts.isSpreadAssignment(property)) {
          return expressionIsProjected(property.expression, seen);
        }
        return false;
      });
    }
    return false;
  };

  const projectedObjectEntries = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return new Set();
    seen.add(current);
    if (
      ts.isIdentifier(current) ||
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      return new Set(objectEntries.get(symbolIdentity(checker, current)) ?? []);
    }
    if (!ts.isObjectLiteralExpression(current)) return new Set();
    const entries = new Set();
    for (const property of current.properties) {
      if (ts.isSpreadAssignment(property)) {
        for (const entry of projectedObjectEntries(property.expression, seen)) {
          entries.add(entry);
        }
      }
      if (
        ts.isPropertyAssignment(property) &&
        (expressionIsProjected(property.initializer) ||
          expressionIsOwnerDerived(property.initializer))
      ) {
        const name = propertyNameText(property.name);
        if (name) entries.add(name);
      }
      if (
        ts.isShorthandPropertyAssignment(property) &&
        (expressionIsProjected(property.name) ||
          expressionIsOwnerDerived(property.name))
      ) {
        entries.add(property.name.text);
      }
    }
    return entries;
  };

  let changed = true;
  while (changed) {
    changed = false;
    for (const node of variableNodes) {
      if (!node.initializer) continue;
      if (expressionIsProjected(node.initializer)) {
        changed =
          addBindingSymbols(checker, node.name, projectedValues) || changed;
      }
      const entries = projectedObjectEntries(node.initializer);
      for (const identifier of bindingNames(node.name)) {
        const symbol = symbolIdentity(checker, identifier);
        if (!symbol || entries.size === 0) continue;
        const current = objectEntries.get(symbol) ?? new Set();
        const next = new Set([...current, ...entries]);
        if (next.size !== current.size) {
          objectEntries.set(symbol, next);
          changed = true;
        }
      }
    }
    for (const node of assignmentNodes) {
      const left = unwrapExpression(node.left);
      if (ts.isIdentifier(left) && expressionIsProjected(node.right)) {
        changed = addBindingSymbols(checker, left, projectedValues) || changed;
      }
      if (ts.isIdentifier(left)) {
        const symbol = symbolIdentity(checker, left);
        const entries = projectedObjectEntries(node.right);
        if (symbol && entries.size > 0) {
          const current = objectEntries.get(symbol) ?? new Set();
          const next = new Set([...current, ...entries]);
          if (next.size !== current.size) {
            objectEntries.set(symbol, next);
            changed = true;
          }
        }
      }
      const property = objectPropertyTarget(left);
      if (
        property?.object &&
        (expressionIsProjected(node.right) ||
          expressionIsOwnerDerived(node.right))
      ) {
        const current = objectEntries.get(property.object) ?? new Set();
        if (!current.has(property.name)) {
          objectEntries.set(
            property.object,
            new Set([...current, property.name]),
          );
          changed = true;
        }
      }
    }
    for (const node of functions) {
      const symbol = functionSymbol(checker, node);
      if (
        symbol &&
        !authorizedFunctions.has(symbol) &&
        !projectedFunctions.has(symbol) &&
        functionReturnExpressions(node).some((expression) =>
          expressionIsProjected(expression),
        )
      ) {
        projectedFunctions.set(symbol, new Set([-1]));
        changed = true;
      }
    }
  }

  const revivals = [];
  const addRevival = (sourceFile, node, evidence = {}) => {
    const relative = pathOf(sourceFile);
    for (const descriptor of revivalDescriptors) {
      const contract = descriptor.revivalContract;
      if (contract?.kind === "run_status_projection" && !evidence.runStatus) continue;
      if (contract?.kind === "glyph_intent_sink" && !evidence.glyphSink) continue;
      if (
        contract?.kind === "unverified_indexed_status_projection" &&
        (!evidence.unverifiedStatus || !descriptor.paths.includes(relative))
      ) {
        continue;
      }
      revivals.push({
        candidateId: descriptor.candidateId,
        path: relative,
        line: lineOf(sourceFile, node),
      });
    }
  };
  const projectedPresentationSink = (attributeName, expression) => {
    if (!PRESENTATION_SINK_ATTRIBUTES.has(attributeName)) return false;
    if (
      !expressionIsProjected(expression) &&
      !expressionIsOwnerDerived(expression)
    ) {
      return false;
    }
    if (attributeName !== "className") return true;
    const members = expressionStringMembers(checker, expression);
    return members.size === 0 || !isLayoutOnlyClassVocabulary(members);
  };
  const containsJsx = (node) => {
    let found = false;
    const visit = (current) => {
      if (
        ts.isJsxElement(current) ||
        ts.isJsxSelfClosingElement(current) ||
        ts.isJsxFragment(current)
      ) {
        found = true;
        return;
      }
      ts.forEachChild(current, visit);
    };
    visit(node);
    return found;
  };
  const isNonStringScalar = (node) => {
    const type = checker.getTypeAtLocation(node);
    const members = type.isUnion?.() ? type.types : [type];
    const scalarFlags =
      ts.TypeFlags.BooleanLike |
      ts.TypeFlags.NumberLike |
      ts.TypeFlags.BigIntLike |
      ts.TypeFlags.Null |
      ts.TypeFlags.Undefined;
    return (
      members.length > 0 &&
      members.every((member) => (member.flags & scalarFlags) !== 0)
    );
  };
  const isReturnedValue = (node) => {
    let current = node;
    while (
      current.parent &&
      (ts.isParenthesizedExpression(current.parent) ||
        ts.isAsExpression(current.parent) ||
        ts.isTypeAssertionExpression(current.parent) ||
        ts.isNonNullExpression(current.parent) ||
        ts.isSatisfiesExpression(current.parent))
    ) {
      current = current.parent;
    }
    return (
      ts.isReturnStatement(current.parent) ||
      (ts.isFunctionLike(current.parent) && current.parent.body === current)
    );
  };
  const controlledSubtreeHasLifecycleEffect = (node) => {
    let found = false;
    const visit = (current) => {
      if (current !== node && ts.isFunctionLike(current)) return;
      if (
        ts.isJsxElement(current) ||
        ts.isJsxSelfClosingElement(current) ||
        ts.isJsxFragment(current) ||
        ts.isThrowStatement(current) ||
        ts.isBreakStatement(current) ||
        ts.isContinueStatement(current) ||
        ((ts.isPrefixUnaryExpression(current) ||
          ts.isPostfixUnaryExpression(current)) &&
          [ts.SyntaxKind.PlusPlusToken, ts.SyntaxKind.MinusMinusToken].includes(
            current.operator,
          )) ||
        (ts.isReturnStatement(current) &&
          current.expression &&
          (containsJsx(current.expression) ||
            isNonStringScalar(current.expression)))
      ) {
        found = true;
        return;
      }
      ts.forEachChild(current, visit);
    };
    visit(node);
    return found;
  };
  const branchControlIsLifecycle = (node) => {
    if (ts.isConditionalExpression(node)) {
      return (
        containsJsx(node.whenTrue) ||
        containsJsx(node.whenFalse) ||
        (isReturnedValue(node) &&
          isNonStringScalar(node.whenTrue) &&
          isNonStringScalar(node.whenFalse) &&
          node.whenTrue.getText(node.getSourceFile()) !==
            node.whenFalse.getText(node.getSourceFile()))
      );
    }
    if (ts.isIfStatement(node)) {
      return (
        controlledSubtreeHasLifecycleEffect(node.thenStatement) ||
        Boolean(
          node.elseStatement &&
          controlledSubtreeHasLifecycleEffect(node.elseStatement),
        )
      );
    }
    if (ts.isSwitchStatement(node)) {
      return controlledSubtreeHasLifecycleEffect(node);
    }
    return true;
  };

  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isJsxAttribute(node)) {
        const attributeName = propertyNameText(node.name);
        if (attributeName) {
          const matching = revivalDescriptors;
          const directGlyphSink = matching.some((descriptor) =>
            descriptor.revivalContract?.kind === "glyph_intent_sink" &&
            glyphIntentSink(
              descriptor.revivalContract,
              node,
              attributeName,
              checker,
              false,
            ),
          );
          if (directGlyphSink) {
            addRevival(sourceFile, node, { glyphSink: true });
          }
          if (
            node.initializer &&
            ts.isJsxExpression(node.initializer) &&
            node.initializer.expression
          ) {
            const projected =
              projectedPresentationSink(attributeName, node.initializer.expression) ||
              (LIFECYCLE_SINK_ATTRIBUTES.has(attributeName) &&
                (expressionIsProjected(node.initializer.expression) ||
                  expressionIsOwnerDerived(node.initializer.expression)));
            const glyphSink = matching.some((descriptor) =>
              descriptor.revivalContract?.kind === "glyph_intent_sink" &&
              glyphIntentSink(
                descriptor.revivalContract,
                node,
                attributeName,
                checker,
                projected,
              ),
            );
            if (projected || glyphSink) {
              addRevival(sourceFile, node, {
                runStatus: runStatusEvidence(node.initializer.expression),
                unverifiedStatus: unverifiedStatusEvidence(node.initializer.expression),
                glyphSink,
              });
            }
          }
        }
      }
      if (ts.isJsxSpreadAttribute(node)) {
        const entries = projectedObjectEntries(node.expression);
        const projected =
          expressionIsProjected(node.expression) ||
          [...entries].some(
            (entry) =>
              PRESENTATION_SINK_ATTRIBUTES.has(entry) ||
              LIFECYCLE_SINK_ATTRIBUTES.has(entry),
          );
        const explicitEntries = resolvedObjectPropertyNames(
          checker,
          node.expression,
        );
        const matching = revivalDescriptors;
        const glyphSink = matching.some((descriptor) => {
          const contract = descriptor.revivalContract;
          if (contract?.kind !== "glyph_intent_sink") return false;
          return (
            [...explicitEntries].some((entry) =>
              glyphIntentSink(contract, node, entry, checker, false),
            ) ||
            [...entries].some((entry) =>
              glyphIntentSink(contract, node, entry, checker, true),
            ) ||
            (jsxTagName(checker, node) === contract.component &&
              glyphIntentPropType(checker, node.expression, contract))
          );
        });
        if (projected || glyphSink) {
          addRevival(sourceFile, node, {
            runStatus: runStatusEvidence(node.expression),
            unverifiedStatus: unverifiedStatusEvidence(node.expression),
            glyphSink,
          });
        }
      }
      if (
        ((ts.isIfStatement(node) || ts.isSwitchStatement(node)) &&
          expressionIsProjected(node.expression) &&
          branchControlIsLifecycle(node)) ||
        ((ts.isWhileStatement(node) || ts.isDoStatement(node)) &&
          expressionIsProjected(node.expression)) ||
        (ts.isForStatement(node) &&
          node.condition &&
          expressionIsProjected(node.condition)) ||
        (ts.isConditionalExpression(node) &&
          expressionIsProjected(node.condition) &&
          branchControlIsLifecycle(node))
      ) {
        const controlExpression =
          ts.isConditionalExpression(node) || ts.isForStatement(node)
            ? node.condition
            : node.expression;
        addRevival(sourceFile, node, {
          runStatus: runStatusEvidence(controlExpression),
          unverifiedStatus: unverifiedStatusEvidence(controlExpression),
        });
      }
      if (
        ts.isBinaryExpression(node) &&
        LOGICAL_CONTROL_OPERATORS.has(node.operatorToken.kind) &&
        expressionIsProjected(node.left) &&
        (ts.isJsxElement(unwrapExpression(node.right)) ||
          ts.isJsxSelfClosingElement(unwrapExpression(node.right)) ||
          (isReturnedValue(node) && isNonStringScalar(node.right)))
      ) {
        addRevival(sourceFile, node, {
          runStatus: runStatusEvidence(node.left),
          unverifiedStatus: unverifiedStatusEvidence(node.left),
        });
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return revivals;
}

function collectProtectedRevivals(
  sourceFiles,
  protectedDefinitions,
  pathOf,
  checker,
  governedPaths,
) {
  const descriptors = Array.isArray(protectedDefinitions)
    ? protectedDefinitions
    : [];
  const runStatusContract = descriptors.find(
    (descriptor) => descriptor.revivalContract?.kind === "run_status_projection",
  )?.revivalContract;
  const runStatusEvidence = createRunStatusEvidence(
    sourceFiles,
    checker,
    runStatusContract,
  );
  const unverifiedStatusContract = descriptors.find(
    (descriptor) =>
      descriptor.revivalContract?.kind === "unverified_indexed_status_projection",
  )?.revivalContract;
  const unverifiedStatusEvidence = createUnverifiedIndexedStatusEvidence(
    sourceFiles,
    checker,
    unverifiedStatusContract,
  );
  const revivals = new Map();
  for (const fact of collectAuthoredProjectionRevivals(
    sourceFiles,
    descriptors,
    pathOf,
    checker,
    governedPaths,
    runStatusEvidence,
    unverifiedStatusEvidence,
  )) {
    revivals.set(`${fact.candidateId}:${fact.path}:${fact.line}`, fact);
  }
  for (const sourceFile of sourceFiles) {
    const relative = pathOf(sourceFile);
    const pathMatching = descriptors.filter(
      (descriptor) =>
        Array.isArray(descriptor.paths) && descriptor.paths.includes(relative),
    );
    const contractMatching = descriptors.filter(
      (descriptor) =>
        descriptor.revivalContract &&
        (descriptor.revivalContract.kind !== "unverified_indexed_status_projection" ||
          descriptor.paths.includes(relative)),
    );
    const matching = [
      ...new Map(
        [...pathMatching, ...contractMatching].map((descriptor) => [
          descriptor.candidateId,
          descriptor,
        ]),
      ).values(),
    ];
    if (matching.length === 0) continue;
    for (const fact of collectThresholdPresentationRevivals(
      sourceFile,
      matching,
      relative,
      checker,
      runStatusEvidence,
      unverifiedStatusEvidence,
    )) {
      revivals.set(`${fact.candidateId}:${fact.path}:${fact.line}`, fact);
    }
    const visit = (node) => {
      const members = genericVocabularyMembers(node, sourceFile, checker);
      if (members) {
        for (const descriptor of pathMatching) {
          const expected = Array.isArray(descriptor.members)
            ? [...descriptor.members].sort()
            : [];
          if (
            members.length === expected.length &&
            members.every((member, index) => member === expected[index])
          ) {
            const fact = {
              candidateId: descriptor.candidateId,
              path: relative,
              line: lineOf(sourceFile, node),
            };
            revivals.set(`${fact.candidateId}:${fact.path}:${fact.line}`, fact);
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return [...revivals.values()].sort((left, right) =>
    `${left.candidateId}:${left.path}:${left.line}`.localeCompare(
      `${right.candidateId}:${right.path}:${right.line}`,
    ),
  );
}

function collectInteractionLeaks(sourceFiles, identities) {
  const taintedValues = new Set();
  const taintedFunctions = new Set();

  const expressionUsesTaintedFunction = (node) => {
    const current = unwrapExpression(node);
    if (ts.isIdentifier(current) || ts.isPropertyAccessExpression(current)) {
      const identity = identities.binding(current);
      return identity !== undefined && taintedFunctions.has(identity);
    }
    return false;
  };

  const expressionIsTainted = (node, seen = new Set()) => {
    const current = unwrapExpression(node);
    if (seen.has(current)) return false;
    seen.add(current);
    const identity = identities.binding(current);
    if (identity !== undefined && taintedValues.has(identity)) return true;
    if (ts.isCallExpression(current)) {
      if (identities.isFactory(current.expression)) return true;
      const callee = identities.binding(current.expression);
      if (callee !== undefined && taintedFunctions.has(callee)) return true;
      return current.arguments.some((argument) =>
        expressionIsTainted(argument, seen),
      );
    }
    if (
      ts.isPropertyAccessExpression(current) ||
      ts.isElementAccessExpression(current)
    ) {
      return expressionIsTainted(current.expression, seen);
    }
    if (ts.isConditionalExpression(current)) {
      return (
        expressionIsTainted(current.whenTrue, seen) ||
        expressionIsTainted(current.whenFalse, seen)
      );
    }
    if (ts.isBinaryExpression(current)) {
      return (
        expressionIsTainted(current.left, seen) ||
        expressionIsTainted(current.right, seen)
      );
    }
    if (ts.isArrayLiteralExpression(current)) {
      return current.elements.some((element) =>
        expressionIsTainted(element, seen),
      );
    }
    if (ts.isObjectLiteralExpression(current)) {
      return current.properties.some((property) => {
        if (ts.isPropertyAssignment(property)) {
          return expressionIsTainted(property.initializer, seen);
        }
        if (ts.isShorthandPropertyAssignment(property)) {
          return expressionIsTainted(property.name, seen);
        }
        if (ts.isSpreadAssignment(property)) {
          return expressionIsTainted(property.expression, seen);
        }
        return false;
      });
    }
    if (ts.isTemplateExpression(current)) {
      return current.templateSpans.some((span) =>
        expressionIsTainted(span.expression, seen),
      );
    }
    if (
      ts.isAwaitExpression(current) ||
      ts.isYieldExpression(current) ||
      ts.isSpreadElement(current)
    ) {
      return Boolean(
        current.expression && expressionIsTainted(current.expression, seen),
      );
    }
    return false;
  };

  const addBindings = (name, target) => {
    let changed = false;
    for (const identifier of bindingNames(name)) {
      const identity = identities.binding(identifier);
      if (identity !== undefined && !target.has(identity)) {
        target.add(identity);
        changed = true;
      }
    }
    return changed;
  };

  let changed = true;
  while (changed) {
    changed = false;
    for (const sourceFile of sourceFiles) {
      const visit = (node) => {
        if (ts.isVariableDeclaration(node) && node.initializer) {
          if (
            ts.isArrowFunction(node.initializer) ||
            ts.isFunctionExpression(node.initializer)
          ) {
            if (
              functionReturnExpressions(node.initializer).some((expression) =>
                expressionIsTainted(expression),
              )
            ) {
              changed = addBindings(node.name, taintedFunctions) || changed;
            }
          } else {
            if (expressionIsTainted(node.initializer)) {
              changed = addBindings(node.name, taintedValues) || changed;
            }
            if (expressionUsesTaintedFunction(node.initializer)) {
              changed = addBindings(node.name, taintedFunctions) || changed;
            }
          }
        }
        if (
          ts.isFunctionLike(node) &&
          node.name &&
          functionReturnExpressions(node).some((expression) =>
            expressionIsTainted(expression),
          )
        ) {
          changed = addBindings(node.name, taintedFunctions) || changed;
        }
        if (
          ts.isBinaryExpression(node) &&
          node.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
          expressionIsTainted(node.right)
        ) {
          const left = unwrapExpression(node.left);
          if (ts.isIdentifier(left)) {
            changed = addBindings(left, taintedValues) || changed;
          }
        }
        ts.forEachChild(node, visit);
      };
      visit(sourceFile);
    }
  }

  const leaks = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (
        ts.isCallExpression(node) &&
        identities.isSink(node.expression) &&
        node.arguments.some((argument) => expressionIsTainted(argument))
      ) {
        leaks.push({
          path: identities.path(sourceFile),
          line: lineOf(sourceFile, node),
        });
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return leaks;
}

function consumerKind(sourceFile, node) {
  const relative = relativePath(sourceFile.fileName);
  if (/\.stories\.[cm]?tsx?$/.test(relative)) return "story";
  if (/\.(?:a11y\.)?(?:test|spec)\.[cm]?tsx?$/.test(relative)) return "test";
  if (/fixture/iu.test(relative)) return "fixture";
  for (
    let current = node.parent;
    current && current !== sourceFile;
    current = current.parent
  ) {
    if (ts.isImportDeclaration(current) || ts.isExportDeclaration(current))
      return "import";
    if (
      ts.isCallExpression(current) &&
      /(?:useState|createSignal)/u.test(current.expression.getText(sourceFile))
    ) {
      return "state_initializer";
    }
    if (
      ts.isBinaryExpression(current) ||
      ts.isSwitchStatement(current) ||
      ts.isCaseClause(current)
    ) {
      return "comparison";
    }
    if (ts.isObjectLiteralExpression(current)) return "map";
    if (
      ts.isJsxAttribute(current) ||
      ts.isPropertyAssignment(current) ||
      ts.isPropertyAccessExpression(current)
    ) {
      return "prop";
    }
  }
  return "prop";
}

function symbolIdentity(checker, node) {
  let symbol = checker.getSymbolAtLocation(node);
  if (symbol && (symbol.flags & ts.SymbolFlags.Alias) !== 0) {
    symbol = checker.getAliasedSymbol(symbol);
  }
  return symbol;
}

function atlasComponentDeclaration(checker, tagName) {
  const symbol = symbolIdentity(checker, tagName);
  return (symbol?.declarations ?? []).find((declaration) =>
    declarationPath(declaration)?.startsWith("packages/atlas-ui/src/"),
  );
}

function componentPropsType(checker, tagName) {
  const tagType = checker.getTypeAtLocation(tagName);
  for (const signature of checker.getSignaturesOfType(
    tagType,
    ts.SignatureKind.Call,
  )) {
    const parameter = signature.getParameters()[0];
    if (parameter) return checker.getTypeOfSymbolAtLocation(parameter, tagName);
  }
  return null;
}

function typeHasProperty(checker, type, field, seen = new Set()) {
  if (!type || seen.has(type)) return false;
  seen.add(type);
  if (checker.getPropertyOfType(type, field)) return true;
  return (type.types ?? []).some((member) =>
    typeHasProperty(checker, member, field, seen),
  );
}

function atlasSinkDeclaration(checker, tagName, prop) {
  const declaration = atlasComponentDeclaration(checker, tagName);
  if (!declaration) return null;
  const componentDeclarationPath = declarationPath(declaration);
  if (
    prop === "presentation" &&
    componentDeclarationPath ===
      "packages/atlas-ui/src/primitives/AuthorityBadge.tsx"
  ) {
    return componentDeclarationPath;
  }
  if (!LIFECYCLE_SINK_ATTRIBUTES.has(prop)) return null;
  const propsType = componentPropsType(checker, tagName);
  return typeHasProperty(checker, propsType, prop)
    ? componentDeclarationPath
    : null;
}

function collectAuthoritySinkDeclarations(sourceFiles, checker, pathOf) {
  const declarations = new Map();
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        for (const prop of ["presentation", ...LIFECYCLE_SINK_ATTRIBUTES]) {
          const hasAttribute = node.attributes.properties.some(
            (attribute) =>
              ts.isJsxAttribute(attribute) && attribute.name.text === prop,
          );
          if (!hasAttribute) continue;
          const componentDeclarationPath = atlasSinkDeclaration(
            checker,
            node.tagName,
            prop,
          );
          if (!componentDeclarationPath) continue;
          const key = `${componentDeclarationPath}:${prop}`;
          if (!declarations.has(key)) {
            declarations.set(key, {
              componentDeclarationPath,
              prop,
              observedAt: {
                path: pathOf(sourceFile),
                line: lineOf(sourceFile, node),
              },
            });
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return [...declarations.values()].sort((left, right) =>
    `${left.componentDeclarationPath}:${left.prop}`.localeCompare(
      `${right.componentDeclarationPath}:${right.prop}`,
    ),
  );
}

function jsxOpening(node) {
  if (ts.isJsxElement(node)) return node.openingElement;
  return ts.isJsxSelfClosingElement(node) ? node : null;
}

function componentDeclarationIdentity(checker, tagName) {
  const symbol = symbolIdentity(checker, tagName);
  const declarations = (symbol?.declarations ?? [])
    .map((declaration) => ({
      declaration,
      path: declarationPath(declaration),
      line: lineOf(declaration.getSourceFile(), declaration),
      declarationSha256: textSha256(
        declaration.getText(declaration.getSourceFile()),
      ),
    }))
    .filter(({ path: candidatePath }) => Boolean(candidatePath));
  return {
    component: String(symbol?.name ?? tagName.getText()),
    declarations,
  };
}

function siteReceipt(sourceFile, node, pathOf) {
  return {
    path: pathOf(sourceFile),
    line: lineOf(sourceFile, node),
    siteSha256: textSha256(node.getText(sourceFile)),
  };
}

function collectDirectBadgeSites(sourceFiles, checker, pathOf) {
  const sites = [];
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      const opening = jsxOpening(node);
      if (opening) {
        const identity = componentDeclarationIdentity(checker, opening.tagName);
        const badgeDeclaration = identity.declarations.find(
          ({ path: candidatePath }) =>
            candidatePath === "packages/atlas-ui/src/primitives/Badge.tsx",
        );
        if (badgeDeclaration) {
          sites.push({
            ...siteReceipt(sourceFile, node, pathOf),
            component: identity.component,
            componentDeclarationPath: badgeDeclaration.path,
            componentDeclarationLine: badgeDeclaration.line,
            componentDeclarationSha256: badgeDeclaration.declarationSha256,
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return sites.sort((left, right) =>
    `${left.path}:${String(left.line).padStart(8, "0")}:${left.siteSha256}`.localeCompare(
      `${right.path}:${String(right.line).padStart(8, "0")}:${right.siteSha256}`,
    ),
  );
}

function collectAuthorityPropCensus(sourceFiles, checker, pathOf, descriptors) {
  const requested = new Map(
    (Array.isArray(descriptors) ? descriptors : []).map((descriptor) => [
      `${descriptor.component}:${descriptor.componentDeclarationPath}:${descriptor.prop}`,
      descriptor,
    ]),
  );
  const facts = new Map();
  for (const sourceFile of sourceFiles) {
    const visit = (node) => {
      const opening = jsxOpening(node);
      if (!opening) {
        ts.forEachChild(node, visit);
        return;
      }
      const identity = componentDeclarationIdentity(checker, opening.tagName);
      for (const {
        declaration,
        path: componentDeclarationPath,
      } of identity.declarations) {
        const descriptorEntries = [...requested.entries()].filter(
          ([, descriptor]) =>
            descriptor.component === identity.component &&
            descriptor.componentDeclarationPath === componentDeclarationPath,
        );
        if (descriptorEntries.length === 0) continue;
        const propsType = componentPropsType(checker, opening.tagName);
        for (const [key, descriptor] of descriptorEntries) {
          const attribute = opening.attributes.properties.find(
            (candidate) =>
              ts.isJsxAttribute(candidate) &&
              candidate.name.text === descriptor.prop,
          );
          if (!attribute) continue;
          const propSymbol = propsType
            ? checker.getPropertyOfType(propsType, descriptor.prop)
            : undefined;
          const propDeclaration = propSymbol?.declarations?.[0];
          if (!facts.has(key)) {
            facts.set(key, {
              descriptorId: descriptor.descriptorId,
              component: identity.component,
              componentDeclarationPath,
              componentDeclarationLine: lineOf(
                declaration.getSourceFile(),
                declaration,
              ),
              componentDeclarationSha256: textSha256(
                declaration.getText(declaration.getSourceFile()),
              ),
              prop: descriptor.prop,
              propDeclarationPath: propDeclaration
                ? declarationPath(propDeclaration)
                : null,
              propDeclarationLine: propDeclaration
                ? lineOf(propDeclaration.getSourceFile(), propDeclaration)
                : null,
              propDeclarationSha256: propDeclaration
                ? textSha256(
                    propDeclaration.getText(propDeclaration.getSourceFile()),
                  )
                : null,
              consumerSites: [],
            });
          }
          facts
            .get(key)
            .consumerSites.push(siteReceipt(sourceFile, attribute, pathOf));
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return [...facts.values()]
    .map((fact) => ({
      ...fact,
      consumerSites: fact.consumerSites.sort((left, right) =>
        `${left.path}:${String(left.line).padStart(8, "0")}`.localeCompare(
          `${right.path}:${String(right.line).padStart(8, "0")}`,
        ),
      ),
    }))
    .sort((left, right) => left.descriptorId.localeCompare(right.descriptorId));
}

function moduleExports(checker, sourceFile) {
  const moduleSymbol =
    checker.getSymbolAtLocation(sourceFile) ?? sourceFile.symbol;
  if (!moduleSymbol) return [];
  return checker.getExportsOfModule(moduleSymbol).map((symbol) => {
    if ((symbol.flags & ts.SymbolFlags.Alias) !== 0) {
      return checker.getAliasedSymbol(symbol);
    }
    return symbol;
  });
}

function privateUniqueBrandSymbol(checker, declaration) {
  if (!ts.isComputedPropertyName(declaration.name)) return undefined;
  const symbol = symbolIdentity(checker, declaration.name.expression);
  const brandDeclaration = symbol?.valueDeclaration;
  if (!brandDeclaration || !ts.isVariableDeclaration(brandDeclaration)) {
    return undefined;
  }
  const statement = brandDeclaration.parent?.parent;
  if (
    !ts.isVariableStatement(statement) ||
    statement.modifiers?.some(
      (modifier) => modifier.kind === ts.SyntaxKind.ExportKeyword,
    )
  ) {
    return undefined;
  }
  const brandType = checker.getTypeAtLocation(brandDeclaration.name);
  return (brandType.flags & ts.TypeFlags.UniqueESSymbol) !== 0
    ? symbol
    : undefined;
}

function typeTouchesAuthorityBrand(
  checker,
  type,
  brandSymbols,
  seen = new Set(),
  depth = 0,
) {
  if (!type || seen.has(type) || depth > 10) return false;
  seen.add(type);
  for (const property of checker.getPropertiesOfType(type)) {
    for (const declaration of property.declarations ?? []) {
      const brand = privateUniqueBrandSymbol(checker, declaration);
      if (brand && brandSymbols.has(brand)) return true;
    }
    const declaration = property.valueDeclaration ?? property.declarations?.[0];
    if (
      declaration &&
      typeTouchesAuthorityBrand(
        checker,
        checker.getTypeOfSymbolAtLocation(property, declaration),
        brandSymbols,
        seen,
        depth + 1,
      )
    ) {
      return true;
    }
  }
  for (const member of type.types ?? []) {
    if (
      typeTouchesAuthorityBrand(checker, member, brandSymbols, seen, depth + 1)
    ) {
      return true;
    }
  }
  for (const argument of type.aliasTypeArguments ?? type.typeArguments ?? []) {
    if (
      typeTouchesAuthorityBrand(
        checker,
        argument,
        brandSymbols,
        seen,
        depth + 1,
      )
    ) {
      return true;
    }
  }
  for (const signature of [
    ...checker.getSignaturesOfType(type, ts.SignatureKind.Call),
    ...checker.getSignaturesOfType(type, ts.SignatureKind.Construct),
  ]) {
    if (
      typeTouchesAuthorityBrand(
        checker,
        checker.getReturnTypeOfSignature(signature),
        brandSymbols,
        seen,
        depth + 1,
      )
    ) {
      return true;
    }
    for (const parameter of signature.getParameters()) {
      const declaration =
        parameter.valueDeclaration ?? parameter.declarations?.[0];
      if (
        declaration &&
        typeTouchesAuthorityBrand(
          checker,
          checker.getTypeOfSymbolAtLocation(parameter, declaration),
          brandSymbols,
          seen,
          depth + 1,
        )
      ) {
        return true;
      }
    }
  }
  return false;
}

function collectBrandsInType(
  checker,
  type,
  brands,
  seen = new Set(),
  depth = 0,
) {
  if (!type || seen.has(type) || depth > 10) return;
  seen.add(type);
  for (const property of checker.getPropertiesOfType(type)) {
    for (const declaration of property.declarations ?? []) {
      const brand = privateUniqueBrandSymbol(checker, declaration);
      if (brand) brands.add(brand);
    }
    const declaration = property.valueDeclaration ?? property.declarations?.[0];
    if (declaration) {
      collectBrandsInType(
        checker,
        checker.getTypeOfSymbolAtLocation(property, declaration),
        brands,
        seen,
        depth + 1,
      );
    }
  }
  for (const member of type.types ?? []) {
    collectBrandsInType(checker, member, brands, seen, depth + 1);
  }
  for (const argument of type.aliasTypeArguments ?? type.typeArguments ?? []) {
    collectBrandsInType(checker, argument, brands, seen, depth + 1);
  }
}

function emptyAuthorityIssuerFacts() {
  return {
    modules: [],
    brands: [],
    factories: [],
    stores: [],
    privateConstructors: [],
    exhaustiveToneMaps: [],
    exactGeneratedScalars: [],
    parityBindings: [],
    unrecognizedNeutralFactories: [],
    ownerMembershipFactories: [],
    exportedValueConstants: [],
    moduleAccesses: [],
    directCalls: [],
  };
}

function enclosingFunctionName(checker, node) {
  const enclosing = enclosingFunctionNode(node);
  return enclosing ? (functionSymbol(checker, enclosing)?.name ?? null) : null;
}

function enclosingFunctionNode(node) {
  for (let current = node.parent; current; current = current.parent) {
    if (ts.isFunctionLike(current)) return current;
  }
  return null;
}

function returnBrandNames(checker, signature, brands) {
  const returnType = checker.getReturnTypeOfSignature(signature);
  return brands
    .filter(({ symbol }) =>
      typeTouchesAuthorityBrand(checker, returnType, new Set([symbol])),
    )
    .map(({ name }) => name)
    .sort();
}

function typeNodeReferencesGeneratedDefinition(
  checker,
  typeNode,
  governedPaths,
  seenSymbols = new Set(),
) {
  let found = false;
  const visit = (node) => {
    if (found) return;
    const symbol =
      ts.isIdentifier(node) || ts.isQualifiedName(node)
        ? symbolIdentity(checker, node)
        : undefined;
    if (symbol && !seenSymbols.has(symbol)) {
      seenSymbols.add(symbol);
      const declarations = symbol.declarations ?? [];
      if (
        declarations.some((declaration) =>
          governedPaths.has(declarationPath(declaration)),
        )
      ) {
        found = true;
        return;
      }
      for (const declaration of declarations) {
        if (ts.isTypeAliasDeclaration(declaration)) {
          visit(declaration.type);
        }
      }
    }
    if (!found) ts.forEachChild(node, visit);
  };
  visit(typeNode);
  return found;
}

function objectLiteralInitializesBrand(checker, objectLiteral, brandSymbol) {
  return objectLiteral.properties.some(
    (property) =>
      ts.isPropertyAssignment(property) &&
      ts.isComputedPropertyName(property.name) &&
      symbolIdentity(checker, property.name.expression) === brandSymbol,
  );
}

function callAuthorityBrandNames(checker, call, brands) {
  const signature = checker.getResolvedSignature(call);
  return signature ? returnBrandNames(checker, signature, brands) : [];
}

function directRootIdentifier(node) {
  let current = unwrapExpression(node);
  while (
    ts.isPropertyAccessExpression(current) ||
    ts.isElementAccessExpression(current)
  ) {
    current = unwrapExpression(current.expression);
  }
  return ts.isIdentifier(current) ? current : null;
}

function isCanonicalTypeScriptLibSymbol(checker, node, expectedName) {
  const symbol = symbolIdentity(checker, node);
  const declarations = symbol?.declarations ?? [];
  return (
    symbol?.name === expectedName &&
    declarations.length > 0 &&
    declarations.every((declaration) => {
      const sourceFile = declaration.getSourceFile();
      return (
        sourceFile.hasNoDefaultLib &&
        /\/typescript\/lib\/lib\.[^/]+\.d\.ts$/u.test(
          sourceFile.fileName.split(path.sep).join("/"),
        )
      );
    })
  );
}

function isCanonicalObjectFreezeCall(checker, node) {
  return (
    ts.isCallExpression(node) &&
    ts.isPropertyAccessExpression(node.expression) &&
    isCanonicalTypeScriptLibSymbol(
      checker,
      node.expression.expression,
      "Object",
    ) &&
    isCanonicalTypeScriptLibSymbol(checker, node.expression.name, "freeze")
  );
}

function closedStringValues(type) {
  const members = type?.isUnion?.() ? type.types : type ? [type] : [];
  return members.length > 0 &&
    members.every((member) => (member.flags & ts.TypeFlags.StringLiteral) !== 0)
    ? members.map((member) => member.value).sort()
    : [];
}

function literalExpressionStrings(node, values = new Set()) {
  const current = unwrapExpression(node);
  if (ts.isStringLiteralLike(current)) {
    values.add(current.text);
  } else if (ts.isArrayLiteralExpression(current)) {
    for (const element of current.elements) {
      literalExpressionStrings(element, values);
    }
  } else if (ts.isObjectLiteralExpression(current)) {
    for (const property of current.properties) {
      if (ts.isPropertyAssignment(property)) {
        const name = propertyNameText(property.name);
        if (name) values.add(name);
        literalExpressionStrings(property.initializer, values);
      }
    }
  } else {
    ts.forEachChild(current, (child) =>
      literalExpressionStrings(child, values),
    );
  }
  return values;
}

function stringPropertyValue(node, name) {
  const property = node.properties.find(
    (candidate) =>
      ts.isPropertyAssignment(candidate) &&
      propertyNameText(candidate.name) === name,
  );
  if (!property || !ts.isPropertyAssignment(property)) return null;
  const value = unwrapExpression(property.initializer);
  return ts.isStringLiteralLike(value) ? value.text : null;
}

function directReturnStatementForCall(call) {
  let expression = call;
  while (
    expression.parent &&
    (ts.isParenthesizedExpression(expression.parent) ||
      ts.isAsExpression(expression.parent) ||
      ts.isTypeAssertionExpression(expression.parent) ||
      ts.isNonNullExpression(expression.parent) ||
      ts.isSatisfiesExpression(expression.parent) ||
      ts.isPartiallyEmittedExpression(expression.parent)) &&
    expression.parent.expression === expression
  ) {
    expression = expression.parent;
  }
  return ts.isReturnStatement(expression.parent) &&
    expression.parent.expression === expression
    ? expression.parent
    : null;
}

function directReturnPlacement(returnStatement, functionBody) {
  if (returnStatement.parent === functionBody) return "top_level";
  const block = returnStatement.parent;
  const conditional = block?.parent;
  return ts.isBlock(block) &&
    ts.isIfStatement(conditional) &&
    conditional.parent === functionBody &&
    conditional.thenStatement === block
    ? "top_level_if"
    : "other";
}

function brandedCallPosture(call) {
  const objectArgument = call.arguments
    .map((argument) => unwrapExpression(argument))
    .find((argument) => ts.isObjectLiteralExpression(argument));
  return {
    presentation: objectArgument
      ? stringPropertyValue(objectArgument, "presentation")
      : null,
    source: objectArgument
      ? stringPropertyValue(objectArgument, "source")
      : null,
    tone: objectArgument ? stringPropertyValue(objectArgument, "tone") : null,
  };
}

function negatedIncludesCall(node) {
  const condition = unwrapExpression(node.expression);
  if (
    !ts.isPrefixUnaryExpression(condition) ||
    condition.operator !== ts.SyntaxKind.ExclamationToken
  ) {
    return null;
  }
  const call = unwrapExpression(condition.operand);
  return ts.isCallExpression(call) &&
    ts.isPropertyAccessExpression(call.expression) &&
    call.expression.name.text === "includes"
    ? call
    : null;
}

function statementThrows(statement) {
  return (
    ts.isThrowStatement(statement) ||
    (ts.isBlock(statement) &&
      statement.statements.some((child) => ts.isThrowStatement(child)))
  );
}

function literalTypeHasKind(node, syntaxKind) {
  return ts.isLiteralTypeNode(node) && node.literal.kind === syntaxKind;
}

function numericLiteralTypeIs(node, value) {
  return (
    ts.isLiteralTypeNode(node) &&
    ts.isNumericLiteral(node.literal) &&
    node.literal.text === String(value)
  );
}

function typeReferenceSymbol(checker, node) {
  return ts.isTypeReferenceNode(node)
    ? symbolIdentity(checker, node.typeName)
    : null;
}

function isAssignabilityProbe(checker, node, targetSymbol) {
  let current = node;
  while (ts.isParenthesizedTypeNode(current)) current = current.type;
  if (
    !ts.isFunctionTypeNode(current) ||
    current.parameters.length !== 0 ||
    current.typeParameters?.length !== 1 ||
    !ts.isConditionalTypeNode(current.type)
  ) {
    return false;
  }
  const valueSymbol = symbolIdentity(checker, current.typeParameters[0].name);
  return (
    Boolean(valueSymbol) &&
    typeReferenceSymbol(checker, current.type.checkType) === valueSymbol &&
    typeReferenceSymbol(checker, current.type.extendsType) === targetSymbol &&
    numericLiteralTypeIs(current.type.trueType, 1) &&
    numericLiteralTypeIs(current.type.falseType, 2)
  );
}

function isExactTwoWayPredicate(checker, declaration) {
  if (
    !ts.isTypeAliasDeclaration(declaration) ||
    declaration.typeParameters?.length !== 2 ||
    !ts.isConditionalTypeNode(declaration.type)
  ) {
    return false;
  }
  const left = symbolIdentity(checker, declaration.typeParameters[0].name);
  const right = symbolIdentity(checker, declaration.typeParameters[1].name);
  const outer = declaration.type;
  const reverse = outer.trueType;
  return (
    Boolean(left && right) &&
    isAssignabilityProbe(checker, outer.checkType, left) &&
    isAssignabilityProbe(checker, outer.extendsType, right) &&
    ts.isConditionalTypeNode(reverse) &&
    isAssignabilityProbe(checker, reverse.checkType, right) &&
    isAssignabilityProbe(checker, reverse.extendsType, left) &&
    literalTypeHasKind(reverse.trueType, ts.SyntaxKind.TrueKeyword) &&
    literalTypeHasKind(reverse.falseType, ts.SyntaxKind.FalseKeyword) &&
    literalTypeHasKind(outer.falseType, ts.SyntaxKind.FalseKeyword)
  );
}

function parityParameterPredicate(checker, typeNode) {
  if (
    !ts.isConditionalTypeNode(typeNode) ||
    !ts.isTypeReferenceNode(typeNode.checkType) ||
    typeNode.checkType.typeArguments?.length !== 2
  ) {
    return null;
  }
  return {
    symbol: typeReferenceSymbol(checker, typeNode.checkType),
    neverFailure:
      literalTypeHasKind(typeNode.extendsType, ts.SyntaxKind.TrueKeyword) &&
      literalTypeHasKind(typeNode.trueType, ts.SyntaxKind.TrueKeyword) &&
      typeNode.falseType.kind === ts.SyntaxKind.NeverKeyword,
  };
}

function collectAuthorityIssuerFacts(
  checker,
  sourceByPath,
  brandSymbols,
  generatedDefinitionPaths,
  compilerOptions,
  authorityIssuerCallerPaths,
) {
  const facts = emptyAuthorityIssuerFacts();
  const governedPaths = new Set(generatedDefinitionPaths ?? []);
  const brands = [...brandSymbols]
    .map((symbol) => {
      const declaration =
        symbol.valueDeclaration ?? symbol.declarations?.[0] ?? null;
      const sourceFile = declaration?.getSourceFile();
      const issuerPath = declaration ? declarationPath(declaration) : null;
      return declaration && sourceFile && issuerPath
        ? {
            symbol,
            name: symbol.name,
            path: issuerPath,
            line: lineOf(sourceFile, declaration),
            declarationSha256: textSha256(declaration.getText(sourceFile)),
          }
        : null;
    })
    .filter(Boolean)
    .sort((left, right) =>
      `${left.path}:${left.name}`.localeCompare(`${right.path}:${right.name}`),
    );
  const modulePaths = [
    ...new Set(brands.map(({ path: issuerPath }) => issuerPath)),
  ].sort();
  const moduleSources = modulePaths
    .map((issuerPath) => sourceByPath.get(issuerPath))
    .filter(Boolean);
  facts.modules = moduleSources.map((sourceFile) => ({
    path: relativePath(sourceFile.fileName),
    sourceSha256: textSha256(sourceFile.text),
  }));

  const exportedSymbols = new Set(
    moduleSources.flatMap((sourceFile) => moduleExports(checker, sourceFile)),
  );
  facts.brands = brands.map(({ symbol, ...fact }) => ({
    ...fact,
    exported: exportedSymbols.has(symbol),
  }));
  const generatedSemanticSets = [];
  for (const sourceFile of moduleSources) {
    const visitGeneratedVocabularies = (node) => {
      if (
        ts.isSatisfiesExpression(node) &&
        isGeneratedToneMapTarget(checker, node.type, governedPaths)
      ) {
        const keyType = node.type.typeArguments[0];
        const values = closedStringValues(checker.getTypeFromTypeNode(keyType));
        if (values.length > 0) generatedSemanticSets.push(new Set(values));
      }
      ts.forEachChild(node, visitGeneratedVocabularies);
    };
    visitGeneratedVocabularies(sourceFile);
  }
  const storeSymbols = new Map();
  for (const sourceFile of moduleSources) {
    const visitStores = (node) => {
      if (
        ts.isVariableDeclaration(node) &&
        ts.isIdentifier(node.name) &&
        node.initializer &&
        ts.isNewExpression(node.initializer) &&
        ts.isIdentifier(node.initializer.expression) &&
        ["WeakMap", "WeakSet"].includes(node.initializer.expression.text) &&
        isCanonicalTypeScriptLibSymbol(
          checker,
          node.initializer.expression,
          node.initializer.expression.text,
        )
      ) {
        const symbol = symbolIdentity(checker, node.name);
        if (symbol) {
          const row = {
            symbol,
            name: node.name.text,
            kind: node.initializer.expression.text,
            path: relativePath(sourceFile.fileName),
            line: lineOf(sourceFile, node),
            exported: exportedSymbols.has(symbol),
            reads: [],
            writes: [],
          };
          storeSymbols.set(symbol, row);
        }
      }
      ts.forEachChild(node, visitStores);
    };
    visitStores(sourceFile);
  }

  const factoryDeclarations = new Map();
  const factorySymbols = new Map();
  for (const sourceFile of moduleSources) {
    for (const symbol of moduleExports(checker, sourceFile)) {
      const declaration = symbol.valueDeclaration ?? symbol.declarations?.[0];
      if (!declaration) continue;
      const valueType = checker.getTypeOfSymbolAtLocation(symbol, declaration);
      const initializer = declaration.initializer ?? null;
      const literalValues = initializer
        ? literalExpressionStrings(initializer)
        : new Set();
      const valuePropertyNames = new Set(
        checker.getPropertiesOfType(valueType).map((property) => property.name),
      );
      const reconstructsGeneratedVocabulary = generatedSemanticSets.some(
        (semanticIds) =>
          semanticIds.size > 0 &&
          [...semanticIds].some(
            (semanticId) =>
              literalValues.has(semanticId) ||
              valuePropertyNames.has(semanticId),
          ),
      );
      const isGeneratedVocabulary = Boolean(
        ts.isVariableDeclaration(declaration) &&
        ((declaration.type &&
          typeNodeReferencesGeneratedDefinition(
            checker,
            declaration.type,
            governedPaths,
          )) ||
          (initializer &&
            ts.isSatisfiesExpression(initializer) &&
            isGeneratedToneMapTarget(
              checker,
              initializer.type,
              governedPaths,
            )) ||
          reconstructsGeneratedVocabulary),
      );
      if (ts.isVariableDeclaration(declaration) && isGeneratedVocabulary) {
        facts.exportedValueConstants.push({
          name: symbol.name,
          path: relativePath(sourceFile.fileName),
          line: lineOf(sourceFile, declaration),
        });
      }
      const signatures = checker.getSignaturesOfType(
        valueType,
        ts.SignatureKind.Call,
      );
      const signature = signatures.find(
        (candidate) => returnBrandNames(checker, candidate, brands).length > 0,
      );
      if (!signature) continue;
      const parameters = signature.getParameters().map((parameter) => {
        const parameterDeclaration =
          parameter.valueDeclaration ?? parameter.declarations?.[0];
        const proof = parameterDeclaration?.type
          ? terminalTypeDeclarationPaths(checker, parameterDeclaration.type)
          : { paths: new Set(), complete: false };
        const parameterType = parameterDeclaration
          ? checker.getTypeOfSymbolAtLocation(parameter, parameterDeclaration)
          : null;
        return {
          name: parameter.name,
          type: parameterDeclaration?.type?.getText(sourceFile) ?? null,
          generated:
            proof.complete &&
            proof.paths.size > 0 &&
            [...proof.paths].every((candidatePath) =>
              governedPaths.has(candidatePath),
            ),
          generatedPaths: [...proof.paths].sort(),
          broadString: Boolean(
            parameterType && (parameterType.flags & ts.TypeFlags.String) !== 0,
          ),
        };
      });
      const row = {
        name: symbol.name,
        path: relativePath(sourceFile.fileName),
        line: lineOf(sourceFile, declaration),
        declarationSha256: textSha256(declaration.getText(sourceFile)),
        overloadCount: signatures.length,
        returnBrands: returnBrandNames(checker, signature, brands),
        parameters: parameters.map((parameter, index) => {
          const parameterDeclaration =
            signature.getParameters()[index]?.valueDeclaration;
          return {
            ...parameter,
            optional: Boolean(
              parameterDeclaration?.questionToken ||
              parameterDeclaration?.initializer,
            ),
            rest: Boolean(parameterDeclaration?.dotDotDotToken),
          };
        }),
      };
      facts.factories.push(row);
      factoryDeclarations.set(symbol.name, { declaration, row });
      factorySymbols.set(symbol.name, symbol);
    }
  }

  const privateIssuerName = "issueTrustPresentation";
  const privateIssuerSymbol = factorySymbols.get(privateIssuerName);
  if (privateIssuerSymbol) {
    const allowedIssuerCallerPaths = new Set(authorityIssuerCallerPaths ?? []);
    const privateIssuerModulePaths = new Set(
      (privateIssuerSymbol.declarations ?? []).map((declaration) =>
        declarationPath(declaration),
      ),
    );
    const moduleTargetsIssuer = (sourceFile, specifier) => {
      if (!specifier || !ts.isStringLiteralLike(specifier)) return false;
      const resolved = ts.resolveModuleName(
        specifier.text,
        sourceFile.fileName,
        compilerOptions,
        ts.sys,
      ).resolvedModule?.resolvedFileName;
      return Boolean(
        resolved && privateIssuerModulePaths.has(relativePath(resolved)),
      );
    };
    const moduleAccesses = [];
    const directCalls = [];
    const record = (sourceFile, node, kind) => {
      moduleAccesses.push({
        factory: privateIssuerName,
        kind,
        path: relativePath(sourceFile.fileName),
        line: lineOf(sourceFile, node),
      });
    };
    for (const sourceFile of sourceByPath.values()) {
      for (const statement of sourceFile.statements) {
        if (
          ts.isImportDeclaration(statement) &&
          moduleTargetsIssuer(sourceFile, statement.moduleSpecifier)
        ) {
          const clause = statement.importClause;
          if (!clause) {
            record(sourceFile, statement, "side_effect_import");
            continue;
          }
          if (clause.isTypeOnly) continue;
          if (clause.name) record(sourceFile, clause.name, "default_import");
          const bindings = clause.namedBindings;
          if (bindings && ts.isNamespaceImport(bindings)) {
            record(sourceFile, bindings, "namespace_import");
          } else if (bindings && ts.isNamedImports(bindings)) {
            for (const element of bindings.elements) {
              if (element.isTypeOnly) continue;
              const importedName =
                element.propertyName?.text ?? element.name.text;
              if (
                importedName === privateIssuerName &&
                symbolIdentity(checker, element.name) === privateIssuerSymbol
              ) {
                if (element.name.text !== privateIssuerName) {
                  record(sourceFile, element, "alias");
                } else if (
                  !allowedIssuerCallerPaths.has(
                    relativePath(sourceFile.fileName),
                  )
                ) {
                  record(sourceFile, element, "named_import");
                }
              }
            }
          }
        }
        if (
          ts.isExportDeclaration(statement) &&
          moduleTargetsIssuer(sourceFile, statement.moduleSpecifier) &&
          !statement.isTypeOnly &&
          (!statement.exportClause ||
            ts.isNamespaceExport(statement.exportClause) ||
            (ts.isNamedExports(statement.exportClause) &&
              statement.exportClause.elements.some(
                (element) =>
                  !element.isTypeOnly &&
                  ["default", privateIssuerName].includes(
                    element.propertyName?.text ?? element.name.text,
                  ),
              )))
        ) {
          record(sourceFile, statement, "reexport");
        }
        if (
          ts.isExportDeclaration(statement) &&
          !statement.moduleSpecifier &&
          !statement.isTypeOnly &&
          statement.exportClause &&
          ts.isNamedExports(statement.exportClause) &&
          statement.exportClause.elements.some(
            (element) =>
              !element.isTypeOnly &&
              symbolIdentity(checker, element.propertyName ?? element.name) ===
                privateIssuerSymbol,
          )
        ) {
          record(sourceFile, statement, "reexport");
        }
        if (
          ts.isImportEqualsDeclaration(statement) &&
          !statement.isTypeOnly &&
          ts.isExternalModuleReference(statement.moduleReference) &&
          moduleTargetsIssuer(sourceFile, statement.moduleReference.expression)
        ) {
          record(sourceFile, statement, "import_equals");
        }
      }

      const expressionResolvesIssuer = (expression) => {
        const candidate = unwrapExpression(expression);
        if (ts.isIdentifier(candidate)) {
          return symbolIdentity(checker, candidate) === privateIssuerSymbol;
        }
        if (ts.isPropertyAccessExpression(candidate)) {
          return (
            symbolIdentity(checker, candidate.name) === privateIssuerSymbol
          );
        }
        if (ts.isElementAccessExpression(candidate)) {
          const argument = candidate.argumentExpression;
          if (!argument || !ts.isStringLiteralLike(argument)) return false;
          let member = checker.getPropertyOfType(
            checker.getTypeAtLocation(candidate.expression),
            argument.text,
          );
          if (member && (member.flags & ts.SymbolFlags.Alias) !== 0) {
            member = checker.getAliasedSymbol(member);
          }
          return member === privateIssuerSymbol;
        }
        return false;
      };
      const transparentExpressionRoot = (expression) => {
        let current = expression;
        while (
          current.parent &&
          unwrapExpression(current.parent) === current &&
          current.parent !== current
        ) {
          current = current.parent;
        }
        return current;
      };
      const issuerDeclarationReference = (node) => {
        const parent = node.parent;
        if (
          ts.isImportSpecifier(parent) ||
          ts.isNamespaceImport(parent) ||
          ts.isImportClause(parent) ||
          ts.isExportSpecifier(parent)
        ) {
          return true;
        }
        return (privateIssuerSymbol.declarations ?? []).some(
          (declaration) => declaration.name === node,
        );
      };
      const issuerValueReference = (node) => {
        if (ts.isIdentifier(node)) {
          if (issuerDeclarationReference(node)) return false;
          if (
            (ts.isPropertyAccessExpression(node.parent) &&
              node.parent.name === node) ||
            (ts.isElementAccessExpression(node.parent) &&
              node.parent.argumentExpression === node)
          ) {
            return false;
          }
          return symbolIdentity(checker, node) === privateIssuerSymbol;
        }
        return (
          (ts.isPropertyAccessExpression(node) ||
            ts.isElementAccessExpression(node)) &&
          expressionResolvesIssuer(node)
        );
      };
      const isDirectIssuerCallReference = (reference) => {
        const outer = transparentExpressionRoot(reference);
        return (
          ts.isCallExpression(outer.parent) &&
          outer.parent.expression === outer &&
          expressionResolvesIssuer(outer.parent.expression)
        );
      };

      const visitModuleAccesses = (node) => {
        if (
          ts.isCallExpression(node) &&
          expressionResolvesIssuer(node.expression)
        ) {
          directCalls.push({
            factory: privateIssuerName,
            path: relativePath(sourceFile.fileName),
            line: lineOf(sourceFile, node),
          });
        }
        if (
          ts.isCallExpression(node) &&
          node.expression.kind === ts.SyntaxKind.ImportKeyword &&
          moduleTargetsIssuer(sourceFile, node.arguments[0])
        ) {
          record(sourceFile, node, "dynamic_import");
        } else if (
          ts.isCallExpression(node) &&
          ts.isIdentifier(node.expression) &&
          node.expression.text === "require" &&
          moduleTargetsIssuer(sourceFile, node.arguments[0])
        ) {
          record(sourceFile, node, "require");
        } else if (
          ts.isVariableDeclaration(node) &&
          ts.isObjectBindingPattern(node.name) &&
          node.initializer &&
          node.name.elements.some((element) => {
            const memberName = element.propertyName ?? element.name;
            return (
              (ts.isIdentifier(memberName) ||
                ts.isStringLiteralLike(memberName)) &&
              memberName.text === privateIssuerName
            );
          })
        ) {
          const namespaceType = checker.getTypeAtLocation(node.initializer);
          let member = checker.getPropertyOfType(
            namespaceType,
            privateIssuerName,
          );
          if (member && (member.flags & ts.SymbolFlags.Alias) !== 0) {
            member = checker.getAliasedSymbol(member);
          }
          if (member === privateIssuerSymbol) {
            record(sourceFile, node, "alias");
          }
        }
        if (issuerValueReference(node) && !isDirectIssuerCallReference(node)) {
          record(sourceFile, node, "value_reference");
        }
        ts.forEachChild(node, visitModuleAccesses);
      };
      visitModuleAccesses(sourceFile);
    }
    facts.moduleAccesses = moduleAccesses.sort((left, right) =>
      `${left.path}:${String(left.line).padStart(8, "0")}:${left.kind}`.localeCompare(
        `${right.path}:${String(right.line).padStart(8, "0")}:${right.kind}`,
      ),
    );
    facts.directCalls = directCalls.sort((left, right) =>
      `${left.path}:${String(left.line).padStart(8, "0")}`.localeCompare(
        `${right.path}:${String(right.line).padStart(8, "0")}`,
      ),
    );
  }

  for (const sourceFile of moduleSources) {
    const visit = (node) => {
      if (
        ts.isCallExpression(node) &&
        ts.isPropertyAccessExpression(node.expression)
      ) {
        const store = storeSymbols.get(
          symbolIdentity(checker, unwrapExpression(node.expression.expression)),
        );
        if (store) {
          const method = node.expression.name.text;
          const enclosing = enclosingFunctionNode(node);
          const argumentSymbol = node.arguments[0]
            ? symbolIdentity(checker, unwrapExpression(node.arguments[0]))
            : null;
          const argumentParameter = enclosing?.parameters
            .filter((parameter) => ts.isIdentifier(parameter.name))
            .find(
              (parameter) =>
                symbolIdentity(checker, parameter.name) === argumentSymbol,
            )?.name.text;
          const operation = {
            function: enclosingFunctionName(checker, node),
            method,
          };
          if (["add", "set"].includes(method)) store.writes.push(operation);
          if (["get", "has"].includes(method)) {
            store.reads.push({
              ...operation,
              argumentParameter: argumentParameter ?? null,
            });
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  facts.stores = [...storeSymbols.values()]
    .map(({ symbol: _symbol, ...row }) => ({
      ...row,
      reads: row.reads.sort((left, right) =>
        `${left.function}:${left.method}`.localeCompare(
          `${right.function}:${right.method}`,
        ),
      ),
      writes: row.writes.sort((left, right) =>
        `${left.function}:${left.method}`.localeCompare(
          `${right.function}:${right.method}`,
        ),
      ),
    }))
    .sort((left, right) => left.name.localeCompare(right.name));

  for (const sourceFile of moduleSources) {
    const visit = (node) => {
      if (ts.isFunctionDeclaration(node) && node.name && node.body) {
        const symbol = symbolIdentity(checker, node.name);
        const signature = checker
          .getSignaturesOfType(
            checker.getTypeAtLocation(node.name),
            ts.SignatureKind.Call,
          )
          .find(
            (candidate) =>
              returnBrandNames(checker, candidate, brands).length > 0,
          );
        if (signature && symbol && !exportedSymbols.has(symbol)) {
          let freezeCalls = 0;
          let returnedFrozenSymbol = null;
          let brandedBindingSymbol = null;
          const constructorWrites = [];
          const inspectBody = (child) => {
            if (child !== node && ts.isFunctionLike(child)) return;
            if (
              ts.isVariableDeclaration(child) &&
              ts.isIdentifier(child.name) &&
              child.initializer &&
              ts.isObjectLiteralExpression(
                unwrapExpression(child.initializer),
              ) &&
              returnBrandNames(checker, signature, brands).some((brandName) => {
                const brand = brands.find(({ name }) => name === brandName);
                return Boolean(
                  brand &&
                  objectLiteralInitializesBrand(
                    checker,
                    unwrapExpression(child.initializer),
                    brand.symbol,
                  ),
                );
              })
            ) {
              brandedBindingSymbol = symbolIdentity(checker, child.name);
            }
            if (isCanonicalObjectFreezeCall(checker, child)) {
              freezeCalls += 1;
            }
            if (
              ts.isReturnStatement(child) &&
              child.expression &&
              ts.isCallExpression(unwrapExpression(child.expression))
            ) {
              const call = unwrapExpression(child.expression);
              if (
                isCanonicalObjectFreezeCall(checker, call) &&
                call.arguments.length === 1
              ) {
                returnedFrozenSymbol = symbolIdentity(
                  checker,
                  unwrapExpression(call.arguments[0]),
                );
              }
            }
            if (
              ts.isCallExpression(child) &&
              ts.isPropertyAccessExpression(child.expression)
            ) {
              const store = storeSymbols.get(
                symbolIdentity(
                  checker,
                  unwrapExpression(child.expression.expression),
                ),
              );
              if (
                store &&
                ["add", "set"].includes(child.expression.name.text)
              ) {
                constructorWrites.push({
                  store: store.name,
                  method: child.expression.name.text,
                  argumentSymbol: child.arguments[0]
                    ? symbolIdentity(
                        checker,
                        unwrapExpression(child.arguments[0]),
                      )
                    : null,
                });
              }
            }
            ts.forEachChild(child, inspectBody);
          };
          inspectBody(node.body);
          facts.privateConstructors.push({
            name: node.name.text,
            path: relativePath(sourceFile.fileName),
            line: lineOf(sourceFile, node),
            returnBrands: returnBrandNames(checker, signature, brands),
            freezeCalls,
            returnedValueFrozen: Boolean(returnedFrozenSymbol),
            brandInitializedOnReturnedValue:
              Boolean(returnedFrozenSymbol) &&
              returnedFrozenSymbol === brandedBindingSymbol,
            issuanceWrites: constructorWrites
              .map(({ store, method, argumentSymbol }) => ({
                store,
                method,
                issuedValue:
                  Boolean(returnedFrozenSymbol) &&
                  argumentSymbol === returnedFrozenSymbol,
              }))
              .sort((left, right) =>
                `${left.store}:${left.method}`.localeCompare(
                  `${right.store}:${right.method}`,
                ),
              ),
          });
        }

        if (
          node.parameters.length === 1 &&
          node.parameters[0].type &&
          node.type &&
          ts.isIdentifier(node.parameters[0].name) &&
          isGeneratedClosedInputType(
            checker,
            node.parameters[0].type,
            governedPaths,
          ) &&
          isClosedStringLiteralType(checker.getTypeFromTypeNode(node.type)) &&
          node.body.statements.length === 1 &&
          ts.isReturnStatement(node.body.statements[0]) &&
          ts.isIdentifier(node.body.statements[0].expression) &&
          node.body.statements[0].expression.text ===
            node.parameters[0].name.text
        ) {
          const scalarCallers = new Set();
          const visitScalarCalls = (child) => {
            if (
              ts.isCallExpression(child) &&
              symbolIdentity(checker, child.expression) === symbol
            ) {
              const caller = enclosingFunctionName(checker, child);
              if (caller) scalarCallers.add(caller);
            }
            ts.forEachChild(child, visitScalarCalls);
          };
          visitScalarCalls(sourceFile);
          facts.exactGeneratedScalars.push({
            name: node.name.text,
            path: relativePath(sourceFile.fileName),
            line: lineOf(sourceFile, node),
            input: node.parameters[0].type.getText(sourceFile),
            output: node.type.getText(sourceFile),
            callers: [...scalarCallers].sort(),
          });
        }

        const resolvedParameters = node.parameters.map((parameter) =>
          parameter.type ? checker.getTypeFromTypeNode(parameter.type) : null,
        );
        if (
          resolvedParameters.length > 1 &&
          node.parameters.every(
            (parameter) =>
              parameter.type &&
              typeNodeReferencesGeneratedDefinition(
                checker,
                parameter.type,
                governedPaths,
              ),
          ) &&
          resolvedParameters.every(
            (type) =>
              type &&
              (type.flags & ts.TypeFlags.BooleanLiteral) !== 0 &&
              type.intrinsicName === "true",
          )
        ) {
          const predicateParameters = node.parameters.map((parameter) =>
            parameter.type
              ? parityParameterPredicate(checker, parameter.type)
              : null,
          );
          const predicateSymbol =
            predicateParameters.length > 0 &&
            predicateParameters[0]?.symbol &&
            predicateParameters.every(
              (parameter) =>
                parameter?.symbol === predicateParameters[0].symbol,
            )
              ? predicateParameters[0].symbol
              : null;
          const predicateDeclaration = predicateSymbol?.declarations?.find(
            (declaration) => ts.isTypeAliasDeclaration(declaration),
          );
          let totalInvocations = 0;
          let literalTrueInvocations = 0;
          const visitParityCalls = (child) => {
            if (
              ts.isCallExpression(child) &&
              symbolIdentity(checker, child.expression) === symbol &&
              ts.isExpressionStatement(child.parent) &&
              child.parent.parent === sourceFile
            ) {
              totalInvocations += 1;
              if (
                child.arguments.length === resolvedParameters.length &&
                child.arguments.every(
                  (argument) =>
                    unwrapExpression(argument).kind ===
                    ts.SyntaxKind.TrueKeyword,
                )
              ) {
                literalTrueInvocations += 1;
              }
            }
            ts.forEachChild(child, visitParityCalls);
          };
          visitParityCalls(sourceFile);
          facts.parityBindings.push({
            name: node.name.text,
            path: relativePath(sourceFile.fileName),
            line: lineOf(sourceFile, node),
            parameters: resolvedParameters.length,
            totalInvocations,
            literalTrueInvocations,
            neverFailureParameters: predicateParameters.filter(
              (parameter) => parameter?.neverFailure,
            ).length,
            predicate:
              predicateDeclaration && predicateSymbol
                ? {
                    name: predicateSymbol.name,
                    path: declarationPath(predicateDeclaration),
                    exactTwoWay: isExactTwoWayPredicate(
                      checker,
                      predicateDeclaration,
                    ),
                  }
                : null,
          });
        }
      }

      if (
        ts.isSatisfiesExpression(node) &&
        isExhaustiveGeneratedToneMap(checker, node.type, governedPaths)
      ) {
        const declaration = ts.isVariableDeclaration(node.parent)
          ? node.parent
          : null;
        const mapSymbol =
          declaration && ts.isIdentifier(declaration.name)
            ? symbolIdentity(checker, declaration.name)
            : null;
        const consumers = new Set();
        if (mapSymbol) {
          const visitMapUses = (child) => {
            if (
              ts.isElementAccessExpression(child) &&
              symbolIdentity(checker, unwrapExpression(child.expression)) ===
                mapSymbol
            ) {
              const consumer = enclosingFunctionName(checker, child);
              if (consumer) consumers.add(consumer);
            }
            ts.forEachChild(child, visitMapUses);
          };
          visitMapUses(sourceFile);
        }
        facts.exhaustiveToneMaps.push({
          path: relativePath(sourceFile.fileName),
          line: lineOf(sourceFile, node),
          target: node.type.getText(sourceFile),
          consumers: [...consumers].sort(),
        });
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  for (const [factoryName, { declaration, row }] of factoryDeclarations) {
    const issuedReturns = [];
    const issuanceCalls = [];
    const ownerMembership = [];
    let returnStatements = 0;
    const sourceFile = declaration.getSourceFile();
    const parameterSymbols = new Map();
    for (const parameter of declaration.parameters ?? []) {
      if (!ts.isIdentifier(parameter.name) || !parameter.type) continue;
      const proof = terminalTypeDeclarationPaths(checker, parameter.type);
      if (
        proof.complete &&
        proof.paths.size > 0 &&
        [...proof.paths].every((candidatePath) =>
          governedPaths.has(candidatePath),
        )
      ) {
        parameterSymbols.set(
          symbolIdentity(checker, parameter.name),
          parameter.name.text,
        );
      }
    }
    const visit = (node) => {
      if (node !== declaration && ts.isFunctionLike(node)) return;
      if (ts.isReturnStatement(node)) returnStatements += 1;
      if (ts.isCallExpression(node)) {
        const returnedBrands = callAuthorityBrandNames(checker, node, brands);
        if (returnedBrands.some((brand) => row.returnBrands.includes(brand))) {
          const returnStatement = directReturnStatementForCall(node);
          const callFact = {
            position: node.getStart(sourceFile),
            ...brandedCallPosture(node),
            directReturn: Boolean(returnStatement),
            placement: returnStatement
              ? directReturnPlacement(returnStatement, declaration.body)
              : null,
          };
          issuanceCalls.push(callFact);
          if (returnStatement) issuedReturns.push(callFact);
        }
      }

      if (
        ts.isIfStatement(node) &&
        node.parent === declaration.body &&
        statementThrows(node.thenStatement)
      ) {
        const membershipCall = negatedIncludesCall(node);
        const receiver = membershipCall
          ? directRootIdentifier(membershipCall.expression.expression)
          : null;
        const argument = membershipCall?.arguments[0]
          ? unwrapExpression(membershipCall.arguments[0])
          : null;
        const receiverParameter = receiver
          ? parameterSymbols.get(symbolIdentity(checker, receiver))
          : undefined;
        const argumentParameter =
          argument && ts.isIdentifier(argument)
            ? parameterSymbols.get(symbolIdentity(checker, argument))
            : undefined;
        if (membershipCall && argumentParameter) {
          const receiverExpression = unwrapExpression(
            membershipCall.expression.expression,
          );
          ownerMembership.push({
            factory: factoryName,
            position: node.getStart(sourceFile),
            receiverParameter: receiverParameter ?? null,
            receiverProperty:
              receiverParameter &&
              ts.isPropertyAccessExpression(receiverExpression)
                ? receiverExpression.name.text
                : null,
            argumentParameter,
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(declaration);
    issuedReturns.sort((left, right) => left.position - right.position);
    issuanceCalls.sort((left, right) => left.position - right.position);
    row.issuedReturns = issuedReturns.map(
      ({
        position: _position,
        directReturn: _direct,
        placement: _placement,
        ...returnFact
      }) => returnFact,
    );
    row.issuanceCalls = issuanceCalls.map(
      ({ position: _position, ...callFact }) => callFact,
    );
    row.returnStatements = returnStatements;
    if (
      issuedReturns.some(
        (returnFact) =>
          returnFact.presentation === "unrecognized" &&
          returnFact.tone === "neutral",
      )
    ) {
      facts.unrecognizedNeutralFactories.push(factoryName);
    }
    const firstIssuance =
      issuanceCalls[0]?.position ?? Number.POSITIVE_INFINITY;
    facts.ownerMembershipFactories.push(
      ...ownerMembership.map(({ position, ...membership }) => ({
        ...membership,
        negatedThrow: true,
        precedesIssuance: position < firstIssuance,
      })),
    );
  }

  facts.factories.sort((left, right) => left.name.localeCompare(right.name));
  facts.privateConstructors.sort((left, right) =>
    left.name.localeCompare(right.name),
  );
  facts.exhaustiveToneMaps.sort((left, right) =>
    `${left.path}:${left.line}`.localeCompare(`${right.path}:${right.line}`),
  );
  facts.exactGeneratedScalars.sort((left, right) =>
    left.name.localeCompare(right.name),
  );
  facts.parityBindings.sort((left, right) =>
    left.name.localeCompare(right.name),
  );
  facts.unrecognizedNeutralFactories.sort();
  facts.ownerMembershipFactories.sort((left, right) =>
    `${left.factory}:${left.receiverParameter}:${left.receiverProperty}:${left.argumentParameter}`.localeCompare(
      `${right.factory}:${right.receiverParameter}:${right.receiverProperty}:${right.argumentParameter}`,
    ),
  );
  facts.exportedValueConstants.sort((left, right) =>
    `${left.path}:${left.name}`.localeCompare(`${right.path}:${right.name}`),
  );
  return facts;
}

function componentPropType(checker, sourceFile, descriptor) {
  const component = moduleExports(checker, sourceFile).find(
    (symbol) => symbol.name === descriptor.component,
  );
  const declaration =
    component?.valueDeclaration ?? component?.declarations?.[0];
  if (!component || !declaration) return null;
  const componentType = checker.getTypeOfSymbolAtLocation(
    component,
    declaration,
  );
  for (const signature of checker.getSignaturesOfType(
    componentType,
    ts.SignatureKind.Call,
  )) {
    const parameter = signature.getParameters()[0];
    const parameterDeclaration =
      parameter?.valueDeclaration ?? parameter?.declarations?.[0];
    if (!parameter || !parameterDeclaration) continue;
    const props = checker.getTypeOfSymbolAtLocation(
      parameter,
      parameterDeclaration,
    );
    const property = checker.getPropertyOfType(props, descriptor.prop);
    const propertyDeclaration =
      property?.valueDeclaration ?? property?.declarations?.[0];
    if (property && propertyDeclaration) {
      return checker.getTypeOfSymbolAtLocation(property, propertyDeclaration);
    }
  }
  return null;
}

function sourceImportsAuthorityFamily(checker, sourceFile, familySymbols) {
  for (const statement of sourceFile.statements) {
    if (!ts.isImportDeclaration(statement) || !statement.importClause) continue;
    const clause = statement.importClause;
    if (
      clause.name &&
      familySymbols.has(symbolIdentity(checker, clause.name))
    ) {
      return true;
    }
    const bindings = clause.namedBindings;
    if (bindings && ts.isNamedImports(bindings)) {
      if (
        bindings.elements.some((element) =>
          familySymbols.has(symbolIdentity(checker, element.name)),
        )
      ) {
        return true;
      }
    } else if (bindings && ts.isNamespaceImport(bindings)) {
      const namespaceBinding = checker.getSymbolAtLocation(bindings.name);
      const namespaceType = checker.getTypeAtLocation(bindings.name);
      let used = false;
      const visit = (node) => {
        if (
          ts.isPropertyAccessExpression(node) ||
          ts.isElementAccessExpression(node)
        ) {
          const expression = unwrapExpression(node.expression);
          if (checker.getSymbolAtLocation(expression) === namespaceBinding) {
            const memberName = ts.isPropertyAccessExpression(node)
              ? node.name.text
              : ts.isStringLiteralLike(node.argumentExpression)
                ? node.argumentExpression.text
                : null;
            let member = memberName
              ? checker.getPropertyOfType(namespaceType, memberName)
              : undefined;
            if (member && (member.flags & ts.SymbolFlags.Alias) !== 0) {
              member = checker.getAliasedSymbol(member);
            }
            if (member && familySymbols.has(member)) {
              used = true;
              return;
            }
          }
        }
        if (!used) ts.forEachChild(node, visit);
      };
      visit(sourceFile);
      if (used) return true;
    }
  }
  return false;
}

function hasAuthorityGovernanceEdge(sourceFile, componentNames, objectNames) {
  let found = false;
  const visit = (node) => {
    if (
      ts.isVariableDeclaration(node) &&
      ts.isIdentifier(node.name) &&
      objectNames.has(node.name.text) &&
      node.initializer
    ) {
      const collection = unwrapExpression(node.initializer);
      if (ts.isObjectLiteralExpression(collection)) {
        const names = new Set(
          collection.properties
            .map((property) => propertyNameText(property.name))
            .filter(Boolean),
        );
        if ([...componentNames].every((name) => names.has(name))) found = true;
      } else if (ts.isArrayLiteralExpression(collection)) {
        const names = new Set(
          collection.elements
            .filter((element) => ts.isStringLiteralLike(element))
            .map((element) => element.text),
        );
        if ([...componentNames].every((name) => names.has(name))) found = true;
      }
    }
    if (!found) ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return found;
}

const anyUnknownTypeCache = new WeakMap();

function declarationsAreExternalTypeBoundary(declarations) {
  return (
    declarations.length > 0 &&
    declarations.every((declaration) => {
      const sourceFile = declaration.getSourceFile();
      return (
        sourceFile.hasNoDefaultLib ||
        sourceFile.fileName.split(path.sep).includes("node_modules")
      );
    })
  );
}

function isExternalTypeExpansionBoundary(type) {
  const symbols = [
    type.aliasSymbol,
    type.getSymbol?.(),
    type.target?.aliasSymbol,
    type.target?.getSymbol?.(),
  ].filter(Boolean);
  const declarations = symbols.flatMap((symbol) => symbol.declarations ?? []);
  return declarationsAreExternalTypeBoundary(declarations);
}

function typeNodeIsExternalTypeBoundary(checker, node) {
  if (!ts.isTypeReferenceNode(node)) return false;
  const name = ts.isQualifiedName(node.typeName)
    ? node.typeName.right
    : node.typeName;
  const symbol = resolvedSymbol(checker, name);
  return declarationsAreExternalTypeBoundary(symbol?.declarations ?? []);
}

function typeContainsAnyOrUnknown(checker, type, seen = new Set()) {
  if (!type) return false;
  let cache = anyUnknownTypeCache.get(checker);
  if (!cache) {
    cache = new Map();
    anyUnknownTypeCache.set(checker, cache);
  }
  if (cache.has(type)) return cache.get(type);
  if ((type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) !== 0) {
    cache.set(type, true);
    return true;
  }
  if (seen.has(type)) return false;
  seen.add(type);
  if (isExternalTypeExpansionBoundary(type)) {
    cache.set(type, false);
    return false;
  }

  for (const member of type.types ?? []) {
    if (typeContainsAnyOrUnknown(checker, member, seen)) {
      cache.set(type, true);
      return true;
    }
  }
  const typeArguments = [
    ...(type.aliasTypeArguments ?? []),
    ...((type.flags & ts.TypeFlags.Object) !== 0 &&
    (type.objectFlags & ts.ObjectFlags.Reference) !== 0
      ? checker.getTypeArguments(type)
      : []),
  ];
  for (const argument of typeArguments) {
    if (typeContainsAnyOrUnknown(checker, argument, seen)) {
      cache.set(type, true);
      return true;
    }
  }
  if ((type.flags & ts.TypeFlags.TypeParameter) !== 0) {
    const constraint = checker.getBaseConstraintOfType(type);
    if (
      constraint &&
      constraint !== type &&
      typeContainsAnyOrUnknown(checker, constraint, seen)
    ) {
      cache.set(type, true);
      return true;
    }
  }
  if ((type.flags & ts.TypeFlags.Object) === 0) {
    cache.set(type, false);
    return false;
  }

  for (const indexType of [
    type.getStringIndexType(),
    type.getNumberIndexType(),
  ]) {
    if (typeContainsAnyOrUnknown(checker, indexType, seen)) {
      cache.set(type, true);
      return true;
    }
  }
  for (const property of checker.getPropertiesOfType(type)) {
    const declaration = property.valueDeclaration ?? property.declarations?.[0];
    if (
      declaration &&
      typeContainsAnyOrUnknown(
        checker,
        checker.getTypeOfSymbolAtLocation(property, declaration),
        seen,
      )
    ) {
      cache.set(type, true);
      return true;
    }
  }
  for (const signature of [
    ...checker.getSignaturesOfType(type, ts.SignatureKind.Call),
    ...checker.getSignaturesOfType(type, ts.SignatureKind.Construct),
  ]) {
    if (
      typeContainsAnyOrUnknown(
        checker,
        checker.getReturnTypeOfSignature(signature),
        seen,
      )
    ) {
      cache.set(type, true);
      return true;
    }
    for (const parameter of signature.getParameters()) {
      const declaration =
        parameter.valueDeclaration ?? parameter.declarations?.[0];
      if (
        declaration &&
        typeContainsAnyOrUnknown(
          checker,
          checker.getTypeOfSymbolAtLocation(parameter, declaration),
          seen,
        )
      ) {
        cache.set(type, true);
        return true;
      }
    }
  }
  cache.set(type, false);
  return false;
}

function typeNodeExplicitlyContainsAnyOrUnknown(node) {
  if (
    node.kind === ts.SyntaxKind.AnyKeyword ||
    node.kind === ts.SyntaxKind.UnknownKeyword
  ) {
    return true;
  }
  let found = false;
  ts.forEachChild(node, (child) => {
    if (!found && typeNodeExplicitlyContainsAnyOrUnknown(child)) found = true;
  });
  return found;
}

function typeNodeContainsAnyOrUnknown(checker, node) {
  if (typeNodeExplicitlyContainsAnyOrUnknown(node)) return true;
  if (typeNodeIsExternalTypeBoundary(checker, node)) return false;
  return (
    typeContainsAnyOrUnknown(checker, checker.getTypeFromTypeNode(node))
  );
}

function isGeneratedToneMapTarget(checker, typeNode, governedPaths) {
  return (
    ts.isTypeReferenceNode(typeNode) &&
    typeNode.typeArguments?.length === 2 &&
    ts.isIndexedAccessTypeNode(typeNode.typeArguments[0]) &&
    isGeneratedClosedInputType(
      checker,
      typeNode.typeArguments[0],
      governedPaths,
    ) &&
    isAtlasBadgeToneType(checker, typeNode.typeArguments[1])
  );
}

function isExhaustiveGeneratedToneMap(checker, typeNode, governedPaths) {
  const recordSymbol = ts.isTypeReferenceNode(typeNode)
    ? symbolIdentity(checker, typeNode.typeName)
    : undefined;
  const recordDeclarations = recordSymbol?.declarations ?? [];
  const isStandardRecord =
    recordDeclarations.length === 1 &&
    recordDeclarations.every(
      (declaration) =>
        ts.isTypeAliasDeclaration(declaration) &&
        declaration.name.text === "Record" &&
        declaration.getSourceFile().hasNoDefaultLib &&
        /\/typescript\/lib\/lib\.es5\.d\.ts$/u.test(
          declaration.getSourceFile().fileName.split(path.sep).join("/"),
        ),
    );
  return (
    isStandardRecord &&
    isGeneratedToneMapTarget(checker, typeNode, governedPaths)
  );
}

function authorityEscapeSite(sourceFile, node, pathOf, construct, target) {
  const location = sourceFile.getLineAndCharacterOfPosition(
    node.getStart(sourceFile),
  );
  return {
    path: pathOf(sourceFile),
    line: location.line + 1,
    column: location.character + 1,
    construct,
    target,
    siteSha256: textSha256(node.getText(sourceFile)),
  };
}

function directiveEscapeSites(sourceFile, pathOf) {
  const sites = [];
  const addDirective = (range, construct, target) => {
    const text = sourceFile.text.slice(range.pos, range.end);
    const location = sourceFile.getLineAndCharacterOfPosition(range.pos);
    sites.push({
      path: pathOf(sourceFile),
      line: location.line + 1,
      column: location.character + 1,
      construct,
      target,
      siteSha256: textSha256(text),
    });
  };
  for (const directive of sourceFile.commentDirectives ?? []) {
    if (directive.type === ts.CommentDirectiveType.Ignore) {
      addDirective(directive.range, "ts_ignore", "@ts-ignore");
    } else if (directive.type === ts.CommentDirectiveType.ExpectError) {
      addDirective(directive.range, "ts_expect_error", "@ts-expect-error");
    }
  }
  const noCheckPragma = sourceFile.pragmas?.get("ts-nocheck");
  const noCheckPragmas = Array.isArray(noCheckPragma)
    ? noCheckPragma
    : noCheckPragma
      ? [noCheckPragma]
      : [];
  for (const pragma of noCheckPragmas) {
    if (pragma.range) {
      addDirective(pragma.range, "ts_nocheck", "@ts-nocheck");
    }
  }
  return sites;
}

function collectAuthorityEscapeFacts(
  program,
  candidates,
  pathOf,
  descriptors,
  generatedDefinitionPaths,
  governanceObjectNames,
  authorityIssuerCallerPaths,
) {
  if (!Array.isArray(descriptors) || descriptors.length === 0) {
    return {
      authorityPathFiles: [],
      authorityEscapeSites: [],
      authorityIssuerFacts: emptyAuthorityIssuerFacts(),
    };
  }
  const checker = program.getTypeChecker();
  const sourceByPath = new Map(
    program
      .getSourceFiles()
      .map((sourceFile) => [relativePath(sourceFile.fileName), sourceFile]),
  );
  const brandSymbols = new Set();
  const issuerPaths = new Set();
  for (const descriptor of descriptors) {
    const sourceFile = sourceByPath.get(descriptor.componentDeclarationPath);
    if (!sourceFile) continue;
    issuerPaths.add(descriptor.componentDeclarationPath);
    const propType = componentPropType(checker, sourceFile, descriptor);
    collectBrandsInType(checker, propType, brandSymbols);
  }
  for (const brand of brandSymbols) {
    for (const declaration of brand.declarations ?? []) {
      const brandPath = declarationPath(declaration);
      if (brandPath) issuerPaths.add(brandPath);
    }
  }
  for (const issuerPath of [...issuerPaths]) {
    const sourceFile = sourceByPath.get(issuerPath);
    if (!sourceFile) continue;
    const visitBrands = (node) => {
      if (ts.isPropertySignature(node) || ts.isPropertyDeclaration(node)) {
        const brand = privateUniqueBrandSymbol(checker, node);
        if (brand) brandSymbols.add(brand);
      }
      ts.forEachChild(node, visitBrands);
    };
    visitBrands(sourceFile);
  }
  for (const brand of brandSymbols) {
    for (const declaration of brand.declarations ?? []) {
      const brandPath = declarationPath(declaration);
      if (brandPath) issuerPaths.add(brandPath);
    }
  }
  const governedPaths = new Set(generatedDefinitionPaths ?? []);
  const authorityIssuerFacts = collectAuthorityIssuerFacts(
    checker,
    sourceByPath,
    brandSymbols,
    generatedDefinitionPaths,
    program.getCompilerOptions(),
    authorityIssuerCallerPaths,
  );

  const familySymbols = new Set();
  for (const issuerPath of issuerPaths) {
    const sourceFile = sourceByPath.get(issuerPath);
    if (!sourceFile) continue;
    for (const symbol of moduleExports(checker, sourceFile)) {
      const declaration = symbol.valueDeclaration ?? symbol.declarations?.[0];
      if (!declaration) continue;
      const valueType = checker.getTypeOfSymbolAtLocation(symbol, declaration);
      const declaredType =
        (symbol.flags & ts.SymbolFlags.Type) !== 0
          ? checker.getDeclaredTypeOfSymbol(symbol)
          : null;
      if (
        typeTouchesAuthorityBrand(checker, valueType, brandSymbols) ||
        typeTouchesAuthorityBrand(checker, declaredType, brandSymbols)
      ) {
        familySymbols.add(symbol);
      }
    }
  }

  const componentNames = new Set(descriptors.map((item) => item.component));
  const objectNames = new Set(governanceObjectNames ?? []);
  const pathRows = [];
  const authoritySources = [];
  for (const sourceFile of candidates) {
    const relative = pathOf(sourceFile);
    const edges = [];
    if (issuerPaths.has(relative)) edges.push("issuer_declaration");
    if (
      moduleExports(checker, sourceFile).some((symbol) =>
        familySymbols.has(symbol),
      )
    ) {
      edges.push("authority_reexport");
    }
    if (sourceImportsAuthorityFamily(checker, sourceFile, familySymbols)) {
      edges.push("authority_import");
    }
    if (hasAuthorityGovernanceEdge(sourceFile, componentNames, objectNames)) {
      edges.push("governance_owner");
    }
    if (edges.length === 0) continue;
    authoritySources.push(sourceFile);
    pathRows.push({
      path: relative,
      edges: [...new Set(edges)].sort(),
      sourceSha256: textSha256(sourceFile.text),
    });
  }

  const sites = [];
  for (const sourceFile of authoritySources) {
    sites.push(...directiveEscapeSites(sourceFile, pathOf));
    const visit = (node) => {
      if (ts.isAsExpression(node) || ts.isTypeAssertionExpression(node)) {
        sites.push(
          authorityEscapeSite(
            sourceFile,
            node,
            pathOf,
            ts.isAsExpression(node) ? "as_assertion" : "type_assertion",
            node.type.getText(sourceFile),
          ),
        );
      } else if (node.kind === ts.SyntaxKind.AnyKeyword) {
        sites.push(
          authorityEscapeSite(sourceFile, node, pathOf, "explicit_any", "any"),
        );
      } else if (ts.isSatisfiesExpression(node)) {
        const targetType = checker.getTypeFromTypeNode(node.type);
        const proof = terminalTypeDeclarationPaths(checker, node.type);
        const isGeneratedConformance =
          proof.complete &&
          proof.paths.size > 0 &&
          [...proof.paths].every((candidatePath) =>
            governedPaths.has(candidatePath),
          );
        let safety = "unrelated_conformance";
        if (isExhaustiveGeneratedToneMap(checker, node.type, governedPaths)) {
          safety = "exhaustive_generated_record";
        } else if (
          isGeneratedToneMapTarget(checker, node.type, governedPaths)
        ) {
          safety = "unsafe_exhaustiveness_lookalike";
        } else if (isGeneratedConformance) {
          safety = "generated_conformance";
        } else if (typeNodeContainsAnyOrUnknown(checker, node.type)) {
          safety = "unsafe_widening";
        } else if (typeNodeIsExternalTypeBoundary(checker, node.type)) {
          safety = "unrelated_conformance";
        } else if (
          typeTouchesAuthorityBrand(checker, targetType, brandSymbols)
        ) {
          safety = "unsafe_brand";
        }
        sites.push({
          ...authorityEscapeSite(
            sourceFile,
            node,
            pathOf,
            "satisfies",
            node.type.getText(sourceFile),
          ),
          safety,
        });
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  const sortKey = (item) =>
    `${item.path}:${String(item.line ?? 0).padStart(8, "0")}:${String(item.column ?? 0).padStart(8, "0")}:${item.construct ?? ""}`;
  return {
    authorityPathFiles: pathRows.sort((left, right) =>
      left.path.localeCompare(right.path),
    ),
    authorityEscapeSites: sites.sort((left, right) =>
      sortKey(left).localeCompare(sortKey(right)),
    ),
    authorityIssuerFacts,
  };
}

function collectProgramFacts(
  program,
  protectedDefinitions = [],
  generatedDefinitionPaths = [],
  authorityPropDescriptors = [],
  authorityPathDescriptors = [],
  authorityGovernanceObjects = [],
  authorityIssuerCallerPaths = [],
) {
  const checker = program.getTypeChecker();
  const definitions = [];
  const authorityCandidates = [];
  const authorityCandidateKeys = new Set();
  const definitionNodes = new Set();
  const definitionSources = program
    .getSourceFiles()
    .filter((sourceFile) => isDefinitionSource(sourceFile.fileName));
  const statusInventorySources = definitionSources.filter((sourceFile) =>
    isDashboardStatusInventorySource(sourceFile.fileName),
  );
  const atlasUiProductionSources = definitionSources.filter((sourceFile) =>
    relativePath(sourceFile.fileName).startsWith("packages/atlas-ui/src/"),
  );
  const dashboardProductionSources = definitionSources.filter((sourceFile) =>
    relativePath(sourceFile.fileName).startsWith(DASHBOARD_SOURCE_PREFIX),
  );
  const definitionSourceReceipt = sourceFileSetReceipt(definitionSources);
  const atlasUiSourceReceipt = sourceFileSetReceipt(atlasUiProductionSources);
  const dashboardSourceReceipt = sourceFileSetReceipt(dashboardProductionSources);
  const statusInventorySourceReceipt = sourceFileSetReceipt(statusInventorySources);
  const statusAliasSymbols = collectReferencedStatusAliases(
    statusInventorySources,
    checker,
  );

  for (const sourceFile of statusInventorySources) {
    const visit = (node) => {
      const constFact = constVocabularyFact(
        node,
        sourceFile,
        relativePath(sourceFile.fileName),
        checker,
      );
      if (constFact) {
        const key = JSON.stringify(constFact);
        if (!authorityCandidateKeys.has(key)) {
          authorityCandidateKeys.add(key);
          authorityCandidates.push(constFact);
        }
      }
      const returnFact = semanticReturnFact(
        node,
        sourceFile,
        relativePath(sourceFile.fileName),
      );
      if (returnFact) {
        const key = JSON.stringify(returnFact);
        if (!authorityCandidateKeys.has(key)) {
          authorityCandidateKeys.add(key);
          authorityCandidates.push(returnFact);
        }
      }
      const interactionWrapperAlias =
        ts.isTypeAliasDeclaration(node) &&
        (isInteractionStateDeclaration(node, checker) ||
          typeNodeResolvesToInteractionState(node.type, checker));
      if (
        !interactionWrapperAlias &&
        (ts.isTypeAliasDeclaration(node) || ts.isEnumDeclaration(node)) &&
        (semanticName(node.name.text) ||
          statusAliasSymbols.has(symbolIdentity(checker, node.name)))
      ) {
        const namedStatusAlias =
          ts.isTypeAliasDeclaration(node) &&
          (node.name.text.endsWith("Status") ||
            statusAliasSymbols.has(symbolIdentity(checker, node.name)));
        const resolvedStatus = namedStatusAlias
          ? resolvedStringUnionMembers(node.type, checker)
          : null;
        const candidateUnresolved = namedStatusAlias
          ? resolvedStatus?.unresolved ?? ["non_finite_status_alias"]
          : [];
        const candidateMembers = namedStatusAlias
          ? candidateUnresolved.length === 0
            ? resolvedStatus.members
            : []
          : ts.isTypeAliasDeclaration(node)
            ? (stringUnionMembers(node.type) ?? [])
            : enumMembers(node);
        if (candidateMembers.length > 0 || candidateUnresolved.length > 0) {
          const candidate = {
            kind: "named",
            path: relativePath(sourceFile.fileName),
            startLine: lineOf(sourceFile, node),
            endLine: endLineOf(sourceFile, node),
            declarationName: node.name.text,
            ownerName: node.name.text,
            fieldName: null,
            members: candidateMembers,
            ...(candidateUnresolved.length > 0
              ? { unresolved: candidateUnresolved }
              : {}),
            typeExpression: ts.isTypeAliasDeclaration(node)
              ? node.type.getText(sourceFile)
              : node.getText(sourceFile),
          };
          const key = JSON.stringify(candidate);
          if (!authorityCandidateKeys.has(key)) {
            authorityCandidateKeys.add(key);
            authorityCandidates.push(candidate);
          }
        }
      }
      const namedStatusDeclaration =
        !interactionWrapperAlias &&
        (ts.isTypeAliasDeclaration(node) ||
          ts.isEnumDeclaration(node) ||
          ts.isInterfaceDeclaration(node)) &&
        (node.name.text.endsWith("Status") ||
          statusAliasSymbols.has(symbolIdentity(checker, node.name)));
      if (namedStatusDeclaration) {
        const aliasUsesStatusClosure =
          ts.isTypeAliasDeclaration(node) &&
          (node.name.text.endsWith("Status") ||
            statusAliasSymbols.has(symbolIdentity(checker, node.name)));
        const resolvedStatus = aliasUsesStatusClosure
          ? resolvedStringUnionMembers(node.type, checker)
          : null;
        const unresolvedStatus = aliasUsesStatusClosure
          ? resolvedStatus?.unresolved ?? ["non_finite_status_alias"]
          : [];
        const members = ts.isTypeAliasDeclaration(node)
          ? aliasUsesStatusClosure
            ? unresolvedStatus.length === 0
              ? resolvedStatus.members
              : []
            : (stringUnionMembers(node.type) ?? [])
          : ts.isEnumDeclaration(node)
            ? enumMembers(node)
            : [];
        const nameNode = node.name;
        definitionNodes.add(nameNode);
        definitions.push({
          kind: "named",
          path: relativePath(sourceFile.fileName),
          startLine: lineOf(sourceFile, node),
          endLine: endLineOf(sourceFile, node),
          declarationName: node.name.text,
          ownerName: node.name.text,
          fieldName: null,
          members,
          ...(unresolvedStatus.length > 0 ? { unresolved: unresolvedStatus } : {}),
          typeExpression: ts.isTypeAliasDeclaration(node)
            ? node.type.getText(sourceFile)
            : node.getText(sourceFile),
          symbol: symbolIdentity(checker, nameNode),
          symbolNode: nameNode,
        });
      }

      const owner = inlineOwner(node);
      const statusField = owner && isInlineStatusField(owner.fieldName);
      const aliasesOwnStatusDefinition =
        statusField &&
        statusFieldUsesOnlyNamedAliases(node, checker, statusAliasSymbols);
      const statusResolution = statusField
        ? resolvedStringUnionMembers(node, checker, { localSource: sourceFile })
        : null;
      const unresolvedStatus = statusResolution?.unresolved ?? [];
      const members = statusResolution
        ? unresolvedStatus.length === 0
          ? statusResolution.members
          : []
        : statusField
          ? null
          : stringUnionMembers(node);
      const hasVocabularyFact = members !== null || unresolvedStatus.length > 0;
      if (
        owner &&
        semanticName(owner.fieldName ?? "") &&
        hasVocabularyFact &&
        !aliasesOwnStatusDefinition
      ) {
        const candidate = associateUnionOwner(
          {
            kind: "inline",
            path: relativePath(sourceFile.fileName),
            startLine: lineOf(sourceFile, owner.declaration),
            endLine: endLineOf(sourceFile, owner.declaration),
            declarationName: null,
            ownerName: owner.ownerName,
            fieldName: owner.fieldName,
            members,
            ...(unresolvedStatus.length > 0
              ? { unresolved: unresolvedStatus }
              : {}),
            typeExpression: node.getText(sourceFile),
          },
          owner.typeDeclaration,
        );
        const key = JSON.stringify(candidate);
        if (!authorityCandidateKeys.has(key)) {
          authorityCandidateKeys.add(key);
          authorityCandidates.push(candidate);
        }
      }
      if (statusField && hasVocabularyFact && !aliasesOwnStatusDefinition) {
        const nameNode = owner.declaration.name;
        definitionNodes.add(nameNode);
        definitions.push(
          associateUnionOwner(
            {
              kind: "inline",
              path: relativePath(sourceFile.fileName),
              startLine: lineOf(sourceFile, owner.declaration),
              endLine: endLineOf(sourceFile, owner.declaration),
              declarationName: null,
              ownerName: owner.ownerName,
              fieldName: owner.fieldName,
              members,
              ...(unresolvedStatus.length > 0
                ? { unresolved: unresolvedStatus }
                : {}),
              typeExpression: node.getText(sourceFile),
              symbol: symbolIdentity(checker, nameNode),
              symbolNode: nameNode,
            },
            owner.typeDeclaration,
          ),
        );
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  const aggregatedDefinitions = aggregateUnionOwnerFacts(definitions, checker);
  const aggregatedAuthorityCandidates = aggregateUnionOwnerFacts(
    authorityCandidates,
    checker,
  );
  for (const definition of aggregatedDefinitions) {
    const consumers = new Map();
    if (definition.symbol) {
      for (const sourceFile of program.getSourceFiles()) {
        const relative = relativePath(sourceFile.fileName);
        if (!relative.startsWith("apps/runtime-dashboard/")) continue;
        const visit = (node) => {
          if (
            (ts.isIdentifier(node) || ts.isStringLiteral(node)) &&
            !definitionNodes.has(node) &&
            symbolIdentity(checker, node) === definition.symbol
          ) {
            const line = lineOf(sourceFile, node);
            const key = `${relative}:${line}`;
            consumers.set(key, {
              path: relative,
              line,
              kind: consumerKind(sourceFile, node),
            });
          }
          ts.forEachChild(node, visit);
        };
        visit(sourceFile);
      }
    }
    definition.consumers = [...consumers.values()].sort((left, right) =>
      `${left.path}:${String(left.line).padStart(8, "0")}`.localeCompare(
        `${right.path}:${String(right.line).padStart(8, "0")}`,
      ),
    );
    delete definition.symbol;
    delete definition.symbolNode;
  }
  const statusOwnership = statusInventorySources.find(
    (sourceFile) =>
      relativePath(sourceFile.fileName) ===
      "apps/runtime-dashboard/src/shared/lib/domain/statusOwnership.ts",
  );
  let factorySymbol;
  let sinkSymbol;
  if (statusOwnership) {
    for (const statement of statusOwnership.statements) {
      if (!ts.isFunctionDeclaration(statement) || !statement.name) continue;
      if (statement.name.text === "createInteractionState") {
        factorySymbol = symbolIdentity(checker, statement.name);
      }
      if (statement.name.text === "presentAuthority") {
        sinkSymbol = symbolIdentity(checker, statement.name);
      }
    }
  }
  const interactionLeaks = collectInteractionLeaks(statusInventorySources, {
    binding(node) {
      if (!ts.isIdentifier(node) && !ts.isPropertyAccessExpression(node)) {
        return undefined;
      }
      return symbolIdentity(checker, node);
    },
    isFactory(node) {
      return (
        factorySymbol !== undefined &&
        symbolIdentity(checker, node) === factorySymbol
      );
    },
    isSink(node) {
      return (
        sinkSymbol !== undefined && symbolIdentity(checker, node) === sinkSymbol
      );
    },
    path(sourceFile) {
      return relativePath(sourceFile.fileName);
    },
  });
  const protectedRevivals = collectProtectedRevivals(
    statusInventorySources,
    protectedDefinitions,
    (sourceFile) => relativePath(sourceFile.fileName),
    checker,
    new Set(generatedDefinitionPaths),
  );
  const authorityEscapeFacts = collectAuthorityEscapeFacts(
    program,
    program.getSourceFiles().filter((sourceFile) => {
      const relative = relativePath(sourceFile.fileName);
      return (
        relative.startsWith("apps/runtime-dashboard/src/") ||
        relative.startsWith("packages/atlas-ui/src/") ||
        relative.startsWith("packages/atlas-ui/tests/")
      );
    }),
    (sourceFile) => relativePath(sourceFile.fileName),
    authorityPathDescriptors,
    generatedDefinitionPaths,
    authorityGovernanceObjects,
    authorityIssuerCallerPaths,
  );
  const capabilityDiscoveryFacts = {
    productionFiles: statusInventorySources.length,
    ...collectCapabilityDiscoveryFacts(
      statusInventorySources,
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
    ),
  };
  const offlineQueueProductionSources = statusInventorySources.filter(
    (sourceFile) => isOfflineQueueProductionSource(sourceFile.fileName),
  );
  const offlineQueueFacts = collectOfflineQueueFacts(
    offlineQueueProductionSources,
    (sourceFile) => relativePath(sourceFile.fileName),
  );
  offlineQueueFacts.definitionFiles = statusInventorySources.length;
  offlineQueueFacts.nonTypeScriptDefinitionFiles = statusInventorySources
    .filter((sourceFile) => !/\.tsx?$/.test(relativePath(sourceFile.fileName)))
    .map((sourceFile) => relativePath(sourceFile.fileName))
    .sort();
  return {
    authorityCandidates: aggregatedAuthorityCandidates,
    definitions: aggregatedDefinitions,
    interactionLeaks,
    protectedRevivals,
    sourceDenominators: {
      atlasUiProduction: atlasUiSourceReceipt.count,
      atlasUiProductionSources: atlasUiSourceReceipt,
      dashboardProduction: dashboardSourceReceipt.count,
      dashboardProductionSources: dashboardSourceReceipt,
      definitionSources: definitionSourceReceipt,
      statusInventorySources: statusInventorySourceReceipt,
      selection: {
        included_roots: [
          "apps/runtime-dashboard/src/",
          "packages/atlas-ui/src/",
        ],
        exclusion_rules: [
          "exclude apps/runtime-dashboard/src/api/types.ts as generated definitions",
          "exclude TypeScript files matching .test, .spec, .a11y.test, .a11y.spec, or .stories suffix patterns",
          "do not exclude apps/runtime-dashboard/src/test/ directories as a whole",
        ],
        status_inventory_scope:
          "dashboard src TypeScript sources selected by isDashboardStatusInventorySource, including selected src/test protocol and fixture files",
      },
    },
    authoritySinkDeclarations: collectAuthoritySinkDeclarations(
      definitionSources,
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
    ),
    badgeSites: collectDirectBadgeSites(
      definitionSources,
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
    ),
    authorityPropCensus: collectAuthorityPropCensus(
      definitionSources,
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
      authorityPropDescriptors,
    ),
    capabilityDiscoveryFacts,
    offlineQueueFacts,
    queryCachePolicyFacts: collectQueryCachePolicyFacts(
      program.getSourceFiles(),
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
    ),
    persistenceConstructionFacts: collectPersistenceConstructionFacts(
      program,
      checker,
    ),
    authzDecisionFacts: collectAuthzDecisionFacts(program, checker),
    ...authorityEscapeFacts,
  };
}

function overrideInteractionIdentities(sourceFile, relative) {
  const factoryBindings = new Set();
  const sinkBindings = new Set();
  const namespaceBindings = new Set();
  const key = (name) => `${relative}:${name}`;
  for (const statement of sourceFile.statements) {
    if (
      !ts.isImportDeclaration(statement) ||
      !ts.isStringLiteral(statement.moduleSpecifier) ||
      !statement.moduleSpecifier.text.endsWith("statusOwnership") ||
      !statement.importClause?.namedBindings
    ) {
      continue;
    }
    const bindings = statement.importClause.namedBindings;
    if (ts.isNamespaceImport(bindings)) {
      namespaceBindings.add(bindings.name.text);
      continue;
    }
    for (const element of bindings.elements) {
      const imported = element.propertyName?.text ?? element.name.text;
      if (imported === "createInteractionState") {
        factoryBindings.add(key(element.name.text));
      }
      if (imported === "presentAuthority") {
        sinkBindings.add(key(element.name.text));
      }
    }
  }
  const matchesNamespaceMember = (node, member) => {
    const current = unwrapExpression(node);
    return (
      ts.isPropertyAccessExpression(current) &&
      ts.isIdentifier(current.expression) &&
      namespaceBindings.has(current.expression.text) &&
      current.name.text === member
    );
  };
  return {
    binding(node) {
      const current = unwrapExpression(node);
      if (ts.isIdentifier(current)) return key(current.text);
      if (ts.isPropertyAccessExpression(current)) {
        return key(current.getText(sourceFile));
      }
      return undefined;
    },
    isFactory(node) {
      const current = unwrapExpression(node);
      return (
        (ts.isIdentifier(current) && factoryBindings.has(key(current.text))) ||
        matchesNamespaceMember(current, "createInteractionState")
      );
    },
    isSink(node) {
      const current = unwrapExpression(node);
      return (
        (ts.isIdentifier(current) && sinkBindings.has(key(current.text))) ||
        matchesNamespaceMember(current, "presentAuthority")
      );
    },
    path() {
      return relative;
    },
  };
}

function createOverrideProgram(
  overrides,
  includeDashboardProgramRoots = false,
) {
  const sources = new Map(
    Object.entries(overrides).map(([relative, source]) => [
      path.resolve(repoRoot, relative),
      source,
    ]),
  );
  const configPath = path.join(dashboardRoot, "tsconfig.app.json");
  const config = ts.readConfigFile(configPath, ts.sys.readFile);
  if (config.error) {
    throw new Error(
      ts.flattenDiagnosticMessageText(config.error.messageText, "\n"),
    );
  }
  const parsed = ts.parseJsonConfigFileContent(
    config.config,
    ts.sys,
    dashboardRoot,
  );
  const options = { ...parsed.options, noEmit: true, types: [] };
  const host = ts.createCompilerHost(options, true);
  const defaultFileExists = host.fileExists.bind(host);
  const defaultGetSourceFile = host.getSourceFile.bind(host);
  const defaultReadFile = host.readFile.bind(host);
  const canonical = (fileName) => path.resolve(fileName);
  host.fileExists = (fileName) =>
    sources.has(canonical(fileName)) || defaultFileExists(fileName);
  host.readFile = (fileName) =>
    sources.get(canonical(fileName)) ?? defaultReadFile(fileName);
  host.getSourceFile = (
    fileName,
    languageVersion,
    onError,
    shouldCreateNewSourceFile,
  ) => {
    const source = sources.get(canonical(fileName));
    return source === undefined
      ? defaultGetSourceFile(
          fileName,
          languageVersion,
          onError,
          shouldCreateNewSourceFile,
        )
      : ts.createSourceFile(
          fileName,
          source,
          ts.ScriptTarget.Latest,
          true,
          fileName.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
        );
  };
  return ts.createProgram({
    host,
    options,
    rootNames: includeDashboardProgramRoots
      ? [...new Set([...parsed.fileNames, ...sources.keys()])]
      : [...sources.keys()],
  });
}

function collectOverrideFacts(
  overrides,
  protectedDefinitions = [],
  generatedDefinitionPaths = [],
  validateOverrideDiagnostics = false,
  authorityPropDescriptors = [],
  authorityPathDescriptors = [],
  authorityGovernanceObjects = [],
  includeDashboardProgramRoots = false,
  authorityIssuerCallerPaths = [],
) {
  const facts = {
    authorityCandidates: [],
    definitions: [],
    interactionLeaks: [],
    protectedRevivals: [],
    authoritySinkDeclarations: [],
    badgeSites: [],
    authorityPropCensus: [],
    authorityPathFiles: [],
    authorityEscapeSites: [],
    authorityIssuerFacts: emptyAuthorityIssuerFacts(),
    capabilityDiscoveryFacts: {
      productionFiles: 0,
      issuerCalls: [],
      featureLiterals: [],
    },
    authzDecisionFacts: {
      defaultAllowSites: [],
      hookCalls: [],
      residual: AUTHZ_DECISION_RESIDUAL,
    },
  };
  const program = createOverrideProgram(
    overrides,
    includeDashboardProgramRoots,
  );
  if (validateOverrideDiagnostics) {
    const overridePaths = new Set(
      Object.keys(overrides).map((relative) =>
        path.resolve(repoRoot, relative),
      ),
    );
    facts.overrideDiagnostics = [
      ...program.getSyntacticDiagnostics(),
      ...program.getSemanticDiagnostics(),
    ]
      .filter(
        (diagnostic) =>
          diagnostic.file &&
          overridePaths.has(path.resolve(diagnostic.file.fileName)),
      )
      .map((diagnostic) => {
        const location = diagnostic.file.getLineAndCharacterOfPosition(
          diagnostic.start ?? 0,
        );
        return {
          path: relativePath(diagnostic.file.fileName),
          line: location.line + 1,
          column: location.character + 1,
          code: diagnostic.code,
          message: ts
            .flattenDiagnosticMessageText(diagnostic.messageText, " ")
            .split(`${repoRoot}${path.sep}`)
            .join(""),
        };
      })
      .sort((left, right) =>
        `${left.path}:${String(left.line).padStart(8, "0")}:${String(left.column).padStart(8, "0")}:${left.code}:${left.message}`.localeCompare(
          `${right.path}:${String(right.line).padStart(8, "0")}:${String(right.column).padStart(8, "0")}:${right.code}:${right.message}`,
        ),
      );
  }
  const checker = program.getTypeChecker();
  const sourceFiles = Object.keys(overrides).map((relative) => {
    const sourceFile = program.getSourceFile(path.resolve(repoRoot, relative));
    if (!sourceFile) throw new Error(`missing override source: ${relative}`);
    return sourceFile;
  });
  const statusAliasSymbols = collectReferencedStatusAliases(sourceFiles, checker);
  for (const sourceFile of sourceFiles) {
    const relative = relativePath(sourceFile.fileName);
    const visit = (node) => {
      const constFact = constVocabularyFact(node, sourceFile, relative, checker);
      if (constFact) {
        facts.authorityCandidates.push(constFact);
      }
      const returnFact = semanticReturnFact(node, sourceFile, relative);
      if (returnFact) {
        facts.authorityCandidates.push(returnFact);
      }
      const interactionWrapperAlias =
        ts.isTypeAliasDeclaration(node) &&
        (isInteractionStateDeclaration(node, checker) ||
          typeNodeResolvesToInteractionState(node.type, checker));
      if (
        !interactionWrapperAlias &&
        (ts.isTypeAliasDeclaration(node) || ts.isEnumDeclaration(node))
      ) {
        const namedStatusAlias =
          ts.isTypeAliasDeclaration(node) &&
          (node.name.text.endsWith("Status") ||
            statusAliasSymbols.has(symbolIdentity(checker, node.name)));
        const statusResolution = namedStatusAlias
          ? resolvedStringUnionMembers(node.type, checker)
          : null;
        const unresolved = namedStatusAlias
          ? statusResolution?.unresolved ?? ["non_finite_status_alias"]
          : [];
        const members = namedStatusAlias
          ? unresolved.length === 0
            ? statusResolution.members
            : []
          : ts.isTypeAliasDeclaration(node)
            ? (stringUnionMembers(node.type) ?? [])
            : enumMembers(node);
        const typeExpression = ts.isTypeAliasDeclaration(node)
          ? node.type.getText(sourceFile)
          : node.getText(sourceFile);
        if (
          (members.length > 0 || unresolved.length > 0) &&
          (semanticName(node.name.text) || members.length > 1 || unresolved.length > 0)
        ) {
          facts.definitions.push({
            kind: "named",
            path: relative,
            startLine: lineOf(sourceFile, node),
            declarationName: node.name.text,
            ownerName: node.name.text,
            fieldName: null,
            members,
            ...(unresolved.length > 0 ? { unresolved } : {}),
          });
        }
        if (
          (members.length > 0 || unresolved.length > 0) &&
          (semanticName(node.name.text) || unresolved.length > 0)
        ) {
          facts.authorityCandidates.push({
            kind: "named",
            path: relative,
            startLine: lineOf(sourceFile, node),
            endLine: endLineOf(sourceFile, node),
            declarationName: node.name.text,
            ownerName: node.name.text,
            fieldName: null,
            members,
            ...(unresolved.length > 0 ? { unresolved } : {}),
            typeExpression,
          });
        }
      }
      const owner = inlineOwner(node);
      const statusField = owner && isInlineStatusField(owner.fieldName);
      const aliasesOwnStatusDefinition =
        statusField &&
        statusFieldUsesOnlyNamedAliases(node, checker, statusAliasSymbols);
      const statusResolution = statusField
        ? resolvedStringUnionMembers(node, checker, { localSource: sourceFile })
        : null;
      const unresolved = statusResolution?.unresolved ?? [];
      const members = statusField
        ? statusResolution
          ? unresolved.length === 0
            ? statusResolution.members
            : []
          : stringUnionMembers(node)
        : stringUnionMembers(node);
      const hasVocabularyFact = members !== null || unresolved.length > 0;
      if (
        owner &&
        semanticName(owner.fieldName ?? "") &&
        !aliasesOwnStatusDefinition
      ) {
        facts.authorityCandidates.push({
          kind: "inline",
          path: relative,
          startLine: lineOf(sourceFile, owner.declaration),
          endLine: endLineOf(sourceFile, owner.declaration),
          declarationName: null,
          ownerName: owner.ownerName,
          fieldName: owner.fieldName,
          members,
          ...(unresolved.length > 0 ? { unresolved } : {}),
          typeExpression: node.getText(sourceFile),
        });
        if (hasVocabularyFact && !aliasesOwnStatusDefinition) {
          facts.definitions.push({
            kind: "inline",
            path: relative,
            startLine: lineOf(sourceFile, owner.declaration),
            declarationName: null,
            ownerName: owner.ownerName,
            fieldName: owner.fieldName,
            members,
            ...(unresolved.length > 0 ? { unresolved } : {}),
          });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
    facts.interactionLeaks.push(
      ...collectInteractionLeaks(
        [sourceFile],
        overrideInteractionIdentities(sourceFile, relative),
      ),
    );
  }
  facts.protectedRevivals.push(
    ...collectProtectedRevivals(
      sourceFiles,
      protectedDefinitions,
      (sourceFile) => relativePath(sourceFile.fileName),
      checker,
      new Set(generatedDefinitionPaths),
    ),
  );
  facts.authoritySinkDeclarations.push(
    ...collectAuthoritySinkDeclarations(sourceFiles, checker, (sourceFile) =>
      relativePath(sourceFile.fileName),
    ),
  );
  facts.badgeSites.push(
    ...collectDirectBadgeSites(sourceFiles, checker, (sourceFile) =>
      relativePath(sourceFile.fileName),
    ),
  );
  facts.authorityPropCensus.push(
    ...collectAuthorityPropCensus(
      sourceFiles,
      checker,
      (sourceFile) => relativePath(sourceFile.fileName),
      authorityPropDescriptors,
    ),
  );
  const authorityEscapeFacts = collectAuthorityEscapeFacts(
    program,
    sourceFiles,
    (sourceFile) => relativePath(sourceFile.fileName),
    authorityPathDescriptors,
    generatedDefinitionPaths,
    authorityGovernanceObjects,
    authorityIssuerCallerPaths,
  );
  facts.authorityPathFiles.push(...authorityEscapeFacts.authorityPathFiles);
  facts.authorityEscapeSites.push(...authorityEscapeFacts.authorityEscapeSites);
  facts.authorityIssuerFacts = authorityEscapeFacts.authorityIssuerFacts;
  facts.capabilityDiscoveryFacts = {
    productionFiles: sourceFiles.length,
    ...collectCapabilityDiscoveryFacts(sourceFiles, checker, (sourceFile) =>
      relativePath(sourceFile.fileName),
    ),
  };
  const offlineQueueDefinitionSources = includeDashboardProgramRoots
    ? program
        .getSourceFiles()
        .filter((sourceFile) =>
          isDashboardStatusInventorySource(sourceFile.fileName),
        )
    : sourceFiles.filter((sourceFile) =>
        isDashboardStatusInventorySource(sourceFile.fileName),
      );
  facts.offlineQueueFacts = collectOfflineQueueFacts(
    offlineQueueDefinitionSources.filter((sourceFile) =>
      isOfflineQueueProductionSource(sourceFile.fileName),
    ),
    (sourceFile) => relativePath(sourceFile.fileName),
  );
  facts.offlineQueueFacts.definitionFiles =
    offlineQueueDefinitionSources.length;
  facts.offlineQueueFacts.nonTypeScriptDefinitionFiles =
    offlineQueueDefinitionSources
      .filter(
        (sourceFile) => !/\.tsx?$/.test(relativePath(sourceFile.fileName)),
      )
      .map((sourceFile) => relativePath(sourceFile.fileName))
      .sort();
  facts.queryCachePolicyFacts = collectQueryCachePolicyFacts(
    [...program.getSourceFiles()],
    checker,
    (sourceFile) => relativePath(sourceFile.fileName),
  );
  facts.persistenceConstructionFacts = collectPersistenceConstructionFacts(
    program,
    checker,
  );
  facts.authzDecisionFacts = collectAuthzDecisionFacts(program, checker);
  return facts;
}

function parseConfig(configPath, root) {
  const config = ts.readConfigFile(configPath, ts.sys.readFile);
  if (config.error) {
    throw new Error(
      ts.flattenDiagnosticMessageText(config.error.messageText, "\n"),
    );
  }
  return ts.parseJsonConfigFileContent(config.config, ts.sys, root);
}

let input = "";
for await (const chunk of process.stdin) input += chunk;
const request = input.trim() ? JSON.parse(input) : {};

if (request.sourceOverrides) {
  process.stdout.write(
    JSON.stringify(
      collectOverrideFacts(
        request.sourceOverrides,
        request.protectedDefinitions,
        request.generatedDefinitionPaths,
        request.validateOverrideDiagnostics === true,
        request.authorityPropDescriptors,
        request.authorityPathDescriptors,
        request.authorityGovernanceObjects,
        request.includeDashboardProgramRoots === true,
        request.authorityIssuerCallerPaths,
      ),
    ),
  );
} else {
  const parsed = parseConfig(
    path.join(dashboardRoot, "tsconfig.app.json"),
    dashboardRoot,
  );
  const atlasUiParsed = parseConfig(
    path.join(atlasUiRoot, "tsconfig.json"),
    atlasUiRoot,
  );
  const program = ts.createProgram({
    rootNames: [...new Set([...parsed.fileNames, ...atlasUiParsed.fileNames])],
    options: parsed.options,
  });
  process.stdout.write(
    JSON.stringify(
      collectProgramFacts(
        program,
        request.protectedDefinitions,
        request.generatedDefinitionPaths,
        request.authorityPropDescriptors,
        request.authorityPathDescriptors,
        request.authorityGovernanceObjects,
        request.authorityIssuerCallerPaths,
      ),
    ),
  );
}
