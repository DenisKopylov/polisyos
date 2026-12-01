import { formatCurrency } from "./currency";
import {
  formatDate,
  formatIsoDate,
  formatIsoDateTime,
  formatLongDate,
  formatRelativeTime,
  formatTime,
} from "./date";
import { formatNumber, formatPercent } from "./number";

const NBSP = "\u00A0";
const TIMESTAMP = "2026-04-22T14:30:00Z";

describe("i18n formatters", () => {
  it.each([
    ["en", 0, "0"],
    ["en", 1, "1"],
    ["en", 2, "2"],
    ["en", 5, "5"],
    ["en", 11, "11"],
    ["en", 21, "21"],
    ["en", 101, "101"],
    ["uk", 0, "0"],
    ["uk", 1, "1"],
    ["uk", 2, "2"],
    ["uk", 5, "5"],
    ["uk", 11, "11"],
    ["uk", 21, "21"],
    ["uk", 101, "101"],
    ["ru", 0, "0"],
    ["ru", 1, "1"],
    ["ru", 2, "2"],
    ["ru", 5, "5"],
    ["ru", 11, "11"],
    ["ru", 21, "21"],
    ["ru", 101, "101"],
  ] as const)(
    "formats scalar numbers for %s locale (%s)",
    (locale, value, expected) => {
      expect(formatNumber(value, undefined, locale)).toBe(expected);
    },
  );

  it("formats localized separators and percentages", () => {
    expect(formatNumber(1234567.89, undefined, "en")).toBe("1,234,567.89");
    expect(formatNumber(1234567.89, undefined, "uk")).toBe(
      `1${NBSP}234${NBSP}567,89`,
    );
    expect(formatNumber(1234567.89, undefined, "ru")).toBe(
      `1${NBSP}234${NBSP}567,89`,
    );
    expect(formatPercent(0.256, undefined, "en")).toBe("25.6%");
    expect(formatPercent(0.256, undefined, "uk")).toBe("25,6%");
    expect(formatPercent(Number.NaN, undefined, "uk")).toBe("-");
  });

  it.each([
    ["en", "USD", "$12.30"],
    ["en", "EUR", "€12.30"],
    ["en", "UAH", "₴12.30"],
    ["uk", "USD", `12,30${NBSP}$`],
    ["uk", "EUR", `12,30${NBSP}€`],
    ["uk", "UAH", `12,30${NBSP}₴`],
    ["ru", "USD", `12,30${NBSP}$`],
    ["ru", "EUR", `12,30${NBSP}€`],
    ["ru", "UAH", `12,30${NBSP}₴`],
  ] as const)(
    "formats %s currency in %s locale",
    (locale, currency, expected) => {
      expect(formatCurrency(12.3, currency, locale)).toBe(expected);
    },
  );

  it("formats dates in locale-aware and ISO variants", () => {
    expect(formatDate(undefined, "en")).toBe("-");
    expect(formatDate("not-a-date", "en")).toBe("not-a-date");
    expect(formatLongDate(TIMESTAMP, "uk", { timeZone: "UTC" })).toBe(
      "22 квітня 2026 р.",
    );
    expect(formatLongDate(TIMESTAMP, "ru", { timeZone: "UTC" })).toBe(
      "22 апреля 2026 г.",
    );
    expect(formatLongDate(TIMESTAMP, "en", { timeZone: "UTC" })).toBe(
      "April 22, 2026",
    );
    expect(
      formatDate(TIMESTAMP, "uk", {
        dateStyle: "medium",
        timeStyle: "short",
        timeZone: "UTC",
      }),
    ).toBe(`22 квіт. 2026 р., 14:30`);
    expect(formatTime(TIMESTAMP, "en", { hour12: true, timeZone: "UTC" })).toBe(
      "02:30 PM",
    );
    expect(
      formatTime(TIMESTAMP, "uk", { hour12: false, timeZone: "UTC" }),
    ).toBe("14:30");
    expect(formatIsoDate(TIMESTAMP)).toBe("2026-04-22");
    expect(formatIsoDateTime(TIMESTAMP)).toBe("2026-04-22 14:30");
  });

  it("formats the granular date fields used by Clerk history and exports", () => {
    const date = new Date(TIMESTAMP);
    const historyOptions = {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      timeZone: "UTC",
    } satisfies Intl.DateTimeFormatOptions;
    const exportOptions = {
      year: "numeric",
      month: "long",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      timeZone: "UTC",
    } satisfies Intl.DateTimeFormatOptions;

    expect(formatDate(TIMESTAMP, "en", historyOptions)).toBe(
      new Intl.DateTimeFormat("en-US", historyOptions).format(date),
    );
    expect(formatDate(TIMESTAMP, "en", exportOptions)).toBe(
      new Intl.DateTimeFormat("en-US", exportOptions).format(date),
    );
  });

  it("preserves style defaults for metadata options and explicit Intl conflicts", () => {
    const date = new Date(TIMESTAMP);
    expect(formatDate(TIMESTAMP, "en", { timeZone: "UTC" })).toBe(
      new Intl.DateTimeFormat("en-US", {
        dateStyle: "medium",
        timeStyle: "short",
        timeZone: "UTC",
      }).format(date),
    );
    expect(
      formatDate(TIMESTAMP, "en", { weekday: "long", timeZone: "UTC" }),
    ).toBe(
      new Intl.DateTimeFormat("en-US", {
        weekday: "long",
        timeZone: "UTC",
      }).format(date),
    );
    expect(formatDate(TIMESTAMP, "en", { era: "short", timeZone: "UTC" })).toBe(
      new Intl.DateTimeFormat("en-US", {
        era: "short",
        timeZone: "UTC",
      }).format(date),
    );
    expect(() =>
      formatDate(TIMESTAMP, "en", { dateStyle: "medium", month: "short" }),
    ).toThrow(TypeError);
    expect(() =>
      formatDate(TIMESTAMP, "en", { timeStyle: "short", hour: "2-digit" }),
    ).toThrow(TypeError);
  });

  it("inspects only the own option snapshot and reads own getters once", () => {
    const date = new Date(TIMESTAMP);
    let inheritedMonthReads = 0;
    class InheritedMonthOptions implements Intl.DateTimeFormatOptions {
      readonly timeZone = "UTC";

      get month(): "short" {
        inheritedMonthReads += 1;
        return "short";
      }
    }

    const inheritedOptions: Intl.DateTimeFormatOptions =
      new InheritedMonthOptions();
    expect(
      Object.prototype.hasOwnProperty.call(inheritedOptions, "month"),
    ).toBe(false);
    expect(formatDate(TIMESTAMP, "en", inheritedOptions)).toBe(
      new Intl.DateTimeFormat("en-US", {
        dateStyle: "medium",
        timeStyle: "short",
        timeZone: "UTC",
      }).format(date),
    );
    expect(inheritedMonthReads).toBe(0);

    let ownMonthReads = 0;
    const ownGetterOptions = Object.defineProperty(
      {
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        timeZone: "UTC",
      },
      "month",
      {
        enumerable: true,
        get: () => {
          ownMonthReads += 1;
          return "short";
        },
      },
    ) as Intl.DateTimeFormatOptions;
    expect(formatDate(TIMESTAMP, "en", ownGetterOptions)).toBe(
      new Intl.DateTimeFormat("en-US", {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        timeZone: "UTC",
      }).format(date),
    );
    expect(ownMonthReads).toBe(1);
  });

  it("formats relative time boundaries", () => {
    expect(
      formatRelativeTime("2026-04-22T14:29:30Z", "en", "2026-04-22T14:30:00Z"),
    ).toContain("second");
    expect(
      formatRelativeTime("2026-04-22T14:00:00Z", "en", "2026-04-22T14:30:00Z"),
    ).toContain("minute");
    expect(
      formatRelativeTime("2026-04-22T10:30:00Z", "en", "2026-04-22T14:30:00Z"),
    ).toContain("hour");
    expect(
      formatRelativeTime("2026-04-20T14:30:00Z", "en", "2026-04-22T14:30:00Z"),
    ).toContain("day");
  });
});
