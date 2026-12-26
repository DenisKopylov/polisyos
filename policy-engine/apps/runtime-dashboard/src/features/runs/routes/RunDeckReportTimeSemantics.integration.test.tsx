import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterAll, afterEach, expect, it, onTestFinished, vi } from "vitest";

import * as quantity from "@/shared/ui/quantity";
import governanceFixture from "@/test/contracts/fixtures/governance-debug.json";
import runDetailsFixture from "@/test/contracts/fixtures/run-details.json";
import runTimelineFixture from "@/test/contracts/fixtures/run-timeline.json";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import {
  epochProjection,
  epochStalenessPositiveFixture,
  withServerSemanticHash,
} from "@/test/fixtures/epochStaleness";
import { runPaperPacketFixture } from "@/test/fixtures/runPaper";
import { server } from "@/test/msw/server";
import { renderRouteWithProviders } from "@/test/routes";

import RunDeckPage from "./RunDeckPage";
import RunReportPage from "./RunReportPage";

// Node Request needs an absolute URL before MSW can intercept the browser GET.
vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const routeSelector = "control-run-alias";
const coreRunId = "run-1";
const readerRevision = `sha256:${"d".repeat(64)}`;
const detailsPath = `/api/v1/runs/${routeSelector}`;
const epochPath = `/api/v1/temporal/runs/${coreRunId}/epoch-staleness`;
const paperPath = `/api/v1/runs/${coreRunId}/paper`;
const timelinePath = `/api/v1/runs/${coreRunId}/timeline`;
const errorsPath = `/api/v1/debug/runs/${coreRunId}/errors`;
const agentsPath = `/api/v1/runs/${coreRunId}/agents`;
const evidencePath = `/api/v1/runs/${coreRunId}/evidence-context`;
const governancePath = `/api/v1/debug/runs/${coreRunId}/governance`;
const decisionCardRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "scientist.decision_card",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};
const artifactPath = `/api/v1/artifacts/${decisionCardRef.artifact_id}/content`;
const decisionCard = {
  confidence: "LOW",
  generated_at: "2026-03-11T08:00:00Z",
  key_metrics: [],
  policy_summary: "Retained card",
  run_id: coreRunId,
  verdict: "REJECT",
};
const evaluatorScore = 0.73;

const current = {
  asOf: "2026-02-11T12:02:00Z",
  epoch: `sha256:${"c".repeat(64)}`,
  observedAt: "2026-02-11T12:06:00Z",
  status: "current",
  statusLabel: "current",
  txAt: "2026-02-11T12:04:00Z",
  validAt: "2026-02-11T12:00:00Z",
  validity: "active",
};
const revalidation = {
  asOf: "2026-02-12T10:02:00Z",
  epoch: `sha256:${"e".repeat(64)}`,
  observedAt: "2026-02-12T10:06:00Z",
  status: "revalidation_required",
  statusLabel: "revalidation required",
  txAt: "2026-02-12T10:04:00Z",
  validAt: "2026-02-12T10:00:00Z",
  validity: "review_required",
};

function epochResponse(values: typeof current) {
  const packet = epochStalenessPositiveFixture();
  packet.meta = {
    ...runDetailsFixture.meta,
    generated_at: values.observedAt,
  };
  Object.assign(epochProjection(packet), {
    current_epoch_ref: values.epoch,
    decision_validity_status: values.validity,
    observed_at: values.observedAt,
    owner_as_of: values.asOf,
    revalidation_required: values.status === "revalidation_required",
    run_id: coreRunId,
    scoped_epoch_refs: [values.epoch],
    status: values.status,
    temporal_scope: {
      branch: "main",
      scenario_id: null,
      snapshot_id: null,
      tx_at: values.txAt,
      valid_at: values.validAt,
    },
  });
  return withServerSemanticHash(packet);
}

function paperTimestamp(value: string) {
  return new Intl.DateTimeFormat("en", {
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    month: "short",
    second: "2-digit",
    timeZone: "UTC",
    timeZoneName: "short",
    year: "numeric",
  }).format(new Date(value));
}

function expectTimeSemantics(
  surface: HTMLElement,
  values: typeof current,
  paperDisplay = false,
) {
  const time = within(surface);
  const visibleTime = (value: string) =>
    paperDisplay ? paperTimestamp(value) : value;
  expect(time.getByTestId("time-semantics-validity")).toHaveAttribute(
    "data-raw-value",
    values.validity,
  );
  for (const [field, expected] of [
    ["as-of", visibleTime(values.asOf)],
    ["payload-as-of", visibleTime(values.asOf)],
    ["epoch", values.epoch],
    ["epoch-status", values.statusLabel],
    ["tx-at", visibleTime(values.txAt)],
    ["valid-at", visibleTime(values.validAt)],
    ["validity", values.validity === "active" ? "Active" : "Review required"],
  ]) {
    expect(time.getByTestId(`time-semantics-${field}`)).toHaveTextContent(
      expected,
    );
  }
}

function readBlob(blob: Blob): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(
        new Error("Could not read the run paper export", {
          cause: reader.error,
        }),
      );
    reader.onload = () => {
      if (!(reader.result instanceof ArrayBuffer)) {
        reject(new TypeError("Run paper export did not contain bytes"));
        return;
      }
      resolve(new Uint8Array(reader.result));
    };
    reader.readAsArrayBuffer(blob);
  });
}

afterEach(() => vi.restoreAllMocks());

async function verifyMountedEpoch(route: "deck" | "report") {
  const isReport = route === "report";
  const element = isReport ? <RunReportPage /> : <RunDeckPage />;
  const surface = isReport ? "run-paper-time-semantics" : "run-deck-root";
  let releaseDetails: () => void = () => undefined;
  const detailsGate = new Promise<void>((resolve) => {
    releaseDetails = () => resolve();
  });
  onTestFinished(() => releaseDetails());
  const paper = runPaperPacketFixture();
  const paperSearch = new URL(paper.replay_address, window.location.origin)
    .search;
  const paperWire = `${JSON.stringify(paper, null, 2)}\n`;
  const requests: string[] = [];
  let epochWire = epochResponse(current);
  let detailSource = "control_run";
  const meta = runDetailsFixture.meta;

  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json({
        ...TEST_AUTH_ME_RESPONSE,
        auth_session_revision: readerRevision,
      }),
    ),
    http.get("*/api/v1/runs/:runId", async ({ request }) => {
      requests.push(new URL(request.url).pathname);
      await detailsGate;
      return HttpResponse.json({
        meta,
        run: {
          finished_at: runDetailsFixture.run.finished_at,
          root_artifacts:
            detailSource === "core_run" && !isReport ? [decisionCardRef] : [],
          run_id: coreRunId,
          source_kind: detailSource,
          status: runDetailsFixture.run.status,
        },
      });
    }),
    http.get("*/api/v1/temporal/runs/:runId/epoch-staleness", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json(epochWire);
    }),
    http.get("*/api/v1/runs/:runId/paper", ({ request }) => {
      const { pathname, search } = new URL(request.url);
      requests.push(`${pathname}${search}`);
      return HttpResponse.text(paperWire, {
        headers: { "Content-Type": "application/json" },
      });
    }),
    http.get("*/api/v1/runs/:runId/timeline", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json({
        ...runTimelineFixture,
        timeline: {
          ...runTimelineFixture.timeline,
          run_id: coreRunId,
          summary: {
            ...runTimelineFixture.timeline.summary,
            run_id: coreRunId,
          },
        },
      });
    }),
    http.get("*/api/v1/debug/runs/:runId/errors", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json({ meta, run_id: coreRunId, errors: [] });
    }),
    http.get("*/api/v1/runs/:runId/agents", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json({
        meta,
        pipeline: {
          evaluator: { scores: { total_score: evaluatorScore } },
          run_id: coreRunId,
          source_kind: "core_run",
        },
      });
    }),
    http.get("*/api/v1/artifacts/:artifactId/content", ({ request }) => {
      const url = new URL(request.url);
      requests.push(decodeURIComponent(url.pathname));
      expect(url.searchParams.get("manifest_profile_sha256")).toBe(
        decisionCardRef.manifest_profile_sha256,
      );
      return HttpResponse.json({
        meta,
        artifact: {
          ...decisionCardRef,
          max_bytes: 262144,
          mode: "json",
          preview: decisionCard,
          size_bytes: JSON.stringify(decisionCard).length,
        },
      });
    }),
    http.get("*/api/v1/runs/:runId/evidence-context", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json({
        meta,
        context: { run_id: coreRunId, source_kind: "core_run" },
      });
    }),
    http.get("*/api/v1/debug/runs/:runId/governance", ({ request }) => {
      requests.push(new URL(request.url).pathname);
      return HttpResponse.json(
        {
          ...governanceFixture,
          debug: { ...governanceFixture.debug, run_id: coreRunId },
        },
        {
          headers: {
            "X-PolicyOS-Reader-Cell": "cell-a",
            "X-PolicyOS-Reader-Revision": readerRevision,
          },
        },
      );
    }),
  );

  const { queryClient } = renderRouteWithProviders({
    element,
    initialEntry: `/runs/${routeSelector}/${route}${isReport ? paperSearch : ""}`,
    path: `/runs/:runId/${route}`,
  });
  await waitFor(() => expect(requests).toEqual([detailsPath]));
  expect(screen.queryByTestId(surface)).not.toBeInTheDocument();
  releaseDetails();

  await screen.findByText(
    isReport ? "Run report is unavailable." : "Unable to load run details",
  );
  expect(screen.queryByTestId(surface)).not.toBeInTheDocument();
  expect(requests).toEqual([detailsPath]);

  detailSource = "core_run";
  await queryClient.refetchQueries({
    queryKey: ["runtime", "run", routeSelector],
  });

  const rendered = await screen.findByTestId(surface);
  await waitFor(() =>
    expect(
      within(rendered).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent(isReport ? paperTimestamp(current.asOf) : current.asOf),
  );
  expectTimeSemantics(rendered, current, isReport);
  const consumerPaths = isReport
    ? [`${paperPath}${paperSearch}`]
    : [
        agentsPath,
        evidencePath,
        governancePath,
        timelinePath,
        errorsPath,
        artifactPath,
      ];
  await waitFor(() =>
    expect([...requests].sort()).toEqual(
      [detailsPath, detailsPath, epochPath, ...consumerPaths].sort(),
    ),
  );

  epochWire = epochResponse(revalidation);
  await queryClient.refetchQueries({
    queryKey: ["runtime", "run", coreRunId, "epoch-staleness"],
  });
  await waitFor(() =>
    expect(
      within(rendered).getByTestId("time-semantics-as-of"),
    ).toHaveTextContent(
      isReport ? paperTimestamp(revalidation.asOf) : revalidation.asOf,
    ),
  );
  expect(screen.getByTestId(surface)).toBe(rendered);
  expectTimeSemantics(rendered, revalidation, isReport);
  expect(requests.filter((path) => path === epochPath)).toHaveLength(2);

  const user = userEvent.setup();
  const print = vi.spyOn(window, "print").mockImplementation(() => {
    expectTimeSemantics(screen.getByTestId(surface), revalidation, isReport);
  });
  await user.click(screen.getByRole("button", { name: "Print / Save PDF" }));
  expect(print).toHaveBeenCalledOnce();

  return { paperSearch, paperWire, rendered, requests, surface, user };
}

it("binds Deck to the Core epoch and preserves the separate quantity scopes", async () => {
  const quantityRender = vi.spyOn(quantity, "Quantity");
  const { rendered, user } = await verifyMountedEpoch("deck");
  expect(rendered).toHaveAttribute("id", "run-deck-root");
  const blockerCount = quantityRender.mock.calls
    .map(([props]) => props.value)
    .reverse()
    .find((value) => value.metric_id === "deck_blocker_count");
  expect.soft(blockerCount).toMatchObject({
    lineage: { status: "untraced" },
    point: 1,
    time: null,
  });

  const createObjectUrl = vi
    .spyOn(URL, "createObjectURL")
    .mockReturnValue("blob:run-deck");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
    () => undefined,
  );
  await user.click(screen.getByRole("button", { name: "Export deck JSON" }));
  const blob = createObjectUrl.mock.calls[0]?.[0];
  if (!(blob instanceof Blob)) {
    throw new TypeError("Run deck export did not produce a Blob");
  }
  const deck = JSON.parse(new TextDecoder().decode(await readBlob(blob)));
  expect(deck.report.decisionScore).toMatchObject({
    lineage: { status: "untraced" },
    point: evaluatorScore,
    time: null,
  });
});

it("binds Report, print content and MACHINE bytes to the resolved Core run", async () => {
  const { paperSearch, paperWire, rendered, requests, surface, user } =
    await verifyMountedEpoch("report");
  const paperDocument = screen.getByTestId("run-paper-document");
  expect(paperDocument).toHaveAttribute("data-print-document", "true");
  expect(within(paperDocument).getByTestId(surface)).toBe(rendered);
  expect(rendered).toHaveAttribute("data-print-keep-together", "true");
  const createObjectUrl = vi
    .spyOn(URL, "createObjectURL")
    .mockReturnValue("blob:run-paper");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
  const download = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => undefined);
  await user.click(
    screen.getByRole("button", { name: "Export MACHINE packet" }),
  );
  expect(download).toHaveBeenCalledOnce();
  const blob = createObjectUrl.mock.calls[0]?.[0];
  if (!(blob instanceof Blob)) {
    throw new TypeError("Run paper export did not produce a Blob");
  }
  // Normalize the jsdom FileReader and Node transport byte arrays to one realm.
  expect(Array.from(await readBlob(blob))).toEqual(
    Array.from(new TextEncoder().encode(paperWire)),
  );
  expect(requests.filter((path) => path.startsWith(paperPath))).toEqual([
    `${paperPath}${paperSearch}`,
  ]);
});
