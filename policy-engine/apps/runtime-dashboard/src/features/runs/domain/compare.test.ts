import {
  buildAuditTrail,
  buildRunComparison,
  buildRunDeckSnapshot,
  buildRunReportSnapshot,
} from "./compare";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";
import { resolveGovernanceBlockerProjection } from "@/shared/lib/domain/governance";

const score = (point: number | null) =>
  untracedDecisionQuantity({ metricId: "test.decision_score", point });

const traceError = (message: string, timestamp: string | null) => ({
  code: "trace.error",
  message,
  source: "trace" as const,
  timestamp,
});

describe("run comparison helpers", () => {
  it("builds comparison rows from two summaries", () => {
    const baseSummary = {
      decisionScore: score(0.52),
      blockerCount: 2,
      artifactRefs: [{ artifact_id: "a-1" }],
      evidenceContext: {
        fetchPlans: [{ planId: "p-1" }],
        promotionCandidates: [],
      },
    } as never;
    const targetSummary = {
      decisionScore: score(0.74),
      blockerCount: 1,
      artifactRefs: [{ artifact_id: "a-1" }, { artifact_id: "a-2" }],
      evidenceContext: {
        fetchPlans: [{ planId: "p-1" }, { planId: "p-2" }],
        promotionCandidates: [{ promotionId: "pr-1" }],
      },
    } as never;

    expect(buildRunComparison(baseSummary, targetSummary)).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ label: "Decision score", delta: "+0.22" }),
        expect.objectContaining({ label: "Governance blockers", delta: "-1" }),
      ]),
    );
  });

  it.each([
    {
      encoding: "a later wall time for the earlier instant",
      timestamp: "2026-03-09T10:05:00+02:00",
      diagnosticOrder: ["Provider timeout", "Data warning"],
    },
    {
      encoding: "the same earlier instant in UTC",
      timestamp: "2026-03-09T08:05:00Z",
      diagnosticOrder: ["Provider timeout", "Data warning"],
    },
    {
      encoding: "a later instant with an earlier wall time",
      timestamp: "2026-03-09T03:20:00-05:00",
      diagnosticOrder: ["Data warning", "Provider timeout"],
    },
  ])(
    "orders the audit and selects the deck fallback with $encoding",
    ({ timestamp, diagnosticOrder }) => {
      const auditTrail = buildAuditTrail({
        errors: [
          traceError("Data warning", timestamp),
          traceError("Provider timeout", "2026-03-09T08:15:00Z"),
        ],
        governanceIssues: [],
        timelineEvents: [
          {
            index: 1,
            event: "finished",
            phase: "evaluate",
            timestamp: "2026-03-09T08:25:00Z",
          },
        ],
      });
      const summary = {
        artifactRefs: [],
        decisionScore: score(null),
        governanceIssues: [],
        transportStatus: "live",
      } as never;
      const deck = buildRunDeckSnapshot(summary, auditTrail, (key) => key);
      const uncertainty = `${diagnosticOrder[0]}: trace`;

      expect(deck.report.mainUncertainty).toBe(uncertainty);
      expect(deck.tradeoff.reviewContext).toContain(
        `Main uncertainty: ${uncertainty}`,
      );
      expect(auditTrail.map((entry) => entry.title)).toEqual([
        "finished",
        ...diagnosticOrder,
      ]);
      expect(
        auditTrail.find((entry) => entry.title === "Data warning")?.timestamp,
      ).toBe(timestamp);
    },
  );

  it("orders sub-millisecond events and preserves source order for equal instants", () => {
    const entries = buildAuditTrail({
      errors: [
        traceError("Earlier", "2026-03-09T08:15:00.123400Z"),
        traceError("First at instant", "2026-03-09T08:15:00.123450Z"),
        traceError("Second at instant", "2026-03-09T10:15:00.12345+02:00"),
      ],
      governanceIssues: [],
      timelineEvents: [],
    });

    expect(entries.map((entry) => entry.title)).toEqual([
      "First at instant",
      "Second at instant",
      "Earlier",
    ]);
  });

  it("preserves undated entry order after entries with established instants", () => {
    const errors = [
      traceError("Naive", "2026-03-09T23:15:00"),
      traceError("Missing", null),
      traceError("Invalid", "2026-02-30T08:20:00Z"),
      traceError("Unknown", "unknown"),
      traceError("Dated", "2026-02-01T08:15:00Z"),
    ];
    const entries = buildAuditTrail({
      errors,
      governanceIssues: [],
      timelineEvents: [],
    });

    expect(entries.map((entry) => [entry.title, entry.timestamp])).toEqual([
      ["Dated", "2026-02-01T08:15:00Z"],
      ["Naive", "2026-03-09T23:15:00"],
      ["Missing", null],
      ["Invalid", "2026-02-30T08:20:00Z"],
      ["Unknown", "unknown"],
    ]);
  });

  it("orders audit entries while keeping local presentation out of recorded state", () => {
    const entries = buildAuditTrail({
      governanceIssues: [
        {
          code: "g-1",
          message: "Blocked",
          severity: "blocker",
          passId: "governance",
          path: null,
          durationMs: null,
          raw: {},
        },
      ],
      errors: [
        {
          code: "err-1",
          message: "Crash",
          source: "trace",
          timestamp: "2026-03-09T10:00:00Z",
          details: {},
          node_alias: null,
        },
      ] as never,
      timelineEvents: [
        {
          index: 1,
          event: "started",
          phase: "prepare",
          timestamp: "2026-03-09T09:00:00Z",
        },
      ] as never,
    });

    expect(entries[0]).toEqual(
      expect.objectContaining({
        ownerLabel: "err-1",
        recordedState: null,
        source: "runtime",
      }),
    );
    expect(entries.find((entry) => entry.source === "timeline")).toEqual(
      expect.objectContaining({ recordedState: "started" }),
    );
    expect(entries[1]).toEqual(expect.objectContaining({ source: "timeline" }));
    expect(entries[2]).toEqual(
      expect.objectContaining({
        ownerLabel: "blocker",
        recordedState: null,
        source: "governance",
      }),
    );
  });

  it("withholds a blocker delta when either report count is unknown", () => {
    const baseSummary = {
      artifactRefs: [],
      blockerCount: null,
      decisionScore: score(0.5),
    } as never;
    const targetSummary = {
      artifactRefs: [],
      blockerCount: 2,
      decisionScore: score(0.6),
    } as never;

    expect(buildRunComparison(baseSummary, targetSummary)).toContainEqual({
      base: "Unknown",
      delta: "unavailable",
      label: "Governance blockers",
      target: "2",
    });
  });

  it("builds typed report and deck snapshots from a run summary", () => {
    const summary = {
      artifactRefs: [{ artifact_id: "artifact-1", kind: "decision_card" }],
      blockerCount: 1,
      decisionHeadline: "Reject with conditions",
      decisionScore: score(0.81),
      decisionView: {
        confidence: "HIGH",
        verdict: "REJECT",
      },
      evidenceContext: {
        fetchPlans: [{ planId: "plan-1" }],
        promotionCandidates: [{ promotionId: "promotion-1" }],
      },
      governanceIssues: [],
      impactRows: [{ display: "+2.4", label: "Coverage", value: 2.4 }],
      pipeline: {
        evaluator: { verdict: "APPROVE" },
      },
      primaryIssue: { message: "Pending legal confirmation" },
      run: {
        run_id: "run-1",
        source_kind: "core_run",
        status: "completed",
      },
      selectedNeed: {
        granularity: "monthly",
        metric: "Inflation",
        needId: "need-1",
        timeEnd: "2025",
        timeStart: "2022",
      },
      selectedPlan: {
        connectorId: "world-bank",
        datasetId: "inflation",
        matchedNeedIds: ["need-1"],
        planId: "plan-1",
        sourceLane: "core",
      },
      selectedPromotion: {
        confidence: 0.82,
        connectorId: "world-bank",
        datasetId: "inflation",
        promotionId: "promotion-1",
        sourceLane: "promotion",
        status: "pending",
      },
      transportStatus: "live",
    } as never;

    const auditTrail = buildAuditTrail({
      errors: [traceError("Runtime diagnostic", "2026-03-09T10:00:00Z")],
      governanceIssues: [],
      timelineEvents: [],
    });
    const report = buildRunReportSnapshot(summary, auditTrail);
    const deck = buildRunDeckSnapshot(summary, auditTrail, (key) => key);

    expect(report).toMatchObject({
      decisionConfidence: "HIGH",
      mainUncertainty: "Pending legal confirmation",
      primaryVerdict: "REJECT",
      runId: "run-1",
    });
    expect(deck.verdict.verdict).toBe("REJECT");
    expect(deck.cover.title).toContain("run-1");
    expect(deck.metrics.cards).toHaveLength(4);
    expect(deck.evidence.provenance).toContain("world-bank");

    expect(deck.report).toEqual(report);
    const revised = {
      ...(summary as unknown as Record<string, unknown>),
      artifactRefs: [],
      decisionHeadline: "Do not release the grant",
      primaryIssue: { message: "Mandate withdrawn" },
    } as never;
    const revisedDeck = buildRunDeckSnapshot(revised, [], (key) => key);
    expect(revisedDeck.report).toEqual(buildRunReportSnapshot(revised, []));
    expect(revisedDeck.report.runId).toBe(deck.report.runId);
    expect(revisedDeck.verdict.headline).toBe("Do not release the grant");
    expect(revisedDeck.tradeoff.reviewContext).toContain(
      "Main uncertainty: Mandate withdrawn",
    );
    expect(revisedDeck.tradeoff.supportingContext).toContain(
      "No artifact references are available for review.",
    );
    expect(revisedDeck.report.artifactRefs).toEqual([]);
    expect(deck.report.artifactRefs).toEqual([
      { artifact_id: "artifact-1", kind: "decision_card" },
    ]);
    expect(deck.verdict.headline).toBe("Reject with conditions");

    const unknownDeck = buildRunDeckSnapshot(
      {
        ...(summary as unknown as Record<string, unknown>),
        decisionScore: score(null),
      } as never,
      [],
      (key) => key,
    );
    expect(
      unknownDeck.metrics.cards.find((card) => card.label === "Decision score"),
    ).not.toHaveProperty("tone");
  });

  it("keeps owner decision and impact labels opaque without minting a deck recommendation", () => {
    const summary = {
      artifactRefs: [],
      blockerCount: 0,
      decisionHeadline: "Owner-authored headline",
      decisionScore: score(0.93),
      decisionView: {
        confidence: "future_confidence_label",
        generatedAt: "2026-03-09T10:00:00Z",
        verdict: "future_verdict_label",
      },
      evidenceContext: { fetchPlans: [], promotionCandidates: [] },
      governanceIssues: [],
      impactRows: [
        { display: "+2.4 owner units", label: "Owner impact", value: 2.4 },
      ],
      pipeline: { evaluator: { verdict: null } },
      run: {
        run_id: "run-owner-labels",
        source_kind: "core_run",
        status: "future_terminal_label",
      },
      transportStatus: "future_transport_label",
    } as never;

    const report = buildRunReportSnapshot(summary, []);
    const deck = buildRunDeckSnapshot(summary, [], (key) => key);

    expect(report.impactOwnerLabels).toEqual([
      {
        label: "Owner impact",
        ownerLabel: "+2.4 owner units",
      },
    ]);
    expect(report.impactRows).toEqual([]);
    expect(deck.verdict).toMatchObject({
      confidence: "future_confidence_label",
      status: "future_terminal_label",
      verdict: "future_verdict_label",
    });
    expect(
      deck.metrics.cards.find((card) => card.label === "Impact delta"),
    ).toMatchObject({
      kind: "text",
      value: "+2.4 owner units",
    });
    expect(deck.metrics.cards.every((card) => !("tone" in card))).toBe(true);
    expect(
      JSON.stringify({ close: deck.close, tradeoff: deck.tradeoff }),
    ).not.toMatch(/\b(?:ratify|hold|recommendation)\b/iu);
  });

  it("keeps a missing packet verdict and absent governance report unknown", () => {
    const governanceBlockerProjection = resolveGovernanceBlockerProjection({
      issue_summary: { blocker_count: 0 },
    });
    const summary = {
      artifactRefs: [],
      blockerCount: governanceBlockerProjection.blockerCount,
      governanceBlockerProjection,
      decisionHeadline: "Unknown owner decision",
      decisionScore: score(null),
      decisionView: null,
      evidenceContext: { fetchPlans: [], promotionCandidates: [] },
      governanceIssues: [],
      impactRows: [],
      pipeline: { evaluator: { verdict: "APPROVE" } },
      run: {
        run_id: "run-status-only",
        source_kind: "core_run",
        status: "completed",
      },
      transportStatus: "live",
    } as never;

    const report = buildRunReportSnapshot(summary, []);
    const deck = buildRunDeckSnapshot(summary, [], (key) => key);

    expect(report.primaryVerdict).toBeNull();
    expect(report.decisionHeadline).toBe("Unknown owner decision");
    expect(deck.verdict).toMatchObject({
      blockers: "panels.governance.blockerStatus.reportUnavailable",
      headline: "Unknown owner decision",
      verdict: "Unknown",
    });
    expect(report.blockerCount).toBeNull();
    expect(
      deck.metrics.cards.find((card) => card.label === "Blocker state"),
    ).toMatchObject({
      kind: "text",
      value: "panels.governance.blockerStatus.reportUnavailable",
    });
  });
});
