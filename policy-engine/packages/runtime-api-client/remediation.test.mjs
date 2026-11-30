import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import test from "node:test";

const PACKAGE_ROOT = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(PACKAGE_ROOT, "../..");
const SPEC_PATH = path.join(
  PROJECT_ROOT,
  "schemas/runtime_api_v1.openapi.json",
);
const GENERATOR = path.join(
  PACKAGE_ROOT,
  "scripts/generate-runtime-api-client.sh",
);

test("package generation keeps raw client intermediates outside the output family", () => {
  const outputRoot = mkdtempSync(
    path.join(os.tmpdir(), "polisyos-runtime-client-remediation-"),
  );
  const specRoot = mkdtempSync(
    path.join(os.tmpdir(), "polisyos-runtime-client-remediation-spec-"),
  );
  const openapiPath = path.join(specRoot, "override.openapi.json");
  try {
    const openapi = JSON.parse(readFileSync(SPEC_PATH, "utf8"));
    openapi.paths["/api/v1/cli-01-openapi-override-witness"] = {
      get: {
        operationId: "get_cli_01_openapi_override_witness",
        responses: {
          200: {
            content: {
              "application/json": {
                schema: {
                  properties: { witness: { type: "string" } },
                  required: ["witness"],
                  type: "object",
                },
              },
            },
            description: "CLI-01 override witness",
          },
        },
      },
    };
    writeFileSync(openapiPath, JSON.stringify(openapi), "utf8");
    execFileSync(
      "bash",
      [GENERATOR, "--openapi", openapiPath, "--output-root", outputRoot],
      { cwd: PROJECT_ROOT, stdio: "pipe" },
    );

    const observed = [];
    const walk = (directory) => {
      for (const entry of readdirSync(directory, { withFileTypes: true })) {
        const entryPath = path.join(directory, entry.name);
        if (entry.isDirectory()) walk(entryPath);
        else observed.push(path.relative(outputRoot, entryPath));
      }
    };
    walk(outputRoot);

    assert.deepEqual(observed.sort(), [
      "packages/runtime-api-client/canonicalRuntimeApiClient.js",
      "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
      "packages/runtime-api-client/types.ts",
    ]);
    assert.match(
      readFileSync(
        path.join(
          outputRoot,
          "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
        ),
        "utf8",
      ),
      /cli-01-openapi-override-witness/,
    );
  } finally {
    rmSync(outputRoot, { recursive: true, force: true });
    rmSync(specRoot, { recursive: true, force: true });
  }
});

test("the committed package surface does not retain raw generated twins", () => {
  assert.equal(
    existsSync(path.join(PACKAGE_ROOT, "runtimeApiClient.ts")),
    false,
  );
  assert.equal(
    existsSync(path.join(PACKAGE_ROOT, "runtimeApiClient.js")),
    false,
  );
});

test("generated wire keys remain own data properties in the native pipeline", () => {
  const tmp = mkdtempSync(
    path.join(os.tmpdir(), "polisyos-runtime-client-wire-"),
  );
  const literalPath =
    "/wire/" +
    String.fromCharCode(96) +
    "/" +
    String.fromCharCode(92) +
    "/$" +
    "{literal}";
  const firstPathKey = "item-id";
  const secondPathKey = 'item"\\key';
  const ordinaryQueryKeys = ["filter-mode", "filter_mode", 'filter"\\key'];
  const reserved = ["__proto__", "constructor", "toString"];
  const params = (names, location) =>
    names.map((name) => ({
      name,
      in: location,
      required: location === "path",
      schema: { type: "string" },
    }));
  const get = (name, parameters) => ({
    get: {
      operationId: name,
      parameters,
      responses: { 200: { description: "wire fixture" } },
    },
  });
  const spec = {
    openapi: "3.1.0",
    info: { title: "CLI-01 wire fixture", version: "1.0.0" },
    components: {
      schemas: {
        WireFixture: {
          type: "object",
          properties: { result: { type: "string" } },
        },
      },
    },
    paths: {
      [literalPath + "/{" + firstPathKey + "}"]: get("get_primary", [
        ...params([firstPathKey], "path"),
        ...params(ordinaryQueryKeys, "query"),
        ...params(["X-Trace-ID"], "header"),
      ]),
      ["/other/{" + secondPathKey + "}"]: get("get_renamed", [
        ...params([...ordinaryQueryKeys].reverse(), "query"),
        ...params([secondPathKey], "path"),
      ]),
      "/optional": get("get_optional", params(reserved, "query")),
      "/required/{toString}": get("get_required", params(["toString"], "path")),
    },
  };
  try {
    const input = path.join(tmp, "wire.openapi.json");
    writeFileSync(input, JSON.stringify(spec));
    execFileSync(
      "bash",
      [GENERATOR, "--openapi", input, "--output-root", tmp],
      {
        cwd: PROJECT_ROOT,
        stdio: "pipe",
      },
    );
    const output = path.join(tmp, "packages/runtime-api-client");
    const ts = path.join(output, "canonicalRuntimeApiClient.ts");
    const js = path.join(output, "canonicalRuntimeApiClient.js");
    const consumer = path.join(output, "wire-consumer.ts");
    const values = {
      ...Object.fromEntries(
        ordinaryQueryKeys.map((name, index) => [name, "v " + index]),
      ),
      "X-Trace-ID": "trace a",
    };
    const originalKeys = Object.fromEntries(
      reserved.map((name) => [name, "own " + name]),
    );
    const probe = [
      'import assert from "node:assert/strict";',
      "import { RuntimeApiClient } from " +
        JSON.stringify(pathToFileURL(js).href) +
        ";",
      "const observed = [];",
      'const baseUrl = "https://runtime.invalid";',
      "const client = new RuntimeApiClient({baseUrl, fetchImpl: async (url, init) => {",
      "  observed.push({url, headers: Object.fromEntries(init.headers.entries())});",
      "  return new Response(JSON.stringify({ ok: true }));",
      "}});",
      "const primary = " +
        JSON.stringify({ ...values, [firstPathKey]: "a/b" }) +
        ";",
      "const renamed = " +
        JSON.stringify({ ...values, [secondPathKey]: "c/d" }) +
        ";",
      "const own = JSON.parse(" +
        JSON.stringify(JSON.stringify(originalKeys)) +
        ");",
      "const startingPrototype = Object.getPrototypeOf(own);",
      "await client.getPrimary(primary);",
      "await client.getRenamed(renamed);",
      "await client.getOptional(own);",
      "await client.getOptional({});",
      'const required = Object.assign(Object.create(null), { toString: "e/f" });',
      "await client.getRequired(required);",
      "await assert.rejects(client.getRequired({}), /Missing required Runtime API parameter: toString/);",
      "assert.equal(observed.length, 5);",
      'assert.equal(observed[0].url.split("?")[0], baseUrl + ' +
        JSON.stringify(literalPath + "/a%2Fb") +
        ");",
      'assert.equal(observed[1].url.split("?")[0], baseUrl + "/other/c%2Fd");',
      'assert.equal(observed[0].headers["x-trace-id"], "trace a");',
      "const expected = " +
        JSON.stringify(
          Object.fromEntries(
            ordinaryQueryKeys.map((name) => [name, [values[name]]]),
          ),
        ) +
        ";",
      "for (const row of observed.slice(0, 2)) {",
      "  const query = new URL(row.url).searchParams;",
      "  assert.deepEqual(Object.fromEntries([...query.keys()].map(name => [name, query.getAll(name)])), expected);",
      "}",
      "const named = new URL(observed[2].url).searchParams;",
      "assert.deepEqual([...named.keys()], " + JSON.stringify(reserved) + ");",
      'for (const name of named.keys()) assert.deepEqual(named.getAll(name), ["own " + name]);',
      'assert.equal(observed[3].url, baseUrl + "/optional");',
      'assert.equal(observed[4].url, baseUrl + "/required/e%2Ff");',
      "assert.equal(Object.getPrototypeOf(own), startingPrototype);",
      'assert.equal(Object.hasOwn(own, "__proto__"), true);',
    ].join("\n");
    execFileSync(process.execPath, ["--input-type=module", "-e", probe], {
      stdio: "pipe",
    });

    writeFileSync(
      consumer,
      [
        'import { RuntimeApiClient } from "./canonicalRuntimeApiClient.js";',
        'const client = new RuntimeApiClient({baseUrl: "https://runtime.invalid"});',
        "void client.getPrimary(" +
          JSON.stringify({ ...values, [firstPathKey]: "a/b" }) +
          ");",
        "void client.getRenamed(" +
          JSON.stringify(
            Object.fromEntries(
              [...ordinaryQueryKeys, secondPathKey].map((name) => [
                name,
                "value",
              ]),
            ),
          ) +
          ");",
        'void client.getOptional({["__proto__"]: "p", constructor: "c", toString: "t"});',
        'void client.getRequired({toString: "e/f"});',
      ].join("\n"),
    );
    execFileSync(
      process.execPath,
      [
        path.join(PACKAGE_ROOT, "node_modules/typescript/bin/tsc"),
        "--noEmit",
        "--strict",
        "--skipLibCheck",
        "--target",
        "ES2023",
        "--module",
        "ESNext",
        "--moduleResolution",
        "Bundler",
        "--lib",
        "DOM,ES2023",
        ts,
        consumer,
      ],
      { stdio: "pipe" },
    );

    const malformed = [
      ["/wire/{undeclared}", [], /Missing path parameter 'undeclared'/],
      [
        "/wire/query",
        [{ name: 1, in: "query" }],
        /Malformed query parameter name/,
      ],
      [
        "/wire/ref",
        [{ $ref: "#/components/parameters/absent" }],
        /Unresolved parameter reference/,
      ],
      [
        "/wire/{same}",
        [...params(["same"], "path"), ...params(["same"], "query")],
        /invalid names for a flat parameter record/,
      ],
    ];
    const badInput = path.join(tmp, "malformed.openapi.json");
    const badTs = path.join(tmp, "malformed.ts");
    const badJs = path.join(tmp, "malformed.js");
    for (const [route, parameters, violation] of malformed) {
      writeFileSync(
        badInput,
        JSON.stringify({
          ...spec,
          paths: { [route]: get("get_invalid", parameters) },
        }),
      );
      const rejected = spawnSync(
        path.join(PROJECT_ROOT, ".venv/bin/python"),
        [
          path.join(
            PROJECT_ROOT,
            "tools/ops_runners/runtime/generate_runtime_client.py",
          ),
          "--openapi",
          badInput,
          "--out-ts",
          badTs,
          "--out-js",
          badJs,
        ],
        { encoding: "utf8" },
      );
      assert.equal(rejected.status, 1, rejected.stderr);
      assert.match(rejected.stderr, violation);
      assert.equal(existsSync(badTs), false);
      assert.equal(existsSync(badJs), false);
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("architecture checks module syntax and the exact package surface", () => {
  const candidate = mkdtempSync(
    path.join(os.tmpdir(), "polisyos-runtime-client-architecture-"),
  );
  try {
    cpSync(PACKAGE_ROOT, candidate, {
      recursive: true,
      filter: (file) => path.basename(file) !== "node_modules",
    });
    const excluded = path.join(candidate, "node_modules");
    mkdirSync(excluded);
    writeFileSync(
      path.join(excluded, "outside-selector.mjs"),
      'import "outside-scope";',
    );
    const checker = path.join(PACKAGE_ROOT, "scripts/check-architecture.mjs");
    const check = () =>
      spawnSync(process.execPath, [checker], {
        cwd: candidate,
        encoding: "utf8",
      });
    const owner = path.join(candidate, "canonicalRuntimeApiClient.js");
    const baseline = readFileSync(owner, "utf8");
    const decoys = [
      '// import "outside-comment";',
      '/* export * from "outside-block"; */',
      'const importFixture = "import \\"outside-string\\"";',
      'const templateFixture = `import("outside-template")`;',
    ].join("\n");
    writeFileSync(owner, baseline + "\n" + decoys + "\n");
    const allowed = check();
    assert.equal(allowed.status, 0, allowed.stdout + allowed.stderr);
    assert.match(allowed.stdout, /"unreadSources":\[\]/);
    assert.match(allowed.stdout, /"excluded":\["node_modules\/"\]/);
    assert.doesNotMatch(allowed.stdout, /outside-selector/);
    const mutations = [
      ['import "outside-static";', /outside-static/],
      ['export * from "outside-export";', /outside-export/],
      ['const x = import("outside-dynamic");', /outside-dynamic/],
      [
        'const x = `test ${import("outside-interpolation")}`;',
        /outside-interpolation/,
      ],
      ['const x = require("outside-require");', /outside-require/],
      [
        "const x = import(variable);",
        /unsupported nonliteral module specifier/,
      ],
      [
        "const x = require(variable);",
        /unsupported nonliteral module specifier/,
      ],
    ];
    for (const [mutation, expected] of mutations) {
      writeFileSync(owner, baseline + "\n" + decoys + "\n" + mutation + "\n");
      const rejected = check();
      assert.equal(rejected.status, 1, rejected.stdout + rejected.stderr);
      assert.match(rejected.stderr, expected);
      assert.doesNotMatch(
        rejected.stderr,
        /outside-(?:comment|block|string|template)/,
      );
    }
    writeFileSync(owner, baseline);
    const typed = path.join(candidate, "runtimeApiClient.type-test.ts");
    const originalTyped = readFileSync(typed, "utf8");
    writeFileSync(
      typed,
      originalTyped + '\nimport Outside = require("outside-equals");\n',
    );
    const equalsRejected = check();
    assert.equal(
      equalsRejected.status,
      1,
      equalsRejected.stdout + equalsRejected.stderr,
    );
    assert.match(equalsRejected.stderr, /outside-equals/);
    writeFileSync(typed, originalTyped);

    writeFileSync(
      path.join(candidate, "runtimeApiClient.js"),
      "// private raw output",
    );
    const extra = check();
    assert.equal(extra.status, 1, extra.stdout + extra.stderr);
    assert.match(
      extra.stderr,
      /Unexpected file in runtime-api-client surface: runtimeApiClient.js/,
    );
    rmSync(path.join(candidate, "runtimeApiClient.js"));
    rmSync(path.join(candidate, "types.ts"));
    const missing = check();
    assert.equal(missing.status, 1, missing.stdout + missing.stderr);
    assert.match(
      missing.stderr,
      /Missing file in runtime-api-client surface: types.ts/,
    );
    assert.match(missing.stdout, /"unreadSources":\["types.ts"\]/);
  } finally {
    rmSync(candidate, { recursive: true, force: true });
  }
});
