import { render, screen } from "@testing-library/react";

import type { RunChoreographyView } from "@/features/runs/domain/runChoreography";
import { buildRunChoreographyView } from "@/features/runs/domain/runChoreography";

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ t: (key: string) => key }),
}));

vi.mock("@/shared/lib/utils", () => ({
  cn: (...values: unknown[]) => values.filter(Boolean).join(" "),
  formatDate: (value: string) => value,
  formatDuration: (value: number | null | undefined) =>
    value == null ? "-" : `${value} ms`,
  formatNumber: (value: number) => String(value),
}));

import { RunChoreographyPanel } from "@/features/runs/components/RunChoreographyPanel";

describe("RunChoreographyPanel timing and outcome presentation", () => {
  it("shows measured zero, partial timing, and unknown outcome without summing a lane", () => {
    const view: RunChoreographyView = buildRunChoreographyView({
      timelineEvents: [
        {
          event: "zero measurement",
          index: 1,
          metrics: { duration_ms: 0 },
          phase: "worker",
          timestamp: "2026-03-09T10:00:00Z",
        },
        {
          event: "measured step",
          index: 2,
          metrics: { duration_ms: 250 },
          phase: "worker",
          timestamp: "2026-03-09T10:00:01Z",
        },
        {
          event: "unmeasured step",
          index: 3,
          phase: "worker",
          timestamp: "2026-03-09T10:00:02Z",
        },
      ],
      workflow: null,
    });

    render(<RunChoreographyPanel view={view} />);

    const panel = screen.getByTestId("run-choreography-panel");
    expect(panel).toHaveTextContent("0 ms");
    expect(panel).toHaveTextContent("250 ms");
    expect(screen.getAllByText("common.unknown")).toHaveLength(2);
    expect(panel).not.toHaveTextContent("400 ms");
    expect(screen.getByText("unknown")).toHaveClass(
      "bg-white/65",
      "text-muted",
    );
    expect(screen.queryByText("complete")).not.toBeInTheDocument();
  });
});
