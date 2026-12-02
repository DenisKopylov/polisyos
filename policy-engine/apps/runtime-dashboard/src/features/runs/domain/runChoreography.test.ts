import { buildRunChoreographyView } from "./runChoreography";

import type { RunTimelinePayload, RunWorkflowPayload } from "@/api/validators";

const timelineEvents = [
  {
    event: "parse input",
    index: 2,
    input_artifact_ids: ["request"],
    output_artifact_ids: ["manifest"],
    parent_span_id: "root",
    phase: "parse",
    span_id: "parse",
    timestamp: "2026-03-09T10:00:02Z",
  },
  {
    error_count: 1,
    event: "execute retry attempt",
    index: 3,
    metrics: { duration_ms: 900 },
    parent_span_id: "root",
    phase: "execute",
    span_id: "execute",
    timestamp: "2026-03-09T10:00:06Z",
    warning_count: 0,
  },
  {
    event: "audit packet",
    index: 4,
    phase: "audit",
    timestamp: "2026-03-09T10:00:08Z",
    warning_count: 1,
  },
  {
    event: "bootstrap",
    index: 1,
    phase: "parse",
    span_id: "root",
    timestamp: "2026-03-09T10:00:01Z",
  },
] satisfies NonNullable<RunTimelinePayload["timeline"]["events"]>;

const workflow = {
  edges: [
    {
      from_alias: "parse",
      to_alias: "execute",
    },
    {
      from_alias: "execute",
      to_alias: "audit",
    },
  ],
  nodes: [
    {
      alias: "parse",
      depth: 0,
      duration_ms: 120,
      status: "ok",
    },
    {
      alias: "execute",
      depth: 1,
      duration_ms: 900,
      status: "fail",
    },
    {
      alias: "audit",
      depth: 2,
      duration_ms: 80,
      status: "unknown",
    },
  ],
  run_id: "run-1",
  source_kind: "core_run",
  summary: {
    critical_path_duration_ms: 1100,
    edge_count: 2,
    fail_count: 1,
    max_depth: 2,
    node_count: 3,
    ok_count: 1,
    skip_count: 0,
  },
} satisfies RunWorkflowPayload["workflow"];

describe("buildRunChoreographyView", () => {
  it("orders lanes from workflow and enriches timeline events", () => {
    const view = buildRunChoreographyView({
      timelineEvents,
      workflow,
    });

    expect(view.laneOrder).toEqual(["parse", "execute", "audit"]);
    expect(view.totalEvents).toBe(4);
    expect(view.criticalPathMs).toBe(1100);
    expect(view.lanes.find((lane) => lane.id === "parse")).toMatchObject({
      retries: 0,
      status: "complete",
    });
    expect(
      view.lanes
        .find((lane) => lane.id === "parse")
        ?.events.map((event) => event.durationMs),
    ).toEqual([120, 120]);
    expect(view.lanes.find((lane) => lane.id === "execute")).toMatchObject({
      retries: 1,
      status: "blocked",
    });
    expect(
      view.lanes
        .find((lane) => lane.id === "parse")
        ?.events.some((event) => event.branch),
    ).toBe(true);
    expect(view.lanes.find((lane) => lane.id === "audit")).toMatchObject({
      status: "unknown",
    });
    expect(
      view.lanes.find((lane) => lane.id === "audit")?.events[0]?.durationMs,
    ).toBe(80);
  });

  it("keeps missing duration and unconfirmed status unknown", () => {
    const view = buildRunChoreographyView({
      timelineEvents: [
        {
          event: "transport pulse",
          index: 1,
          phase: "sse",
          timestamp: "2026-03-09T10:00:00Z",
        },
      ],
      workflow: null,
    });

    expect(view.laneOrder).toEqual(["sse"]);
    expect(view.lanes[0]).toMatchObject({
      id: "sse",
      status: "unknown",
    });
    expect(view.lanes[0]?.events[0]?.durationMs).toBeNull();
  });

  it("preserves explicit zero and partial event measurements without summing a lane", () => {
    const view = buildRunChoreographyView({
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

    expect(view.lanes[0]).toMatchObject({
      id: "worker",
      status: "unknown",
    });
    expect(view.lanes[0]).not.toHaveProperty("durationMs");
    expect(view.lanes[0]?.events.map((event) => event.durationMs)).toEqual([
      0,
      250,
      null,
    ]);
  });

  it("does not treat a legacy workflow default zero as a measured duration", () => {
    const view = buildRunChoreographyView({
      timelineEvents: [
        {
          event: "NODE_OK",
          index: 1,
          phase: "worker",
          timestamp: "2026-03-09T10:00:00Z",
        },
      ],
      workflow: {
        edges: [],
        nodes: [
          {
            alias: "worker",
            depth: 0,
            duration_ms: 0,
            status: "ok",
          },
        ],
        run_id: "run-1",
        source_kind: "core_run",
        summary: {
          critical_path_duration_ms: null,
          edge_count: 0,
          fail_count: 0,
          max_depth: 0,
          node_count: 1,
          ok_count: 1,
          skip_count: 0,
        },
      },
    });

    expect(view.lanes[0]?.events[0]).toMatchObject({
      durationMs: null,
      status: "complete",
    });
  });

  it("prefers valid event measurements and shares workflow legacy timing rules", () => {
    const view = buildRunChoreographyView({
      timelineEvents: [
        {
          event: "bound zero",
          index: 1,
          metrics: { duration_ms: 0 },
          phase: "explicit-unknown",
          timestamp: "2026-03-09T10:00:00Z",
        },
        {
          event: "event timing wins",
          index: 2,
          metrics: { duration_ms: 15 },
          phase: "measured",
          timestamp: "2026-03-09T10:00:01Z",
        },
        {
          event: "invalid event timing falls back",
          index: 3,
          metrics: { duration_ms: -1 },
          phase: "measured",
          timestamp: "2026-03-09T10:00:02Z",
        },
        {
          event: "fractional event timing falls back",
          index: 4,
          metrics: { duration_ms: 1.5 },
          phase: "measured",
          timestamp: "2026-03-09T10:00:03Z",
        },
        {
          event: "legacy zero remains unknown",
          index: 5,
          phase: "legacy-zero",
          timestamp: "2026-03-09T10:00:04Z",
        },
        {
          event: "legacy positive remains measured",
          index: 6,
          phase: "legacy-positive",
          timestamp: "2026-03-09T10:00:05Z",
        },
        {
          event: "observed workflow zero",
          index: 7,
          phase: "observed-zero",
          timestamp: "2026-03-09T10:00:06Z",
        },
      ],
      workflow: {
        edges: [],
        nodes: [
          {
            alias: "explicit-unknown",
            depth: 0,
            duration_ms: 0,
            observed_duration_ms: null,
            status: "ok",
          },
          {
            alias: "measured",
            depth: 0,
            duration_ms: 80,
            observed_duration_ms: 80,
            status: "ok",
          },
          {
            alias: "legacy-zero",
            depth: 0,
            duration_ms: 0,
            status: "ok",
          },
          {
            alias: "legacy-positive",
            depth: 0,
            duration_ms: 60,
            status: "ok",
          },
          {
            alias: "observed-zero",
            depth: 0,
            duration_ms: 0,
            observed_duration_ms: 0,
            status: "ok",
          },
        ],
        run_id: "run-1",
        source_kind: "core_run",
        summary: {
          critical_path_duration_ms: null,
          edge_count: 0,
          fail_count: 0,
          max_depth: 0,
          node_count: 5,
          ok_count: 5,
          skip_count: 0,
        },
      },
    });

    expect(
      view.lanes.find((lane) => lane.id === "explicit-unknown")?.events[0]
        ?.durationMs,
    ).toBe(0);
    expect(
      view.lanes
        .find((lane) => lane.id === "measured")
        ?.events.map((event) => event.durationMs),
    ).toEqual([15, 80, 80]);
    expect(
      view.lanes.find((lane) => lane.id === "legacy-zero")?.events[0]
        ?.durationMs,
    ).toBeNull();
    expect(
      view.lanes.find((lane) => lane.id === "legacy-positive")?.events[0]
        ?.durationMs,
    ).toBe(60);
    expect(
      view.lanes.find((lane) => lane.id === "observed-zero")?.events[0]
        ?.durationMs,
    ).toBe(0);
  });

  it("marks a lane complete only when each event has an observed successful outcome", () => {
    const view = buildRunChoreographyView({
      timelineEvents: [
        {
          event: "NODE_OK",
          index: 1,
          phase: "worker",
          timestamp: "2026-03-09T10:00:00Z",
        },
        {
          event: "request accepted",
          index: 2,
          phase: "worker",
          timestamp: "2026-03-09T10:00:01Z",
        },
      ],
      workflow: null,
    });

    expect(view.lanes[0]?.events.map((event) => event.status)).toEqual([
      "complete",
      "unknown",
    ]);
    expect(view.lanes[0]?.status).toBe("unknown");
  });
});
