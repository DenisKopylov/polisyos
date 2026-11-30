import type { PropsWithChildren } from "react";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { describe, expect, it, onTestFinished, vi } from "vitest";

import { LocaleProvider, useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TemporalScrubber, useTemporalCursor } from "@/shared/ui/temporal";

import { TemporalCursorProvider } from "./TemporalCursorProvider";

function wrapper({ children }: PropsWithChildren) {
  return <TemporalCursorProvider>{children}</TemporalCursorProvider>;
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
          <AppLanguageControl />
          <TemporalScrubber />
        </TemporalCursorProvider>
      </LocaleProvider>,
    );

    expect(document.documentElement.lang).toBe("uk");
    const slider = screen.getByRole("slider", { name: "Temporal cursor" });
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
        day: "numeric",
        month: "long",
        year: "numeric",
      });
      const validDate = formatter.format(new Date(selectedValidAt));
      const recordedDate = formatter.format(new Date(selectedTxAt));
      const announcement = `Policy time moved to ${validDate}; knowledge as of ${recordedDate}`;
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
});
