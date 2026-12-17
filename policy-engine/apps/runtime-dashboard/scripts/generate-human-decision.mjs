#!/usr/bin/env node
import fs from "node:fs/promises";
import { constants as fsConstants } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";

const GATE_COMPONENT = "HumanDecisionGateResponse";
const GATE_EXPORT = "humanDecisionGateStructure";
const SELECTOR_EXPORT = "humanDecisionReplaySelectorStructure";
const GATE_CONTRACT = "policyos.runtime.human_decision_gate.v1";
const ARTIFACT_MANIFEST_COMPONENT = "ArtifactManifestView";
const MIGRATION_HISTORY_PROPERTY = "migration_history";
const MIGRATION_HISTORY_EXPORT = "artifactManifestMigrationHistorySchema";
const OPTIONAL_V1_PROVENANCE = new Set(["source_ref"]);

function fail(message) {
  throw new Error(message);
}

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function requireRecord(value, description) {
  if (!isRecord(value)) fail(description + " must be an object");
  return value;
}

function json(value) {
  return JSON.stringify(value);
}

function decodePointerToken(value) {
  if (/~(?![01])/u.test(value))
    fail("Malformed JSON pointer token " + json(value));
  return value.replaceAll("~1", "/").replaceAll("~0", "~");
}

function componentNameFromRef(reference, owner) {
  if (typeof reference !== "string" || !reference.startsWith("#/")) {
    fail("External or invalid reference " + json(reference) + " in " + owner);
  }
  const segments = reference.slice(2).split("/").map(decodePointerToken);
  if (
    segments.length !== 3 ||
    segments[0] !== "components" ||
    segments[1] !== "schemas" ||
    !segments[2]
  ) {
    fail(
      "Reference " +
        json(reference) +
        " is outside components.schemas in " +
        owner,
    );
  }
  return segments[2];
}

function requiredPropertyNames(schema, owner) {
  if (schema.required === undefined) return new Set();
  if (
    !Array.isArray(schema.required) ||
    schema.required.some((name) => typeof name !== "string") ||
    new Set(schema.required).size !== schema.required.length
  ) {
    fail("Malformed required list in " + owner);
  }
  const properties = requireRecord(
    schema.properties ?? {},
    "properties in " + owner,
  );
  for (const name of schema.required) {
    if (!Object.hasOwn(properties, name))
      fail("Required property " + json(name) + " is missing from " + owner);
  }
  return new Set(schema.required);
}

function validateGateRoles(gateSchema) {
  const metadata = requireRecord(
    gateSchema["x-policyos"],
    "HumanDecisionGateResponse x-policyos metadata",
  );
  const expectedMetadata = {
    contract: GATE_CONTRACT,
    purpose: "review_projection",
    audience: ["reviewer", "expert", "machine"],
    tenant: "tenant_id",
    provenance: ["source_kind", "source_ref", "run_id", "verifier_epoch"],
    resolution_time: "resolved_at",
    decision_status: "status",
    authority: "operational_authority",
  };
  const extra = Object.keys(metadata).filter(
    (key) => !Object.hasOwn(expectedMetadata, key),
  );
  if (extra.length) fail("Unsupported x-policyos member " + json(extra[0]));
  for (const [key, expected] of Object.entries(expectedMetadata)) {
    if (json(metadata[key]) !== json(expected))
      fail(
        "The " + GATE_CONTRACT + " x-policyos member " + json(key) + " changed",
      );
  }

  const properties = requireRecord(
    gateSchema.properties,
    "HumanDecisionGateResponse properties",
  );
  const required = requiredPropertyNames(
    gateSchema,
    "HumanDecisionGateResponse",
  );
  const roleFields = [
    metadata.tenant,
    metadata.resolution_time,
    metadata.decision_status,
    metadata.authority,
    ...metadata.provenance,
  ];
  for (const name of roleFields) {
    if (typeof name !== "string" || !Object.hasOwn(properties, name)) {
      fail(
        "The " + GATE_CONTRACT + " role field " + json(name) + " is missing",
      );
    }
  }
  for (const name of roleFields) {
    if (OPTIONAL_V1_PROVENANCE.has(name)) {
      if (required.has(name))
        fail(
          "The " +
            GATE_CONTRACT +
            " provenance field " +
            json(name) +
            " must stay optional",
        );
    } else if (!required.has(name)) {
      fail(
        "The " +
          GATE_CONTRACT +
          " role field " +
          json(name) +
          " must remain required",
      );
    }
  }
  const authority = properties[metadata.authority];
  if (
    authority?.type !== "boolean" ||
    authority.const !== false ||
    Object.hasOwn(authority, "default")
  ) {
    fail(
      "The " +
        GATE_CONTRACT +
        " authority field must be the required literal false",
    );
  }
  if (properties[metadata.resolution_time]?.format !== "date-time") {
    fail(
      "The " + GATE_CONTRACT + " resolution-time field must remain date-time",
    );
  }
  if (
    !Array.isArray(properties[metadata.decision_status]?.enum) ||
    properties[metadata.decision_status].enum.length === 0
  ) {
    fail(
      "The " + GATE_CONTRACT + " decision-status field must retain its enum",
    );
  }
}

function schemaReferenceName(schema, owner) {
  keywords(schema, ["$ref"], owner);
  return componentNameFromRef(schema.$ref, owner);
}

function nullableSchemaValue(schema, owner, expectedType) {
  keywords(schema, ["anyOf"], owner);
  if (!Array.isArray(schema.anyOf) || schema.anyOf.length !== 2) {
    fail("Expected one nullable " + expectedType + " in " + owner);
  }
  const nullArms = schema.anyOf.filter((arm) => arm?.type === "null");
  const valueArms = schema.anyOf.filter((arm) => arm?.type !== "null");
  if (nullArms.length !== 1 || valueArms.length !== 1) {
    fail("Expected one nullable " + expectedType + " in " + owner);
  }
  keywords(nullArms[0], ["type"], owner);
  if (nullArms[0].type !== "null")
    fail("Expected a nullable " + expectedType + " in " + owner);
  return valueArms[0];
}

function nullableReferenceName(schema, owner) {
  const value = nullableSchemaValue(schema, owner, "component reference");
  return schemaReferenceName(value, owner);
}

function nullableString(schema, owner) {
  const value = nullableSchemaValue(schema, owner, "string");
  keywords(value, ["type"], owner);
  if (value.type !== "string") fail("Expected nullable string in " + owner);
}

function requireStringLiteral(schema, expected, owner) {
  requireRecord(schema, owner);
  const literal =
    schema.type === "string" &&
    (schema.const === expected ||
      (Array.isArray(schema.enum) &&
        schema.enum.length === 1 &&
        schema.enum[0] === expected));
  if (!literal) fail("Expected literal " + json(expected) + " in " + owner);
}

function migrationHistoryComponentName(schemas) {
  const manifest = requireRecord(
    schemas[ARTIFACT_MANIFEST_COMPONENT],
    ARTIFACT_MANIFEST_COMPONENT,
  );
  const properties = requireRecord(
    manifest.properties,
    ARTIFACT_MANIFEST_COMPONENT + " properties",
  );
  const required = requiredPropertyNames(manifest, ARTIFACT_MANIFEST_COMPONENT);
  if (required.has(MIGRATION_HISTORY_PROPERTY)) {
    fail("ArtifactManifestView.migration_history must remain optional");
  }
  const historySchema = requireRecord(
    properties[MIGRATION_HISTORY_PROPERTY],
    ARTIFACT_MANIFEST_COMPONENT + "." + MIGRATION_HISTORY_PROPERTY,
  );
  const componentName = nullableReferenceName(
    historySchema,
    ARTIFACT_MANIFEST_COMPONENT + "." + MIGRATION_HISTORY_PROPERTY,
  );
  const history = requireRecord(schemas[componentName], componentName);
  const historyProperties = requireRecord(
    history.properties,
    componentName + " properties",
  );
  const expectedFields = [
    "family",
    "rule_version",
    "source_version",
    "target_version",
    "outcome",
    "reason",
    "source_ref",
    "target_ref",
    "event_time",
    "record_time",
    "purpose",
    "current_authority",
  ].sort();
  if (json(Object.keys(historyProperties).sort()) !== json(expectedFields)) {
    fail(componentName + " field family changed");
  }
  if (history.type !== "object" || history.additionalProperties !== false) {
    fail(componentName + " must remain a strict object");
  }
  const historyRequired = requiredPropertyNames(history, componentName);
  if (
    historyRequired.size !== expectedFields.length ||
    expectedFields.some((field) => !historyRequired.has(field))
  ) {
    fail(
      componentName +
        " fields must remain required, with nullable values explicit",
    );
  }
  for (const field of [
    "family",
    "rule_version",
    "source_version",
    "target_version",
  ]) {
    const value = requireRecord(
      historyProperties[field],
      componentName + "." + field,
    );
    if (value.type !== "string" || value.minLength !== 1) {
      fail(componentName + "." + field + " must remain a non-empty string");
    }
  }
  const outcome = requireRecord(
    historyProperties.outcome,
    componentName + ".outcome",
  );
  if (
    outcome.type !== "string" ||
    json(outcome.enum) !== json(["converted", "blocked", "error"])
  ) {
    fail(componentName + ".outcome changed its supported migration outcomes");
  }
  nullableString(historyProperties.reason, componentName + ".reason");
  if (
    requireRecord(historyProperties.event_time, componentName + ".event_time")
      .format !== "date-time" ||
    requireRecord(historyProperties.record_time, componentName + ".record_time")
      .format !== "date-time"
  ) {
    fail(componentName + " audit times must remain date-time values");
  }
  requireStringLiteral(
    historyProperties.purpose,
    "migration_verification",
    componentName + ".purpose",
  );
  requireStringLiteral(
    historyProperties.current_authority,
    "not_established",
    componentName + ".current_authority",
  );
  const sourceRef = schemaReferenceName(
    historyProperties.source_ref,
    componentName + ".source_ref",
  );
  const targetRef = nullableReferenceName(
    historyProperties.target_ref,
    componentName + ".target_ref",
  );
  if (sourceRef !== targetRef) {
    fail(
      componentName +
        " source and target must use the same ArtifactRef contract",
    );
  }
  const artifactRef = requireRecord(schemas[sourceRef], sourceRef);
  const refProperties = requireRecord(
    artifactRef.properties,
    sourceRef + " properties",
  );
  for (const field of [
    "artifact_id",
    "kind",
    "media_type",
    "manifest_profile_sha256",
  ]) {
    if (!Object.hasOwn(refProperties, field)) {
      fail(
        sourceRef +
          "." +
          field +
          " is required for selected migration references",
      );
    }
  }
  return componentName;
}

function componentIdentifier(name) {
  if (!/^[A-Za-z_$][A-Za-z0-9_$]*$/u.test(name))
    fail(
      "Component name " +
        json(name) +
        " cannot be emitted as a JavaScript identifier",
    );
  return name + "Structure";
}

// Deliberately restricted to the forms emitted by this response family.
// Reject unknown assertions instead of compiling a more permissive decoder.
function keywords(schema, allowed, owner) {
  requireRecord(schema, owner);
  for (const k of Object.keys(schema)) {
    if (!["title", "description", "default", ...allowed].includes(k)) {
      fail("Unsupported OpenAPI keyword " + json(k) + " in " + owner);
    }
  }
}

function bounds(schema, kind, owner) {
  let result = "";
  for (const op of ["min", "max"]) {
    const key = op + kind;
    const value = schema[key];
    if (value === undefined) continue;
    if (!Number.isSafeInteger(value) || value < 0)
      fail("Malformed " + key + " in " + owner);
    result += "." + op + "(" + value + ")";
  }
  return result;
}

export function compileHumanDecisionSource(document) {
  if (!/^3\.1(?:\.|$)/u.test(document?.openapi ?? ""))
    fail("Expected an OpenAPI 3.1 document");
  const schemas = requireRecord(
    document.components?.schemas,
    "components.schemas",
  );
  const root = requireRecord(schemas[GATE_COMPONENT], GATE_COMPONENT);
  validateGateRoles(root);
  const active = new Set();
  const emitted = new Map();
  let inlineReferences = false;

  function component(name) {
    if (!Object.hasOwn(schemas, name))
      fail("Unresolved schema component " + json(name));
    if (active.has(name)) fail("Recursive component reference at " + name);
    if (inlineReferences) {
      active.add(name);
      try {
        return compile(schemas[name], name);
      } finally {
        active.delete(name);
      }
    }
    const identifier =
      name === GATE_COMPONENT ? GATE_EXPORT : componentIdentifier(name);
    if (!emitted.has(identifier)) {
      active.add(name);
      const code = compile(schemas[name], name);
      active.delete(name);
      emitted.set(identifier, code);
    }
    return identifier;
  }

  function compile(schema, owner) {
    requireRecord(schema, owner);
    if (Object.hasOwn(schema, "$ref")) {
      keywords(schema, ["$ref"], owner);
      return component(componentNameFromRef(schema.$ref, owner));
    }
    if (Object.hasOwn(schema, "anyOf")) {
      keywords(schema, ["anyOf"], owner);
      const arms = schema.anyOf;
      if (
        !Array.isArray(arms) ||
        arms.length !== 2 ||
        arms.filter((a) => a?.type === "null").length !== 1
      )
        fail("Unsupported anyOf in " + owner);
      keywords(
        arms.find((a) => a.type === "null"),
        ["type"],
        owner,
      );
      return (
        compile(
          arms.find((a) => a.type !== "null"),
          owner,
        ) + ".nullable()"
      );
    }
    if (Object.hasOwn(schema, "oneOf")) {
      keywords(schema, ["oneOf", "discriminator"], owner);
      const { propertyName, mapping } = requireRecord(
        schema.discriminator,
        "discriminator in " + owner,
      );
      keywords(schema.discriminator, ["propertyName", "mapping"], owner);
      requireRecord(mapping, "discriminator mapping in " + owner);
      if (
        typeof propertyName !== "string" ||
        !Array.isArray(schema.oneOf) ||
        schema.oneOf.length < 2
      )
        fail("Malformed discriminated union in " + owner);
      const tags = new Set();
      const branches = schema.oneOf.map((arm) => {
        keywords(arm, ["$ref"], owner);
        const name = componentNameFromRef(arm.$ref, owner);
        const ref = component(name);
        const target = schemas[name];
        const tag = target.properties?.[propertyName]?.const;
        if (
          typeof tag !== "string" ||
          tags.has(tag) ||
          mapping[tag] !== arm.$ref ||
          !target.required?.includes(propertyName)
        )
          fail("Invalid discriminator mapping or duplicate tag in " + owner);
        tags.add(tag);
        return ref;
      });
      if (Object.keys(mapping).length !== tags.size)
        fail("Incomplete discriminator coverage in " + owner);
      return (
        "z.discriminatedUnion(" +
        json(propertyName) +
        ", [" +
        branches.join(", ") +
        "])"
      );
    }
    if (Object.hasOwn(schema, "const")) {
      keywords(schema, ["const", "type"], owner);
      if (
        !["string", "boolean"].includes(schema.type) ||
        typeof schema.const !== schema.type ||
        ("default" in schema && schema.const !== schema.default)
      )
        fail("Invalid const in " + owner);
      return "z.literal(" + json(schema.const) + ")";
    }
    if (Object.hasOwn(schema, "enum")) {
      keywords(schema, ["enum", "type"], owner);
      const options = schema.enum;
      if (
        schema.type !== "string" ||
        !Array.isArray(options) ||
        !options.length ||
        options.some((x) => typeof x !== "string") ||
        new Set(options).size !== options.length
      )
        fail("Malformed enum in " + owner);
      return "z.enum(" + json(options) + ")";
    }
    if (schema.type === "string") {
      if (schema.format !== undefined) {
        keywords(schema, ["type", "format"], owner);
        if (schema.format !== "date-time")
          fail("Unsupported string format in " + owner);
        return "z.iso.datetime({ offset: true })";
      }
      keywords(schema, ["type", "minLength", "maxLength", "pattern"], owner);
      let result = "z.string()" + bounds(schema, "Length", owner);
      if (schema.pattern !== undefined) {
        if (typeof schema.pattern !== "string")
          fail("Malformed pattern in " + owner);
        const pattern = new RegExp(schema.pattern);
        result += ".regex(new RegExp(" + json(pattern.source) + "))";
      }
      return result;
    }
    if (schema.type === "array") {
      keywords(schema, ["type", "items", "minItems", "maxItems"], owner);
      return (
        "z.array(" +
        compile(schema.items, owner + "[]") +
        ")" +
        bounds(schema, "Items", owner)
      );
    }
    if (schema.type === "object") {
      const keys = ["type", "properties", "required", "additionalProperties"];
      if (schema === root) keys.push("x-policyos");
      keywords(schema, keys, owner);
      if (schema.additionalProperties !== false)
        fail("Expected additionalProperties=false in " + owner);
      const properties = requireRecord(
        schema.properties,
        "properties in " + owner,
      );
      const required = requiredPropertyNames(schema, owner);
      const fields = Object.keys(properties)
        .sort()
        .map((name) => {
          if (name === "__proto__") fail("Unsupported property in " + owner);
          const child = properties[name];
          // Match the TypeScript response view. Non-null defaults are emitted
          // by the server. A nullable field with no required flag can be absent.
          const present =
            required.has(name) ||
            (Object.hasOwn(child, "default") && child.default !== null);
          return (
            json(name) +
            ": " +
            compile(child, owner + "." + name) +
            (present ? "" : ".optional()")
          );
        });
      return "z.object({" + fields.join(", ") + "}).strict()";
    }
    fail("Unsupported schema type in " + owner);
  }

  component(GATE_COMPONENT);
  const migrationHistoryComponent = migrationHistoryComponentName(schemas);
  const previousInlineReferences = inlineReferences;
  inlineReferences = true;
  active.add(migrationHistoryComponent);
  let migrationHistoryExpression;
  try {
    migrationHistoryExpression = compile(
      schemas[migrationHistoryComponent],
      migrationHistoryComponent,
    );
  } finally {
    active.delete(migrationHistoryComponent);
    inlineReferences = previousInlineReferences;
  }
  const selector = root.properties.continuation?.anyOf?.find(
    (arm) => arm.oneOf,
  );
  if (!selector) fail("Missing continuation discriminator");
  // Reuse the exact non-null continuation decoder rather than constructing
  // another copy of its two alternatives.
  emitted.set(
    SELECTOR_EXPORT,
    GATE_EXPORT + ".shape.continuation.unwrap().unwrap()",
  );
  if (
    root.required?.includes("continuation") ||
    root.properties.continuation.default != null
  )
    fail("Expected optional nullable continuation");
  return (
    [
      "// Generated from HumanDecisionGateResponse in the Runtime OpenAPI snapshot.",
      'import { z } from "zod";',
      ...[...emitted].map(
        ([id, expression]) => "export const " + id + " = " + expression + ";",
      ),
      "// Generated from ArtifactManifestView.migration_history in the Runtime OpenAPI snapshot.",
      "export const " +
        MIGRATION_HISTORY_EXPORT +
        " = " +
        migrationHistoryExpression +
        ";",
    ].join("\n\n") + "\n"
  );
}

export function parseCliArguments(argv) {
  const values = new Map();
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag !== "--openapi" && flag !== "--output")
      fail("Unknown argument: " + flag);
    const value = argv[index + 1];
    if (!value || value.startsWith("--")) fail(flag + " requires a file path");
    if (values.has(flag)) fail("Duplicate argument " + flag);
    values.set(flag, value);
    index += 1;
  }
  if (!values.has("--openapi") || !values.has("--output")) {
    fail(
      "Usage: node generate-human-decision.mjs --openapi FILE --output FILE",
    );
  }
  return { openapi: values.get("--openapi"), output: values.get("--output") };
}

async function readRegularFile(filePath, description) {
  const resolved = path.resolve(filePath);
  const info = await fs.lstat(resolved);
  if (!info.isFile() || info.isSymbolicLink()) {
    fail(description + " must be a regular file");
  }
  return fs.readFile(resolved, "utf8");
}

async function writeGeneratedFile(filePath, contents) {
  const outputPath = path.resolve(filePath);
  const parent = path.dirname(outputPath);
  const name = path.basename(outputPath);
  let previous;
  try {
    previous = await fs.lstat(outputPath);
    if (
      !previous.isFile() ||
      previous.isSymbolicLink() ||
      previous.nlink !== 1
    ) {
      fail("Output must be a regular, singly linked file");
    }
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  const temporary = path.join(
    parent,
    "." + name + "." + process.pid + "." + randomUUID() + ".tmp",
  );
  const mode = previous ? previous.mode & 0o777 : 0o644;
  let handle;
  try {
    handle = await fs.open(
      temporary,
      fsConstants.O_WRONLY |
        fsConstants.O_CREAT |
        fsConstants.O_EXCL |
        fsConstants.O_NOFOLLOW,
      mode,
    );
    if ((await handle.stat()).nlink !== 1)
      fail("Temporary output has unexpected hard links");
    await handle.writeFile(contents, "utf8");
    await handle.sync();
    await handle.close();
    handle = undefined;
    if (previous) {
      const current = await fs.lstat(outputPath);
      if (
        !current.isFile() ||
        current.isSymbolicLink() ||
        current.nlink !== 1 ||
        current.dev !== previous.dev ||
        current.ino !== previous.ino
      ) {
        fail("Output changed while generation was in progress");
      }
    } else {
      try {
        await fs.lstat(outputPath);
        fail("Output appeared while generation was in progress");
      } catch (error) {
        if (error?.code !== "ENOENT") throw error;
      }
    }
    await fs.rename(temporary, outputPath);
  } catch (error) {
    if (handle) await handle.close().catch(() => {});
    await fs.unlink(temporary).catch(() => {});
    throw error;
  }
}

export async function main(argv = process.argv.slice(2)) {
  const args = parseCliArguments(argv);
  const inputPath = path.resolve(args.openapi);
  const outputPath = path.resolve(args.output);
  if (inputPath === outputPath)
    fail("OpenAPI input and generated output must be different files");
  const documentText = await readRegularFile(inputPath, "OpenAPI input");
  let document;
  try {
    document = JSON.parse(documentText);
  } catch (error) {
    fail("OpenAPI input is not valid JSON: " + error.message);
  }
  const source = compileHumanDecisionSource(document);
  await writeGeneratedFile(outputPath, source);
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  main().catch((error) => {
    console.error("generate-human-decision: " + error.message);
    process.exitCode = 1;
  });
}
