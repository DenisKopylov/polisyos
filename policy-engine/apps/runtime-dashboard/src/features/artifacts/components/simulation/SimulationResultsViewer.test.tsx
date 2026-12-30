import type { PropsWithChildren } from "react";

import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, vi } from "vitest";

import { queryKeys } from "@/api/queryKeys";
import { renderWithProviders } from "@/test/render";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

import SimulationResultsViewer from "./SimulationResultsViewer";

const { lineChartData, xAxisProps } = vi.hoisted(() => ({
  lineChartData: vi.fn(),
  xAxisProps: vi.fn(),
}));

vi.mock("recharts", () => {
  function ChartStub({ children }: PropsWithChildren) {
    return <div>{children}</div>;
  }

  function LineChartStub({
    children,
    ...props
  }: PropsWithChildren<Record<string, unknown>>) {
    lineChartData(props.data);
    return <div>{children}</div>;
  }

  function XAxisStub(props: Record<string, unknown>) {
    xAxisProps(props);
    return <div />;
  }

  return {
    Area: ChartStub,
    CartesianGrid: ChartStub,
    Legend: ChartStub,
    Line: ChartStub,
    LineChart: LineChartStub,
    ResponsiveContainer: ChartStub,
    Tooltip: ChartStub,
    XAxis: XAxisStub,
    YAxis: ChartStub,
  };
});

describe("SimulationResultsViewer", () => {
  beforeEach(() => {
    lineChartData.mockReset();
    xAxisProps.mockReset();
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  it("shows an explicit heuristic interval, source and method without calling it a 95% confidence interval", () => {
    renderWithProviders(
      <SimulationResultsViewer
        artifactKind="ir.uncertainty_envelope"
        preview={{
          point_estimate: 0.4,
          confidence_interval: [0.2, 0.5],
          interval_semantics: "heuristic_range",
          source: "range study",
          propagation_method: "monte_carlo",
        }}
      />,
    );

    expect(screen.getByText(/Heuristic range.*0\.2.*0\.5/)).toBeVisible();
    expect(screen.getByText("range study")).toBeVisible();
    expect(screen.getByText("monte_carlo", { selector: "p" })).toBeVisible();
    expect(
      screen.queryByRole("img", { name: /95% confidence interval/i }),
    ).toBeNull();
  });

  function renderUkrainianScalarInterval(level: number | null) {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
    renderWithProviders(
      <SimulationResultsViewer
        artifactKind="ir.uncertainty_envelope"
        preview={{
          point_estimate: 0.002,
          confidence_interval: [0.001, 0.004],
          confidence_level: level,
          interval_semantics: "confidence_interval",
        }}
      />,
    );
  }

  it("shows the actual Ukrainian scalar interval in text and the chart", () => {
    renderUkrainianScalarInterval(0.8);

    expect(screen.getByText("0,002000")).toBeVisible();
    expect(
      screen.getByText(/Довірчий інтервал \[0,001, 0,004\]/u),
    ).toHaveTextContent(/80\s*%/u);
    const chart = screen.getByRole("img");
    expect(chart).toHaveAccessibleName(
      /Результати симуляції\. Точкова оцінка 0,002\. Довірчий інтервал рівня 80%.*0,001.*0,004/u,
    );
    expect(within(chart).getByText("0,001")).toBeVisible();
    expect(within(chart).getByText("0,004")).toBeVisible();
    const patternRect = within(chart).getByText("", {
      selector: 'rect[fill^="url(#"]',
    });
    expect(patternRect).toHaveAttribute(
      "fill",
      expect.stringMatching(/-unknown\)$/u),
    );
    expect(within(chart).queryByText("0,00")).not.toBeInTheDocument();
    expect(screen.queryByText(/95\s*%/u)).not.toBeInTheDocument();
  });

  it("keeps the Ukrainian scalar bounds when the confidence level is unknown", () => {
    renderUkrainianScalarInterval(null);

    expect(screen.getByText("0,002000")).toBeVisible();
    expect(
      screen.getByText(/Довірчий інтервал \[0,001, 0,004\]/u),
    ).toHaveTextContent("Рівень невідомий");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByText(/95\s*%/u)).not.toBeInTheDocument();
  });

  it.each([0, null])(
    "shows a measured zero and an unavailable scalar as distinct Ukrainian values (%s)",
    (pointEstimate) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
      renderWithProviders(
        <SimulationResultsViewer
          artifactKind="ir.uncertainty_envelope"
          preview={{ point_estimate: pointEstimate }}
        />,
      );

      expect(
        screen.getByText(pointEstimate === null ? "Недоступно" : "0,000000", {
          exact: true,
        }),
      ).toBeVisible();
    },
  );

  it.each([
    {
      locale: "en",
      sourceAxisLabel: "Source time",
      stepAxisLabel: "Step",
    },
    {
      locale: "uk",
      sourceAxisLabel: "Часові координати джерела",
      stepAxisLabel: "Крок",
    },
  ] as const)(
    "passes localized axis metadata and source-time gaps through both chart consumers in $locale",
    async ({ locale, sourceAxisLabel, stepAxisLabel }) => {
      const user = userEvent.setup();
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const comparisonPoints = [
        { step: 2019.5, observed: 10, fitted: 11 },
        { step: 2020.5, observed: null, fitted: null },
        { step: 2021.5, observed: 12, fitted: 13 },
      ];
      const invalidAxisPoints = [
        { step: 2019.5, observed: 20, fitted: 21 },
        {
          step: null,
          value: null,
          baseline: null,
          policy: null,
          observed: null,
          fitted: null,
          lower1: null,
          upper1: null,
          lower2: null,
          upper2: null,
        },
        { step: 2021.5, observed: 22, fitted: 23 },
      ];
      const calibrationInvalidAxisPoints = [
        { step: 2019.5, observed: 20, fitted: 21 },
        { step: null, observed: null, fitted: null },
        { step: 2021.5, observed: 22, fitted: 23 },
      ];
      const historyPoints = [
        { step: 0, value: 3 },
        { step: 1, value: null },
        { step: 2, value: 1 },
      ];

      const rendered = renderWithProviders(
        <SimulationResultsViewer
          artifactKind="foundry.calibration_report"
          preview={{
            loss_history: [3, null, 1],
            series_comparison: {
              gdp: {
                model: [11, null, 13],
                real: [10, null, 12],
                time: [2019.5, 2020.5, 2021.5],
              },
              gdp_invalid_axis: {
                model: [21, 22, 23],
                real: [20, 21, 22],
                time: [2019.5, "invalid", 2021.5],
              },
            },
            total_loss: 1,
          }}
        />,
      );

      await waitFor(() =>
        expect(
          rendered.queryClient.getQueryState(queryKeys.authMe())?.fetchStatus,
        ).toBe("idle"),
      );

      const chartCallsAtAuthReady = lineChartData.mock.calls.length;
      const settledChartCalls = lineChartData.mock.calls.slice(-3);
      expect(settledChartCalls).toHaveLength(3);
      expect(settledChartCalls[0]?.[0]).toEqual(historyPoints);
      expect(settledChartCalls[1]?.[0]).toEqual(historyPoints);
      expect(settledChartCalls[2]?.[0]).toEqual(comparisonPoints);
      expect(
        screen.getAllByRole("img", { name: stepAxisLabel }).length,
      ).toBeGreaterThan(0);
      expect(
        screen.getAllByRole("img", { name: sourceAxisLabel }).length,
      ).toBeGreaterThan(0);

      type CapturedXAxis = {
        "aria-label"?: string;
        label?: { value?: string };
        tickFormatter?: (value: number) => string;
      };
      const axes = xAxisProps.mock.calls.map(
        (call) => call[0] as CapturedXAxis,
      );
      const sourceAxis = axes.find(
        (axis) => axis["aria-label"] === sourceAxisLabel,
      );
      const ordinalAxis = axes.find(
        (axis) => axis["aria-label"] === stepAxisLabel,
      );
      expect(sourceAxis?.label?.value).toBe(sourceAxisLabel);
      expect(sourceAxis?.tickFormatter?.(2019.5)).toBe(
        new Intl.NumberFormat(locale === "en" ? "en-US" : "uk-UA", {
          maximumSignificantDigits: 15,
        }).format(2019.5),
      );
      expect(ordinalAxis?.label?.value).toBe(stepAxisLabel);
      expect(ordinalAxis?.tickFormatter?.(1)).toBe("1");

      const [metricsSeriesSelect, calibrationSeriesSelect] =
        screen.getAllByRole("combobox");
      if (!metricsSeriesSelect) {
        throw new Error("Metrics chart should expose its series selector");
      }
      if (!calibrationSeriesSelect) {
        throw new Error("Calibration chart should expose its series selector");
      }
      await user.selectOptions(metricsSeriesSelect, "gdp_invalid_axis");

      expect(lineChartData.mock.calls).toHaveLength(chartCallsAtAuthReady + 1);
      expect(lineChartData.mock.calls.at(-1)?.[0]).toEqual(invalidAxisPoints);
      await user.selectOptions(calibrationSeriesSelect, "gdp_invalid_axis");

      expect(lineChartData.mock.calls).toHaveLength(chartCallsAtAuthReady + 3);
      expect(lineChartData.mock.calls.slice(-2).map((call) => call[0])).toEqual(
        [historyPoints, calibrationInvalidAxisPoints],
      );
    },
  );
});
