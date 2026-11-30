import { setImmediate } from "node:timers/promises";

import { afterEach, expect, test, vi } from "vitest";

import shellMarkup from "../../../runtime-reference-shell/index.html?raw";

const originA = "http://runtime-a.invalid";
const originB = "http://runtime-b.invalid";
const loadShellApp = import.meta.glob(
  "../../../runtime-reference-shell/app.js",
)["../../../runtime-reference-shell/app.js"];
const resultSelectors = [
  "#runs-table",
  "#timeline-summary",
  "#timeline-events",
  "#node-graph",
  "#node-debug-view",
  "#artifact-view",
];

type PendingRequest = {
  url: URL;
  respond: (response: Response) => void;
};

function element(selector: string): HTMLElement {
  const target = document.querySelector(selector);
  if (!(target instanceof HTMLElement)) {
    throw new Error(`Missing shell element: ${selector}`);
  }
  return target;
}

function setValue(selector: string, value: string) {
  const field = element(selector);
  if (!(field instanceof HTMLInputElement)) {
    throw new Error(`Expected a shell input: ${selector}`);
  }
  field.value = value;
}

function submit(selector: string) {
  element(selector).dispatchEvent(new Event("submit", { cancelable: true }));
}

function connect(origin: string) {
  setValue("#base-url", origin);
  submit("#connection-form");
}

function loadTimeline(runId: string) {
  setValue("#timeline-run-id", runId);
  submit("#timeline-form");
}

function loadDebug(runId: string) {
  setValue("#node-debug-run-id", runId);
  setValue("#node-debug-alias", "source");
  submit("#node-debug-form");
}

function loadManifest(artifactId: string) {
  setValue("#artifact-id", artifactId);
  element("#artifact-manifest-btn").click();
}

function runs(runId: string) {
  return {
    runs: [{ run_id: runId, source_kind: "core", status: "completed" }],
    page: { count: 1 },
  };
}

function timeline(label: string) {
  return {
    timeline: {
      summary: label,
      events: [
        { index: 0, timestamp: "2026-11-30", phase: "run", event: label },
      ],
    },
  };
}

async function mountShell() {
  vi.resetModules();
  const pending: PendingRequest[] = [];
  vi.stubGlobal(
    "fetch",
    (url: string) =>
      new Promise<Response>((respond) => {
        pending.push({ url: new URL(url), respond });
      }),
  );
  const shellDocument = new DOMParser().parseFromString(
    shellMarkup,
    "text/html",
  );
  document.body.replaceChildren(...shellDocument.body.childNodes);
  await loadShellApp();

  function take(origin: string, pathname: string) {
    const index = pending.findIndex(
      (request) =>
        request.url.origin === origin && request.url.pathname === pathname,
    );
    if (index < 0)
      throw new Error(`No request received for ${origin}${pathname}`);
    const [request] = pending.splice(index, 1);
    return request;
  }

  async function answer(request: PendingRequest, body: unknown, status = 200) {
    request.respond(new Response(JSON.stringify(body), { status }));
    await setImmediate();
  }

  return { pending, take, answer };
}

async function populateViews(
  { take, answer }: Awaited<ReturnType<typeof mountShell>>,
  origin: string,
  runId: string,
) {
  submit("#runs-form");
  loadTimeline(runId);
  loadDebug(runId);
  loadManifest(runId);
  const id = encodeURIComponent(runId);
  const runPath = "/api/v1/runs/" + id;
  await answer(take(origin, "/api/v1/runs"), runs(runId));
  await answer(take(origin, runPath + "/timeline"), timeline(runId));
  await answer(take(origin, runPath + "/nodes"), { nodes: [{ alias: runId }] });
  await answer(take(origin, "/api/v1/debug/runs/" + id + "/nodes/source"), {
    message: runId,
  });
  await answer(take(origin, "/api/v1/artifacts/" + id), {
    artifact_id: runId,
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

test("reconnect clears displayed data before the next request", async () => {
  const shell = await mountShell();
  connect(originA);
  await populateViews(shell, originA, "shown-a");
  for (const selector of resultSelectors) {
    expect(element(selector)).toHaveTextContent("shown-a");
  }
  connect(originB);
  for (const selector of resultSelectors) {
    expect(element(selector)).toBeEmptyDOMElement();
  }
});

test("a late success or failure cannot replace results from the connected Runtime", async () => {
  const shell = await mountShell();
  const { take, answer } = shell;
  connect(originA);
  submit("#runs-form");
  loadTimeline("pending-a");
  await answer(
    take(originA, "/api/v1/runs/pending-a/timeline"),
    timeline("pending-a"),
  );
  loadDebug("pending-a");
  loadManifest("pending-a");

  connect(originB);
  await populateViews(shell, originB, "selected-b");

  await answer(take(originA, "/api/v1/runs"), runs("late-a"));
  await answer(take(originA, "/api/v1/runs/pending-a/nodes"), {
    nodes: [{ alias: "late-a" }],
  });
  await answer(
    take(originA, "/api/v1/debug/runs/pending-a/nodes/source"),
    { message: "late-a" },
    503,
  );
  await answer(take(originA, "/api/v1/artifacts/pending-a"), {
    artifact_id: "late-a",
  });
  await answer(take(originB, "/api/v1/exports/governed-projections"), {
    projections: [{}],
  });

  for (const selector of resultSelectors) {
    expect(element(selector)).toHaveTextContent("selected-b");
    expect(element(selector)).not.toHaveTextContent("late-a");
  }
  expect(element("#runs-state")).toHaveTextContent("Loaded 1 runs.");
});

test("the latest request and run-row selection retire earlier work on the same connection", async () => {
  const { pending, take, answer } = await mountShell();
  connect(originB);
  submit("#runs-form");
  const oldList = take(originB, "/api/v1/runs");
  setValue("#runs-status", "completed");
  submit("#runs-form");
  const selectedList = take(originB, "/api/v1/runs");
  expect(selectedList.url.searchParams.get("status")).toBe("completed");
  await answer(selectedList, runs("selected-run"));
  await answer(oldList, { message: "old failure" }, 503);
  expect(element("#runs-state")).toHaveTextContent("Loaded 1 runs.");

  loadTimeline("previous-run");
  loadDebug("previous-run");
  // The editable field can already show the next row's ID when it is selected.
  setValue("#timeline-run-id", "selected-run");
  element("#runs-table tr").click();
  await answer(
    take(originB, "/api/v1/runs/previous-run/timeline"),
    timeline("previous-run"),
  );
  await answer(take(originB, "/api/v1/debug/runs/previous-run/nodes/source"), {
    message: "old data",
  });
  expect(pending.map((request) => request.url.pathname)).not.toContain(
    "/api/v1/runs/previous-run/nodes",
  );
  expect(element("#timeline-summary")).toBeEmptyDOMElement();
  expect(element("#node-debug-view")).toBeEmptyDOMElement();
});

test("the real run renderer keeps quoted IDs and presents aliases and events as literal text", async () => {
  const { take, answer } = await mountShell();
  connect(originB);
  const runId = 'run "north"';
  const label = "Regional <em>sample</em>";
  submit("#runs-form");
  await answer(take(originB, "/api/v1/runs"), runs(runId));
  const row = element("#runs-table tr");
  expect(row.dataset.runId).toBe(runId);
  expect(row.querySelector(".status-completed")).toHaveTextContent("completed");
  row.click();
  submit("#timeline-form");
  const basePath = "/api/v1/runs/" + encodeURIComponent(runId);
  await answer(take(originB, basePath + "/timeline"), timeline(label));
  await answer(take(originB, basePath + "/nodes"), {
    nodes: [{ alias: label }],
  });

  expect(element("#node-graph strong")).toHaveTextContent(label);
  expect(element("#timeline-events td:nth-child(4)")).toHaveTextContent(label);
  expect(
    document.querySelector("#node-graph em, #timeline-events em"),
  ).toBeNull();
});
