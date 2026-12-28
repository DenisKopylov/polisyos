import { RuntimeApiClient } from "../../packages/runtime-api-client/canonicalRuntimeApiClient.js";
import {
  ARTIFACT_CONTENT_MAX_BYTES,
  ARTIFACT_CONTENT_MIN_BYTES,
  ARTIFACT_LINEAGE_MAX_DEPTH,
  ARTIFACT_LINEAGE_MAX_NODES,
  boundedInteger,
  describeArtifactContent,
  describeArtifactLineage,
} from "./artifactReadPresentation.js";
import {
  appendRunCursor,
  parseRuntimeApiProblem,
  resolveRunListArea,
} from "./runListPresentation.js";
import { checkGovernedProjectionCatalogAvailability } from "./governedProjectionProof.js";
import { formatNodeDuration } from "./nodeGraphPresentation.js";

/**
 * @template {typeof HTMLElement} T
 * @param {string} id
 * @param {T} expectedType
 * @returns {InstanceType<T>}
 */
function requireElement(id, expectedType) {
  const element = document.getElementById(id);
  if (!(element instanceof expectedType)) {
    throw new Error(`Missing required element #${id}`);
  }
  return /** @type {InstanceType<T>} */ (element);
}

function getTabs() {
  return Array.from(document.querySelectorAll(".tab")).flatMap((element) =>
    element instanceof HTMLButtonElement ? [element] : [],
  );
}

function getPages() {
  return Array.from(document.querySelectorAll(".page")).flatMap((element) =>
    element instanceof HTMLElement ? [element] : [],
  );
}

/**
 * @type {{
 *   baseUrl: string;
 *   client: RuntimeApiClient | null;
 *   runs: {
 *     query: { limit: number; status: string | undefined };
 *     cursorTrail: Array<string | null>;
 *     pageIndex: number;
 *     page: any | null;
 *     lastCursor: string | null;
 *   };
 * }}
 */
const state = {
  baseUrl: "http://127.0.0.1:8000",
  client: null,
  runs: {
    query: { limit: 50, status: undefined },
    cursorTrail: [null],
    pageIndex: 0,
    page: null,
    lastCursor: null,
  },
};

const elements = {
  artifactContentButton: requireElement(
    "artifact-content-btn",
    HTMLButtonElement,
  ),
  artifactContentMaxBytes: requireElement(
    "artifact-content-max-bytes",
    HTMLInputElement,
  ),
  artifactId: requireElement("artifact-id", HTMLInputElement),
  artifactLineageButton: requireElement(
    "artifact-lineage-btn",
    HTMLButtonElement,
  ),
  artifactLineageMaxDepth: requireElement(
    "artifact-lineage-max-depth",
    HTMLInputElement,
  ),
  artifactLineageMaxNodes: requireElement(
    "artifact-lineage-max-nodes",
    HTMLInputElement,
  ),
  artifactManifestButton: requireElement(
    "artifact-manifest-btn",
    HTMLButtonElement,
  ),
  artifactSchemaButton: requireElement(
    "artifact-schema-btn",
    HTMLButtonElement,
  ),
  artifactReadStatus: requireElement("artifact-read-status", HTMLElement),
  artifactView: requireElement("artifact-view", HTMLElement),
  baseUrl: requireElement("base-url", HTMLInputElement),
  connectionForm: requireElement("connection-form", HTMLFormElement),
  nodeDebugAlias: requireElement("node-debug-alias", HTMLInputElement),
  nodeDebugForm: requireElement("node-debug-form", HTMLFormElement),
  nodeDebugRunId: requireElement("node-debug-run-id", HTMLInputElement),
  nodeDebugView: requireElement("node-debug-view", HTMLElement),
  nodeGraph: requireElement("node-graph", HTMLDivElement),
  pages: getPages(),
  runsForm: requireElement("runs-form", HTMLFormElement),
  runsLimit: requireElement("runs-limit", HTMLInputElement),
  runsNextButton: requireElement("runs-next-btn", HTMLButtonElement),
  runsPageScope: requireElement("runs-page-scope", HTMLElement),
  runsPreviousButton: requireElement("runs-prev-btn", HTMLButtonElement),
  runsRestartButton: requireElement("runs-restart-btn", HTMLButtonElement),
  runsState: requireElement("runs-state", HTMLElement),
  runsStatus: requireElement("runs-status", HTMLInputElement),
  runsTable: requireElement("runs-table", HTMLTableSectionElement),
  tabs: getTabs(),
  timelineEvents: requireElement("timeline-events", HTMLTableSectionElement),
  timelineForm: requireElement("timeline-form", HTMLFormElement),
  timelineRunId: requireElement("timeline-run-id", HTMLInputElement),
  timelineSummary: requireElement("timeline-summary", HTMLElement),
};

const clearResults = {
  runs: () => {
    elements.runsState.textContent = "";
    elements.runsPageScope.textContent = "";
    elements.runsTable.replaceChildren();
    state.runs.page = null;
    updateRunListControls();
  },
  timeline: () => {
    elements.timelineSummary.textContent = "";
    elements.timelineEvents.replaceChildren();
    elements.nodeGraph.replaceChildren();
  },
  nodeDebug: () => {
    elements.nodeDebugView.textContent = "";
  },
  artifact: () => {
    elements.artifactReadStatus.textContent = "";
    elements.artifactView.textContent = "";
  },
};

/** @typedef {keyof typeof clearResults} ResultSurface */
/** @type {Map<ResultSurface, symbol>} */
const requests = new Map();

/** @param {ResultSurface} surface */
function resetSurface(surface) {
  requests.delete(surface);
  clearResults[surface]();
}

/** @param {ResultSurface} surface */
function beginRequest(surface) {
  const client = ensureClient();
  resetSurface(surface);
  const request = Symbol(surface);
  requests.set(surface, request);
  return {
    client,
    isCurrent: () =>
      state.client === client && requests.get(surface) === request,
  };
}

/** @param {string} baseUrl */
function connectClient(baseUrl) {
  state.baseUrl = baseUrl.replace(/\/$/, "");
  state.client = new RuntimeApiClient({ baseUrl: state.baseUrl });
  state.runs.cursorTrail = [null];
  state.runs.pageIndex = 0;
  state.runs.lastCursor = null;
  resetSurface("runs");
  resetSurface("timeline");
  resetSurface("nodeDebug");
  resetSurface("artifact");
  void renderGovernedProjectionCatalogProof(state.baseUrl);
}

/**
 * Prove the reference shell consumes the shared generated-client home without
 * introducing a DS3 UI route.
 * @param {string} baseUrl
 */
async function renderGovernedProjectionCatalogProof(baseUrl) {
  const { client, isCurrent } = beginRequest("runs");
  elements.runsState.textContent = `Connected to ${baseUrl}`;
  const proof = await checkGovernedProjectionCatalogAvailability(client);
  if (!isCurrent()) {
    return;
  }
  if (proof.status === "available") {
    elements.runsState.textContent = `Connected to ${baseUrl}; governed projections: ${proof.projectionCount}`;
  } else {
    elements.runsState.textContent = `Connected to ${baseUrl}; projection catalog unavailable: ${proof.reason}`;
  }
}

/** @returns {RuntimeApiClient} */
function ensureClient() {
  if (state.client) {
    return state.client;
  }
  connectClient(state.baseUrl);
  if (!state.client) {
    throw new Error("Runtime API client failed to initialize");
  }
  return state.client;
}

/**
 * @param {HTMLElement} target
 * @param {unknown} value
 */
function setJson(target, value) {
  target.textContent = JSON.stringify(value, null, 2);
}

/** @param {string} page */
function showPage(page) {
  elements.tabs.forEach((tab) => {
    tab.classList.toggle("is-active", tab.dataset.page === page);
  });
  elements.pages.forEach((section) => {
    section.classList.toggle("is-visible", section.id === `page-${page}`);
  });
}

/** @param {any} payload */
function renderRuns(payload) {
  const rows = /** @type {Array<any>} */ (payload.runs || []);
  for (const run of rows) {
    const row = elements.runsTable.insertRow();
    row.dataset.runId = run.run_id;

    const runIdCode = document.createElement("code");
    runIdCode.textContent = run.run_id;
    row.insertCell().append(runIdCode);

    const source = document.createElement("span");
    source.className = "badge core";
    source.textContent = run.source_kind;
    row.insertCell().append(source);

    const status = row.insertCell();
    status.textContent = run.status;
    const statusKey = String(run.status || "").toLowerCase();
    if (/^[a-z0-9_-]+$/.test(statusKey)) {
      status.classList.add(`status-${statusKey}`);
    }
    row.insertCell().textContent = run.started_at || "-";
    row.insertCell().textContent = run.tenant_id || "<unscoped>";
    row.insertCell().textContent = run.cell_id || "<unscoped>";
    row.insertCell().textContent = String(run.duration_ms ?? "-");

    row.addEventListener("click", () => {
      const runId = row.dataset.runId;
      if (!runId) {
        return;
      }
      resetSurface("timeline");
      resetSurface("nodeDebug");
      elements.timelineRunId.value = runId;
      elements.nodeDebugRunId.value = runId;
      showPage("timeline");
    });
  }
}

/** @param {ReturnType<typeof resolveRunListArea>} area */
function describeRunListArea(area) {
  if (!area.consistent) {
    return `Page hidden because the access scope could not be verified (${area.reason}).`;
  }
  if (area.tenantId === null && area.cellId === null) {
    return "Access area not reported by /auth/me or this empty page.";
  }
  return `Showing tenant ${area.tenantId ?? "not reported"}, cell ${area.cellId ?? "not reported"} (${area.source}).`;
}

function updateRunListControls() {
  const page = state.runs.page;
  elements.runsPreviousButton.disabled = !page || state.runs.pageIndex <= 0;
  elements.runsNextButton.disabled =
    !page || typeof page.next_cursor !== "string" || !page.next_cursor;
  elements.runsRestartButton.disabled = state.runs.lastCursor === null;
}

/**
 * Load one API page. Continuation and area are always rechecked by the API;
 * the independent identity read is compared with returned rows before display.
 * @param {{query?: {limit: number; status: string | undefined}, cursor?: string | null, cursorTrail?: Array<string | null>, pageIndex?: number}} options
 */
async function loadRuns(options = {}) {
  const query = options.query ?? state.runs.query;
  const cursor = options.cursor ?? null;
  const cursorTrail = options.cursorTrail ?? state.runs.cursorTrail;
  const pageIndex = options.pageIndex ?? state.runs.pageIndex;
  state.runs.query = query;
  state.runs.cursorTrail = cursorTrail;
  state.runs.pageIndex = pageIndex;
  state.runs.lastCursor = cursor;

  const { client, isCurrent } = beginRequest("runs");
  const [runsResult, identityResult] = await Promise.allSettled([
    client.listRuns({ ...query, cursor: cursor ?? undefined }),
    client.getAuthMe({}),
  ]);
  if (!isCurrent()) {
    return;
  }

  if (runsResult.status === "rejected") {
    const problem = parseRuntimeApiProblem(runsResult.reason);
    const cursorExpired =
      problem.status === 409 && problem.code === "run_list_cursor_expired";
    const cursorInvalid =
      problem.status === 400 && problem.code === "run_list_cursor_invalid";
    const detail = problem.detail ?? problem.message;
    elements.runsState.textContent = cursorExpired
      ? `Run-list continuation expired (409): ${detail} Restart from the first page with the same filters.`
      : cursorInvalid
        ? `Run-list continuation was rejected (400): ${detail} Restart from the first page with the current filters.`
        : `Run-list request failed${problem.status === null ? "" : ` (${problem.status})`}: ${detail}`;
    elements.runsPageScope.textContent =
      "No runs to display until a page loads.";
    state.runs.page = null;
    updateRunListControls();
    if (cursor === null) {
      elements.runsRestartButton.disabled = true;
    }
    return;
  }

  const payload = runsResult.value;
  if (
    !payload ||
    !payload.page ||
    !Array.isArray(payload.runs) ||
    payload.page.cursor !== cursor
  ) {
    elements.runsState.textContent =
      "Results hidden because the response used a different page cursor.";
    elements.runsPageScope.textContent = "Page scope not established.";
    state.runs.page = null;
    updateRunListControls();
    elements.runsRestartButton.disabled = cursor === null;
    return;
  }

  const identity =
    identityResult.status === "fulfilled" ? identityResult.value : null;
  const area = resolveRunListArea(identity, payload.runs);
  if (!area.consistent) {
    elements.runsState.textContent =
      "Page hidden because the runs fall outside your current access scope.";
    elements.runsPageScope.textContent = describeRunListArea(area);
    state.runs.page = null;
    updateRunListControls();
    elements.runsRestartButton.disabled = cursor === null;
    return;
  }

  state.runs.page = payload.page;
  renderRuns(payload);
  const reportedTotal =
    typeof payload.page.total === "number" &&
    Number.isSafeInteger(payload.page.total) &&
    payload.page.total >= 0
      ? `${payload.page.total} matching`
      : "an unreported number of matching";
  const pageCount = Number.isSafeInteger(payload.page.count)
    ? payload.page.count
    : payload.runs.length;
  const pageLimit = Number.isSafeInteger(payload.page.limit)
    ? payload.page.limit
    : query.limit;
  elements.runsState.textContent = `Loaded ${pageCount} of ${reportedTotal} runs.`;
  const continuation = payload.page.next_cursor
    ? "A continuation token is available."
    : "The API provided no next page.";
  elements.runsPageScope.textContent = `Page ${pageIndex + 1} shows ${pageCount} rows with a limit of ${pageLimit}. ${describeRunListArea(area)} ${continuation}`;
  updateRunListControls();
}

/** @param {Array<any> | undefined} events */
function renderTimelineEvents(events) {
  for (const event of events || []) {
    const row = elements.timelineEvents.insertRow();
    row.insertCell().textContent = String(event.index);
    row.insertCell().textContent = event.timestamp;
    row.insertCell().textContent = event.phase;
    row.insertCell().textContent = event.event;
    row.insertCell().textContent = String(event.error_count ?? "-");
  }
}

/** @param {Array<any> | undefined} nodes */
function renderNodeGraph(nodes) {
  if (!nodes?.length) {
    const chip = document.createElement("div");
    chip.className = "node-chip";
    chip.textContent = "No node records";
    elements.nodeGraph.append(chip);
    return;
  }
  for (const node of nodes) {
    const chip = document.createElement("div");
    chip.className = "node-chip";
    const alias = document.createElement("strong");
    alias.textContent = node.alias;
    chip.append(
      alias,
      document.createElement("br"),
      `status=${node.status || "unknown"}`,
      document.createElement("br"),
      formatNodeDuration(node),
    );
    elements.nodeGraph.append(chip);
  }
}

elements.connectionForm.addEventListener("submit", (event) => {
  event.preventDefault();
  connectClient(elements.baseUrl.value || state.baseUrl);
});

elements.tabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    showPage(tab.dataset.page || "runs");
  });
});

elements.runsForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const rawLimit = elements.runsLimit.value.trim();
  const limit = rawLimit ? Number(rawLimit) : 50;
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > 200) {
    state.runs.cursorTrail = [null];
    state.runs.pageIndex = 0;
    state.runs.lastCursor = null;
    resetSurface("runs");
    elements.runsState.textContent =
      "Page limit must be an integer from 1 to 200.";
    elements.runsPageScope.textContent =
      "Correct the page limit and load the list again.";
    return;
  }
  const query = {
    limit,
    status: elements.runsStatus.value.trim() || undefined,
  };
  state.runs.query = query;
  void loadRuns({ query, cursor: null, cursorTrail: [null], pageIndex: 0 });
});

elements.runsNextButton.addEventListener("click", () => {
  const nextCursor = state.runs.page?.next_cursor;
  if (typeof nextCursor !== "string" || !nextCursor) {
    return;
  }
  const cursorTrail = appendRunCursor(
    state.runs.cursorTrail,
    state.runs.pageIndex,
    nextCursor,
  );
  void loadRuns({
    query: state.runs.query,
    cursor: nextCursor,
    cursorTrail,
    pageIndex: cursorTrail.length - 1,
  });
});

elements.runsPreviousButton.addEventListener("click", () => {
  const pageIndex = state.runs.pageIndex - 1;
  if (pageIndex < 0) {
    return;
  }
  void loadRuns({
    query: state.runs.query,
    cursor: state.runs.cursorTrail[pageIndex] ?? null,
    cursorTrail: state.runs.cursorTrail.slice(0, pageIndex + 1),
    pageIndex,
  });
});

elements.runsRestartButton.addEventListener("click", () => {
  void loadRuns({
    query: state.runs.query,
    cursor: null,
    cursorTrail: [null],
    pageIndex: 0,
  });
});

elements.timelineForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const { client, isCurrent } = beginRequest("timeline");
  const runId = elements.timelineRunId.value.trim();
  if (!runId) {
    elements.timelineSummary.textContent = "run_id is required";
    return;
  }
  try {
    const timeline = await client.getRunTimeline({ run_id: runId });
    if (!isCurrent()) {
      return;
    }
    const nodes = await client.getRunNodes({ run_id: runId });
    if (!isCurrent()) {
      return;
    }
    setJson(elements.timelineSummary, {
      source_kind: timeline.timeline?.source_kind,
      summary: timeline.timeline?.summary,
      notes: timeline.timeline?.notes,
    });
    renderTimelineEvents(timeline.timeline?.events || []);
    renderNodeGraph(nodes.nodes || []);
  } catch (error) {
    if (isCurrent()) {
      clearResults.timeline();
      elements.timelineSummary.textContent = String(error);
    }
  }
});

elements.nodeDebugForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const { client, isCurrent } = beginRequest("nodeDebug");
  const runId = elements.nodeDebugRunId.value.trim();
  const alias = elements.nodeDebugAlias.value.trim();
  if (!runId || !alias) {
    elements.nodeDebugView.textContent = "run_id and alias are required";
    return;
  }
  try {
    const payload = await client.getNodeDebug({ run_id: runId, alias });
    if (isCurrent()) {
      setJson(elements.nodeDebugView, payload);
    }
  } catch (error) {
    if (isCurrent()) {
      elements.nodeDebugView.textContent = String(error);
    }
  }
});

/** @param {"manifest" | "content" | "lineage" | "schema"} mode */
async function loadArtifact(mode) {
  const { client, isCurrent } = beginRequest("artifact");
  const artifactId = elements.artifactId.value.trim();
  if (!artifactId) {
    elements.artifactView.textContent = "artifact_id is required";
    return;
  }
  const contentMaxBytes = boundedInteger(
    elements.artifactContentMaxBytes.valueAsNumber,
    ARTIFACT_CONTENT_MIN_BYTES,
    ARTIFACT_CONTENT_MAX_BYTES,
  );
  const lineageMaxDepth = boundedInteger(
    elements.artifactLineageMaxDepth.valueAsNumber,
    1,
    ARTIFACT_LINEAGE_MAX_DEPTH,
  );
  const lineageMaxNodes = boundedInteger(
    elements.artifactLineageMaxNodes.valueAsNumber,
    1,
    ARTIFACT_LINEAGE_MAX_NODES,
  );
  if (mode === "content" && contentMaxBytes === null) {
    elements.artifactReadStatus.textContent = `Preview bytes must be an integer from ${ARTIFACT_CONTENT_MIN_BYTES} to ${ARTIFACT_CONTENT_MAX_BYTES}.`;
    return;
  }
  if (
    mode === "lineage" &&
    (lineageMaxDepth === null || lineageMaxNodes === null)
  ) {
    elements.artifactReadStatus.textContent = `Lineage depth must be 1–${ARTIFACT_LINEAGE_MAX_DEPTH} and node cap must be 1–${ARTIFACT_LINEAGE_MAX_NODES}. Both values must be integers.`;
    return;
  }
  try {
    let payload;
    if (mode === "manifest") {
      payload = await client.getArtifactManifest({ artifact_id: artifactId });
    } else if (mode === "content") {
      payload = await client.getArtifactContent({
        artifact_id: artifactId,
        max_bytes: contentMaxBytes,
      });
    } else if (mode === "lineage") {
      if (lineageMaxDepth === null || lineageMaxNodes === null) {
        return;
      }
      payload = await client.getArtifactLineage({
        artifact_id: artifactId,
        max_depth: lineageMaxDepth,
        max_nodes: lineageMaxNodes,
      });
    } else {
      payload = await client.getArtifactSchema({ artifact_id: artifactId });
    }
    if (isCurrent()) {
      if (mode === "content") {
        elements.artifactReadStatus.textContent =
          describeArtifactContent(payload);
      } else if (
        mode === "lineage" &&
        lineageMaxDepth !== null &&
        lineageMaxNodes !== null
      ) {
        elements.artifactReadStatus.textContent = describeArtifactLineage(
          payload,
          { maxDepth: lineageMaxDepth, maxNodes: lineageMaxNodes },
        );
      }
      setJson(elements.artifactView, payload);
    }
  } catch (error) {
    if (isCurrent()) {
      elements.artifactReadStatus.textContent = "Artifact read failed.";
      elements.artifactView.textContent = String(error);
    }
  }
}

elements.artifactManifestButton.addEventListener("click", () =>
  loadArtifact("manifest"),
);
elements.artifactContentButton.addEventListener("click", () =>
  loadArtifact("content"),
);
elements.artifactLineageButton.addEventListener("click", () =>
  loadArtifact("lineage"),
);
elements.artifactSchemaButton.addEventListener("click", () =>
  loadArtifact("schema"),
);

connectClient(state.baseUrl);
showPage("runs");
