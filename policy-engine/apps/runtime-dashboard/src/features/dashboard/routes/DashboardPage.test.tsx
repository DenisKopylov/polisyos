import type { PropsWithChildren, ReactNode } from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import en from "@/shared/i18n/locales/en.json";
import uk from "@/shared/i18n/locales/uk.json";

const { axisProps, barChartProps, tooltipProps } = vi.hoisted(() => ({
  axisProps: vi.fn(),
  barChartProps: vi.fn(),
  tooltipProps: vi.fn(),
}));

const {
  useLexGraphStatsMock,
  useSuspenseCapabilitiesMock,
  useSuspenseDataIndexStatsMock,
  useSuspenseDataPromotionCandidatesMock,
  useSuspenseHealthMock,
  useSuspenseRunsSampleMock,
} = vi.hoisted(() => ({
  useLexGraphStatsMock: vi.fn(),
  useSuspenseCapabilitiesMock: vi.fn(),
  useSuspenseDataIndexStatsMock: vi.fn(),
  useSuspenseDataPromotionCandidatesMock: vi.fn(),
  useSuspenseHealthMock: vi.fn(),
  useSuspenseRunsSampleMock: vi.fn(),
}));

vi.mock("recharts", () => {
  function Stub({
    children,
    ...props
  }: PropsWithChildren<Record<string, unknown>>) {
    return <div data-props={JSON.stringify(props)}>{children}</div>;
  }

  return {
    Bar: Stub,
    BarChart: (props: Record<string, unknown>) => {
      barChartProps(props);
      return <Stub {...props} />;
    },
    CartesianGrid: Stub,
    Line: Stub,
    LineChart: Stub,
    ResponsiveContainer: Stub,
    Tooltip: (props: Record<string, unknown>) => {
      tooltipProps(props);
      return <Stub {...props} />;
    },
    XAxis: (props: Record<string, unknown>) => {
      axisProps(props);
      return <Stub {...props} />;
    },
    YAxis: Stub,
  };
});

vi.mock("@/app/routes/PrefetchLink", () => ({
  PrefetchLink: ({
    children,
    to,
    ...props
  }: PropsWithChildren<{ to: string }>) => (
    <a href={to} {...props}>
      {children}
    </a>
  ),
}));

vi.mock("@/shared/components/FeatureAsyncBoundary", () => ({
  FeatureAsyncBoundary: ({ children }: { children: ReactNode }) => children,
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useSuspenseCapabilities: (...args: unknown[]) =>
    useSuspenseCapabilitiesMock(...args),
}));

vi.mock("@/api/hooks/useDataIndexStats", () => ({
  useSuspenseDataIndexStats: (...args: unknown[]) =>
    useSuspenseDataIndexStatsMock(...args),
}));

vi.mock("@/api/hooks/useDataPromotionCandidates", () => ({
  useSuspenseDataPromotionCandidates: (...args: unknown[]) =>
    useSuspenseDataPromotionCandidatesMock(...args),
}));

vi.mock("@/api/hooks/useHealth", () => ({
  useSuspenseHealth: (...args: unknown[]) => useSuspenseHealthMock(...args),
}));

vi.mock("@/api/hooks/useLexGraphStats", () => ({
  useLexGraphStats: (...args: unknown[]) => useLexGraphStatsMock(...args),
}));

vi.mock("@/features/runs", async () => {
  const actual = await vi.importActual("@/features/runs");
  return {
    ...actual,
    useSuspenseRunsSample: (...args: unknown[]) =>
      useSuspenseRunsSampleMock(...args),
  };
});

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => {
      const labels = actual.useOptionalI18n();
      return localStorage.getItem(LOCALE_STORAGE_KEY)
        ? labels
        : {
            ...labels,
            t: (key: string, payload?: Record<string, unknown>) =>
              payload ? `${key}:${JSON.stringify(payload)}` : key,
          };
    },
  };
});

import DashboardPage from "@/features/dashboard/routes/DashboardPage";

function renderDashboard() {
  return render(
    <MemoryRouter>
      <DashboardPage />
    </MemoryRouter>,
  );
}

describe("DashboardPage", () => {
  afterEach(() => {
    axisProps.mockClear();
    barChartProps.mockClear();
    tooltipProps.mockClear();
    localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  beforeEach(() => {
    useSuspenseCapabilitiesMock.mockReset();
    useSuspenseCapabilitiesMock.mockReturnValue({
      data: {
        features: [{ enabled: true, key: "lex_pipeline", label: "Lex ready" }],
      },
    });
    useSuspenseDataIndexStatsMock.mockReset();
    useSuspenseDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          docs_added_last_run: 12,
          index_docs_total: 120,
          last_updated: "2026-03-10T08:00:00Z",
          source_coverage: {
            world_bank: 12,
            imf: 5,
          },
        },
      },
    });
    useSuspenseDataPromotionCandidatesMock.mockReset();
    useSuspenseDataPromotionCandidatesMock.mockReturnValue({
      data: {
        candidates: [
          {
            confidence: 0.91,
            connector_id: "world-bank",
            dataset_id: "inflation",
            metric_id: "CPI",
            promotion_id: "promotion-1",
            source_lane: "fastlane",
            status: "pending",
          },
        ],
      },
    });
    useSuspenseHealthMock.mockReset();
    useSuspenseHealthMock.mockReturnValue({
      data: { status: "ok" },
    });
    useLexGraphStatsMock.mockReset();
    useLexGraphStatsMock.mockReturnValue({
      data: {
        db_exists: true,
        total_entities: 0,
        total_facts: 0,
        total_provisions: 0,
      },
    });
    useSuspenseRunsSampleMock.mockReset();
    useSuspenseRunsSampleMock.mockReturnValue({
      data: {
        page: {
          count: 3,
          total: 3,
          next_cursor: null,
        },
        runs: [
          {
            duration_ms: 1_000,
            root_artifact_count: 2,
            run_id: "run-001",
            status: "running",
          },
          {
            duration_ms: 2_500,
            root_artifact_count: 1,
            run_id: "run-002",
            status: "completed",
          },
          {
            duration_ms: 1_700,
            root_artifact_count: 0,
            run_id: "run-003",
            status: "blocked_preflight",
          },
        ],
      },
    });
  });

  it("renders dashboard metrics, queues, charts, and promotion shortcuts", () => {
    renderDashboard();

    expect(screen.getByTestId("dashboard-page")).toBeInTheDocument();
    expect(screen.getByText("pages.dashboard.heroTitle")).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.graphDatabaseReadable"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.graphReadinessUnknown"),
    ).toBeInTheDocument();
    expect(screen.queryByText("pages.dashboard.graphReady")).toBeNull();
    expect(
      screen.getByText("pages.dashboard.narrativeHeading"),
    ).toBeInTheDocument();
    expect(screen.getByText("run-001")).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.indexFreshness"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
      'pages.dashboard.sampleScopeComplete:{"count":3}',
    );
    expect(screen.getByText("world bank")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /CPI/ })).toHaveAttribute(
      "href",
      "/evidence?focus=promotion&promotionId=promotion-1",
    );
  });

  it.each([
    {
      name: "a cold index",
      lastUpdated: null,
      visibleCount: en.common.unknown,
    },
    {
      name: "an observed update",
      lastUpdated: "2026-03-10T10:00:00.123456+02:00",
      visibleCount: "0",
    },
  ])(
    "qualifies the last-run document count in $name",
    ({ lastUpdated, visibleCount }) => {
      localStorage.setItem(LOCALE_STORAGE_KEY, "en");
      useSuspenseDataIndexStatsMock.mockReturnValue({
        data: {
          stats: {
            docs_added_last_run: 0,
            index_docs_total: 0,
            last_updated: lastUpdated,
            source_coverage: {},
          },
        },
      });

      renderDashboard();

      const freshness = screen
        .getAllByRole("article")
        .find((article) =>
          within(article).queryByText(en.pages.dashboard.indexFreshness),
        );
      if (!freshness) throw new Error("Index freshness card is missing");
      expect(within(freshness).getByText(visibleCount)).toBeVisible();
      expect(screen.getByText(`${visibleCount} / 1`)).toBeVisible();
      expect(
        screen.getByText(
          en.pages.dashboard.narrativeEvidenceBody
            .replace("{docs}", visibleCount)
            .replace("{promotions}", "1"),
        ),
      ).toBeVisible();
    },
  );

  it("preserves an unseen run label and reports unknown sample total", () => {
    useSuspenseRunsSampleMock.mockReturnValue({
      data: {
        runs: [
          {
            duration_ms: 1_000,
            root_artifact_count: 2,
            run_id: "run-opaque",
            status: "awaiting_external_attestation",
          },
        ],
      },
    });

    renderDashboard();

    const ownerLabel = screen.getByText("awaiting_external_attestation");
    expect(ownerLabel).toHaveClass("bg-white/65", "text-muted");
    expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
      'pages.dashboard.sampleScopeUnknown:{"count":1}',
    );
  });

  it("keeps queue and duration totals inside the actual partial sample", () => {
    const runs = Array.from({ length: 7 }, (_, index) => ({
      duration_ms: index === 6 ? null : 1_000,
      root_artifact_count: 1,
      run_id: `sample-${index + 1}`,
      status: "completed",
    }));
    useSuspenseRunsSampleMock.mockReturnValue({
      data: {
        page: {
          count: 7,
          total: 12,
          next_cursor: "more",
        },
        runs,
      },
    });

    renderDashboard();

    expect(screen.getByTestId("dashboard-run-sample-count")).toHaveTextContent(
      "7",
    );
    expect(
      screen.getByTestId("dashboard-artifact-bearing-run-count"),
    ).toHaveTextContent("7");
    expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
      'pages.dashboard.sampleScopePartial:{"count":7,"total":12}',
    );
    expect(
      screen.getByText('pages.dashboard.avgDurationSampleHint:{"count":6}'),
    ).toBeInTheDocument();
    expect(screen.queryByText("pages.dashboard.queueEmptyTitle")).toBeNull();
  });

  it("keeps empty artifact copy scoped to the sample when pagination is incomplete or inconsistent", () => {
    const run = {
      duration_ms: null,
      root_artifact_count: 0,
      run_id: "sample-empty",
      status: "completed",
    };

    for (const page of [
      undefined,
      { count: 1, next_cursor: null, total: null },
      { count: 2, next_cursor: null, total: 2 },
    ]) {
      useSuspenseRunsSampleMock.mockReturnValue({
        data: {
          ...(page ? { page } : {}),
          runs: [run],
        },
      });

      const view = renderDashboard();

      expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
        "pages.dashboard.sampleScopeUnknown",
      );
      expect(
        screen.getByTestId("dashboard-artifact-bearing-run-count"),
      ).toHaveTextContent("0");
      expect(
        screen.getByText("pages.dashboard.queueEmptyTitle"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("pages.dashboard.queueEmptyBody"),
      ).toBeInTheDocument();

      view.unmount();
    }
  });

  it.each([
    [
      "en",
      "Showing all 1,001 returned runs. Run statistics below cover this set.",
      "Average of reported durations from 1,001 runs in the sample.",
      "1,001 runs with artifacts are in this sample.",
    ],
    [
      "uk",
      "У повній вибірці є 1 001 запуск. Статистика запусків нижче охоплює цей набір.",
      "Середню тривалість обчислено за даними для 1 001 запуску у вибірці.",
      "У цій вибірці є 1 001 запуск з артефактами.",
    ],
  ] as const)(
    "formats complete 1,001-run quantities with %s ICU rules",
    (locale, expectedScope, expectedDuration, expectedArtifacts) => {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const runs = Array.from({ length: 1_001 }, (_, index) => ({
        duration_ms: 1_000,
        root_artifact_count: 1,
        run_id: `large-sample-${index + 1}`,
        status: "completed",
      }));
      useSuspenseRunsSampleMock.mockReturnValue({
        data: {
          page: {
            count: runs.length,
            next_cursor: null,
            total: runs.length,
          },
          runs,
        },
      });

      renderDashboard();

      expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
        expectedScope,
      );
      expect(screen.getByText(expectedDuration)).toBeInTheDocument();
      expect(screen.getByText(expectedArtifacts)).toBeInTheDocument();
    },
  );

  it.each([
    [
      "en",
      "Showing 1 run from a total of 1,001. Run statistics below cover this sample only.",
      "Average of reported durations from 0 runs in the sample.",
      "No artifact-bearing runs in this sample",
    ],
    [
      "uk",
      "Показано 1 запуск із загальної кількості 1 001. Статистика запусків нижче охоплює лише цю вибірку.",
      "Середню тривалість обчислено за даними для 0 запусків у вибірці.",
      "У цій вибірці немає запусків з артефактами",
    ],
  ] as const)(
    "formats partial sample counts and zero artifact results with %s ICU rules",
    (locale, expectedScope, expectedDuration, expectedEmptyTitle) => {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      useSuspenseRunsSampleMock.mockReturnValue({
        data: {
          page: {
            count: 1,
            next_cursor: "more",
            total: 1_001,
          },
          runs: [
            {
              duration_ms: null,
              root_artifact_count: 0,
              run_id: "partial-empty",
              status: "completed",
            },
          ],
        },
      });

      renderDashboard();

      expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
        expectedScope,
      );
      expect(screen.getByText(expectedDuration)).toBeInTheDocument();
      expect(screen.getByText(expectedEmptyTitle)).toBeInTheDocument();
    },
  );

  it.each([
    ["en", en],
    ["uk", uk],
  ] as const)(
    "labels chart ticks and tooltips using %s after grouping",
    (locale, catalog) => {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      useSuspenseRunsSampleMock.mockReturnValue({
        data: {
          runs: [
            { run_id: "a", status: "completed" },
            { run_id: "b", status: "completed" },
            { run_id: "c", status: "done" },
            { run_id: "d", status: "future_state" },
            { run_id: "e", status: null },
            { run_id: "f" },
          ],
        },
      });
      renderDashboard();
      const axis = axisProps.mock.calls.find(
        ([props]) => props.dataKey === "status",
      )?.[0];
      const tooltip = tooltipProps.mock.calls.find(
        ([props]) => props.labelFormatter === axis?.tickFormatter,
      )?.[0];
      for (const [status, expected] of [
        ["completed", catalog.labels.runStatuses.completed],
        ["done", catalog.labels.runStatuses.done],
        ["future_state", catalog.common.unknown],
        ["", catalog.common.unavailable],
      ]) {
        expect(axis?.tickFormatter(status)).toBe(expected);
        expect(tooltip?.labelFormatter(status)).toBe(expected);
      }
      expect(
        tooltip?.formatter(1, "count", { payload: { status: "future_state" } }),
      ).toEqual([
        "1",
        `${catalog.pages.dashboard.runsTooltipLabel} (future_state)`,
      ]);
      expect(barChartProps).toHaveBeenCalledWith(
        expect.objectContaining({
          data: [
            { status: "", count: 2 },
            { status: "completed", count: 2 },
            { status: "done", count: 1 },
            { status: "future_state", count: 1 },
          ],
        }),
      );
    },
  );

  it("renders an open health label neutrally without minting authority clothing", () => {
    useSuspenseHealthMock.mockReturnValue({
      data: { status: "degraded_future" },
    });

    renderDashboard();

    expect(
      screen.getByText(
        'pages.dashboard.healthStatus:{"status":"degraded_future"}',
      ),
    ).toHaveClass("bg-white/65", "text-muted");
  });

  it("renders empty states when queue, charts, coverage, and promotions are unavailable", () => {
    useSuspenseDataIndexStatsMock.mockReturnValue({
      data: {
        stats: {
          docs_added_last_run: 0,
          index_docs_total: 0,
          source_coverage: {},
        },
      },
    });
    useSuspenseDataPromotionCandidatesMock.mockReturnValue({
      data: { candidates: [] },
    });
    useSuspenseRunsSampleMock.mockReturnValue({
      data: {
        page: {
          count: 0,
          total: 0,
          next_cursor: null,
        },
        runs: [],
      },
    });
    useLexGraphStatsMock.mockReturnValue({
      data: {
        db_exists: false,
      },
    });

    renderDashboard();

    expect(screen.getByTestId("dashboard-sample-scope")).toHaveTextContent(
      'pages.dashboard.sampleScopeComplete:{"count":0}',
    );
    expect(
      screen.getByText("pages.dashboard.queueEmptyTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.queueEmptyBody"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("dashboard-artifact-bearing-run-count"),
    ).toHaveTextContent("0");
    expect(
      screen.getByText("pages.dashboard.statusChartEmptyTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.trendEmptyTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.coverageEmptyTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.promotionsEmptyTitle"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.graphDatabaseNotConfirmed"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.dashboard.graphReadinessUnknown"),
    ).toBeInTheDocument();
  });
});
