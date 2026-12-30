import { describe, expect, it, vi } from "vitest";

import {
  compareTemporalScopes,
  fromApiTemporalScope,
  normalizeTemporalScope,
  readExplicitInstant,
  scheduleClockBoundary,
  temporalScopeKey,
  toApiTemporalParams,
} from "./temporal";

describe("recorded instants", () => {
  it.each([
    null,
    undefined,
    "",
    "2026-02-30T10:00:00Z",
    "2026-02-01",
    "2026-02-01T10:00:00",
  ])("leaves missing, invalid or unzoned %s unknown", (value) =>
    expect(readExplicitInstant(value)).toBeNull(),
  );

  it.each([
    "1970-01-01T00:00:00Z",
    "2026-11-01T01:30:01.234567-04:00",
    "2026-11-01T01:30:01.234567-05:00",
  ])("preserves the exact owner timestamp %s", (value) =>
    expect(readExplicitInstant(value)).toBe(value),
  );
});

it("does not expire a long-lived grant on timer overflow or after replacement", () => {
  vi.useFakeTimers();
  try {
    const delay = 2_147_483_647;
    const original = vi.fn();
    const retained = vi.fn();
    const boundary = Date.now() + delay + 3;
    const cancel = scheduleClockBoundary(boundary, original);
    scheduleClockBoundary(boundary, retained);
    vi.advanceTimersByTime(delay);
    expect(retained).not.toHaveBeenCalled();
    cancel();
    vi.advanceTimersByTime(3);
    expect(retained).toHaveBeenCalledTimes(1);
    expect(original).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

describe("temporal-scope", () => {
  it("normalizes timestamps to UTC", () => {
    expect(
      normalizeTemporalScope({
        txAt: "2026-04-16T12:20:00+03:00",
        validAt: "2026-04-15T15:00:00+03:00",
      }),
    ).toEqual({
      branch: null,
      scenarioId: null,
      snapshotId: null,
      txAt: "2026-04-16T09:20:00.000Z",
      validAt: "2026-04-15T12:00:00.000Z",
    });
  });

  it("serializes API and query-key shapes", () => {
    const scope = {
      branch: "main",
      txAt: "2026-04-16T09:20:00Z",
      validAt: "2026-04-15T12:00:00Z",
    };

    expect(toApiTemporalParams(scope)).toEqual({
      branch: "main",
      tx_at: "2026-04-16T09:20:00.000Z",
      valid_at: "2026-04-15T12:00:00.000Z",
    });
    expect(temporalScopeKey(scope)).toMatchObject({
      branch: "main",
      txAt: "2026-04-16T09:20:00.000Z",
      validAt: "2026-04-15T12:00:00.000Z",
    });
  });

  it("compares normalized scopes", () => {
    expect(
      compareTemporalScopes(
        { validAt: "2026-04-15T12:00:00Z" },
        {
          validAt: "2026-04-15T15:00:00+03:00",
        },
      ),
    ).toBe(true);
  });

  it("normalizes generated API payloads", () => {
    expect(
      fromApiTemporalScope({
        branch: "main",
        tx_at: null,
        valid_at: "2026-04-15T12:00:00Z",
      }),
    ).toEqual({
      branch: "main",
      scenarioId: null,
      snapshotId: null,
      txAt: null,
      validAt: "2026-04-15T12:00:00.000Z",
    });
  });
});
