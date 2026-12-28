import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

const {
  useCompareCandidatesMock,
  useMaybeAuthzMock,
  useMaybeTemporalCursorMock,
} = vi.hoisted(() => ({
  useCompareCandidatesMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useMaybeTemporalCursorMock: vi.fn(),
}));

vi.mock("@/api/hooks/useCompareRuns", () => ({
  useCompareCandidates: (...args: unknown[]) =>
    useCompareCandidatesMock(...args),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (path: string, values?: Record<string, unknown>) =>
      values ? `${path}:${JSON.stringify(values)}` : path,
  }),
}));

vi.mock("@/shared/ui/temporal/TemporalRuntimeBridge", () => ({
  useMaybeTemporalCursor: () => useMaybeTemporalCursorMock(),
}));

import { CompareCommandDialog } from "./CompareCommandDialog";

const meta = {
  generated_at: "2026-12-28T00:00:00Z",
  request_id: "request-a",
  source_kinds: ["core_run"] as const,
};

function page(cursor?: string) {
  return cursor
    ? {
        meta,
        run_id: "run-current",
        ranking_scope: "page" as const,
        candidates: [
          { run_id: "run-later", comparability: { status: "compatible" } },
          { run_id: "run-last", comparability: { status: "warning" } },
        ],
        page: {
          limit: 4,
          cursor,
          next_cursor: null,
          count: 2,
          total: 6,
        },
      }
    : {
        meta,
        run_id: "run-current",
        ranking_scope: "page" as const,
        candidates: [
          { run_id: "run-first", comparability: { status: "compatible" } },
          { run_id: "run-second", comparability: { status: "warning" } },
          { run_id: "run-third", comparability: { status: "compatible" } },
          { run_id: "run-fourth", comparability: { status: "warning" } },
        ],
        page: {
          limit: 4,
          cursor: null,
          next_cursor: "cursor-page-two",
          count: 4,
          total: 6,
        },
      };
}

function readyAuthz(userId = "user-a", generation = 1) {
  return {
    status: "ready",
    sessionGeneration: generation,
    user: {
      tenant_id: "tenant-a",
      cell_id: "cell-a",
      user_id: userId,
      principal_type: "user",
      auth_session_revision: `revision-${generation}`,
    },
    roles: new Set(["reviewer"]),
    permissions: new Set(["runs.review"]),
  };
}

function queryResult(data: ReturnType<typeof page>, overrides = {}) {
  return {
    data,
    error: null,
    isError: false,
    isFetching: false,
    isLoading: false,
    refetch: vi.fn(),
    ...overrides,
  };
}

function tree() {
  return (
    <MemoryRouter>
      <CompareCommandDialog currentRunId="run-current" />
    </MemoryRouter>
  );
}

describe("CompareCommandDialog candidate pages", () => {
  beforeEach(() => {
    useMaybeAuthzMock.mockReturnValue(readyAuthz());
    useMaybeTemporalCursorMock.mockReturnValue({ committedScope: null });
    useCompareCandidatesMock.mockImplementation(
      (_runId: string, options: { cursor?: string }) =>
        queryResult(options.cursor ? page(options.cursor) : page()),
    );
  });

  it("shows one page at a time and can restart from its first page", async () => {
    const user = userEvent.setup();
    render(tree());

    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.compareRuns",
      }),
    );
    expect(
      await screen.findByRole("button", { name: /run-first/ }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        'pages.runs.policyDiff.comparatorPageScope:{"count":4,"total":6}',
      ),
    ).toBeTruthy();
    expect(useCompareCandidatesMock).toHaveBeenLastCalledWith(
      "run-current",
      expect.objectContaining({ enabled: true, cursor: undefined }),
    );
    await user.click(screen.getByLabelText("pages.runs.policyDiff.runB"));
    await user.tab();
    expect(screen.getByRole("button", { name: /run-first/ })).toHaveFocus();
    await user.click(await screen.findByRole("button", { name: /run-fourth/ }));
    expect(
      (screen.getByLabelText("pages.runs.policyDiff.runB") as HTMLInputElement)
        .value,
    ).toBe("run-fourth");

    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.nextComparatorPage",
      }),
    );
    expect(
      await screen.findByRole("button", { name: /run-later/ }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: /run-first/ })).toBeNull();

    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.restartComparators",
      }),
    );
    expect(
      await screen.findByRole("button", { name: /run-first/ }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: /run-later/ })).toBeNull();
  });

  it("restarts the continuation when temporal or authorization scope changes", async () => {
    const user = userEvent.setup();
    const view = render(tree());
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.compareRuns",
      }),
    );
    await user.click(
      await screen.findByRole("button", {
        name: "pages.runs.policyDiff.nextComparatorPage",
      }),
    );
    expect(
      await screen.findByRole("button", { name: /run-later/ }),
    ).toBeTruthy();

    useMaybeTemporalCursorMock.mockReturnValue({
      committedScope: { branch: "later" },
    });
    view.rerender(tree());
    expect(
      await screen.findByRole("button", { name: /run-first/ }),
    ).toBeTruthy();
    expect(useCompareCandidatesMock).toHaveBeenLastCalledWith(
      "run-current",
      expect.objectContaining({ cursor: undefined }),
    );

    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.nextComparatorPage",
      }),
    );
    expect(
      await screen.findByRole("button", { name: /run-later/ }),
    ).toBeTruthy();

    useMaybeAuthzMock.mockReturnValue(readyAuthz("user-b", 2));
    view.rerender(tree());
    expect(
      await screen.findByRole("button", { name: /run-first/ }),
    ).toBeTruthy();
    expect(useCompareCandidatesMock).toHaveBeenLastCalledWith(
      "run-current",
      expect.objectContaining({ cursor: undefined }),
    );
  });

  it("withholds cached rows while refreshing and after a page refusal", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    useCompareCandidatesMock.mockReturnValue(
      queryResult(page(), { isFetching: true, refetch }),
    );
    const view = render(tree());
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.compareRuns",
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "pages.runs.policyDiff.loadingComparators",
    );
    expect(screen.queryByRole("button", { name: /run-first/ })).toBeNull();

    useCompareCandidatesMock.mockReturnValue(
      queryResult(page(), { isError: true, isFetching: false, refetch }),
    );
    view.rerender(tree());
    expect(screen.getByRole("status")).toHaveTextContent(
      "pages.runs.policyDiff.comparatorPageUnavailable",
    );
    expect(screen.queryByRole("button", { name: /run-first/ })).toBeNull();
    await user.click(
      screen.getByRole("button", {
        name: "pages.runs.policyDiff.restartComparators",
      }),
    );
    expect(refetch).toHaveBeenCalledOnce();
  });
});
