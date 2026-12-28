/**
 * Parse the canonical runtime client's HTTP error wrapper without treating
 * arbitrary response text as an error code.
 * @param {unknown} error
 * @returns {{status: number | null, code: string | null, detail: string | null, message: string}}
 */
export function parseRuntimeApiProblem(error) {
  const message = error instanceof Error ? error.message : String(error);
  const statusMatch = message.match(/Runtime API request failed:\s+(\d{3})\b/u);
  const status = statusMatch ? Number(statusMatch[1]) : null;
  const statusIndex = statusMatch?.index;
  const bodyStart = statusMatch
    ? message.indexOf("{", (statusIndex ?? 0) + statusMatch[0].length)
    : -1;
  if (bodyStart < 0) {
    return { status, code: null, detail: null, message };
  }

  try {
    const body = JSON.parse(message.slice(bodyStart));
    return {
      status,
      code: typeof body?.code === "string" ? body.code : null,
      detail: typeof body?.detail === "string" ? body.detail : null,
      message,
    };
  } catch {
    return { status, code: null, detail: null, message };
  }
}

/**
 * Resolve the single tenant/cell area evidenced by /auth/me and one API page.
 * Conflicting or incomplete row scope is a refusal condition for display.
 * @param {unknown} identity
 * @param {unknown} runs
 * @returns {{consistent: boolean, reason: string | null, tenantId: string | null, cellId: string | null, source: string}}
 */
export function resolveRunListArea(identity, runs) {
  const auth = isRecord(identity) ? identity : null;
  const authTenantId = nonEmptyString(auth?.tenant_id);
  const authCellId = nonEmptyString(auth?.cell_id);
  const rows = Array.isArray(runs) ? runs : [];
  const rowScopes = rows.map((run) => ({
    tenantId: isRecord(run) ? nonEmptyString(run.tenant_id) : null,
    cellId: isRecord(run) ? nonEmptyString(run.cell_id) : null,
  }));
  if (
    rowScopes.some((scope) => scope.tenantId === null || scope.cellId === null)
  ) {
    return unavailable("page_scope_missing");
  }

  const rowTenantIds = unique(rowScopes.map((scope) => scope.tenantId));
  const rowCellIds = unique(rowScopes.map((scope) => scope.cellId));
  if (rowTenantIds.length > 1 || rowCellIds.length > 1) {
    return unavailable("page_contains_multiple_scopes");
  }

  const rowTenantId = rowTenantIds[0] ?? null;
  const rowCellId = rowCellIds[0] ?? null;
  if (
    (authTenantId !== null &&
      rowTenantId !== null &&
      authTenantId !== rowTenantId) ||
    (authCellId !== null && rowCellId !== null && authCellId !== rowCellId)
  ) {
    return unavailable("identity_and_page_scope_mismatch");
  }

  const tenantId = authTenantId ?? rowTenantId;
  const cellId = authCellId ?? rowCellId;
  const hasIdentityScope = authTenantId !== null || authCellId !== null;
  const hasRowScope = rowTenantId !== null || rowCellId !== null;
  return {
    consistent: true,
    reason: null,
    tenantId,
    cellId,
    source:
      hasIdentityScope && hasRowScope
        ? "identity and returned rows"
        : hasIdentityScope
          ? "current identity"
          : hasRowScope
            ? "scope from API rows, identity scope unavailable"
            : "not reported",
  };
}

/**
 * Return a continuation history that discards pages after the current page.
 * @param {Array<string | null>} trail
 * @param {number} pageIndex
 * @param {string} nextCursor
 * @returns {Array<string | null>}
 */
export function appendRunCursor(trail, pageIndex, nextCursor) {
  if (!Number.isSafeInteger(pageIndex) || pageIndex < 0 || !nextCursor) {
    return [...trail];
  }
  return [...trail.slice(0, pageIndex + 1), nextCursor];
}

/** @param {unknown} value @returns {value is Record<string, unknown>} */
function isRecord(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** @param {unknown} value @returns {string | null} */
function nonEmptyString(value) {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** @param {Array<string | null>} values @returns {string[]} */
function unique(values) {
  return [...new Set(values.filter((value) => value !== null))];
}

/** @param {string} reason */
function unavailable(reason) {
  return {
    consistent: false,
    reason,
    tenantId: null,
    cellId: null,
    source: "not reported",
  };
}
