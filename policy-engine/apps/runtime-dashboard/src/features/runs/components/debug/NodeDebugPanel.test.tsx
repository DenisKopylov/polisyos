import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

const { useI18nMock } = vi.hoisted(() => ({
  useI18nMock: vi.fn(),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => useI18nMock(),
}));

import NodeDebugPanel from "@/features/runs/components/debug/NodeDebugPanel";

describe("NodeDebugPanel", () => {
  beforeEach(() => {
    useI18nMock.mockReset();
    useI18nMock.mockReturnValue({
      t: (key: string, payload?: Record<string, unknown>) =>
        payload ? `${key}:${JSON.stringify(payload)}` : key,
    });
  });

  it("renders the unavailable state without debug data", () => {
    render(
      <MemoryRouter>
        <NodeDebugPanel
          debugData={null}
          nodes={[{ alias: "planner", duration_ms: 10, status: "ok" }]}
          onSelectAlias={vi.fn()}
          selectedAlias={null}
        />
      </MemoryRouter>,
    );

    expect(
      screen.getByText("panels.nodeDebug.unavailable"),
    ).toBeInTheDocument();
  });

  it("renders node details, timeline metrics, and artifact links", async () => {
    const user = userEvent.setup();
    const onSelectAlias = vi.fn();

    render(
      <MemoryRouter>
        <NodeDebugPanel
          debugData={{
            alias: "planner",
            cache_bypasses: 1,
            cache_hits: 4,
            cache_stores: 2,
            record: {
              alias: "planner",
              duration_ms: 2_300,
              error_code: "E_TIMEOUT",
              error_details: { reason: "timeout" },
              error_message: "Planner exceeded latency budget.",
              input_artifact_ids: ["artifact-input"],
              node_id: "node-1",
              output_artifact_ids: ["artifact-output"],
              status: "ok",
            },
            run_id: "run-1",
            source_kind: "core_run",
            timeline_events: [
              {
                event: "running",
                index: 1,
                metrics: { cacheHit: 3 },
                phase: "planner",
                timestamp: "2026-03-10T10:00:00Z",
              },
              {
                event: "failed",
                index: 2,
                metrics: {},
                phase: "planner",
                timestamp: "2026-03-10T10:00:30Z",
              },
              {
                event: "queued",
                index: 3,
                metrics: {},
                phase: "planner",
                timestamp: "2026-03-10T10:00:45Z",
              },
            ],
          }}
          nodes={[
            { alias: "planner", duration_ms: 10, status: "ok" },
            { alias: "judge", duration_ms: 12, status: "fail" },
          ]}
          onSelectAlias={onSelectAlias}
          selectedAlias="planner"
        />
      </MemoryRouter>,
    );

    await user.selectOptions(
      screen.getByLabelText("panels.nodeDebug.alias"),
      "judge",
    );

    expect(onSelectAlias).toHaveBeenCalledWith("judge");
    expect(screen.getByText("node-1")).toBeInTheDocument();
    expect(screen.getByText("E_TIMEOUT")).toBeInTheDocument();
    expect(
      screen.getByText("Planner exceeded latency budget."),
    ).toBeInTheDocument();
    expectArtifactLinkToPreserveSelection(
      screen.getByRole("link", { name: "artifact-input" }),
      "artifact-input",
    );
    expectArtifactLinkToPreserveSelection(
      screen.getByRole("link", { name: "artifact-output" }),
      "artifact-output",
    );
    expect(screen.getByText("running")).toBeInTheDocument();
    expect(screen.getByText("failed")).toBeInTheDocument();
    expect(screen.getByText("queued")).toBeInTheDocument();
    expect(screen.getByText(/"cacheHit": 3/)).toBeInTheDocument();
    expect(screen.getByText(/"reason": "timeout"/)).toBeInTheDocument();
  });

  it.each([
    {
      expected: "common.unknown",
      name: "legacy zero stays unmeasured",
      record: { duration_ms: 0 },
    },
    {
      expected: "75 ms",
      name: "legacy positive duration remains readable",
      record: { duration_ms: 75 },
    },
    {
      expected: "common.unknown",
      name: "explicitly unmeasured duration does not fall back to legacy data",
      record: { duration_ms: 75, observed_duration_ms: null },
    },
    {
      expected: "0 ms",
      name: "actual observed zero stays distinct from unknown",
      record: { duration_ms: 0, observed_duration_ms: 0 },
    },
    {
      expected: "40 ms",
      name: "observed positive duration takes precedence",
      record: { duration_ms: 75, observed_duration_ms: 40 },
    },
  ])("$name", ({ expected, record }) => {
    render(
      <MemoryRouter>
        <NodeDebugPanel
          debugData={{
            alias: "planner",
            cache_bypasses: 0,
            cache_hits: 0,
            cache_stores: 0,
            record: {
              alias: "planner",
              input_artifact_ids: [],
              node_id: "node-1",
              output_artifact_ids: [],
              status: "ok",
              ...record,
            },
            run_id: "run-1",
            source_kind: "core_run",
            timeline_events: [],
          }}
          nodes={[{ alias: "planner", duration_ms: 0, status: "ok" }]}
          onSelectAlias={vi.fn()}
          selectedAlias="planner"
        />
      </MemoryRouter>,
    );

    expect(screen.getByText(expected)).toBeInTheDocument();
  });

  it("maps generated node status but never infers authority from open timeline event labels", () => {
    render(
      <MemoryRouter>
        <NodeDebugPanel
          debugData={{
            alias: "planner",
            cache_bypasses: 0,
            cache_hits: 0,
            cache_stores: 0,
            record: {
              alias: "planner",
              duration_ms: 12,
              input_artifact_ids: [],
              node_id: "node-owner-bound",
              output_artifact_ids: [],
              status: "ok",
            },
            run_id: "run-opaque",
            source_kind: "core_run",
            timeline_events: [
              {
                event: "failed",
                index: 1,
                metrics: {},
                phase: "producer-extension",
                timestamp: "2026-03-10T10:00:00Z",
              },
              {
                event: "completed_future",
                index: 2,
                metrics: {},
                phase: "producer-extension",
                timestamp: "2026-03-10T10:00:01Z",
              },
            ],
          }}
          nodes={[{ alias: "planner", duration_ms: 12, status: "ok" }]}
          onSelectAlias={vi.fn()}
          selectedAlias="planner"
        />
      </MemoryRouter>,
    );

    expect(screen.getByText("ok")).toHaveClass(
      "text-[var(--color-status-approved)]",
    );
    expect(screen.getByText("failed")).toHaveClass("bg-white/65", "text-muted");
    expect(screen.getByText("completed_future")).toHaveClass(
      "bg-white/65",
      "text-muted",
    );
  });
});

function expectArtifactLinkToPreserveSelection(
  link: HTMLElement,
  artifactId: string,
) {
  const href = new URL(link.getAttribute("href") ?? "", window.location.origin);

  expect(href.pathname).toBe(`/artifacts/${artifactId}`);
  expect(href.searchParams.get("tab")).toBe("content");
  expect(JSON.parse(href.searchParams.get("artifactRefKey") ?? "null")).toEqual(
    [artifactId, null, null, null],
  );
}
