import { RuntimeApiClient } from "../../packages/runtime-api-client/canonicalRuntimeApiClient.js";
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

/** @type {{ baseUrl: string; client: RuntimeApiClient | null }} */
const state = {
  baseUrl: "http://127.0.0.1:8000",
  client: null,
};

const elements = {
  artifactContentButton: requireElement(
    "artifact-content-btn",
    HTMLButtonElement,
  ),
  artifactId: requireElement("artifact-id", HTMLInputElement),
  artifactLineageButton: requireElement(
    "artifact-lineage-btn",
    HTMLButtonElement,
  ),
  artifactManifestButton: requireElement(
    "artifact-manifest-btn",
    HTMLButtonElement,
  ),
  artifactSchemaButton: requireElement(
    "artifact-schema-btn",
    HTMLButtonElement,
  ),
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
    elements.runsTable.replaceChildren();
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

elements.runsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const { client, isCurrent } = beginRequest("runs");
  try {
    const limit = Number(elements.runsLimit.value || 50);
    const status = elements.runsStatus.value.trim() || undefined;
    const payload = await client.listRuns({ limit, status });
    if (isCurrent()) {
      renderRuns(payload);
      elements.runsState.textContent = `Loaded ${payload.page?.count ?? 0} runs.`;
    }
  } catch (error) {
    if (isCurrent()) {
      clearResults.runs();
      elements.runsState.textContent = String(error);
    }
  }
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
  try {
    let payload;
    if (mode === "manifest") {
      payload = await client.getArtifactManifest({ artifact_id: artifactId });
    } else if (mode === "content") {
      payload = await client.getArtifactContent({
        artifact_id: artifactId,
        max_bytes: 4096,
      });
    } else if (mode === "lineage") {
      payload = await client.getArtifactLineage({
        artifact_id: artifactId,
        max_depth: 16,
        max_nodes: 500,
      });
    } else {
      payload = await client.getArtifactSchema({ artifact_id: artifactId });
    }
    if (isCurrent()) {
      setJson(elements.artifactView, payload);
    }
  } catch (error) {
    if (isCurrent()) {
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
