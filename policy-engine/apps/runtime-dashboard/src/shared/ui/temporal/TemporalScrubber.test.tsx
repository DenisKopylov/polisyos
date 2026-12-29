import type { ComponentProps, PropsWithChildren } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from "vitest";

import { ReducedMotionProvider } from "@/shared/a11y";
import type {
  TemporalEventPoint,
  TemporalRange,
  TemporalScope,
} from "@/shared/lib/domain/temporal";
import {
  TemporalRuntimeBridgeProvider,
  type TemporalRuntimeBridgeValue,
} from "./TemporalRuntimeBridge";
import { TemporalScrubber } from "./TemporalScrubber";

const RANGE = {
  earliest: "2026-04-10T00:00:00Z",
  latest: "2026-04-20T00:00:00Z",
};

const HOUR = 60 * 60 * 1000;

function validityPoint(id: string, validAt: string): TemporalEventPoint {
  return {
    id,
    kind: "policy_change",
    label: id,
    timestamp: validAt,
    validAt,
  };
}

function renderScrubber({
  eventPoints = [],
  effectiveScope = {
    txAt: "2026-04-16T00:00:00Z",
    validAt: "2026-04-15T00:00:00Z",
  },
  labels,
  range = RANGE,
  txRange = RANGE,
}: {
  eventPoints?: TemporalEventPoint[];
  effectiveScope?: TemporalScope;
  labels?: ComponentProps<typeof TemporalScrubber>["labels"];
  range?: TemporalRange;
  txRange?: TemporalRange;
} = {}) {
  const commitScope = vi.fn();
  const value: TemporalRuntimeBridgeValue = {
    capabilities: {
      defaultScope: {
        txAt: "2026-04-16T00:00:00Z",
        validAt: "2026-04-15T00:00:00Z",
      },
      eventPoints,
      resolution: "event",
      runId: "run-1",
      surfaces: [],
      txRange,
      validRange: range,
    },
    committedScope: null,
    commitPreview: vi.fn(),
    commitScope,
    effectiveScope,
    eventPoints,
    previewScope: null,
    range,
    resetScope: vi.fn(),
    setPreviewScope: vi.fn(),
    setTemporalCapabilities: vi.fn(),
    stepValidTime: vi.fn(),
    txRange,
  };

  function Wrapper({ children }: PropsWithChildren) {
    return (
      <ReducedMotionProvider>
        <TemporalRuntimeBridgeProvider value={value}>
          {children}
        </TemporalRuntimeBridgeProvider>
      </ReducedMotionProvider>
    );
  }

  return {
    commitScope,
    ...render(
      <TemporalScrubber labels={labels ?? { slider: "Temporal cursor" }} />,
      { wrapper: Wrapper },
    ),
  };
}

function selectTime(validAt: string) {
  fireEvent.change(screen.getByRole("slider", { name: "Temporal cursor" }), {
    target: { value: Date.parse(validAt) },
  });
  act(() => {
    vi.advanceTimersByTime(16);
    vi.advanceTimersByTime(150);
  });
}

describe("TemporalScrubber", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("updates preview on change and commits after debounce", () => {
    const { commitScope } = renderScrubber();
    const slider = screen.getByRole("slider", { name: "Temporal cursor" });

    fireEvent.change(slider, {
      target: { value: new Date("2026-04-18T00:00:00Z").getTime() },
    });
    act(() => {
      vi.advanceTimersByTime(16);
      vi.advanceTimersByTime(150);
    });

    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-18T00:00:00.000Z" }),
    );
  });

  describe.each([false, true])("with reduced motion %s", (reducedMotion) => {
    beforeEach(() => {
      const original = window.matchMedia.bind(window);
      const preference = vi
        .spyOn(window, "matchMedia")
        .mockImplementation((query) => {
          const response = original(query);
          return query.includes("prefers-reduced-motion")
            ? Object.defineProperty(response, "matches", {
                value: reducedMotion,
              })
            : response;
        });
      onTestFinished(() => {
        preference.mockRestore();
      });
    });

    it("selects the nearest explicit validity coordinate and preserves the prior transaction", () => {
      const { commitScope } = renderScrubber({
        eventPoints: [
          {
            id: "nearby-observation",
            kind: "trace_event",
            label: "Trace observed",
            timestamp: "2026-04-18T01:00:00Z",
          },
          {
            id: "policy-change",
            kind: "policy_change",
            label: "Policy change",
            timestamp: "2026-04-14T00:00:00Z",
            txAt: "2026-04-17T00:00:00Z",
            validAt: "2026-04-19T00:00:00Z",
          },
          {
            id: "misleading-observation",
            kind: "late_evidence",
            label: "Late evidence",
            timestamp: "2026-04-18T00:01:00Z",
            validAt: "2026-04-13T00:00:00Z",
          },
        ],
      });

      selectTime("2026-04-18T00:00:00Z");

      expect(commitScope).toHaveBeenCalledWith({
        txAt: "2026-04-16T00:00:00Z",
        validAt: "2026-04-19T00:00:00.000Z",
      });
    });
  });

  it("uses one validity range without inventing observed or simulated boundaries", () => {
    renderScrubber();

    const slider = screen.getByRole("slider", { name: "Temporal cursor" });
    expect(screen.getAllByRole("slider")).toHaveLength(1);
    expect(slider).toHaveAttribute(
      "aria-valuemin",
      String(Date.parse(RANGE.earliest)),
    );
    expect(slider).toHaveAttribute(
      "aria-valuemax",
      String(Date.parse(RANGE.latest)),
    );
    expect(
      screen.getByRole("button", { name: "Latest valid time" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Now" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Observed" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Simulated" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/\b(?:observed|simulated)\b/i),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("temporal-scrubber").outerHTML).not.toContain(
      "72%",
    );
  });

  it("does not select a timestamp-only event as a validity coordinate", () => {
    const { commitScope } = renderScrubber({
      eventPoints: [
        {
          id: "timestamp-only",
          kind: "trace_event",
          label: "Trace event",
          timestamp: "2026-04-18T00:00:00Z",
        },
        {
          ...validityPoint("validity-event", "2026-04-19T00:00:00Z"),
          timestamp: "2026-04-14T00:00:00Z",
        },
      ],
    });

    selectTime("2026-04-18T00:00:00Z");

    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-19T00:00:00.000Z" }),
    );
  });

  it.each([
    {
      closest: "the current time",
      validTimes: ["2026-04-15T00:00:00Z", "2026-04-20T00:00:00Z"],
    },
    {
      closest: "an earlier time",
      validTimes: ["2026-04-13T00:00:00Z", "2026-04-20T00:00:00Z"],
    },
  ])(
    "moves to the next explicit valid time when the closest event is $closest",
    ({ validTimes }) => {
      const { commitScope } = renderScrubber({
        eventPoints: validTimes.map((validAt, index) =>
          validityPoint(`valid-${index}`, validAt),
        ),
      });

      fireEvent.keyDown(
        screen.getByRole("slider", { name: "Temporal cursor" }),
        {
          key: "ArrowRight",
        },
      );
      act(() => {
        vi.advanceTimersByTime(150);
      });

      expect(commitScope).toHaveBeenCalledWith({
        txAt: "2026-04-16T00:00:00Z",
        validAt: "2026-04-20T00:00:00.000Z",
      });
    },
  );

  it.each([
    { order: "chronological", reverse: false },
    { order: "reversed", reverse: true },
  ])(
    "selects the earlier valid time on an exact midpoint tie with $order input",
    ({ reverse }) => {
      const points = [
        validityPoint("earlier", "2026-04-14T00:00:00Z"),
        validityPoint("later", "2026-04-16T00:00:00Z"),
      ];
      if (reverse) points.reverse();

      const { commitScope } = renderScrubber({
        effectiveScope: {
          txAt: "2026-04-16T00:00:00Z",
          validAt: "2026-04-12T00:00:00Z",
        },
        eventPoints: points,
      });
      selectTime("2026-04-15T00:00:00Z");

      expect(commitScope).toHaveBeenCalledWith(
        expect.objectContaining({ validAt: "2026-04-14T00:00:00.000Z" }),
      );
    },
  );

  it.each([
    {
      key: "ArrowRight",
      currentValidAt: "2026-04-20T00:00:00Z",
      oppositeValidAt: "2026-04-19T00:00:00Z",
    },
    {
      key: "ArrowLeft",
      currentValidAt: "2026-04-10T00:00:00Z",
      oppositeValidAt: "2026-04-11T00:00:00Z",
    },
  ])(
    "$key does not select an event in the opposite direction at a range edge",
    ({ key, currentValidAt, oppositeValidAt }) => {
      const { commitScope } = renderScrubber({
        effectiveScope: {
          txAt: "2026-04-16T00:00:00Z",
          validAt: currentValidAt,
        },
        eventPoints: [validityPoint("edge-event", oppositeValidAt)],
      });

      fireEvent.keyDown(
        screen.getByRole("slider", { name: "Temporal cursor" }),
        {
          key,
        },
      );
      act(() => {
        vi.advanceTimersByTime(150);
      });

      expect(commitScope).not.toHaveBeenCalledWith(
        expect.objectContaining({
          validAt: new Date(oppositeValidAt).toISOString(),
        }),
      );
    },
  );

  it("exposes and selects the latest explicit valid time beyond the first 24 events", () => {
    const firstValidTime = Date.parse("2026-04-10T00:00:00Z");
    const eventPoints = Array.from({ length: 40 }, (_, index) =>
      validityPoint(
        `valid-${index}`,
        new Date(firstValidTime + index * 6 * HOUR).toISOString(),
      ),
    );
    const latestExplicitValidTime =
      eventPoints[eventPoints.length - 1]!.validAt;
    const rect = {
      x: 0,
      y: 0,
      width: 100,
      height: 8,
      top: 0,
      right: 100,
      bottom: 8,
      left: 0,
      toJSON: () => ({}),
    } satisfies DOMRect;
    const measureTicks = vi
      .spyOn(SVGSVGElement.prototype, "getBoundingClientRect")
      .mockReturnValue(rect);
    onTestFinished(() => measureTicks.mockRestore());

    const { commitScope } = renderScrubber({ eventPoints });
    expect(screen.getByTestId("validity-ticks")).toHaveAttribute(
      "viewBox",
      "0 0 100 8",
    );
    expect(screen.getByTestId("validity-tick-path")).toHaveAttribute(
      "d",
      expect.stringMatching(/M97\.5 0v8$/),
    );

    fireEvent.click(screen.getByRole("button", { name: "Latest valid time" }));
    act(() => {
      vi.advanceTimersByTime(150);
    });

    expect(eventPoints).toHaveLength(40);
    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: latestExplicitValidTime }),
    );
  });

  it("keeps a sub-hour valid-time range continuous", () => {
    const range = {
      earliest: "2026-04-15T12:00:00Z",
      latest: "2026-04-15T12:45:00Z",
    };
    renderScrubber({
      range,
      effectiveScope: { txAt: null, validAt: range.earliest },
    });
    const slider = screen.getByRole("slider", { name: "Temporal cursor" });

    expect(slider).toHaveAttribute("step", "any");
    expect(slider).toHaveAttribute(
      "aria-valuemin",
      String(Date.parse(range.earliest)),
    );
    expect(slider).toHaveAttribute(
      "aria-valuemax",
      String(Date.parse(range.latest)),
    );
  });

  it("uses an adaptive keyboard step to commit an interior sub-hour time and preserve transaction time", () => {
    const range = {
      earliest: "2026-04-15T12:00:00Z",
      latest: "2026-04-15T12:45:00Z",
    };
    const txAt = "2026-04-16T03:00:00Z";
    const { commitScope } = renderScrubber({
      range,
      effectiveScope: { txAt, validAt: range.earliest },
    });
    const slider = screen.getByRole("slider", { name: "Temporal cursor" });

    fireEvent.keyDown(slider, { key: "ArrowRight" });
    act(() => {
      vi.advanceTimersByTime(150);
    });

    expect(commitScope).toHaveBeenCalledWith({
      txAt,
      validAt: "2026-04-15T12:15:00.000Z",
    });
  });

  it("keeps the standard keyboard step on a multi-day continuous range", () => {
    const range = {
      earliest: "2026-04-10T00:00:00Z",
      latest: "2026-04-20T00:00:00Z",
    };
    const { commitScope } = renderScrubber({
      range,
      effectiveScope: {
        txAt: "2026-04-16T00:00:00Z",
        validAt: range.earliest,
      },
    });

    fireEvent.keyDown(screen.getByRole("slider", { name: "Temporal cursor" }), {
      key: "ArrowRight",
    });
    act(() => {
      vi.advanceTimersByTime(150);
    });

    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-11T00:00:00.000Z" }),
    );
  });

  it.each([
    {
      validAt: "2026-04-15T12:30:00.000Z",
      expectedTime: /\b12:30:00(?:\.000)? UTC\b/,
    },
    {
      validAt: "2026-04-15T12:30:00.123Z",
      expectedTime: /\b12:30:00\.123 UTC\b/,
    },
  ])(
    "includes seconds and milliseconds in the same-day UTC announcement for $validAt",
    ({ validAt, expectedTime }) => {
      renderScrubber({ effectiveScope: { txAt: null, validAt } });

      expect(
        screen.getByRole("slider", { name: "Temporal cursor" }),
      ).toHaveAttribute("aria-valuetext", expect.stringMatching(expectedTime));
    },
  );

  it.each([
    {
      key: "ArrowUp",
      currentValidAt: "2026-04-15T12:15:00Z",
      expectedValidAt: "2026-04-15T12:30:00Z",
    },
    {
      key: "ArrowDown",
      currentValidAt: "2026-04-15T12:30:00Z",
      expectedValidAt: "2026-04-15T12:15:00Z",
    },
  ])(
    "$key selects the adjacent explicit sub-hour valid time",
    ({ key, currentValidAt, expectedValidAt }) => {
      const range = {
        earliest: "2026-04-15T12:00:00Z",
        latest: "2026-04-15T12:45:00Z",
      };
      const { commitScope } = renderScrubber({
        range,
        effectiveScope: { txAt: null, validAt: currentValidAt },
        eventPoints: [
          validityPoint("first", "2026-04-15T12:15:00Z"),
          validityPoint("second", "2026-04-15T12:30:00Z"),
        ],
      });

      fireEvent.keyDown(
        screen.getByRole("slider", { name: "Temporal cursor" }),
        {
          key,
        },
      );
      act(() => {
        vi.advanceTimersByTime(150);
      });

      expect(commitScope).toHaveBeenCalledWith(
        expect.objectContaining({
          validAt: new Date(expectedValidAt).toISOString(),
        }),
      );
    },
  );

  it("keeps custom latest-time labels available to callers", () => {
    renderScrubber({ labels: { now: "Choose latest valid time" } });

    expect(
      screen.getByRole("button", { name: "Choose latest valid time" }),
    ).toBeInTheDocument();
  });

  it("supports keyboard navigation and the latest valid time action", () => {
    const { commitScope } = renderScrubber();
    const slider = screen.getByRole("slider", { name: "Temporal cursor" });

    fireEvent.keyDown(slider, { key: "Home" });
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-10T00:00:00.000Z" }),
    );

    commitScope.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Latest valid time" }));
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-20T00:00:00.000Z" }),
    );
  });
});
