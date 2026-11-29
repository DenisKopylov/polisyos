import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import en from "@/shared/i18n/locales/en.json";
import uk from "@/shared/i18n/locales/uk.json";

const { useRunDetailsMock, useRunsMock } = vi.hoisted(() => ({
  useRunDetailsMock: vi.fn(),
  useRunsMock: vi.fn(),
}));

vi.mock("@/api/hooks/useRuns", () => ({
  useRuns: (...args: unknown[]) => useRunsMock(...args),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

import { ClerkHistoryList } from "./ClerkHistoryList";
import ClerkRunSummaryPage from "../routes/ClerkRunSummaryPage";

function renderSummary(runId: string) {
  return render(
    <LocaleProvider>
      <MemoryRouter initialEntries={[`/runs/${runId}`]}>
        <Routes>
          <Route path="/runs/:runId" element={<ClerkRunSummaryPage />} />
        </Routes>
      </MemoryRouter>
    </LocaleProvider>,
  );
}

describe("Clerk run status surfaces", () => {
  afterEach(() => {
    localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it.each([
    ["en", en],
    ["uk", uk],
  ] as const)(
    "labels known, missing and unseen statuses in both %s Clerk surfaces",
    (locale, catalog) => {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const runStatuses = [
        ...Object.entries(catalog.labels.runStatuses),
        ["awaiting_external_attestation", catalog.common.unknown],
        [null, catalog.common.unavailable],
      ] as const;
      const runs = runStatuses.map(([status], index) => ({
        run_id: `run-${index}`,
        source_kind: "core_run",
        status,
      }));
      useRunsMock.mockReturnValue({ data: { runs }, isLoading: false });
      const history = render(
        <LocaleProvider>
          <MemoryRouter>
            <ClerkHistoryList />
          </MemoryRouter>
        </LocaleProvider>,
      );
      for (const [status, expected] of runStatuses) {
        const badge = status
          ? screen.getByTitle(status)
          : screen.getByText(expected);
        expect(badge).toHaveTextContent(expected);
        expect(badge).toHaveClass("bg-white/65", "text-muted");
      }
      history.unmount();

      for (const [index, run] of runs.entries()) {
        useRunDetailsMock.mockReturnValue({
          data: { run },
          isError: false,
          isLoading: false,
        });
        const summary = renderSummary(run.run_id);
        const badge = screen.getByText(runStatuses[index][1]);
        expect(badge).toHaveClass("bg-white/65", "text-muted");
        expect(badge.getAttribute("title")).toBe(run.status);
        expect(useRunDetailsMock).toHaveBeenLastCalledWith(run.run_id, {
          resolveCurrentAlias: true,
        });
        summary.unmount();
      }
    },
  );

  it("does not show a cached run as current while its stable selector refreshes", () => {
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          run_id: "core-attempt-1",
          source_kind: "core_run",
          status: "completed",
        },
      },
      isError: false,
      isFetching: true,
      isLoading: false,
    });

    renderSummary("control-run-alias");

    expect(useRunDetailsMock).toHaveBeenCalledWith("control-run-alias", {
      resolveCurrentAlias: true,
    });
    expect(screen.queryByTitle("completed")).not.toBeInTheDocument();
  });

  it("withholds details without a usable Core identity", () => {
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          run_id: "   ",
          source_kind: "core_run",
          status: "completed",
        },
      },
      isError: false,
      isFetching: false,
      isLoading: false,
    });

    renderSummary("control-run-alias");

    expect(screen.queryByTitle("completed")).not.toBeInTheDocument();
  });
});
