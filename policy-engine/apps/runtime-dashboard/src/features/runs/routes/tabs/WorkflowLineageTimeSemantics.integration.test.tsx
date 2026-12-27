import { readFileSync } from "node:fs";

import { act, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterAll, expect, it, onTestFinished, vi } from "vitest";

import { TemporalCursorProvider } from "@/app/providers/TemporalCursorProvider";
import runDetailsFixture from "@/test/contracts/fixtures/run-details.json";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import {
  epochProjection,
  epochStalenessAbsenceFixture,
  epochStalenessPositiveFixture,
  withServerSemanticHash,
} from "@/test/fixtures/epochStaleness";
import { server } from "@/test/msw/server";
import { createAppRenderHarness } from "@/test/render";

import { RunInspectorProvider } from "@/features/runs/context/RunInspectorContext";
import RunDetailLayout from "../RunDetailLayout";
import EvidenceTab from "./EvidenceTab";
import WorkflowTab from "./WorkflowTab";

// Keep the real generated clients on the MSW transport under Node's Request.
vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const coreRunId = runDetailsFixture.run.run_id;
const aliasRunId = "control-run-alias";
const runPath = `/api/v1/runs/${coreRunId}`;
const aliasRunPath = `/api/v1/runs/${aliasRunId}`;
const epochPath = `/api/v1/temporal/runs/${coreRunId}/epoch-staleness`;
const scope = {
  valid_at: "2026-02-11T12:00:00.000Z",
  tx_at: "2026-02-11T12:01:00.000Z",
  branch: "main",
};
const temporalScope = { ...scope, scenario_id: null, snapshot_id: null };
const ownerAsOf = "2026-02-11T11:58:00Z";

type WorkflowContract =
  | "/api/v1/runs/{run_id}/lineage"
  | "/api/v1/runs/{run_id}/workflow"
  | "/api/v1/runs/{run_id}/timeline";
type ExampleOperation = {
  get: {
    responses: {
      "200": {
        content: {
          "application/json": {
            examples: { default: { value: Record<string, unknown> } };
          };
        };
      };
    };
  };
};

function runWorkflowExamples() {
  const openApi = JSON.parse(
    readFileSync("../../schemas/runtime_api_v1.openapi.json", "utf8"),
  ) as { paths: Record<WorkflowContract, ExampleOperation> };
  function example(path: WorkflowContract) {
    return openApi.paths[path].get.responses["200"].content["application/json"]
      .examples.default.value;
  }
  return {
    lineage: example("/api/v1/runs/{run_id}/lineage"),
    timeline: example("/api/v1/runs/{run_id}/timeline"),
    workflow: example("/api/v1/runs/{run_id}/workflow"),
  };
}

it("keeps the mounted workflow and time scope while lineage admission changes", async () => {
  const examples = runWorkflowExamples();
  const admitted = epochStalenessPositiveFixture();
  Object.assign(epochProjection(admitted), {
    owner_as_of: ownerAsOf,
    temporal_scope: temporalScope,
  });
  const absent = epochStalenessAbsenceFixture();
  Object.assign(epochProjection(absent), { temporal_scope: temporalScope });
  const admittedEpoch = withServerSemanticHash(admitted);
  const absentEpoch = withServerSemanticHash(absent);
  const epochScopes: Array<Record<string, string>> = [];
  const lineageScopes: Array<Record<string, string>> = [];
  let lineageRefused = false;
  const { meta, run } = runDetailsFixture;
  const route = `/runs/${aliasRunId}/workflow?${new URLSearchParams(scope)}`;
  const previousUrl = window.location.href;
  window.history.replaceState(null, "", route);
  onTestFinished(() => window.history.replaceState(null, "", previousUrl));

  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json(TEST_AUTH_ME_RESPONSE),
    ),
    http.get(`*${aliasRunPath}`, () =>
      HttpResponse.json({
        meta,
        run: {
          run_id: coreRunId,
          source_kind: "core_run",
          status: run.status,
          started_at: run.started_at,
          finished_at: run.finished_at,
        },
        temporal_scope: temporalScope,
      }),
    ),
    http.get(`*${runPath}/agents`, () =>
      HttpResponse.json({
        meta,
        pipeline: { run_id: coreRunId, source_kind: "core_run" },
      }),
    ),
    http.get(`*${runPath}/evidence-context`, () =>
      HttpResponse.json({
        meta,
        context: { run_id: coreRunId, source_kind: "core_run" },
      }),
    ),
    http.get(`*${runPath}/workflow`, () =>
      HttpResponse.json(examples.workflow),
    ),
    http.get(`*${epochPath}`, ({ request }) => {
      epochScopes.push(Object.fromEntries(new URL(request.url).searchParams));
      return HttpResponse.json(lineageRefused ? absentEpoch : admittedEpoch);
    }),
    http.get(`*${runPath}/lineage`, ({ request }) => {
      lineageScopes.push(Object.fromEntries(new URL(request.url).searchParams));
      if (!lineageRefused) {
        return HttpResponse.json({
          ...examples.lineage,
          temporal_scope: temporalScope,
        });
      }
      return HttpResponse.json(
        {
          type: "https://polisyos.dev/problems/conflict",
          title: "Authority surface admission blocked",
          status: 409,
          status_code: 409,
          detail:
            "Run lineage blocked or downgraded by composed authority surface admission",
          code: "authority_surface_admission_blocked",
          extensions: {
            run_id: coreRunId,
            authority_surface_decision: {
              surface: "lineage",
              purpose: "runtime_closeout_authority",
              status: "downgraded",
              reason: "authority_purpose_forbidden",
            },
          },
        },
        {
          status: 409,
          headers: { "Content-Type": "application/problem+json" },
        },
      );
    }),
  );

  const { queryClient, baseWrapper: AppProviders } = createAppRenderHarness();
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId",
        element: (
          <AppProviders>
            <TemporalCursorProvider>
              <RunDetailLayout />
            </TemporalCursorProvider>
          </AppProviders>
        ),
        children: [{ path: "workflow", element: <WorkflowTab /> }],
      },
    ],
    { initialEntries: [route] },
  );
  render(<RouterProvider router={router} />);
  const workflow = await screen.findByTestId("run-tab-workflow");
  const owner = within(screen.getByTestId("run-detail-page"));
  expect(owner.getByTestId("run-tab-workflow")).toBe(workflow);
  const epochSurface = await owner.findByTestId("epoch-staleness-view");
  const epoch = within(epochSurface);
  expect(epochSurface).toHaveAttribute("data-epoch-status", "current");
  expect(epoch.getByTestId("time-semantics-as-of")).toHaveTextContent(
    ownerAsOf,
  );
  expect(epoch.getByTestId("time-semantics-valid-at")).toHaveTextContent(
    scope.valid_at,
  );
  expect(epoch.getByTestId("time-semantics-tx-at")).toHaveTextContent(
    scope.tx_at,
  );
  const dag = await within(workflow).findByText("scientist_default");
  const diagram = within(workflow).getByRole("region", {
    name: "Workflow diagram",
  });
  const nodes = within(workflow).getByRole("region", {
    name: "Workflow nodes and dependencies",
  });
  expect(diagram).toHaveAttribute("tabindex", "0");
  expect(nodes).toHaveAttribute("tabindex", "0");
  expect(within(diagram).getAllByRole("group")).toHaveLength(2);
  expect(within(nodes).getAllByRole("row")).toHaveLength(3);
  const debugLinks = within(nodes).getAllByRole("link", { name: "open debug" });
  expect(debugLinks).toHaveLength(2);
  for (const link of debugLinks) {
    expect(link).toHaveAttribute("href", `/runs/${aliasRunId}/debug`);
  }
  expect(window.location.pathname).toBe(`/runs/${aliasRunId}/workflow`);
  const related = await within(workflow).findByTestId(
    "lineage-related-materials",
  );
  expect(
    within(related).getByRole("link", {
      name: `sha256:${"a".repeat(64)}`,
    }),
  ).toBeVisible();
  expect(
    within(workflow).queryByTestId("lineage-admission-limitation"),
  ).not.toBeInTheDocument();

  lineageRefused = true;
  await act(async () => {
    await Promise.all([
      queryClient.refetchQueries({
        queryKey: ["runtime", "run", coreRunId, "epoch-staleness"],
      }),
      queryClient.refetchQueries({
        queryKey: ["runtime", "run", coreRunId, "lineage"],
      }),
    ]);
  });

  const limitation = await within(workflow).findByTestId(
    "lineage-admission-limitation",
  );
  expect(
    within(limitation).getByTestId("lineage-admission-decision"),
  ).toHaveTextContent(
    "authority_surface_admission_blocked · downgraded · authority_purpose_forbidden",
  );
  expect(
    within(workflow).queryByTestId("lineage-related-materials"),
  ).not.toBeInTheDocument();
  expect(owner.getByTestId("run-tab-workflow")).toBe(workflow);
  expect(within(workflow).getByText("scientist_default")).toBe(dag);
  await waitFor(() =>
    expect(epochSurface).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    ),
  );
  expect(owner.getByTestId("epoch-staleness-view")).toBe(epochSurface);
  expect(epoch.getByTestId("time-semantics-as-of")).toHaveTextContent(
    "Time not established by the owner",
  );
  expect(epoch.getByTestId("time-semantics-as-of")).toHaveAttribute(
    "data-raw-value",
    "owner_time_not_established",
  );
  expect(epoch.getByTestId("time-semantics-valid-at")).toHaveTextContent(
    scope.valid_at,
  );
  expect(epoch.getByTestId("time-semantics-tx-at")).toHaveTextContent(
    scope.tx_at,
  );
  expect(epochScopes).toEqual([scope, scope]);
  expect(lineageScopes).toEqual([scope, scope]);
});

it("recovers Evidence and Workflow boundaries when the same alias resolves from Core A to Core B", async () => {
  const examples = runWorkflowExamples();
  const coreAId = "core-attempt-a";
  const coreBId = coreRunId;
  const workflowRunIds: string[] = [];
  const evidenceRunIds: string[] = [];
  const timelineRunIds: string[] = [];
  const { meta, run } = runDetailsFixture;
  const aliasRoute = `/runs/${aliasRunId}/workflow`;
  let aliasTargetCoreId = coreAId;
  const detailFor = (resolvedCoreId: string) => ({
    meta,
    run: {
      run_id: resolvedCoreId,
      source_kind: "core_run",
      status: run.status,
      started_at: run.started_at,
      finished_at: run.finished_at,
    },
    temporal_scope: null,
  });

  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json(TEST_AUTH_ME_RESPONSE),
    ),
    http.get(`*${aliasRunPath}`, () =>
      HttpResponse.json(detailFor(aliasTargetCoreId)),
    ),
    http.get("*/api/v1/runs/:runId/agents", ({ params }) =>
      HttpResponse.json({
        meta,
        pipeline: {
          run_id: String(params.runId),
          source_kind: "core_run",
        },
      }),
    ),
    http.get("*/api/v1/runs/:runId/evidence-context", ({ params }) => {
      const requestedRunId = String(params.runId);
      evidenceRunIds.push(requestedRunId);
      if (requestedRunId === coreAId) {
        return HttpResponse.json(
          { detail: "Core A evidence context is unavailable" },
          { status: 503 },
        );
      }
      return HttpResponse.json({
        meta,
        context: {
          run_id: requestedRunId,
          source_kind: "core_run",
        },
      });
    }),
    http.get("*/api/v1/runs/:runId/workflow", ({ params }) => {
      const requestedRunId = String(params.runId);
      workflowRunIds.push(requestedRunId);
      if (requestedRunId === coreAId) {
        return HttpResponse.json(
          { detail: "Core A workflow is unavailable" },
          { status: 503 },
        );
      }
      if (requestedRunId === coreBId) {
        return HttpResponse.json(examples.workflow);
      }
      return HttpResponse.json(
        { detail: "Unexpected run identity" },
        { status: 404 },
      );
    }),
    http.get("*/api/v1/runs/:runId/timeline", ({ params }) => {
      timelineRunIds.push(String(params.runId));
      return HttpResponse.json(examples.timeline);
    }),
    http.get("*/api/v1/runs/:runId/lineage", ({ params }) =>
      params.runId === coreBId
        ? HttpResponse.json(examples.lineage)
        : HttpResponse.json(
            { detail: "Previous lineage unavailable" },
            { status: 503 },
          ),
    ),
  );

  const { queryClient, baseWrapper: AppProviders } = createAppRenderHarness();
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId/workflow",
        element: (
          <AppProviders>
            <nav data-testid="stable-run-navigation">
              <a href={`/runs/${aliasRunId}/overview`}>Run overview</a>
            </nav>
            <RunInspectorProvider runId={aliasRunId}>
              <EvidenceTab />
              <WorkflowTab />
            </RunInspectorProvider>
          </AppProviders>
        ),
      },
    ],
    { initialEntries: [aliasRoute] },
  );
  render(<RouterProvider router={router} />);

  await waitFor(() => {
    expect(
      screen.getAllByRole("button", { name: /retry/i }).length,
    ).toBeGreaterThanOrEqual(2);
    expect(workflowRunIds).toContain(coreAId);
    expect(evidenceRunIds).toContain(coreAId);
  });

  // Capture the settled failed panels after the reader has mounted.
  const navigation = screen.getByTestId("stable-run-navigation");
  const workflow = screen.getByTestId("run-tab-workflow");
  await act(async () => {
    aliasTargetCoreId = coreBId;
    queryClient.setQueriesData(
      { queryKey: ["runtime", "run", aliasRunId] },
      detailFor(coreBId),
    );
  });

  expect(await screen.findByTestId("run-tab-evidence")).toBeInTheDocument();
  const diagram = await within(workflow).findByRole("region", {
    name: "Workflow diagram",
  });
  expect(within(diagram).getAllByRole("group")).toHaveLength(2);
  expect(
    await within(workflow).findByTestId("lineage-related-materials"),
  ).toBeVisible();
  expect(
    within(workflow).queryByRole("button", { name: /retry/i }),
  ).not.toBeInTheDocument();
  expect(
    await within(workflow).findByTestId("run-choreography-panel"),
  ).toBeInTheDocument();
  expect(screen.getByTestId("stable-run-navigation")).toBe(navigation);
  expect(screen.getByTestId("run-tab-workflow")).toBe(workflow);
  expect(router.state.location.pathname).toBe(aliasRoute);
  expect(workflowRunIds).toContain(coreBId);
  expect(evidenceRunIds).toContain(coreBId);
  expect(timelineRunIds).toContain(coreBId);
  expect(workflowRunIds).not.toContain(aliasRunId);
  expect(evidenceRunIds).not.toContain(aliasRunId);
  expect(timelineRunIds).not.toContain(aliasRunId);
});
