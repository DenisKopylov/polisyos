import type { PropsWithChildren } from "react";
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

function renderScrubber({
  eventPoints = [],
  effectiveScope = {
    txAt: "2026-04-16T00:00:00Z",
    validAt: "2026-04-15T00:00:00Z",
  },
  txRange = RANGE,
}: {
  eventPoints?: TemporalEventPoint[];
  effectiveScope?: TemporalScope;
  txRange?: TemporalRange;
} = {}) {
  const commitScope = vi.fn();
  const value: TemporalRuntimeBridgeValue = {
    capabilities: {
      defaultScope: {
        txAt: "2026-04-16T00:00:00Z",
        validAt: "2026-04-15T00:00:00Z",
      },
      eventPoints: [
        {
          id: "start",
          kind: "run_start",
          label: "start",
          timestamp: RANGE.earliest,
        },
        {
          id: "finish",
          kind: "run_finish",
          label: "finish",
          timestamp: RANGE.latest,
        },
      ],
      resolution: "event",
      runId: "run-1",
      surfaces: [],
      txRange: RANGE,
      validRange: RANGE,
    },
    committedScope: null,
    commitPreview: vi.fn(),
    commitScope,
    effectiveScope,
    eventPoints,
    previewScope: null,
    range: RANGE,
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
      <TemporalScrubber
        labels={{
          now: "Now",
          observed: "Observed",
          simulated: "Simulated",
          slider: "Temporal cursor",
        }}
      />,
      { wrapper: Wrapper },
    ),
  };
}

function selectApril18() {
  fireEvent.change(screen.getByRole("slider", { name: "Temporal cursor" }), {
    target: { value: Date.parse("2026-04-18T00:00:00Z") },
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

    it("keeps an observation mark out of the validity and transaction coordinates", () => {
      const { commitScope } = renderScrubber({
        eventPoints: [
          {
            id: "runtime-observation",
            kind: "trace_event",
            label: "Trace observed",
            timestamp: "2026-04-17T23:00:00Z",
            txAt: null,
            validAt: null,
          },
        ],
        effectiveScope: { validAt: "2026-04-15T00:00:00Z" },
        txRange: RANGE,
      });

      selectApril18();

      expect(commitScope).toHaveBeenCalledWith({
        txAt: null,
        validAt: "2026-04-18T00:00:00.000Z",
      });
      expect(screen.getByRole("slider")).not.toHaveAttribute(
        "aria-valuetext",
        expect.stringContaining("knowledge as of"),
      );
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

      selectApril18();

      expect(commitScope).toHaveBeenCalledWith({
        txAt: "2026-04-16T00:00:00Z",
        validAt: "2026-04-19T00:00:00.000Z",
      });
    });
  });

  it("supports keyboard navigation and now action", () => {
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
    fireEvent.click(screen.getByRole("button", { name: "Now" }));
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(commitScope).toHaveBeenCalledWith(
      expect.objectContaining({ validAt: "2026-04-20T00:00:00.000Z" }),
    );
  });
});
