import assert from "node:assert/strict";
import test from "node:test";

import { RuntimeApiClient } from "../../packages/runtime-api-client/canonicalRuntimeApiClient.js";
import {
  appendRunCursor,
  parseRuntimeApiProblem,
  resolveRunListArea,
} from "./runListPresentation.js";

test("the real runtime client sends the opaque cursor and filters to the list route", async () => {
  const requests = [];
  const client = new RuntimeApiClient({
    baseUrl: "https://runtime.example",
    fetchImpl: async (url) => {
      requests.push(new URL(url));
      return Response.json({ page: {}, runs: [] });
    },
  });

  await client.listRuns({
    limit: 37,
    status: "completed",
    cursor: "opaque-token",
  });
  await client.getAuthMe({});

  assert.equal(requests[0].pathname, "/api/v1/runs");
  assert.equal(requests[0].searchParams.get("limit"), "37");
  assert.equal(requests[0].searchParams.get("status"), "completed");
  assert.equal(requests[0].searchParams.get("cursor"), "opaque-token");
  assert.equal(requests[1].pathname, "/api/v1/auth/me");
  assert.equal(requests[1].search, "");
});

test("run-list errors expose only the canonical status, code, and detail", () => {
  assert.deepEqual(
    parseRuntimeApiProblem(
      new Error(
        'Runtime API request failed: 409 Conflict {"code":"run_list_cursor_expired","detail":"Restart from page one."}',
      ),
    ),
    {
      status: 409,
      code: "run_list_cursor_expired",
      detail: "Restart from page one.",
      message:
        'Runtime API request failed: 409 Conflict {"code":"run_list_cursor_expired","detail":"Restart from page one."}',
    },
  );
  assert.equal(
    parseRuntimeApiProblem(new Error("network unavailable")).code,
    null,
  );
});

test("run-list area agrees with current identity and all returned rows", () => {
  assert.deepEqual(
    resolveRunListArea({ tenant_id: "tenant-a", cell_id: "cell-a" }, [
      { tenant_id: "tenant-a", cell_id: "cell-a" },
      { tenant_id: "tenant-a", cell_id: "cell-a" },
    ]),
    {
      consistent: true,
      reason: null,
      tenantId: "tenant-a",
      cellId: "cell-a",
      source: "identity and returned rows",
    },
  );
  assert.equal(
    resolveRunListArea({ tenant_id: "tenant-a", cell_id: "cell-a" }, [
      { tenant_id: "tenant-b", cell_id: "cell-a" },
    ]).consistent,
    false,
  );
  assert.equal(
    resolveRunListArea(null, [
      { tenant_id: "tenant-a", cell_id: "cell-a" },
      { tenant_id: "tenant-b", cell_id: "cell-b" },
    ]).reason,
    "page_contains_multiple_scopes",
  );
  assert.equal(
    resolveRunListArea(null, [{ tenant_id: null, cell_id: "cell-a" }]).reason,
    "page_scope_missing",
  );
  assert.equal(
    resolveRunListArea({ tenant_id: "tenant-a", cell_id: "cell-a" }, [])
      .tenantId,
    "tenant-a",
  );
});

test("run cursor history supports back then a new continuation branch", () => {
  assert.deepEqual(
    appendRunCursor([null, "cursor-1", "cursor-2"], 1, "cursor-new"),
    [null, "cursor-1", "cursor-new"],
  );
});
