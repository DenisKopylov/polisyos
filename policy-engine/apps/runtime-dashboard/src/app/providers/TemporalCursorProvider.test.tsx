import { useEffect, type PropsWithChildren } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it, onTestFinished, vi } from "vitest";

import { useRunTimeline } from "@/api/hooks/useRunTimeline";
import { queryKeys } from "@/api/queryKeys";
import { ConnectedTemporalScrubber } from "@/app/layout/ConnectedTemporalScrubber";
import { LocaleProvider, useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import type { TemporalCapabilities } from "@/shared/lib/domain/temporal";
import { TemporalScrubber, useTemporalCursor } from "@/shared/ui/temporal";
import timelineFixture from "@/test/contracts/fixtures/run-timeline.json";
import { server } from "@/test/msw/server";
import { createTestQueryClient } from "@/test/queryClient";

import { TemporalCursorProvider } from "./TemporalCursorProvider";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});

function wrapper({ children }: PropsWithChildren) {
  return <TemporalCursorProvider>{children}</TemporalCursorProvider>;
}

const APRIL_RANGE = {
  earliest: "2026-04-10T00:00:00Z",
  latest: "2026-04-20T00:00:00Z",
};

const APRIL_CAPABILITIES = {
  defaultScope: null,
  eventPoints: [],
  resolution: "event",
  runId: "run-1",
  surfaces: [],
  txRange: APRIL_RANGE,
  validRange: APRIL_RANGE,
} satisfies TemporalCapabilities;

function AprilCapabilities() {
  const { setTemporalCapabilities } = useTemporalCursor();
  useEffect(
    () => setTemporalCapabilities(APRIL_CAPABILITIES),
    [setTemporalCapabilities],
  );
  return null;
}

function TimelineConsumer({ runId }: { runId: string }) {
  useRunTimeline(runId);
  return null;
}

function AppLanguageControl() {
  const { locale, setLocale } = useI18n();
  return (
    <button
      type="button"
      onClick={() => setLocale(locale === "uk" ? "en" : "uk")}
    >
      Switch app language
    </button>
  );
}

describe("TemporalCursorProvider", () => {
  it("keeps both query axes absent before a run supplies real bounds", () => {
    const originalUrl = window.location.href;
    const originalHistoryState = window.history.state;
    onTestFinished(() => {
      window.history.replaceState(originalHistoryState, "", originalUrl);
    });
    window.history.replaceState({}, "", "/runs");
    const { result } = renderHook(() => useTemporalCursor(), { wrapper });

    expect(result.current.range).toEqual({ earliest: null, latest: null });
    expect(result.current.txRange).toEqual({ earliest: null, latest: null });
    act(() => result.current.stepValidTime(60 * 60 * 1000));
    expect(result.current.committedScope).toBeNull();
    expect(window.location.search).toBe("");
  });

  it("initializes from URL shorthand", () => {
    window.history.replaceState({}, "", "/runs/run-1?t=2026-04-15T12:00:00Z");

    const { result } = renderHook(() => useTemporalCursor(), { wrapper });

    expect(result.current.committedScope?.validAt).toBe(
      "2026-04-15T12:00:00.000Z",
    );
  });

  it("commits canonical URL params", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-20T12:00:00Z"));
    try {
      window.history.replaceState({}, "", "/runs/run-1");
      const { result } = renderHook(() => useTemporalCursor(), { wrapper });

      act(() => {
        result.current.commitScope({
          branch: "main",
          txAt: "2026-04-16T09:20:00Z",
          validAt: "2026-04-15T12:00:00Z",
        });
      });

      expect(window.location.search).toContain(
        "valid_at=2026-04-15T12%3A00%3A00.000Z",
      );
      expect(window.location.search).toContain(
        "tx_at=2026-04-16T09%3A20%3A00.000Z",
      );
      expect(window.location.search).toContain("branch=main");
    } finally {
      vi.useRealTimers();
    }
  });

  it("uses the app locale for visible, spoken and slider dates without changing the selected query", () => {
    const originalUrl = window.location.href;
    const originalHistoryState = window.history.state;
    const originalLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    const originalLanguage = document.documentElement.lang;
    const browserLanguage = vi
      .spyOn(window.navigator, "language", "get")
      .mockReturnValue("en-US");
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-20T12:00:00Z"));
    onTestFinished(() => {
      vi.useRealTimers();
      browserLanguage.mockRestore();
      window.history.replaceState(originalHistoryState, "", originalUrl);
      if (originalLocale === null) {
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      } else {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, originalLocale);
      }
      document.documentElement.lang = originalLanguage;
    });

    const selectedValidAt = "2026-04-16T12:00:00.000Z";
    const selectedTxAt = "2026-04-18T12:00:00.000Z";
    const initialQuery = new URLSearchParams({
      branch: "main",
      tab: "overview",
      tx_at: selectedTxAt,
      valid_at: "2026-04-15T12:00:00.000Z",
    });
    window.history.replaceState({}, "", `/runs/run-1?${initialQuery}`);
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
    render(
      <LocaleProvider>
        <TemporalCursorProvider>
          <AprilCapabilities />
          <AppLanguageControl />
          <TemporalScrubber />
        </TemporalCursorProvider>
      </LocaleProvider>,
    );

    expect(document.documentElement.lang).toBe("uk");
    const slider = screen.getByRole("slider", { name: "Вибір часу" });
    fireEvent.keyDown(slider, { key: "ArrowRight" });
    act(() => {
      vi.advanceTimersByTime(150);
    });

    const savedQuery = window.location.search;
    const selection = new URLSearchParams(savedQuery);
    expect(selection.get("valid_at")).toBe(selectedValidAt);
    expect(selection.get("tx_at")).toBe(selectedTxAt);
    expect(selection.get("branch")).toBe("main");
    expect(selection.get("tab")).toBe("overview");

    const toggleLanguage = screen.getByRole("button", {
      name: "Switch app language",
    });
    fireEvent.click(toggleLanguage);
    act(() => {
      vi.advanceTimersByTime(500);
    });

    function expectSelectedDates(locale: "en-US" | "uk-UA") {
      const formatter = new Intl.DateTimeFormat(locale, {
        timeZone: "UTC",
        day: "numeric",
        month: "long",
        year: "numeric",
      });
      const validDate =
        formatter.format(new Date(selectedValidAt)) + " 12:00:00 UTC";
      const recordedDate =
        formatter.format(new Date(selectedTxAt)) + " 12:00:00 UTC";
      const announcement =
        locale === "uk-UA"
          ? `Вибрано час дії ${validDate}. Час реєстрації ${recordedDate}`
          : `Requested valid time ${validDate}. Knowledge as of ${recordedDate}`;
      expect(screen.getByText(validDate)).toBeInTheDocument();
      expect(slider).toHaveAttribute("aria-valuetext", announcement);
      expect(screen.getByText(announcement)).toHaveAttribute(
        "aria-live",
        "polite",
      );
      expect(slider).toHaveAttribute(
        "aria-valuenow",
        String(Date.parse(selectedValidAt)),
      );
      expect(window.location.search).toBe(savedQuery);
    }

    expectSelectedDates("en-US");
    fireEvent.click(toggleLanguage);
    expect(document.documentElement.lang).toBe("uk");
    expectSelectedDates("uk-UA");
  });

  it("steps and clamps valid time to the known range", () => {
    window.history.replaceState({}, "", "/runs/run-1");
    const { result } = renderHook(() => useTemporalCursor(), { wrapper });

    act(() => {
      result.current.setTemporalCapabilities({
        defaultScope: {
          txAt: "2026-04-20T00:00:00Z",
          validAt: "2026-04-15T00:00:00Z",
        },
        eventPoints: [],
        resolution: "event",
        runId: "run-1",
        surfaces: [],
        txRange: {
          earliest: "2026-04-10T00:00:00Z",
          latest: "2026-04-20T00:00:00Z",
        },
        validRange: {
          earliest: "2026-04-10T00:00:00Z",
          latest: "2026-04-20T00:00:00Z",
        },
      });
    });

    act(() => {
      result.current.commitScope({
        validAt: "2026-04-19T00:00:00Z",
      });
      result.current.stepValidTime(10 * 24 * 60 * 60 * 1000);
    });

    expect(result.current.committedScope?.validAt).toBe(
      "2026-04-20T00:00:00.000Z",
    );
  });

  it.each([
    ["without a selected transaction", null],
    ["with an explicit producer default", "2026-04-13T00:00:00.000Z"],
  ])("steps validity %s", (_, txAt) => {
    const previousUrl = window.location.href;
    const previousState = window.history.state;
    onTestFinished(() => {
      window.history.replaceState(previousState, "", previousUrl);
    });
    window.history.replaceState({}, "", "/runs/run-1");
    const { result } = renderHook(() => useTemporalCursor(), { wrapper });
    act(() => {
      result.current.setTemporalCapabilities({
        ...APRIL_CAPABILITIES,
        defaultScope: { txAt, validAt: "2026-04-15T00:00:00.000Z" },
      });
    });

    act(() => result.current.stepValidTime(24 * 60 * 60 * 1_000));

    const params = new URLSearchParams(window.location.search);
    expect(params.get("valid_at")).toBe("2026-04-16T00:00:00.000Z");
    expect(params.get("tx_at")).toBe(txAt);
    expect(result.current.committedScope?.txAt).toBe(txAt);
  });

  it.each(["keyboard commit", "animation frame"])(
    "drops a pending %s when navigation has already changed the URL",
    (movement) => {
      const previousUrl = window.location.href;
      const previousState = window.history.state;
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
        window.history.replaceState(previousState, "", previousUrl);
      });
      window.history.replaceState(
        {},
        "",
        "/runs/run-1?valid_at=2026-04-15T00:00:00Z&tx_at=2026-04-16T00:00:00Z",
      );
      render(
        <TemporalCursorProvider>
          <AprilCapabilities />
          <TemporalScrubber />
        </TemporalCursorProvider>,
      );
      const slider = screen.getByRole("slider");
      if (movement === "keyboard commit") {
        fireEvent.keyDown(slider, { key: "ArrowRight" });
      } else {
        fireEvent.change(slider, {
          target: { value: Date.parse("2026-04-18T00:00:00Z") },
        });
      }
      const nextUrl = "/runs/run-2?valid_at=2026-05-15T00:00:00Z&tab=evidence";
      window.history.pushState({}, "", nextUrl);

      act(() => {
        vi.advanceTimersByTime(200);
      });

      expect(window.location.pathname + window.location.search).toBe(nextUrl);
    },
  );

  it.each([
    ["with an explicit transaction time", "2026-05-12T00:00:00.000Z"],
    ["without a transaction time", null],
  ])(
    "rehydrates the new run's URL %s and waits for its own capabilities",
    async (_, mayTxAt) => {
      const originalUrl = window.location.href;
      const originalHistoryState = window.history.state;
      let finishNewRun!: () => void;
      const waitForNewRun = new Promise<void>((resolve) => {
        finishNewRun = resolve;
      });
      onTestFinished(() => {
        finishNewRun();
        window.history.replaceState(originalHistoryState, "", originalUrl);
      });
      const aprilRun = "run-1";
      const mayRun = "run-2";
      let reportedMayRun = aprilRun;
      const queryClient = createTestQueryClient();
      const mayCapabilityKey = queryKeys.temporalCapabilities(mayRun);
      const readCapabilitiesFor: string[] = [];
      const timelineReads: {
        runId: string;
        txAt: string | null;
        validAt: string | null;
      }[] = [];
      const mayValidAt = "2026-05-14T00:00:00.000Z";
      const nextMayValidAt = "2026-05-15T00:00:00.000Z";
      const mayTxRange = {
        earliest: "2026-05-11T00:00:00Z",
        latest: "2026-05-19T00:00:00Z",
      };
      const mayRange = {
        earliest: "2026-05-10T00:00:00Z",
        latest: "2026-05-20T00:00:00Z",
      };
      queryClient.setQueryData(mayCapabilityKey, {
        ...APRIL_CAPABILITIES,
        runId: mayRun,
      });
      server.use(
        http.get("*/api/v1/temporal/capabilities", async ({ request }) => {
          const runId = new URL(request.url).searchParams.get("run_id") ?? "";
          readCapabilitiesFor.push(runId);
          if (runId === mayRun) await waitForNewRun;
          return HttpResponse.json({
            capabilities: {
              default_scope: null,
              event_points: [],
              resolution: "event",
              run_id: runId === mayRun ? reportedMayRun : runId,
              surfaces: [],
              tx_range: runId === mayRun ? mayTxRange : APRIL_RANGE,
              valid_range: runId === mayRun ? mayRange : APRIL_RANGE,
            },
            meta: timelineFixture.meta,
          });
        }),
        http.get("*/api/v1/runs/:runId/timeline", ({ params, request }) => {
          const runId = String(params.runId);
          const scope = new URL(request.url).searchParams;
          timelineReads.push({
            runId,
            txAt: scope.get("tx_at"),
            validAt: scope.get("valid_at"),
          });
          return HttpResponse.json({
            ...timelineFixture,
            timeline: {
              ...timelineFixture.timeline,
              run_id: runId,
              summary: { ...timelineFixture.timeline.summary, run_id: runId },
            },
          });
        }),
      );
      function view(runId: string) {
        return (
          <QueryClientProvider client={queryClient}>
            <TemporalCursorProvider>
              <ConnectedTemporalScrubber runId={runId} />
              <TimelineConsumer runId={runId} />
            </TemporalCursorProvider>
          </QueryClientProvider>
        );
      }
      window.history.replaceState(
        {},
        "",
        "/runs/run-1?valid_at=2026-04-14T00:00:00Z&tx_at=2026-04-12T00:00:00Z",
      );
      const { rerender } = render(view(aprilRun));
      await waitFor(() => {
        expect(screen.getByRole("slider")).toHaveAttribute(
          "aria-valuemin",
          String(Date.parse(APRIL_RANGE.earliest)),
        );
      });
      const nextScope = new URLSearchParams({
        tab: "evidence",
        valid_at: mayValidAt,
      });
      if (mayTxAt) nextScope.set("tx_at", mayTxAt);
      window.history.pushState({}, "", `/runs/run-2?${nextScope}`);
      rerender(view(mayRun));
      await waitFor(() =>
        expect(readCapabilitiesFor).toEqual([aprilRun, mayRun]),
      );
      expect(screen.queryByRole("slider")).not.toBeInTheDocument();

      finishNewRun();
      await waitFor(() =>
        expect(
          queryClient.getQueryData<TemporalCapabilities>(mayCapabilityKey)
            ?.runId,
        ).toBe(aprilRun),
      );
      expect(screen.queryByRole("slider")).not.toBeInTheDocument();
      reportedMayRun = mayRun;
      await act(() =>
        queryClient.refetchQueries({ queryKey: mayCapabilityKey }),
      );
      const slider = await screen.findByRole("slider");
      expect(slider).toHaveAttribute(
        "aria-valuemin",
        String(Date.parse(mayRange.earliest)),
      );
      expect(slider).toHaveAttribute(
        "aria-valuenow",
        String(Date.parse(mayValidAt)),
      );
      fireEvent.keyDown(slider, { key: "ArrowRight" });
      await waitFor(() => {
        const query = new URLSearchParams(window.location.search);
        expect(query.get("valid_at")).toBe(nextMayValidAt);
        expect(query.get("tx_at")).toBe(mayTxAt);
        expect(query.get("tab")).toBe("evidence");
      });
      await waitFor(() =>
        expect(timelineReads).toContainEqual({
          runId: mayRun,
          txAt: mayTxAt,
          validAt: nextMayValidAt,
        }),
      );
      const mayRequests = timelineReads.filter((item) => item.runId === mayRun);
      expect(mayRequests).toEqual([
        { runId: mayRun, txAt: mayTxAt, validAt: mayValidAt },
        { runId: mayRun, txAt: mayTxAt, validAt: nextMayValidAt },
      ]);
    },
  );
});
