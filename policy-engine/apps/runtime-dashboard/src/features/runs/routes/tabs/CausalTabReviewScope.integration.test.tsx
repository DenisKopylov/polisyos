import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterAll, describe, expect, it, onTestFinished, vi } from "vitest";

import {
  runDetailsQueryOptions,
  useRunDetails,
} from "@/api/hooks/useRunDetails";
import { queryKeys } from "@/api/queryKeys";
import type { components } from "@/api/types";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { TemporalCursorProvider } from "@/app/providers/TemporalCursorProvider";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { useTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { r5RunHteSelectedProjection } from "@/test/fixtures/runExecutionHte";
import { server } from "@/test/msw/server";
import { createAppRenderHarness } from "@/test/render";

import CausalTab from "./CausalTab";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const runId = "core-causal-reviewed";
const causalRoute = `/runs/${runId}/causal`;
const historicalScope = {
  validAt: "2026-02-11T12:00:00.000Z",
  txAt: "2026-02-11T12:01:00.000Z",
};
const historicalWireScope = {
  valid_at: historicalScope.validAt,
  tx_at: historicalScope.txAt,
  branch: null,
  scenario_id: null,
  snapshot_id: null,
};

const candidate = {
  candidate_scope: "candidate_only",
  candidate_disposition: "completed",
  requested_profile_id: "pag.no_selection.finite_member_sensitivity",
  requested_profile_revision: "1.0",
  selection_identity: "selection:reviewed-causal-family",
  reason_code: null,
  proposal_count: 3,
  member_evaluation_count: 3,
  completed_valid_member_count: 3,
  identified_member_fraction: 1,
  identified_member_fraction_basis: "selected_completed_valid_members",
  source_currentness: "unknown",
  interpretation_limit:
    "selected_family_member_outcomes_do_not_establish_whole_pag_class_probability_calibration_legal_applicability_or_protected_eligibility",
} satisfies components["schemas"]["RunConditionalTransportCandidateProjection"];

function ReviewScopeProbe() {
  const authz = useAuthz();
  return (
    <output data-testid="observed-review-scope">
      {authz.status === "ready"
        ? `${authz.user?.user_id}:${authz.user?.cell_id}:${authz.can("runs.review") ? "review" : "view"}`
        : authz.status}
    </output>
  );
}

function HistoricalScopeControl() {
  const { commitScope } = useTemporalCursor();
  return (
    <button
      type="button"
      onClick={() => commitScope(historicalScope, { replaceUrl: false })}
    >
      Commit test historical scope
    </button>
  );
}

function BaseRunProbe() {
  const query = useRunDetails(runId, { resolveCurrentAlias: true });
  return (
    <output data-testid="base-run-status">{query.data?.run.status}</output>
  );
}

type ReviewReply = {
  wait: Promise<void>;
  deny: boolean;
  identifiedFraction: number;
};

type AuthReply = components["schemas"]["AuthMeResponse"];

const viewer = {
  ...TEST_AUTH_ME_RESPONSE,
  permissions: ["runs.view"],
  roles: ["viewer"],
} satisfies AuthReply;
const anotherReviewer = { ...TEST_AUTH_ME_RESPONSE, user_id: "reviewer-b" };

async function mountCausalRoute({ prefetch = false } = {}) {
  let identity: AuthReply = TEST_AUTH_ME_RESPONSE;
  const requests: Array<Record<string, string>> = [];
  const requestCacheModes: RequestCache[] = [];
  const replyQueue: ReviewReply[] = [];
  const run = {
    run_id: runId,
    source_kind: "core_run",
    status: "completed",
    finished_at: "2026-02-11T12:03:00.000Z",
    started_at: "2026-02-11T11:55:00.000Z",
    tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
    cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
  } as const;

  server.use(
    http.get("*/api/v1/auth/me", () => HttpResponse.json(identity)),
    http.get(`*/api/v1/runs/${runId}`, async ({ request }) => {
      const scope = Object.fromEntries(new URL(request.url).searchParams);
      requests.push(scope);
      requestCacheModes.push(request.cache);
      if (scope.valid_at) {
        return HttpResponse.json({
          meta: TEST_AUTH_ME_RESPONSE.meta,
          temporal_scope: historicalWireScope,
          run: { ...run, status: "running", finished_at: null },
        });
      }
      const selectedIdentity = identity;
      const reply = replyQueue.shift();
      if (reply) await reply.wait;
      const canReview = selectedIdentity.permissions?.includes("runs.review");
      if (
        !canReview ||
        selectedIdentity.cell_id !== run.cell_id ||
        reply?.deny
      ) {
        return HttpResponse.json({
          meta: TEST_AUTH_ME_RESPONSE.meta,
          temporal_scope: null,
          run: {
            ...run,
            method_execution_selection: {
              candidate_only: true,
              status: "withheld",
              limitations: [
                canReview && !reply?.deny
                  ? "owned_run_cell_scope_required"
                  : "selected_view_permission_required",
              ],
            },
          },
        });
      }
      return HttpResponse.json({
        meta: TEST_AUTH_ME_RESPONSE.meta,
        temporal_scope: null,
        run: {
          ...run,
          conditional_transport_candidate: {
            ...candidate,
            identified_member_fraction: reply?.identifiedFraction ?? 1,
          },
          method_execution_selection: r5RunHteSelectedProjection(),
        },
      });
    }),
  );

  const { queryClient, baseWrapper: AppProviders } = createAppRenderHarness();
  let releasePrefetchedReview: (() => void) | undefined;
  if (prefetch) {
    await queryClient.fetchQuery(runDetailsQueryOptions(runId));
    releasePrefetchedReview = holdNextRunRead();
  }
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId/causal",
        element: (
          <AppProviders>
            <TemporalCursorProvider>
              <ReviewScopeProbe />
              <WorkspaceBoundary workspaceKey="runsDecisions">
                <BaseRunProbe />
                <HistoricalScopeControl />
                <CausalTab />
              </WorkspaceBoundary>
            </TemporalCursorProvider>
          </AppProviders>
        ),
      },
    ],
    { initialEntries: [causalRoute] },
  );
  render(<RouterProvider router={router} />);

  async function observeIdentity(next: typeof identity) {
    identity = next;
    await act(async () => {
      await queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.authMe(),
      });
    });
  }

  function holdNextRunRead({ deny = false, identifiedFraction = 1 } = {}) {
    let release!: () => void;
    const wait = new Promise<void>((resolve) => {
      release = resolve;
    });
    replyQueue.push({ wait, deny, identifiedFraction });
    onTestFinished(release);
    return release;
  }

  return {
    queryClient,
    requests,
    requestCacheModes,
    observeIdentity,
    holdNextRunRead,
    releasePrefetchedReview,
  };
}

async function expectReviewedResult(identifiedShare = "100%") {
  expect(
    await screen.findByTestId("conditional-transport-candidate-summary"),
  ).toHaveTextContent(identifiedShare);
  expect(
    await screen.findByTestId("run-hte-execution-summary"),
  ).toHaveTextContent("0.25");
}

async function expectObservedScope(scope: string) {
  await waitFor(() =>
    expect(screen.getByTestId("observed-review-scope")).toHaveTextContent(
      scope,
    ),
  );
}

function expectNoReviewedResult() {
  expect
    .soft(screen.queryByTestId("conditional-transport-candidate-summary"))
    .not.toBeInTheDocument();
  const method = screen.queryByTestId("run-hte-execution-summary");
  expect.soft(method?.textContent ?? "").not.toContain("0.25");
}

describe("Causal tab reviewed RunDetails projections", () => {
  it.each([
    [
      "the viewer retained in the same cell",
      viewer,
      "test-analyst:cell-a:view",
    ],
    [
      "a reviewer now in another cell",
      { ...TEST_AUTH_ME_RESPONSE, cell_id: "cell-b" },
      "test-analyst:cell-b:review",
    ],
  ] satisfies Array<[string, AuthReply, string]>)(
    "withdraws cached candidate counts and selected HTE for %s",
    async (_case: string, nextIdentity: AuthReply, observedScope: string) => {
      const { observeIdentity, queryClient, requests } =
        await mountCausalRoute();
      await expectReviewedResult();
      expect(requests).toEqual([{}]);

      await observeIdentity(nextIdentity);

      await expectObservedScope(observedScope);
      expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
      expect(requests).toEqual([{}]);
      expect(queryClient.getQueryData(queryKeys.run(runId))).toMatchObject({
        run: { conditional_transport_candidate: candidate },
      });
      expectNoReviewedResult();

      await act(async () => {
        await queryClient.invalidateQueries({
          exact: true,
          queryKey: queryKeys.run(runId),
        });
      });
      expect(
        await screen.findByText(
          nextIdentity.permissions?.includes("runs.review")
            ? "owned_run_cell_scope_required"
            : "selected_view_permission_required",
        ),
      ).toBeVisible();
      expect(requests).toEqual([{}, {}]);
    },
  );

  it("retains a same-scope review and keeps the base graph in an explicit historical view", async () => {
    const user = userEvent.setup();
    const { requests } = await mountCausalRoute();
    await expectReviewedResult();

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Overlay" }),
      "transport",
    );
    await expectReviewedResult();
    expect(requests).toEqual([{}]);

    await user.click(
      screen.getByRole("button", { name: "Commit test historical scope" }),
    );
    expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("base-run-status")).toHaveTextContent(
        "running",
      ),
    );
    expect(requests).toEqual([
      {},
      { valid_at: historicalScope.validAt, tx_at: historicalScope.txAt },
    ]);
    expect(
      screen.queryByTestId("conditional-transport-candidate-summary"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("run-hte-execution-summary"),
    ).not.toBeInTheDocument();
  });

  it("requires a new Runtime reviewer decision on same-cell restored review rights", async () => {
    const { requests, requestCacheModes, observeIdentity, holdNextRunRead } =
      await mountCausalRoute();
    await expectReviewedResult();
    await observeIdentity(viewer);
    await expectObservedScope("test-analyst:cell-a:view");
    expectNoReviewedResult();

    const release = holdNextRunRead({ deny: true });
    await observeIdentity(TEST_AUTH_ME_RESPONSE);
    await expectObservedScope("test-analyst:cell-a:review");
    expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
    expectNoReviewedResult();
    await waitFor(() => expect(requests).toEqual([{}, {}]));
    expect(requestCacheModes).toEqual(["no-store", "no-store"]);

    release();
    expect(
      await screen.findByText("selected_view_permission_required"),
    ).toBeVisible();
    expectNoReviewedResult();
    expect(requests).toEqual([{}, {}]);
  });

  it("admits an identical response only after the new same-cell reviewer read succeeds", async () => {
    const { requests, observeIdentity, holdNextRunRead } =
      await mountCausalRoute();
    await expectReviewedResult();

    const release = holdNextRunRead();
    await observeIdentity(anotherReviewer);
    await expectObservedScope("reviewer-b:cell-a:review");
    expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
    expectNoReviewedResult();
    await waitFor(() => expect(requests).toEqual([{}, {}]));

    release();
    await expectReviewedResult();
    expect(requests).toEqual([{}, {}]);
  });

  it("waits for an in-flight prior read before reviewing the new scope", async () => {
    const { queryClient, requests, observeIdentity, holdNextRunRead } =
      await mountCausalRoute();
    await expectReviewedResult();
    const releaseOld = holdNextRunRead();
    let refreshOld!: Promise<void>;
    act(() => {
      refreshOld = queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.run(runId),
      });
    });
    await waitFor(() => expect(requests).toEqual([{}, {}]));
    expectNoReviewedResult();

    const releaseNew = holdNextRunRead({ identifiedFraction: 2 / 3 });
    await observeIdentity(anotherReviewer);
    await expectObservedScope("reviewer-b:cell-a:review");
    expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
    expectNoReviewedResult();
    expect(requests).toEqual([{}, {}]);

    releaseOld();
    await act(async () => {
      await refreshOld;
    });
    await waitFor(() => expect(requests).toEqual([{}, {}, {}]));
    expectNoReviewedResult();

    releaseNew();
    await expectReviewedResult("66.7%");
    expect(requests).toEqual([{}, {}, {}]);
  });

  it("uses ordinary prefetched data as the base while awaiting a reviewer read", async () => {
    const { requests, releasePrefetchedReview } = await mountCausalRoute({
      prefetch: true,
    });
    await expectObservedScope("test-analyst:cell-a:review");
    expect(await screen.findByTestId("causal-atlas-editor")).toBeVisible();
    await waitFor(() => expect(requests).toEqual([{}, {}]));
    expectNoReviewedResult();

    releasePrefetchedReview?.();
    await expectReviewedResult();
    expect(requests).toEqual([{}, {}]);
  });
});
