import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { CompareRunsPayload } from "@/api/validators";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { mockRuntimeGetSuccess } from "@/test/runtimeApi";
import { renderWithProviders } from "@/test/render";

import { PolicyDiffView } from "./PolicyDiffView";
import type { CompareRunsDelta } from "./compare-types";
import { policyDiffFixture } from "./fixtures";
import { toDisplayDeltas } from "./useDiffData";

const { exportJsonMock } = vi.hoisted(() => ({
  exportJsonMock: vi.fn(),
}));

vi.mock("@/shared/lib/constants", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/lib/constants")>()),
  API_BASE_URL: window.location.origin,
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
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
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
    expect(
      within(
        screen.getByRole("region", { name: "Comparison frame" }),
      ).getByText(/2 comparable metrics/i),
    ).toBeVisible();
    expect(screen.getByText("Metric differences")).toBeInTheDocument();
    expect(screen.queryByText("Causal deltas")).not.toBeInTheDocument();
    expect(screen.getAllByText("Employment rate").length).toBeGreaterThan(0);
    expect(screen.getByText("Provenance drift")).toBeInTheDocument();

    expect(getSpy.mock.calls).toEqual([
      [
        "/api/v1/runs/compare",
        { params: { query: { a: "run-a", b: "run-b" } }, cache: "no-store" },
      ],
    ]);
  });

  it.each(["wait_time", "cost_of_delay"])(
    "does not infer budgets, group shares or causal effects from %s",
    async (id) => {
      const [template] = policyDiffFixture.deltas ?? [];
      if (!template) throw new Error("Missing comparison fixture");
      const deltas = Array.from({ length: 9 }, (_, index) => ({
        ...template,
        label: `Waiting time ${index + 1}`,
        metric_id: `${id}_${index + 1}`,
        decision_salience: index ? 0.15 : 0.82,
        significance: "uncertain" as const,
        dominance: "none" as const,
      }));
      mockRuntimeGetSuccess({ ...policyDiffFixture, deltas });
      const user = userEvent.setup();
      renderPolicyDiffView();
      const nav = await screen.findByRole("navigation", {
        name: "Select a metric",
      });
      expect(within(nav).getAllByRole("button")).toHaveLength(deltas.length);
      expect(nav).not.toHaveTextContent(/%|causal/i);
      expect(within(nav).getByText("9", { exact: true })).toBeVisible();
      for (const [name, reason] of [
        ["Budget impact", /does not establish/i],
        ["Effects by group", /no separate estimates/i],
      ] as const) {
        const panel = screen.getByRole("region", { name });
        expect(panel).toHaveTextContent(reason);
        expect(panel).not.toHaveTextContent(/Waiting time|%|Employment rate/i);
      }
      const last = within(nav).getByRole("button", { name: /Waiting time 9/ });
      last.focus();
      await user.keyboard("{Enter}");
      expect(last).toHaveAttribute("aria-current", "true");
      expect(screen.getByTestId("policy-diff-view")).toHaveAttribute(
        "data-active-metric-id",
        `${id}_9`,
      );
      expect(screen.getByTestId("governance-radar-diff")).toHaveTextContent(
        "Waiting time 9",
      );
      expect(screen.getByTestId("governance-radar-diff")).toHaveTextContent(
        "0.15",
      );
      expect(screen.getByTestId("governance-radar-diff")).not.toHaveTextContent(
        "0.82",
      );
    },
  );

  it("keeps a missing selection distinct from the first available metric", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
    mockRuntimeGetSuccess(policyDiffFixture);
    renderPolicyDiffView("run-b", "/compare/run-a/run-b?metric=gone");
    expect(
      await screen.findByText(
        /Вибраний показник — Недоступно\. Вибрати показник\./u,
      ),
    ).toBeVisible();
    expect(
      screen.queryByTestId("governance-significance"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("policy-diff-active-a"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("article", { name: /Employment rate/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("region", { name: /^Вплив на\sбюджет$/u }),
    ).not.toHaveTextContent("Policy cost");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Policy cost/i }));
    expect(screen.getByTestId("policy-diff-active-a")).toHaveTextContent(
      "Policy cost",
    );
    expect(screen.getByTestId("governance-radar-diff")).toHaveTextContent(
      "Policy cost",
    );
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
      await screen.findByRole("region", { name: "Uncertainty comparison" }),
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
      await screen.findByRole("region", { name: "Uncertainty comparison" }),
    );
    expect(distribution.getByText("CI separates")).toBeVisible();
    expect(distribution.getByText("p90")).toBeVisible();
    expect(distribution.getByRole("definition")).toHaveTextContent("0");
    expect(distribution.queryByText("Unavailable")).not.toBeInTheDocument();
  });

  describe("FG-06 mounted comparison", () => {
    const frame: CompareRunsPayload["comparison_frame"] = {
      ...policyDiffFixture.comparison_frame,
      metric_set: ["unemployment_rate"],
      population: null,
      temporal_scope: null,
      assumption_set: [],
    };
    const unbound: CompareRunsPayload = {
      ...policyDiffFixture,
      comparison_frame: frame,
      temporal_scope: null,
      comparability: {
        status: "warning",
        warnings: [
          "population_not_established",
          "measurement_period_not_established",
          "measurement_method_not_established",
          "desired_direction_not_established",
        ],
        blocked_reasons: [],
      },
      deltas: [],
    };

    function readComparison(payload: CompareRunsPayload) {
      const requests: string[][] = [];
      server.use(
        http.get("*/api/v1/runs/compare", ({ request }) => {
          const url = new URL(request.url);
          requests.push([
            url.pathname,
            url.searchParams.get("a") ?? "",
            url.searchParams.get("b") ?? "",
          ]);
          return HttpResponse.json(payload);
        }),
      );
      renderPolicyDiffView();
      return requests;
    }

    function unemploymentDelta(
      marginalIntervals?: readonly [[number, number], [number, number]],
    ): CompareRunsDelta {
      const [template] = policyDiffFixture.deltas ?? [];
      if (!template?.a || !template.b || !template.delta_absolute) {
        throw new Error("Comparison fixture must provide its quantity fields");
      }
      const unit = { code: "%", system: "ucum", display: "percent" } as const;
      const uncertainty = (bounds: [number, number] | undefined) =>
        bounds
          ? {
              ci_95: bounds,
              method: "bootstrap",
              identifiability: "estimated" as const,
              quantiles: { "0.5": 5 },
              disputed: false,
            }
          : null;
      const a = {
        ...template.a,
        metric_id: "unemployment_rate",
        label: "Unemployment rate",
        point: 10,
        time: null,
        uncertainty: uncertainty(marginalIntervals?.[0]),
        unit,
      };
      const b = {
        ...template.b,
        metric_id: "unemployment_rate",
        label: "Unemployment rate",
        point: 14,
        time: null,
        uncertainty: uncertainty(marginalIntervals?.[1]),
        unit,
      };
      const deltaAbsolute = {
        ...template.delta_absolute,
        metric_id: "unemployment_rate.delta_absolute",
        label: "Unemployment rate absolute delta",
        point: 4,
        time: null,
        uncertainty: null,
        unit,
      };
      return {
        ...template,
        metric_id: "unemployment_rate",
        label: "Unemployment rate",
        a,
        b,
        delta_absolute: deltaAbsolute,
        delta_relative: {
          ...deltaAbsolute,
          metric_id: "unemployment_rate.delta_relative",
          label: "Unemployment rate relative delta",
          point: 0.4,
          unit: { code: "1", system: "ucum", display: "ratio" },
        },
        delta_distribution: {
          ci_overlap: marginalIntervals ? true : null,
          mean_shift: null,
          median_shift: marginalIntervals ? 0 : null,
          quantiles: marginalIntervals ? { "0.5": 0 } : {},
        },
        significance: "uncertain",
        dominance: "none",
      };
    }

    it("keeps the +4 unemployment change numeric without direction or intervals", async () => {
      const requests = readComparison({
        ...unbound,
        deltas: [unemploymentDelta()],
      });

      const outcome = await screen.findByRole("article", {
        name: "Unemployment rate uncertain",
      });
      expect(within(outcome).getByText("+4.00", { exact: true })).toBeVisible();
      expect(
        screen.getByText("desired_direction_not_established"),
      ).toBeVisible();
      const summary = within(
        screen.getByRole("region", { name: "Comparison frame" }),
      );
      expect(summary.getByText("warning", { exact: true })).toBeVisible();
      expect(
        summary.queryByText(/1 comparable metric/i),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/^improved$/i)).not.toBeInTheDocument();
      expect(
        within(
          screen.getByRole("region", { name: "Uncertainty comparison" }),
        ).getByText("Unavailable"),
      ).toBeVisible();
      expect(requests).toEqual([["/api/v1/runs/compare", "run-a", "run-b"]]);
    });

    it("distinguishes overlap, nonzero point change and an observed zero quantile difference", async () => {
      const requests = readComparison({
        ...unbound,
        deltas: [
          unemploymentDelta([
            [9, 12],
            [11, 15],
          ]),
        ],
      });

      const distribution = within(
        await screen.findByRole("region", { name: "Uncertainty comparison" }),
      );
      expect(distribution.getByText("CI overlaps")).toBeVisible();
      expect(distribution.getByText("0.5", { selector: "dt" })).toBeVisible();
      expect(distribution.getByRole("definition")).toHaveTextContent(/^0$/);
      expect(
        within(
          screen.getByRole("article", { name: "Unemployment rate uncertain" }),
        ).getByText("+4.00", { exact: true }),
      ).toBeVisible();
      expect(screen.queryByText(/^improved$/i)).not.toBeInTheDocument();
      expect(requests).toEqual([["/api/v1/runs/compare", "run-a", "run-b"]]);
    });

    it("does not advertise a comparable metric when the only matching metric has incompatible units", async () => {
      const requests = readComparison({
        ...unbound,
        comparability: {
          ...unbound.comparability,
          status: "blocked",
          blocked_reasons: ["no_compatible_metric_units"],
        },
      });

      expect(await screen.findByText("No safe deltas to render")).toBeVisible();
      const summary = within(
        screen.getByRole("region", { name: "Comparison frame" }),
      );
      expect(summary.getByText("blocked", { exact: true })).toBeVisible();
      expect(summary.getByText("no_compatible_metric_units")).toBeVisible();
      expect(screen.queryByText("Causal deltas")).not.toBeInTheDocument();
      expect(screen.queryByText("Metric differences")).not.toBeInTheDocument();
      expect(
        summary.queryByText(/1 comparable metric/i),
      ).not.toBeInTheDocument();
      expect(
        screen
          .getAllByRole("link", { name: "Open run" })
          .map((link) => link.getAttribute("href")),
      ).toEqual(["/runs/run-a/overview", "/runs/run-b/overview"]);
      expect(screen.queryByText(/winner|improved/i)).not.toBeInTheDocument();
      expect(requests).toEqual([["/api/v1/runs/compare", "run-a", "run-b"]]);
    });
  });

  it.each([
    {
      locale: "en",
      sectionLabel: "Uncertainty comparison",
      unavailable: "Unavailable",
      quantileLabel: "Differences between corresponding quantiles (B − A)",
      pairedUnavailable: "Distribution of paired differences unavailable",
    },
    {
      locale: "uk",
      sectionLabel: "Порівняння невизначеності",
      unavailable: "Недоступно",
      quantileLabel: "Різниці відповідних квантилів (B − A)",
      pairedUnavailable: "Розподіл парних різниць недоступний",
    },
  ] as const)(
    "keeps a seventh populated quantile row and its distinct evidence meaning in $locale",
    async ({
      locale,
      sectionLabel,
      unavailable,
      quantileLabel,
      pairedUnavailable,
    }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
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
        await screen.findByRole("region", { name: sectionLabel }),
      );
      expect(distribution.getByText("Later quantile evidence")).toBeVisible();
      expect(
        distribution.queryByText(/Empty distribution/u),
      ).not.toBeInTheDocument();
      const quantiles = within(
        distribution.getByRole("group", { name: quantileLabel }),
      );
      expect(quantiles.getByText(quantileLabel)).toBeVisible();
      expect(distribution.getByText(pairedUnavailable)).toBeVisible();
      expect(quantiles.queryByText(pairedUnavailable)).not.toBeInTheDocument();
      expect(quantiles.getByText("0.5", { exact: true })).toBeVisible();
      expect(
        distribution.queryByText("p50", { exact: true }),
      ).not.toBeInTheDocument();
      expect(
        quantiles.getAllByRole("term").map((term) => term.textContent),
      ).toEqual(["0.5", "p90"]);
      expect(
        quantiles
          .getAllByRole("definition")
          .map((definition) => definition.textContent),
      ).toEqual(["0", "0.125"]);
      expect(
        distribution.queryByText(unavailable, { exact: true }),
      ).not.toBeInTheDocument();
    },
  );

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
      await screen.findByRole("region", { name: "Uncertainty comparison" }),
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
    expect(
      distribution.queryByRole("group", { name: /corresponding quantiles/u }),
    ).not.toBeInTheDocument();
    expect(
      distribution.queryByText(
        "Distribution of paired differences unavailable",
      ),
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
