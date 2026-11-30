import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { mockRuntimeGetSuccess } from "@/test/runtimeApi";
import { renderWithProviders } from "@/test/render";

import { PolicyDiffView } from "./PolicyDiffView";
import { policyDiffFixture } from "./fixtures";
import { toDisplayDeltas } from "./useDiffData";

const { exportJsonMock } = vi.hoisted(() => ({
  exportJsonMock: vi.fn(),
}));

vi.mock("@/shared/ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/shared/ui")>();
  return { ...actual, exportJson: exportJsonMock };
});

function renderPolicyDiffView(
  runBId = "run-b",
  initialPath = `/compare/run-a/${runBId}`,
) {
  renderWithProviders(
    <WorkspaceBoundary workspaceKey="runsDecisions">
      <PolicyDiffView runAId="run-a" runBId={runBId} />
    </WorkspaceBoundary>,
    { initialEntries: [initialPath] },
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  exportJsonMock.mockReset();
});

describe("PolicyDiffView", () => {
  it("marks all comparison quantity slots informational without mutating the wire payload", () => {
    const wireDelta = policyDiffFixture.deltas?.[0];
    const [displayDelta] = toDisplayDeltas(policyDiffFixture);
    if (!wireDelta || !displayDelta) {
      throw new Error("comparison fixture must include a complete delta");
    }

    for (const slot of [
      "a",
      "b",
      "delta_absolute",
      "delta_relative",
    ] as const) {
      const wireValue = wireDelta[slot];
      const displayValue = displayDelta[slot];
      if (wireValue == null || displayValue == null) {
        throw new Error(`comparison fixture omitted quantity slot ${slot}`);
      }
      expect(displayValue.point).toBe(wireValue.point);
      expect(displayValue.profile_binding_status).toBe("not_established");
      expect(displayValue.profile_binding_temporal_scope).toEqual(
        policyDiffFixture.temporal_scope,
      );
    }

    expect(wireDelta.a).not.toHaveProperty("profile_binding_status");
  });

  it("refuses a malformed supplied profile instead of normalizing it to absence", () => {
    const wireDelta = policyDiffFixture.deltas?.[0];
    const wireQuantity = wireDelta?.a;
    if (!wireDelta || !wireQuantity) {
      throw new Error("comparison fixture must include its run-A quantity");
    }

    const malformedPayload = {
      ...policyDiffFixture,
      deltas: [
        {
          ...wireDelta,
          a: {
            ...wireQuantity,
            lineage: {
              ...wireQuantity.lineage,
              artifact_ref: {
                artifact_id: `sha256:${"a".repeat(64)}`,
                kind: "core.decision_packet",
                media_type: "application/json",
                manifest_profile_sha256: "malformed-profile",
              },
            },
          },
        },
      ],
    };

    expect(() => toDisplayDeltas(malformedPayload)).toThrow(
      "Comparison quantity carries an invalid selected artifact reference",
    );
  });

  it("exports the original comparison payload rather than its display projection", async () => {
    const getSpy = mockRuntimeGetSuccess(policyDiffFixture);
    const user = userEvent.setup();

    renderPolicyDiffView();
    await screen.findByText("Comparison frame");
    await user.click(screen.getByRole("button", { name: /export json/i }));

    expect(exportJsonMock).toHaveBeenCalledWith(
      "policy-diff.json",
      expect.objectContaining({
        runAId: "run-a",
        runBId: "run-b",
        payload: policyDiffFixture,
      }),
    );
    await waitFor(() => expect(getSpy).toHaveBeenCalledTimes(1));
    expect(getSpy).toHaveBeenNthCalledWith(
      1,
      "/api/v1/runs/compare",
      expect.objectContaining({
        params: expect.objectContaining({
          query: expect.objectContaining({ a: "run-a", b: "run-b" }),
        }),
      }),
    );
  });

  it("keeps profileless comparison quantities numeric and prevents legacy lineage fallback", async () => {
    const getSpy = mockRuntimeGetSuccess(policyDiffFixture);
    const user = userEvent.setup();

    renderPolicyDiffView();

    await screen.findByText("Comparison frame");
    const quantity = screen
      .getAllByTestId("quantity")
      .find(
        (element) =>
          element.getAttribute("data-quantity-metric-id") ===
          "employment_rate_delta",
      );
    if (!quantity) {
      throw new Error("comparison did not render its employment-rate quantity");
    }
    expect(quantity).toHaveAttribute(
      "data-profile-binding-status",
      "not_established",
    );
    expect(quantity).toHaveTextContent("0.18");

    await user.click(quantity);

    expect(
      await screen.findByTestId("popover-profile-binding-status"),
    ).toHaveTextContent("Profile binding not established");
    expect(
      screen.queryByTestId("trust-verification-status"),
    ).not.toBeInTheDocument();
    await waitFor(() => expect(getSpy).toHaveBeenCalledTimes(1));
    expect(getSpy).toHaveBeenNthCalledWith(
      1,
      "/api/v1/runs/compare",
      expect.objectContaining({
        params: expect.objectContaining({
          query: expect.objectContaining({ a: "run-a", b: "run-b" }),
        }),
      }),
    );
  });
  it("renders comparison frame, delta rail and widgets from the compare endpoint", async () => {
    const getSpy = mockRuntimeGetSuccess(policyDiffFixture);
    const authRequested = vi.fn();
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    renderPolicyDiffView();
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(getSpy).not.toHaveBeenCalled();
      expect(screen.queryByTestId("policy-diff-view")).not.toBeInTheDocument();
    } finally {
      finishAuthRead();
    }

    expect(await screen.findByTestId("policy-diff-view")).toBeInTheDocument();
    expect(await screen.findByText("Comparison frame")).toBeInTheDocument();
    expect(screen.getByText("Causal deltas")).toBeInTheDocument();
    expect(screen.getAllByText("Employment rate").length).toBeGreaterThan(0);
    expect(screen.getByText("Provenance drift")).toBeInTheDocument();

    expect(getSpy.mock.calls).toEqual([
      [
        "/api/v1/runs/compare",
        { params: { query: { a: "run-a", b: "run-b" } } },
      ],
    ]);
  });

  it("keeps point changes on their outcome cards when distributions are unavailable", async () => {
    mockRuntimeGetSuccess({
      ...policyDiffFixture,
      deltas: policyDiffFixture.deltas?.map((delta) => ({
        ...delta,
        delta_distribution: undefined,
        significance: "uncertain",
        dominance: "unknown",
      })),
    });
    renderPolicyDiffView();

    const distribution = within(
      await screen.findByRole("region", { name: "Distribution delta" }),
    );
    expect(distribution.getByText("Unavailable")).toBeVisible();
    expect(distribution.queryByText("Employment rate")).not.toBeInTheDocument();
    expect(distribution.queryByText(/Mean shift/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("article", { name: /Employment rate/i }),
    ).toHaveTextContent("+0.050");
  });

  it("shows an observed CI separation and a zero quantile shift", async () => {
    const [ciDelta, quantileDelta] = policyDiffFixture.deltas ?? [];
    if (!ciDelta || !quantileDelta) {
      throw new Error("Comparison fixture must provide two deltas");
    }
    mockRuntimeGetSuccess({
      ...policyDiffFixture,
      deltas: [
        { ...ciDelta, delta_distribution: { ci_overlap: false } },
        { ...quantileDelta, delta_distribution: { quantiles: { p90: 0 } } },
      ],
    });
    renderPolicyDiffView();

    const distribution = within(
      await screen.findByRole("region", { name: "Distribution delta" }),
    );
    expect(distribution.getByText("CI separates")).toBeVisible();
    expect(distribution.getByText("p90")).toBeVisible();
    expect(distribution.getByRole("definition")).toHaveTextContent("0");
    expect(distribution.queryByText("Unavailable")).not.toBeInTheDocument();
  });

  it("keeps a seventh populated quantile row after six empty rows", async () => {
    const [template] = policyDiffFixture.deltas ?? [];
    if (!template) {
      throw new Error("Comparison fixture must provide a delta template");
    }
    mockRuntimeGetSuccess({
      ...policyDiffFixture,
      deltas: [
        ...Array.from({ length: 6 }, (_, index) => ({
          ...template,
          metric_id: `empty_distribution_${index + 1}`,
          label: `Empty distribution ${index + 1}`,
          delta_distribution: {
            quantiles: {},
            mean_shift: null,
            median_shift: null,
            ci_overlap: null,
          },
        })),
        {
          ...template,
          metric_id: "late_quantile_evidence",
          label: "Later quantile evidence",
          delta_distribution: {
            quantiles: { "0.5": 0, p90: 0.125 },
            mean_shift: null,
            median_shift: 0,
            ci_overlap: null,
          },
        },
      ],
    });
    renderPolicyDiffView();

    const distribution = within(
      await screen.findByRole("region", { name: "Distribution delta" }),
    );
    expect(distribution.getByText("Later quantile evidence")).toBeVisible();
    expect(
      distribution.queryByText(/Empty distribution/u),
    ).not.toBeInTheDocument();
    expect(distribution.getByText("0.5", { exact: true })).toBeVisible();
    expect(
      distribution.queryByText("p50", { exact: true }),
    ).not.toBeInTheDocument();
    expect(
      distribution.getAllByRole("term").map((term) => term.textContent),
    ).toEqual(["0.5", "p90"]);
    expect(
      distribution
        .getAllByRole("definition")
        .map((definition) => definition.textContent),
    ).toEqual(["0", "0.125"]);
    expect(distribution.queryByText("Unavailable")).not.toBeInTheDocument();
  });

  it("removes the seventh quantile row when its evidence is removed", async () => {
    const [template] = policyDiffFixture.deltas ?? [];
    if (!template) {
      throw new Error("Comparison fixture must provide a delta template");
    }
    mockRuntimeGetSuccess({
      ...policyDiffFixture,
      deltas: [
        ...Array.from({ length: 6 }, (_, index) => ({
          ...template,
          metric_id: `empty_distribution_${index + 1}`,
          label: `Empty distribution ${index + 1}`,
          delta_distribution: {
            quantiles: {},
            mean_shift: null,
            median_shift: null,
            ci_overlap: null,
          },
        })),
        {
          ...template,
          metric_id: "late_quantile_evidence",
          label: "Later quantile evidence",
          delta_distribution: undefined,
        },
      ],
    });
    renderPolicyDiffView();

    const distribution = within(
      await screen.findByRole("region", { name: "Distribution delta" }),
    );
    expect(distribution.getByText("Unavailable")).toBeVisible();
    expect(
      distribution.queryByText("Later quantile evidence"),
    ).not.toBeInTheDocument();
    expect(
      distribution.queryByText("0.5", { exact: true }),
    ).not.toBeInTheDocument();
    expect(
      distribution.queryByText("p90", { exact: true }),
    ).not.toBeInTheDocument();
  });

  it("reproduces selected metric from URL and updates the deep link on selection", async () => {
    mockRuntimeGetSuccess(policyDiffFixture);
    const user = userEvent.setup();

    renderPolicyDiffView("run-b", "/compare/run-a/run-b?metric=policy_cost");

    await waitFor(() =>
      expect(screen.getByTestId("policy-diff-view")).toHaveAttribute(
        "data-active-metric-id",
        "policy_cost",
      ),
    );

    await user.click(screen.getByRole("button", { name: /Employment rate/i }));

    expect(screen.getByTestId("policy-diff-view")).toHaveAttribute(
      "data-active-metric-id",
      "employment_rate_delta",
    );
  });

  it("renders the blocked state without deltas", async () => {
    mockRuntimeGetSuccess({
      ...policyDiffFixture,
      comparability: {
        status: "blocked",
        warnings: [],
        blocked_reasons: ["same_run"],
      },
      deltas: [],
    });

    renderPolicyDiffView("run-a");

    expect(
      await screen.findByText("No safe deltas to render"),
    ).toBeInTheDocument();
    expect(screen.getByText("same_run")).toBeInTheDocument();
  });
});
