import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Route, Routes, useLocation } from "react-router-dom";

import { queryKeys } from "@/api/queryKeys";
import { setAuthAccessToken } from "@/app/auth/authSession";
import { GlobalRuntimeBanner } from "@/app/layout/GlobalRuntimeBanner";
import { RuntimeApiProvider } from "@/app/providers/RuntimeApiProvider";
import en from "@/shared/i18n/locales/en.json";
import fixture from "@/test/contracts/fixtures/runs-list.json";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";
import { ClerkHistoryList } from "./ClerkHistoryList";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
  vi.stubEnv("VITE_AUTH_REFRESH_URL", "");
});
afterAll(() => vi.unstubAllEnvs());

const runsPath = "*/api/v1/runs";
const empty = {
  ...fixture,
  page: { ...fixture.page, count: 0, total: 0 },
  runs: [],
};

function LoginDestination() {
  const location = useLocation();
  return <output>{location.pathname + location.search}</output>;
}

function renderHistory() {
  return renderWithProviders(
    <RuntimeApiProvider>
      <GlobalRuntimeBanner />
      <Routes>
        <Route path="/runs" element={<ClerkHistoryList />} />
        <Route path="/login" element={<LoginDestination />} />
      </Routes>
    </RuntimeApiProvider>,
    { initialEntries: ["/runs"] },
  );
}

function readFailure(status: number) {
  return HttpResponse.json(
    { status, code: "runs_unavailable", detail: "Run history read failed" },
    { status },
  );
}

describe("ClerkHistoryList using the Runtime query", () => {
  beforeEach(() => setAuthAccessToken(null));

  it("shows loading until the API establishes a successful empty result", async () => {
    let release!: () => void;
    const responseGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(runsPath, async () => {
        await responseGate;
        return HttpResponse.json(empty);
      }),
    );

    const { queryClient } = renderHistory();
    expect(screen.getByText(en.common.loading)).toBeVisible();
    expect(
      screen.queryByRole("link", { name: en.clerk.newAnalysis }),
    ).not.toBeInTheDocument();
    release();
    await waitFor(() => {
      expect(
        queryClient.getQueryState(queryKeys.runs({ limit: 20 }))?.status,
      ).toBe("success");
      expect(
        screen.getByRole("link", { name: en.clerk.newAnalysis }),
      ).toBeVisible();
    });
    expect(screen.queryByText(en.pages.runs.loadError)).not.toBeInTheDocument();
  });

  it.each([
    ["403", () => readFailure(403), en.shell.runtimeBanner.accessDeniedTitle],
    [
      "network",
      () => HttpResponse.error(),
      en.shell.runtimeBanner.networkTitle,
    ],
    ["invalid schema", () => HttpResponse.json({ runs: [] }), null],
  ] as const)(
    "surfaces an initial %s failure separately from empty history",
    async (_kind, response, banner) => {
      server.use(http.get(runsPath, response));
      renderHistory();

      await waitFor(() => {
        const failure = screen.getByRole("region", {
          name: en.pages.runs.loadError,
        });
        expect(
          within(failure).getByRole("button", { name: en.common.retry }),
        ).toBeVisible();
        expect(
          screen.queryByRole("link", { name: en.clerk.newAnalysis }),
        ).not.toBeInTheDocument();
        const bannerText = screen.queryByTestId("runtime-banner")?.textContent;
        expect(bannerText != null).toBe(banner !== null);
        expect(bannerText ?? "").toContain(banner ?? "");
      });
    },
  );

  it("labels retained rows after a refresh failure and retries to a successful empty result", async () => {
    let response: () => Response = () => HttpResponse.json(fixture);
    server.use(http.get(runsPath, () => response()));
    const user = userEvent.setup();
    const { queryClient } = renderHistory();
    const links = () =>
      screen.getAllByRole("link", { name: en.clerk.viewFullAnalysis });
    expect(
      await screen.findAllByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).toHaveLength(2);

    response = () => readFailure(503);
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.runs({ limit: 20 }),
      });
    });
    expect(await screen.findByText(en.pages.runs.loadError)).toBeVisible();
    expect(
      screen.getByText(
        "Showing the last loaded runs. Their status may have changed.",
      ),
    ).toBeVisible();
    expect(links()).toHaveLength(2);
    expect(
      within(screen.getByTestId("runtime-banner")).getByText(
        en.shell.runtimeBanner.serverErrorTitle,
      ),
    ).toBeVisible();

    response = () => HttpResponse.json(empty);
    await user.click(screen.getByRole("button", { name: en.common.retry }));
    expect(
      await screen.findByRole("link", { name: en.clerk.newAnalysis }),
    ).toBeVisible();
    expect(screen.queryByText(en.pages.runs.loadError)).not.toBeInTheDocument();
  });

  it("withholds denied rows through another failure until a successful read", async () => {
    let response: () => Response = () => HttpResponse.json(fixture);
    server.use(http.get(runsPath, () => response()));
    const user = userEvent.setup();
    const { queryClient } = renderHistory();
    const links = () =>
      screen.queryAllByRole("link", { name: en.clerk.viewFullAnalysis });
    expect(
      await screen.findAllByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).toHaveLength(2);

    const otherRunsKey = queryKeys.runs({ limit: 5 });
    queryClient.setQueryData(otherRunsKey, fixture);
    response = () => readFailure(403);
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.runs({ limit: 20 }),
      });
    });
    await waitFor(() => {
      expect(screen.getByText(en.pages.runs.loadError)).toBeVisible();
      expect(links()).toHaveLength(0);
      expect(
        screen.getByText(en.shell.runtimeBanner.accessDeniedTitle),
      ).toBeVisible();
    });

    expect(
      queryClient.getQueryData(queryKeys.runs({ limit: 20 })),
    ).toBeUndefined();
    expect(queryClient.getQueryData(otherRunsKey)).toEqual(fixture);

    response = () => readFailure(503);
    await user.click(screen.getByRole("button", { name: en.common.retry }));
    await waitFor(() => {
      expect(
        screen.getByText(en.shell.runtimeBanner.serverErrorTitle),
      ).toBeVisible();
      expect(links()).toHaveLength(0);
    });

    response = () => HttpResponse.json(fixture);
    await user.click(screen.getByRole("button", { name: en.common.retry }));
    expect(
      await screen.findAllByRole("link", { name: en.clerk.viewFullAnalysis }),
    ).toHaveLength(2);
    expect(
      screen.queryByText(en.clerk.historyRetainedNotice),
    ).not.toBeInTheDocument();
  });

  it("leaves the existing 401 login redirect in control", async () => {
    server.use(http.get(runsPath, () => readFailure(401)));
    renderHistory();

    await waitFor(() =>
      expect(
        screen.getByText("/login?next=%2Fruns&reason=auth_refresh_failed"),
      ).toBeVisible(),
    );
    expect(
      screen.queryByRole("link", { name: en.clerk.newAnalysis }),
    ).not.toBeInTheDocument();
  });
});
