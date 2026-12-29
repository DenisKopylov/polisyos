import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { NetworkStatusProvider } from "@/shared/network";

const { useEpochStalenessMock, useRunsMock } = vi.hoisted(() => ({
  useEpochStalenessMock: vi.fn(),
  useRunsMock: vi.fn(),
}));

vi.mock("@/api/hooks/useRuns", () => ({
  useRuns: (...args: unknown[]) => useRunsMock(...args),
}));

vi.mock("@/features/runs/api/useEpochStaleness", () => ({
  useEpochStaleness: (...args: unknown[]) => useEpochStalenessMock(...args),
}));

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetryReadyMark: vi.fn(),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useOptionalI18n: () => ({
    locale: "en",
    t: (path: string) => path,
  }),
  useI18n: () => ({
    label: (
      _mapName: string,
      value: string | null | undefined,
      fallback?: string,
    ) => fallback ?? value ?? "",
    locale: "en",
    t: (path: string, payload?: Record<string, unknown>) =>
      payload ? `${path}:${JSON.stringify(payload)}` : path,
  }),
}));

import RunsListPage from "@/features/runs/routes/RunsListPage";

function LocationProbe() {
  const location = useLocation();

  return (
    <div data-testid="location">
      {location.pathname}
      {location.search}
    </div>
  );
}

function createRunsListPageTree(initialEntry = "/runs") {
  return (
    <MemoryRouter initialEntries={[initialEntry]}>
      <NetworkStatusProvider>
        <Routes>
          <Route
            path="/runs"
            element={
              <>
                <RunsListPage />
                <LocationProbe />
              </>
            }
          />
          <Route
            path="/runs/:runId/overview"
            element={
              <>
                <div>Opened run</div>
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </NetworkStatusProvider>
    </MemoryRouter>
  );
}

function renderRunsListPage(initialEntry = "/runs") {
  return render(createRunsListPageTree(initialEntry));
}

function readExport(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("Failed to read the download"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

describe("RunsListPage", () => {
  beforeEach(() => {
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      configurable: true,
      value: vi.fn(),
      writable: true,
    });
    useRunsMock.mockReset();
    useEpochStalenessMock.mockReset();
    useEpochStalenessMock.mockImplementation(
      ({ runId }: { runId: string }) => ({
        data: {
          projection: {
            current_epoch_ref: `sha256:${"a".repeat(64)}`,
            decision_validity_status: "active",
            owner_as_of: "2026-03-09T12:00:00Z",
            owner_time_reason: null,
            projection_semantic_hash: `sha256:${"b".repeat(64)}`,
            revalidation_required: false,
            run_id: runId,
            scoped_epoch_refs: [`sha256:${"a".repeat(64)}`],
            status: "current",
            temporal_scope: {
              tx_at: "2026-03-09T12:05:00Z",
              valid_at: "2026-03-09T12:00:00Z",
            },
          },
          rawBytes: new Uint8Array(),
        },
        error: null,
        isError: false,
        isLoading: false,
      }),
    );
    useRunsMock.mockImplementation((filters?: { q?: string }) => ({
      data: {
        page: {
          count: filters?.q === "missing" ? 0 : filters?.q === "policy" ? 1 : 2,
          cursor: null,
          limit: 50,
          next_cursor: filters?.q === "missing" ? null : "cursor-next",
          total: filters?.q === "missing" ? 0 : filters?.q === "policy" ? 1 : 2,
        },
        runs:
          filters?.q === "missing"
            ? []
            : filters?.q === "policy"
              ? [
                  {
                    cell_id: null,
                    duration_ms: 1400,
                    finished_at: null,
                    has_trace: true,
                    has_workflow_report: true,
                    root_artifact_count: 2,
                    run_id: "run-002",
                    run_terminality: "not_established",
                    source_kind: "policy",
                    started_at: new Date("2026-03-09T11:00:00Z").toISOString(),
                    status: "completed",
                    tenant_id: null,
                    warnings: [],
                  },
                ]
              : [
                  {
                    cell_id: null,
                    duration_ms: 1200,
                    finished_at: null,
                    has_trace: false,
                    has_workflow_report: false,
                    root_artifact_count: 0,
                    run_id: "run-001",
                    run_terminality: "not_established",
                    source_kind: "etl",
                    started_at: new Date("2026-03-09T10:00:00Z").toISOString(),
                    status: "running",
                    tenant_id: null,
                    warnings: [],
                  },
                  {
                    cell_id: null,
                    duration_ms: 1400,
                    finished_at: null,
                    has_trace: true,
                    has_workflow_report: true,
                    root_artifact_count: 2,
                    run_id: "run-002",
                    run_terminality: "not_established",
                    source_kind: "policy",
                    started_at: new Date("2026-03-09T11:00:00Z").toISOString(),
                    status: "completed",
                    tenant_id: null,
                    warnings: [],
                  },
                ],
      },
      error: null,
      isError: false,
      isLoading: false,
    }));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
  });

  it("only handles keyboard navigation when focus is inside the explorer", async () => {
    const user = userEvent.setup();
    renderRunsListPage();

    const firstRow = await screen.findByRole("row", { name: /run-001/i });
    const secondRow = screen.getByRole("row", { name: /run-002/i });

    expect(firstRow).toHaveAttribute("tabindex", "0");
    expect(secondRow).toHaveAttribute("tabindex", "-1");

    await user.keyboard("j");

    expect(firstRow).toHaveAttribute("tabindex", "0");
    expect(secondRow).toHaveAttribute("tabindex", "-1");
  });

  it("hands Skip focus to the active row when runs finish loading", async () => {
    const user = userEvent.setup();
    const loadedRunsQuery = useRunsMock.getMockImplementation()?.({});
    expect(loadedRunsQuery).toBeDefined();

    let runsResolved = false;
    useRunsMock.mockImplementation(() =>
      runsResolved
        ? loadedRunsQuery
        : {
            data: undefined,
            error: null,
            isError: false,
            isLoading: true,
          },
    );

    const view = renderRunsListPage();
    const skipExplorerButton = screen.getByRole("button", {
      name: "pages.runs.skipToExplorer",
    });

    await user.tab();
    expect(skipExplorerButton).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(skipExplorerButton).toHaveFocus();

    runsResolved = true;
    view.rerender(createRunsListPageTree());

    const activeRow = await screen.findByRole("row", { name: /run-001/i });
    await waitFor(() => expect(activeRow).toHaveFocus());
    expect(activeRow).toHaveAttribute("tabindex", "0");
  });

  it("does not steal focus when the user leaves Skip before runs finish loading", async () => {
    const user = userEvent.setup();
    const loadedRunsQuery = useRunsMock.getMockImplementation()?.({});
    expect(loadedRunsQuery).toBeDefined();

    let runsResolved = false;
    useRunsMock.mockImplementation(() =>
      runsResolved
        ? loadedRunsQuery
        : {
            data: undefined,
            error: null,
            isError: false,
            isLoading: true,
          },
    );

    const view = renderRunsListPage();
    const skipExplorerButton = screen.getByRole("button", {
      name: "pages.runs.skipToExplorer",
    });

    await user.tab();
    await user.keyboard("{Enter}");
    expect(skipExplorerButton).toHaveFocus();

    const searchInput = screen.getByPlaceholderText(
      "pages.runs.searchPlaceholder",
    );
    await user.click(searchInput);

    runsResolved = true;
    view.rerender(createRunsListPageTree());

    await screen.findByRole("row", { name: /run-001/i });
    expect(searchInput).toHaveFocus();
  });

  it("does not defer Skip from a settled empty list into a later refresh", async () => {
    const user = userEvent.setup();
    const loadedRunsQuery = useRunsMock.getMockImplementation()?.({});
    expect(loadedRunsQuery).toBeDefined();

    let runsRefreshed = false;
    useRunsMock.mockImplementation(() =>
      runsRefreshed
        ? loadedRunsQuery
        : {
            data: {
              page: {
                count: 0,
                cursor: null,
                limit: 50,
                next_cursor: null,
                total: 0,
              },
              runs: [],
            },
            error: null,
            isError: false,
            isFetching: false,
            isLoading: false,
          },
    );

    const view = renderRunsListPage();
    const skipExplorerButton = screen.getByRole("button", {
      name: "pages.runs.skipToExplorer",
    });

    await user.tab();
    await user.keyboard("{Enter}");
    expect(skipExplorerButton).toHaveFocus();

    runsRefreshed = true;
    view.rerender(createRunsListPageTree());

    await screen.findByRole("row", { name: /run-001/i });
    expect(skipExplorerButton).toHaveFocus();
  });

  it("keeps run labels opaque and leaves lifecycle counts unavailable", async () => {
    useRunsMock.mockReturnValue({
      data: {
        page: {
          count: 2,
          cursor: null,
          limit: 50,
          next_cursor: null,
          total: 2,
        },
        runs: [
          {
            duration_ms: 1_200,
            root_artifact_count: 0,
            run_id: "run-opaque",
            run_terminality: "not_established",
            source_kind: "core_run",
            started_at: "2026-03-09T10:00:00Z",
            status: "awaiting_external_attestation",
          },
          {
            duration_ms: 1_400,
            root_artifact_count: 0,
            run_id: "run-known-shaped",
            run_terminality: "not_established",
            source_kind: "core_run",
            started_at: "2026-03-09T10:00:01Z",
            status: "completed",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderRunsListPage();

    expect(
      await screen.findAllByText("awaiting_external_attestation"),
    ).not.toHaveLength(0);
    for (const status of screen.getAllByText("completed")) {
      expect(status).toHaveClass("bg-white/65", "text-muted");
    }
    expect(screen.getAllByText("common.unavailable")).toHaveLength(2);
  });

  it("renders all three run_terminality states without substitution", async () => {
    useRunsMock.mockReturnValue({
      data: {
        page: {
          count: 3,
          cursor: null,
          limit: 50,
          next_cursor: null,
          total: 3,
        },
        runs: [
          {
            duration_ms: 1,
            root_artifact_count: 0,
            run_id: "run-alpha",
            run_terminality: "terminal",
            source_kind: "core_run",
            started_at: "2026-08-21T10:00:00Z",
            status: "still-running-looking",
          },
          {
            duration_ms: 2,
            root_artifact_count: 0,
            run_id: "run-beta",
            run_terminality: "non_terminal",
            source_kind: "core_run",
            started_at: "2026-08-21T10:00:01Z",
            status: "completed-looking",
          },
          {
            duration_ms: 3,
            root_artifact_count: 0,
            run_id: "run-gamma",
            run_terminality: "not_established",
            source_kind: "core_run",
            started_at: "2026-08-21T10:00:02Z",
            status: "terminal-shaped-but-unowned",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderRunsListPage();

    for (const [runId, runTerminality] of [
      ["run-alpha", "terminal"],
      ["run-beta", "non_terminal"],
      ["run-gamma", "not_established"],
    ] as const) {
      const row = await screen.findByRole("row", { name: new RegExp(runId) });
      expect(
        within(row).getByText(runTerminality, { exact: true }),
      ).toBeVisible();
    }
  });

  it("supports j/k navigation and Enter to open the active run when a row is focused", async () => {
    const user = userEvent.setup();
    renderRunsListPage();

    const firstRow = await screen.findByRole("row", { name: /run-001/i });
    await user.click(firstRow);

    await user.keyboard("j");

    await waitFor(() => {
      expect(screen.getByRole("row", { name: /run-002/i })).toHaveAttribute(
        "tabindex",
        "0",
      );
    });
    expect(
      screen.getByText(
        'pages.runs.activeRunAnnouncement:{"count":2,"position":2,"runId":"run-002","status":"completed"}',
      ),
    ).toBeInTheDocument();

    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByText("Opened run")).toBeInTheDocument();
    });
  });

  it("opens the focused run when the pointer has selected another row", async () => {
    const user = userEvent.setup();
    renderRunsListPage();

    const focusedRow = await screen.findByRole("row", { name: /run-001/i });
    const hoveredRow = screen.getByRole("row", { name: /run-002/i });
    await user.click(focusedRow);
    await user.hover(hoveredRow);

    expect(hoveredRow).toHaveAttribute("tabindex", "0");
    expect(focusedRow).toHaveFocus();
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByText("Opened run")).toBeInTheDocument();
    });
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/runs/run-001/overview",
    );
  });

  it("moves from the focused row when hover already selected the next row", async () => {
    const user = userEvent.setup();
    renderRunsListPage();

    const focusedRow = await screen.findByRole("row", { name: /run-001/i });
    const hoveredRow = screen.getByRole("row", { name: /run-002/i });
    await user.click(focusedRow);
    await user.hover(hoveredRow);

    await user.keyboard("{ArrowDown}");

    await waitFor(() => expect(hoveredRow).toHaveFocus());
    expect(hoveredRow).toHaveAttribute("tabindex", "0");
  });

  it("keeps focus on the source row when its pending destination is removed", async () => {
    const user = userEvent.setup();
    const baseQuery = useRunsMock.getMockImplementation()?.({}) as {
      data: {
        page: {
          count: number;
          cursor: string | null;
          limit: number;
          next_cursor: string | null;
          total: number;
        };
        runs: Array<Record<string, unknown>>;
      };
      error: null;
      isError: boolean;
      isLoading: boolean;
    };
    const firstRun = baseQuery.data.runs[0];
    const secondRun = baseQuery.data.runs[1];
    expect(firstRun).toBeDefined();
    expect(secondRun).toBeDefined();
    const thirdRun = { ...secondRun, run_id: "run-003" };
    const responseFor = (runs: Array<Record<string, unknown>>) => ({
      ...baseQuery,
      data: {
        ...baseQuery.data,
        page: {
          ...baseQuery.data.page,
          count: runs.length,
          next_cursor: null,
          total: runs.length,
        },
        runs,
      },
    });
    useRunsMock.mockReturnValue(responseFor([firstRun!, secondRun!, thirdRun]));

    const queuedFrames: FrameRequestCallback[] = [];
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      queuedFrames.push(callback);
      return 101;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(
      () => undefined,
    );

    const view = renderRunsListPage();
    const sourceRow = await screen.findByRole("row", { name: /run-001/i });
    await user.click(sourceRow);
    await user.keyboard("{ArrowDown}");
    expect(sourceRow).toHaveFocus();

    useRunsMock.mockReturnValue(responseFor([firstRun!, thirdRun]));
    view.rerender(createRunsListPageTree());

    const remainingRow = await screen.findByRole("row", { name: /run-003/i });
    await waitFor(() => expect(sourceRow).toHaveFocus());
    expect(queuedFrames.length).toBeGreaterThan(0);
    for (const callback of queuedFrames.splice(0)) callback(0);
    expect(remainingRow).not.toHaveFocus();
  });

  it("keeps keyboard behavior consistent in the virtualized table path", async () => {
    const user = userEvent.setup();
    useRunsMock.mockReturnValue({
      data: {
        page: {
          count: 31,
          cursor: null,
          limit: 50,
          next_cursor: "cursor-next",
          total: 31,
        },
        runs: Array.from({ length: 31 }, (_, index) => ({
          cell_id: null,
          duration_ms: 1_000 + index,
          finished_at: null,
          has_trace: false,
          has_workflow_report: false,
          root_artifact_count: index % 3,
          run_id: `run-${String(index + 1).padStart(3, "0")}`,
          run_terminality: "not_established",
          source_kind: index % 2 === 0 ? "workflow" : "policy",
          started_at: new Date(
            `2026-03-09T${String(index % 24).padStart(2, "0")}:00:00Z`,
          ).toISOString(),
          status: index % 2 === 0 ? "running" : "completed",
          tenant_id: null,
          warnings: [],
        })),
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    // jsdom has no layout. Give the real virtualizer a four-row viewport.
    const viewports = new Set<HTMLElement>();
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(
      function (this: HTMLElement) {
        if (this.tagName === "DIV") viewports.add(this);
        return this.tagName === "TR" ? 56 : 224;
      },
    );
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(1000);

    renderRunsListPage();

    const firstRow = await screen.findByRole("row", { name: /run-001/i });
    expect(viewports.size).toBe(1);
    const [scroller] = viewports;
    fireEvent.scroll(scroller!, { target: { scrollTop: 56 * 18 } });

    await screen.findByRole("row", { name: /run-021/i });
    expect(firstRow).not.toBeInTheDocument();

    const focusedRow = screen.getByRole("row", { name: /run-021/i });
    await user.click(focusedRow);
    await user.keyboard("{ArrowDown}");

    const expectedRow = await screen.findByRole("row", { name: /run-022/i });
    await waitFor(() => expect(expectedRow).toHaveFocus());
    expect(expectedRow).toHaveAttribute("tabindex", "0");
  });

  it("hydrates filters from search params and passes normalized API filters", async () => {
    renderRunsListPage(
      "/runs?status=running&from=2026-03-09T12:15&to=2026-03-09T14:45&q=policy&cursor=cursor-1",
    );

    await waitFor(() =>
      expect(useRunsMock).toHaveBeenCalledWith({
        cursor: "cursor-1",
        from_ts: new Date("2026-03-09T12:15").toISOString(),
        limit: 50,
        q: "policy",
        status: "running",
        to_ts: new Date("2026-03-09T14:45").toISOString(),
      }),
    );

    expect(
      screen.getByPlaceholderText("pages.runs.searchPlaceholder"),
    ).toHaveValue("policy");
    expect(screen.getByDisplayValue("policy")).toBeInTheDocument();
    expect(screen.getByRole("combobox")).toHaveValue("running");
    expect(screen.getByRole("link", { name: "run-002" })).toBeInTheDocument();
    expect(screen.queryByText("run-001")).not.toBeInTheDocument();
  });

  it("applies filters, paginates with cursor trail, and resets search params", async () => {
    const user = userEvent.setup();
    renderRunsListPage();

    await user.clear(
      screen.getByPlaceholderText("pages.runs.searchPlaceholder"),
    );
    await user.type(
      screen.getByPlaceholderText("pages.runs.searchPlaceholder"),
      "run-002",
    );
    await user.selectOptions(screen.getByRole("combobox"), "completed");
    await user.click(screen.getByRole("button", { name: "pages.runs.apply" }));

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/runs?q=run-002&status=completed",
      ),
    );
    await waitFor(() =>
      expect(useRunsMock).toHaveBeenLastCalledWith({
        cursor: undefined,
        from_ts: undefined,
        limit: 50,
        q: "run-002",
        status: "completed",
        to_ts: undefined,
      }),
    );

    await user.click(screen.getByRole("button", { name: "pages.runs.next" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/runs?cursor=cursor-next&q=run-002&status=completed",
      ),
    );

    await user.click(screen.getByRole("button", { name: "pages.runs.prev" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/runs?q=run-002&status=completed",
      ),
    );

    await user.click(screen.getByRole("button", { name: "pages.runs.reset" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/runs"),
    );
    expect(
      screen.getByPlaceholderText("pages.runs.searchPlaceholder"),
    ).toHaveValue("");
    expect(screen.getByRole("combobox")).toHaveValue("");
  });

  it("downloads the current filtered cursor page with units and explicit Epoch scope", async () => {
    const user = userEvent.setup();
    const createObjectURL = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:runs");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const downloads: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloads.push(this.download);
    });

    const readyEpoch = useEpochStalenessMock.getMockImplementation();
    useEpochStalenessMock.mockImplementation(({ runId }: { runId: string }) =>
      runId === "epoch-unavailable"
        ? { data: undefined, isError: true, isLoading: false }
        : readyEpoch?.({ runId }),
    );
    const commonRun = {
      cell_id: null,
      finished_at: null,
      has_trace: false,
      has_workflow_report: false,
      root_artifact_count: 0,
      run_terminality: "not_established",
      source_kind: "core_run",
      started_at: "2026-03-09T10:00:00Z",
      status: "running",
      tenant_id: null,
      warnings: [],
    };
    useRunsMock.mockImplementation(({ cursor }: { cursor?: string }) => {
      const runs = cursor
        ? [{ ...commonRun, run_id: "second-page", duration_ms: 4000 }]
        : [
            { ...commonRun, run_id: "epoch-received", duration_ms: 1400 },
            { ...commonRun, run_id: "epoch-unavailable", duration_ms: null },
          ];
      return {
        data: {
          page: {
            count: runs.length,
            cursor: cursor ?? null,
            limit: 50,
            next_cursor: cursor ? null : "cursor-next",
            total: 3,
          },
          runs,
        },
        error: null,
        isError: false,
        isLoading: false,
      };
    });
    const from = "2026-03-09T08:15";
    const to = "2026-03-09T14:45";
    const q = "policy, reviewed";
    const search = new URLSearchParams({ from, q, status: "running", to });
    renderRunsListPage(`/runs?${search}`);
    expect(screen.getByTestId("run-epoch-epoch-received")).toHaveTextContent(
      "epochChrome.status.current",
    );
    expect(screen.getByTestId("run-epoch-epoch-unavailable")).toHaveTextContent(
      "epochChrome.status.not_established",
    );
    expect(
      screen.getByRole("columnheader", { name: "epochChrome.epoch" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("runs-page-scope")).toHaveTextContent(
      "pages.runs.pageScope",
    );
    expect(screen.getByTestId("runs-page-scope")).toHaveTextContent(
      "pages.runs.pageContinuationAvailable",
    );

    await user.click(screen.getByRole("button", { name: "common.exportCsv" }));
    await user.click(screen.getByRole("button", { name: "common.exportJson" }));
    await user.click(screen.getByRole("button", { name: "pages.runs.next" }));
    await screen.findByRole("link", { name: "second-page" });
    expect(useRunsMock).toHaveBeenLastCalledWith({
      cursor: "cursor-next",
      from_ts: new Date(from).toISOString(),
      limit: 50,
      q,
      status: "running",
      to_ts: new Date(to).toISOString(),
    });
    expect(screen.getByTestId("runs-page-scope")).toHaveTextContent(
      "pages.runs.pageContinuationMissing",
    );
    await user.click(screen.getByRole("button", { name: "common.exportCsv" }));

    expect(downloads).toEqual([
      "runs-view.csv",
      "runs-view.json",
      "runs-view.csv",
    ]);
    const firstPageCsv = await readExport(
      createObjectURL.mock.calls[0][0] as Blob,
    );
    const secondPageCsv = await readExport(
      createObjectURL.mock.calls[2][0] as Blob,
    );
    const firstPageRows = firstPageCsv.split("\n");
    const secondPageRows = secondPageCsv.split("\n");
    expect(firstPageRows[0]).toBe(secondPageRows[0]);
    expect(firstPageRows[0].split(",")).toEqual([
      "pages.runs.columns.runId",
      "pages.runs.columns.status",
      "pages.cycleBoard.columns.lifecycleTerminality",
      "pages.runs.columns.started",
      "duration_ms",
      "pages.runs.columns.artifacts",
      "pages.runs.columns.source",
      "export_version",
      "export_scope",
      "exported_row_count",
      "page_cursor",
      "page_limit",
      "page_total",
      "has_next_page",
      "applied_filters",
      "epoch_projection_included",
    ]);
    const appliedFilters = {
      q,
      status: "running",
      from_ts: new Date(from).toISOString(),
      to_ts: new Date(to).toISOString(),
    };
    const filterCell = `"${JSON.stringify(appliedFilters).replaceAll('"', '""')}"`;
    expect(firstPageRows.slice(1)).toEqual([
      `epoch-received,running,not_established,2026-03-09T10:00:00Z,1400,0,core_run,runs-view.v1,current_page,2,,50,3,true,${filterCell},false`,
      `epoch-unavailable,running,not_established,2026-03-09T10:00:00Z,,0,core_run,runs-view.v1,current_page,2,,50,3,true,${filterCell},false`,
    ]);
    expect(secondPageRows.slice(1)).toEqual([
      `second-page,running,not_established,2026-03-09T10:00:00Z,4000,0,core_run,runs-view.v1,current_page,1,cursor-next,50,3,false,${filterCell},false`,
    ]);

    const json = await readExport(createObjectURL.mock.calls[1][0] as Blob);
    expect(JSON.parse(json)).toMatchObject({
      filters: { cursor: "", from, q, status: "running", to },
      page: { count: 2, cursor: null, next_cursor: "cursor-next", total: 3 },
      runs: [
        { run_id: "epoch-received", duration_ms: 1400 },
        { run_id: "epoch-unavailable", duration_ms: null },
      ],
      export_context: {
        export_version: "runs-view.v1",
        export_scope: "current_page",
        exported_row_count: 2,
        page_cursor: null,
        page_limit: 50,
        page_total: 3,
        has_next_page: true,
        applied_filters: appliedFilters,
        epoch_projection_included: false,
      },
    });
  });

  it("renders the empty state when the server-side search yields no runs", async () => {
    renderRunsListPage("/runs?q=missing");

    expect(
      await screen.findByText("pages.runs.emptyTitle"),
    ).toBeInTheDocument();
    expect(screen.getByText("pages.runs.emptyBody")).toBeInTheDocument();
  });

  it.each([
    [409, "run_list_cursor_expired", "pages.runs.cursorExpiredBody"],
    [400, "run_list_cursor_invalid", "pages.runs.cursorInvalidBody"],
  ] as const)(
    "offers a new first page when the API refuses a %s cursor",
    async (status, code, recoveryMessage) => {
      const user = userEvent.setup();
      const from = "2026-03-09T08:15";
      const to = "2026-03-09T14:45";
      const q = "policy, reviewed";
      const staleResult = {
        data: undefined,
        error: {
          code,
          detail: "Run-list continuation cannot be used.",
          status,
        },
        isError: true,
        isLoading: false,
        isFetching: false,
      };
      useRunsMock.mockImplementation(({ cursor }: { cursor?: string }) => {
        if (cursor === "cursor-stale") {
          return staleResult;
        }
        return {
          data: {
            page: {
              count: 0,
              cursor: null,
              limit: 50,
              next_cursor: null,
              total: 0,
            },
            runs: [],
          },
          error: null,
          isError: false,
          isLoading: false,
          isFetching: false,
        };
      });

      const search = new URLSearchParams({
        cursor: "cursor-stale",
        from,
        q,
        status: "running",
        to,
      });
      renderRunsListPage(`/runs?${search}`);

      expect(screen.getByTestId("runs-cursor-recovery")).toHaveTextContent(
        recoveryMessage,
      );
      await user.click(
        screen.getByRole("button", {
          name: "pages.runs.restartFromFirstPage",
        }),
      );

      await waitFor(() => {
        expect(screen.getByTestId("location")).not.toHaveTextContent(
          "cursor-stale",
        );
      });
      const location = new URL(
        screen.getByTestId("location").textContent ?? "/runs",
        "http://localhost",
      );
      expect(location.searchParams.get("cursor")).toBeNull();
      expect(location.searchParams.get("from")).toBe(from);
      expect(location.searchParams.get("q")).toBe(q);
      expect(location.searchParams.get("status")).toBe("running");
      expect(location.searchParams.get("to")).toBe(to);
      expect(useRunsMock).toHaveBeenLastCalledWith({
        cursor: undefined,
        from_ts: new Date(from).toISOString(),
        limit: 50,
        q,
        status: "running",
        to_ts: new Date(to).toISOString(),
      });
    },
  );
});
