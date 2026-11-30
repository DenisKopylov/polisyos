import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { ComponentProps } from "react";
import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { QuantityValueOutput } from "@polisyos/runtime-api-client";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";
import { FactorImportanceChart } from "@/shared/ui/compounds/FactorImportanceChart";
import { SensitivityPlot } from "@/shared/ui/compounds/SensitivityPlot";

import { AnimatedNumber } from "./AnimatedNumber";
import { BSTSVisualization } from "./BSTSVisualization";
import { DiDVisualization } from "./DiDVisualization";
import { ForestPlot } from "./ForestPlot";
import { describeForestPlot } from "./accessibility";
import {
  ChartQuantityEvidence,
  chartQuantityInterval,
  chartQuantityMembers,
  chartQuantityScalarPoint,
} from "./quantityChartSemantics";
import { SpecificationCurveChart } from "./SpecificationCurveChart";
import { SyntheticControlViz } from "./SyntheticControlViz";

function quantity(
  metricId: string,
  overrides: Partial<QuantityValueOutput> = {},
): QuantityValueOutput {
  return {
    label: metricId,
    lineage: {
      freshness: "current",
      id: `lineage:${metricId}`,
      status: "verified",
    },
    metric_id: metricId,
    point: null,
    quantity_class: "decision",
    time: null,
    uncertainty: null,
    unit: { code: "1", display: "value", system: "ucum" },
    ...overrides,
  };
}

const distribution = quantity("distribution-reference", {
  uncertainty: {
    disputed: false,
    identifiability: "estimated",
    method: "simulation",
    quantiles: { p10: -0.4, p50: 0.1, p90: 0.8 },
  },
});

const interval = quantity("interval-reference", {
  uncertainty: {
    ci_95: [-0.2, 0.6],
    disputed: false,
    identifiability: "estimated",
    method: "analytic",
  },
});

const pointNullEvidence = quantity("point-null-evidence", {
  uncertainty: {
    ci_80: [-0.15, 0.35],
    ci_95: [-0.2, 0.6],
    disputed: false,
    identifiability: "estimated",
    method: "simulation",
    quantiles: {
      owner_lower_tail: -0.41,
      owner_median_key: 0,
      owner_upper_tail: 0.83,
    },
  },
});

const zeroReference = quantity("zero-reference", { point: 0 });

const unknown = quantity("unknown-reference");
const lowerSupport = quantity("lower-support", { point: -0.3 });
const upperSupport = quantity("upper-support", { point: 0.7 });
const incomparable = [lowerSupport, upperSupport] as const;

type C07Resolution = {
  classification: "layout_geometry" | "quantity_semantics";
  closure_test_ref: string;
  origin_identity: { path: string };
  semantic_kind: "decision_bearing" | "non_authority_control";
};

const c07Resolutions = (
  JSON.parse(
    readFileSync(
      resolve(
        process.cwd(),
        "../../architecture/atlas_surfaces/frontend-baseline-debt-manifest.json",
      ),
      "utf8",
    ),
  ) as { lint: { resolutions: Array<C07Resolution & { cluster_id: string }> } }
).lint.resolutions.filter((resolution) => resolution.cluster_id === "C07");

describe("chart quantity semantics", () => {
  it("keeps the existing two-argument forest description behavior", () => {
    expect(
      describeForestPlot([{ label: "Estimate", estimate: 0.2 }], null),
    ).toBe(
      "Forest plot with 1 studies. Direction relative to a reference is unavailable.",
    );
  });

  it("renders decision time next to a quantity instead of leaving as_of implicit", () => {
    renderWithProviders(
      <ChartQuantityEvidence
        value={quantity("time-bound", {
          point: 1,
          time: {
            tx_at: "2026-02-12T12:00:00Z",
            valid_at: "2026-02-11T12:00:00Z",
          },
        })}
      />,
    );

    expect(screen.getByTestId("time-semantics-valid-at")).toHaveTextContent(
      "2026-02-11",
    );
    expect(screen.getByTestId("time-semantics-tx-at")).toHaveTextContent(
      "2026-02-12",
    );
    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      /not established/u,
    );
  });

  it("preserves every finite point-null evidence entry through Quantity", () => {
    renderWithProviders(<ChartQuantityEvidence value={pointNullEvidence} />);

    const evidence = screen.getByTestId("quantity");
    expect(evidence).toHaveTextContent("owner_lower_tail: -0.41");
    expect(evidence).toHaveTextContent("owner_median_key: 0");
    expect(evidence).toHaveTextContent("owner_upper_tail: 0.83");
    expect(evidence).toHaveTextContent("ci_95: [-0.2, 0.6]");
    expect(evidence).toHaveTextContent("ci_80: [-0.15, 0.35]");
    expect(evidence).toHaveAccessibleName(
      /owner_lower_tail: -0\.41.*owner_median_key: 0.*owner_upper_tail: 0\.83.*ci_95: \[-0\.2, 0\.6\].*ci_80: \[-0\.15, 0\.35\]/u,
    );
    expect(evidence).not.toHaveTextContent("Unknown");
  });

  it("accepts only the AnimatedNumber format option it forwards", () => {
    const forwarded: ComponentProps<typeof AnimatedNumber>["formatOptions"] = {
      maximumFractionDigits: 2,
    };
    expect(forwarded).toEqual({ maximumFractionDigits: 2 });

    const unsupported: ComponentProps<typeof AnimatedNumber>["formatOptions"] =
      {
        // @ts-expect-error AnimatedNumber does not forward currency formatting.
        currency: "EUR",
      };
    expect(unsupported).toEqual({ currency: "EUR" });
  });

  it("preserves distribution interval unknown and incomparable chart values without scalar collapse", () => {
    expect(c07Resolutions).toHaveLength(37);
    expect(
      c07Resolutions.reduce<Record<string, number>>((counts, resolution) => {
        counts[resolution.classification] =
          (counts[resolution.classification] ?? 0) + 1;
        return counts;
      }, {}),
    ).toEqual({ layout_geometry: 33, quantity_semantics: 4 });
    expect(
      c07Resolutions.reduce<Record<string, number>>((counts, resolution) => {
        counts[resolution.origin_identity.path] =
          (counts[resolution.origin_identity.path] ?? 0) + 1;
        return counts;
      }, {}),
    ).toEqual({
      "apps/runtime-dashboard/src/shared/charts/AnimatedNumber.tsx": 1,
      "apps/runtime-dashboard/src/shared/charts/BSTSVisualization.tsx": 13,
      "apps/runtime-dashboard/src/shared/charts/DiDVisualization.tsx": 7,
      "apps/runtime-dashboard/src/shared/charts/ForestPlot.tsx": 1,
      "apps/runtime-dashboard/src/shared/charts/SpecificationCurveChart.tsx": 1,
      "apps/runtime-dashboard/src/shared/charts/SyntheticControlViz.tsx": 12,
      "apps/runtime-dashboard/src/shared/ui/compounds/FactorImportanceChart.tsx": 1,
      "apps/runtime-dashboard/src/shared/ui/compounds/SensitivityPlot.tsx": 1,
    });
    expect(
      c07Resolutions.every(
        (resolution) =>
          resolution.semantic_kind ===
          (resolution.classification === "quantity_semantics"
            ? "decision_bearing"
            : "non_authority_control"),
      ),
    ).toBe(true);
    expect(
      c07Resolutions.every(
        (resolution) =>
          resolution.closure_test_ref ===
          "apps/runtime-dashboard/src/shared/charts/quantityChartSemantics.test.tsx",
      ),
    ).toBe(true);

    expect(chartQuantityMembers(distribution)).toEqual([distribution]);
    expect(chartQuantityMembers(interval)).toEqual([interval]);
    expect(chartQuantityMembers(unknown)).toEqual([unknown]);
    expect(chartQuantityMembers(incomparable)).toEqual(incomparable);

    expect(chartQuantityScalarPoint(distribution)).toBeNull();
    expect(chartQuantityScalarPoint(interval)).toBeNull();
    expect(chartQuantityScalarPoint(unknown)).toBeNull();
    expect(chartQuantityScalarPoint(incomparable)).toBeNull();
    expect(chartQuantityScalarPoint(zeroReference)).toBe(0);
    expect(chartQuantityInterval(interval)).toEqual([-0.2, 0.6]);

    renderWithProviders(
      <div>
        <ChartQuantityEvidence value={distribution} />
        <ChartQuantityEvidence value={interval} />
        <ChartQuantityEvidence value={unknown} />
        <ChartQuantityEvidence value={incomparable} />
        <AnimatedNumber value={unknown} />
        <ForestPlot
          estimates={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "forest-estimate",
              label: "Forest estimate",
            },
          ]}
          referenceValue={interval}
        />
        <ForestPlot
          estimates={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "forest-zero-estimate",
              label: "Forest zero estimate",
            },
          ]}
          referenceValue={zeroReference}
        />
        <SpecificationCurveChart
          specifications={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "specification-estimate",
            },
          ]}
          referenceValue={distribution}
        />
        <SpecificationCurveChart
          specifications={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "specification-zero-estimate",
            },
          ]}
          referenceValue={zeroReference}
        />
        <SensitivityPlot
          points={[{ gamma: 1, lowerBound: -0.2, upperBound: 0.6 }]}
          referenceValue={incomparable}
        />
        <SensitivityPlot
          points={[{ gamma: 1, lowerBound: -0.2, upperBound: 0.6 }]}
          referenceValue={zeroReference}
        />
        <BSTSVisualization
          data={[
            { actual: 1, predicted: 0.9, time: "before" },
            { actual: 1.2, predicted: 1, time: "after" },
          ]}
          interventionTime="after"
        />
        <DiDVisualization
          control={{
            id: "control",
            label: "Control",
            postTreatment: 1.1,
            preTreatment: 1,
          }}
          treated={{
            id: "treated",
            label: "Treated",
            postTreatment: 1.4,
            preTreatment: 1,
          }}
          treatmentTime="after"
        />
        <SyntheticControlViz
          data={[
            { actual: 1, synthetic: 0.9, time: "before" },
            { actual: 1.2, synthetic: 1, time: "after" },
          ]}
          treatmentTime="after"
        />
        <FactorImportanceChart
          factors={[
            { direction: "positive", importance: 0.4, label: "Factor A" },
          ]}
        />
      </div>,
    );

    const renderedQuantities = screen.getAllByTestId("quantity");
    const renderedMetricIds = renderedQuantities.map((node) =>
      node.getAttribute("data-quantity-metric-id"),
    );
    expect(renderedMetricIds).toContain("distribution-reference");
    expect(renderedMetricIds).toContain("interval-reference");
    expect(renderedMetricIds).toContain("unknown-reference");
    expect(renderedMetricIds).toContain("lower-support");
    expect(renderedMetricIds).toContain("upper-support");
    const animatedEvidence = screen.getByTestId("animated-number");
    expect(
      within(animatedEvidence)
        .getAllByTestId("quantity")
        .map((node) => node.getAttribute("data-quantity-metric-id")),
    ).toEqual(["unknown-reference"]);
    const forestEvidence = screen.getAllByTestId("forest-reference-evidence");
    expect(
      within(forestEvidence[0]!)
        .getAllByTestId("quantity")
        .map((node) => node.getAttribute("data-quantity-metric-id")),
    ).toEqual(["interval-reference"]);
    expect(
      screen.getByRole("img", {
        name: "Forest plot with 1 estimate. Direction relative to a reference is unavailable.",
      }),
    ).not.toContainElement(forestEvidence[0]!);
    const specificationEvidence = screen.getAllByTestId(
      "specification-reference-evidence",
    );
    expect(
      within(specificationEvidence[0]!)
        .getAllByTestId("quantity")
        .map((node) => node.getAttribute("data-quantity-metric-id")),
    ).toEqual(["distribution-reference"]);
    expect(
      screen.getByRole("img", {
        name: "Specification curve chart. 1 specifications.",
      }),
    ).not.toContainElement(specificationEvidence[0]!);
    const sensitivityEvidence = screen.getAllByTestId(
      "sensitivity-reference-evidence",
    );
    expect(
      within(sensitivityEvidence[0]!)
        .getAllByTestId("quantity")
        .map((node) => node.getAttribute("data-quantity-metric-id")),
    ).toEqual(["lower-support", "upper-support"]);
    expect(
      renderedQuantities.find(
        (node) =>
          node.getAttribute("data-quantity-metric-id") === "interval-reference",
      ),
    ).toHaveAccessibleName(/-0\.2.*0\.6/u);
    expect(
      renderedQuantities.find(
        (node) =>
          node.getAttribute("data-quantity-metric-id") === "unknown-reference",
      ),
    ).toHaveTextContent("Unknown");
    expect(screen.getAllByTestId("forest-reference-line")).toHaveLength(1);
    expect(screen.getAllByTestId("specification-reference-line")).toHaveLength(
      1,
    );
    expect(screen.getAllByTestId("sensitivity-reference-line")).toHaveLength(1);
    expect(
      screen.getByRole("img", { name: /100% above reference/u }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Bayesian Structural Time Series/u }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Difference-in-Differences/u }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Synthetic Control/u }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Factor Importance/u }),
    ).toBeInTheDocument();
  });

  it("keeps non-scalar forest direction neutral and provenance reachable", () => {
    renderWithProviders(
      <ForestPlot
        estimates={[
          {
            ci: { level: 0.95, lower: -0.2, upper: 0.6 },
            estimate: 0.1,
            id: "neutral-forest-estimate",
            label: "Neutral forest estimate",
          },
        ]}
        referenceValue={interval}
      />,
    );

    const chart = screen.getByRole("img", {
      name: /Forest plot with 1 estimate/u,
    });
    expect(chart).not.toHaveAccessibleName(
      /positive effects|negative or null effects/u,
    );
    const evidence = screen.getByTestId("forest-reference-evidence");
    expect(chart).not.toContainElement(evidence);
    expect(
      within(evidence).getByRole("button", { name: /interval-reference/u }),
    ).toBeInTheDocument();
  });

  it("reports estimate counts around a scalar reference without asserting effect authority", () => {
    renderWithProviders(
      <ForestPlot
        estimates={[
          {
            ci: { level: 0.8, lower: 0.1, upper: 0.6 },
            estimate: 0.2,
            id: "above-reference",
            label: "Above reference",
          },
          {
            ci: { level: 0.9, lower: -0.4, upper: 0.2 },
            estimate: 0,
            id: "at-reference",
            label: "At reference",
          },
        ]}
        referenceValue={zeroReference}
      />,
    );

    expect(
      screen.getByRole("img", {
        name: "Forest plot with 2 estimates. Above the reference (1). At or below it (1).",
      }),
    ).toBeInTheDocument();
  });

  it("localizes ForestPlot's accessible table and reports its actual interval level", () => {
    renderWithProviders(
      <ForestPlot
        estimates={[
          {
            ci: { level: 0.8, lower: -0.23456, upper: 0.65432 },
            estimate: 0.12345,
            id: "reported-level",
            label: "Reported estimate",
            weight: 0.25,
          },
          {
            ci: { level: 1, lower: -0.2, upper: 0.4 },
            estimate: 0.1,
            id: "invalid-level",
            label: "Invalid level estimate",
          },
        ]}
      />,
    );

    const table = screen.getByRole("table");
    expect(
      screen.getByText("Forest plot data", { selector: "figcaption" }),
    ).toBeVisible();
    expect(within(table).getByRole("caption")).toHaveTextContent(
      "Forest plot data",
    );
    expect(
      within(table).getByRole("columnheader", { name: "Estimate" }),
    ).toBeInTheDocument();
    expect(
      within(table).getByRole("columnheader", {
        name: "Interval lower bound",
      }),
    ).toBeInTheDocument();
    expect(
      within(table).getByRole("columnheader", {
        name: "Interval upper bound",
      }),
    ).toBeInTheDocument();
    expect(
      within(table).getByRole("columnheader", { name: "Reported level" }),
    ).toBeInTheDocument();
    expect(
      within(table).getByRole("columnheader", { name: "Weight" }),
    ).toBeInTheDocument();

    const reportedRow = within(table).getByRole("row", {
      name: /Reported estimate/u,
    });
    expect(reportedRow).toHaveTextContent("0.1235");
    expect(reportedRow).toHaveTextContent("-0.2346");
    expect(reportedRow).toHaveTextContent("0.6543");
    expect(reportedRow).toHaveTextContent("80%");
    expect(reportedRow).toHaveTextContent("25.0%");
    expect(screen.getByText("-0.37")).toBeInTheDocument();
    expect(screen.getByText("0.79")).toBeInTheDocument();
    expect(screen.getAllByText("25.0%")).toHaveLength(2);

    const invalidRow = within(table).getByRole("row", {
      name: /Invalid level estimate/u,
    });
    expect(within(invalidRow).getAllByRole("cell")[3]).toHaveTextContent(
      "Unavailable",
    );
  });

  it("uses the Ukrainian ForestPlot table labels and localized percent", () => {
    const previousLocale = localStorage.getItem(LOCALE_STORAGE_KEY);
    localStorage.setItem(LOCALE_STORAGE_KEY, "uk");

    try {
      renderWithProviders(
        <ForestPlot
          estimates={[
            {
              ci: { level: 0.805, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "uk-reported-level",
              label: "Оцінка",
              weight: 0.25,
            },
          ]}
        />,
      );

      const table = screen.getByRole("table");
      expect(
        screen.getByText("Дані лісової діаграми", { selector: "figcaption" }),
      ).toBeVisible();
      expect(within(table).getByRole("caption")).toHaveTextContent(
        "Дані лісової діаграми",
      );
      expect(
        screen.getByRole("img", {
          name: /Лісова діаграма з\s*1 оцінкою\. Напрямок щодо орієнтира недоступний\./u,
        }),
      ).toBeInTheDocument();
      expect(
        within(table).getByRole("columnheader", {
          name: "Нижня межа інтервалу",
        }),
      ).toBeInTheDocument();
      expect(table).toHaveTextContent(/80,5\s*%/u);
      expect(table).toHaveTextContent("0,1000");
      expect(table).toHaveTextContent("-0,2000");
      expect(table).toHaveTextContent("0,6000");
      expect(table).toHaveTextContent(/25,0\s*%/u);
      expect(screen.getByText("-0,32")).toBeInTheDocument();
      expect(screen.getByText("0,72")).toBeInTheDocument();
      expect(screen.getAllByText(/25,0\s*%/u)).toHaveLength(2);
    } finally {
      if (previousLocale === null) {
        localStorage.removeItem(LOCALE_STORAGE_KEY);
      } else {
        localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
      }
    }
  });

  it("keeps a measured zero distinct from an invalid weight", () => {
    renderWithProviders(
      <ForestPlot
        estimates={[
          {
            ci: { level: 0.8, lower: 0, upper: 0 },
            estimate: 0,
            id: "measured-zero",
            label: "Measured zero",
            weight: 0,
          },
          {
            ci: { level: 0.8, lower: 0, upper: 0 },
            estimate: 0,
            id: "invalid-weight",
            label: "Invalid weight",
            weight: Number.NaN,
          },
        ]}
      />,
    );

    const table = screen.getByRole("table");
    const zeroRow = within(table).getByRole("row", {
      name: /Measured zero/u,
    });
    const zeroCells = within(zeroRow).getAllByRole("cell");
    expect(zeroCells[0]).toHaveTextContent("0.0000");
    expect(zeroCells[1]).toHaveTextContent("0.0000");
    expect(zeroCells[2]).toHaveTextContent("0.0000");
    expect(zeroCells[4]).toHaveTextContent("0.0%");

    const invalidWeightRow = within(table).getByRole("row", {
      name: /Invalid weight/u,
    });
    expect(within(invalidWeightRow).getAllByRole("cell")[4]).toHaveTextContent(
      "Unavailable",
    );
    expect(screen.getAllByText("0.0%")).toHaveLength(2);
    expect(screen.queryByText("NaN%", { exact: true })).not.toBeInTheDocument();
  });

  it("reports nonfinite effect values as unavailable without plotting invalid geometry", () => {
    const invalidEstimate = {
      ci: {
        level: Number.NaN,
        lower: Number.NEGATIVE_INFINITY,
        upper: Number.NaN,
      },
      estimate: Number.NaN,
      id: "invalid-numeric-values",
      label: "Invalid numeric values",
      weight: Number.POSITIVE_INFINITY,
    } as unknown as ComponentProps<typeof ForestPlot>["estimates"][number];

    renderWithProviders(
      <ForestPlot
        estimates={[
          {
            ci: { level: 0.8, lower: 0.1, upper: 0.4 },
            estimate: 0.2,
            id: "finite-estimate",
            label: "Finite estimate",
            weight: 0,
          },
          invalidEstimate,
        ]}
      />,
    );

    const table = screen.getByRole("table");
    const invalidRow = within(table).getByRole("row", {
      name: /Invalid numeric values/u,
    });
    const invalidCells = within(invalidRow).getAllByRole("cell");
    expect(invalidCells).toHaveLength(5);
    expect(invalidCells.map((cell) => cell.textContent)).toEqual(
      Array(5).fill("Unavailable"),
    );
    expect(screen.getByText("0.06")).toBeInTheDocument();
    expect(screen.getByText("0.45")).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Forest plot with 1 estimate/u }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/NaN|Infinity/u)).not.toBeInTheDocument();
  });

  it.each([
    ["zero", 0],
    ["one", 1],
    ["negative", -0.1],
    ["not finite", Number.NaN],
    ["infinite", Number.POSITIVE_INFINITY],
    ["null", null],
    ["missing", undefined],
  ])("renders an unavailable label for a %s interval level", (_name, level) => {
    const ci: Record<string, unknown> = {
      lower: -0.2,
      upper: 0.6,
    };
    if (level !== undefined) {
      ci.level = level;
    }

    const estimate = {
      ci,
      estimate: 0.1,
      id: `invalid-${_name}`,
      label: "Invalid reported level",
    } as unknown as ComponentProps<typeof ForestPlot>["estimates"][number];

    renderWithProviders(<ForestPlot estimates={[estimate]} />);

    const row = within(screen.getByRole("table")).getByRole("row", {
      name: /Invalid reported level/u,
    });
    expect(within(row).getAllByRole("cell")[3]).toHaveTextContent(
      "Unavailable",
    );
  });

  it("omits reference claims when a chart receives no producer value", () => {
    renderWithProviders(
      <div>
        <ForestPlot
          estimates={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "forest-estimate",
              label: "Forest estimate",
            },
          ]}
        />
        <SpecificationCurveChart
          specifications={[
            {
              ci: { level: 0.95, lower: -0.2, upper: 0.6 },
              estimate: 0.1,
              id: "specification-estimate",
            },
          ]}
        />
        <SensitivityPlot
          points={[{ gamma: 1, lowerBound: -0.2, upperBound: 0.6 }]}
        />
      </div>,
    );

    expect(
      screen.queryByTestId("forest-reference-line"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("specification-reference-line"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sensitivity-reference-line"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/above reference/u)).not.toBeInTheDocument();
  });
});
