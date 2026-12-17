import {
  normalizeGovernanceIssues,
  resolveGovernanceBlockerProjection,
  summarizeGovernanceIssues,
} from "@/shared/lib/domain/governance";

describe("governance domain", () => {
  it("normalizes issues from mixed payload shapes", () => {
    const issues = normalizeGovernanceIssues([
      {
        code: "TRANSPORT_FAIL",
        duration_ms: "10",
        message: "Transport failed",
        pass_id: "transport",
        path: ["payload", 1, "status"],
        severity: "error",
      },
      {
        issue_code: "WARN_1",
        level: "warn",
        msg: "Warning emitted",
        path: "governance.summary",
        scope: "summary",
      },
      {
        check_id: "review",
        description: "Needs review",
        type: "notice",
      },
      {
        message: "Unknown issue",
      },
      null,
    ]);

    expect(issues).toEqual([
      {
        code: "TRANSPORT_FAIL",
        durationMs: 10,
        message: "Transport failed",
        passId: "transport",
        path: "payload.1.status",
        raw: expect.any(Object),
        severity: "error",
      },
      {
        code: "WARN_1",
        durationMs: null,
        message: "Warning emitted",
        passId: "summary",
        path: "governance.summary",
        raw: expect.any(Object),
        severity: "warn",
      },
      {
        code: "issue_3",
        durationMs: null,
        message: "Needs review",
        passId: "review",
        path: null,
        raw: expect.any(Object),
        severity: "notice",
      },
      {
        code: "issue_4",
        durationMs: null,
        message: "Unknown issue",
        passId: null,
        path: null,
        raw: expect.any(Object),
        severity: null,
      },
    ]);
  });

  it("counts opaque owner labels without merging or guessing them", () => {
    const summary = summarizeGovernanceIssues(
      normalizeGovernanceIssues([
        { message: "Blocker", severity: "fail" },
        { message: "Warning", severity: "warning" },
        { message: "Info", severity: "notice" },
        { message: "Unknown" },
      ]),
    );

    expect(summary).toEqual({
      byOwnerLabel: {
        fail: 1,
        notice: 1,
        warning: 1,
      },
      total: 4,
      unlabeled: 1,
    });
  });

  it("preserves novel severity labels as distinct owner extensions", () => {
    const [issue] = normalizeGovernanceIssues([
      { message: "Future owner label", severity: "future_owner_severity" },
    ]);

    expect(issue?.severity).toBe("future_owner_severity");
    expect(summarizeGovernanceIssues(issue ? [issue] : [])).toEqual({
      byOwnerLabel: { future_owner_severity: 1 },
      total: 1,
      unlabeled: 0,
    });
  });

  it.each([
    {
      name: "does not treat an unlinked zero as reported clear",
      value: { issue_summary: { blocker_count: 0 } },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
    {
      name: "keeps missing report references unknown despite a positive count",
      value: { issue_summary: { blocker_count: 2 } },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
    {
      name: "does not turn a numeric reference into a report identity",
      value: {
        report_ref: { artifact_id: 0, kind: "scientist.governance_report" },
        issue_summary: { blocker_count: 0 },
      },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
    {
      name: "a malformed unknown count cannot clear a report",
      value: {
        issue_summary: { blocker_count: 0, unknown_count: "0" },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: { blockerCount: null, source: "report", state: "unknown" },
    },
    {
      name: "a report without an unknown severity count cannot clear the decision",
      value: {
        issue_summary: { blocker_count: 0 },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: { blockerCount: null, source: "report", state: "unknown" },
    },
    {
      name: "accepts an explicit zero only with a typed report reference",
      value: {
        issue_summary: { blocker_count: 0, unknown_count: 0 },
        report_kind: "scientist.governance_report",
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: 0,
        source: "report",
        state: "no_blockers_reported",
      },
    },
    {
      name: "preserves a positive report blocker",
      value: {
        issue_summary: { blocker_count: 3, warning_count: 1 },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: 3,
        source: "report",
        state: "blocked",
        warningCount: 1,
      },
    },
    {
      name: "preserves positive packet fallback blockers",
      value: {
        fallback_from_decision_packet: true,
        issue_summary: { blocker_count: 2 },
      },
      expected: {
        blockerCount: 2,
        source: "packet_fallback",
        state: "blocked",
      },
    },
    {
      name: "keeps packet fallback zero unknown",
      value: {
        fallback_from_decision_packet: true,
        issue_summary: { blocker_count: 0 },
      },
      expected: {
        blockerCount: null,
        source: "packet_fallback",
        state: "unknown",
      },
    },
    {
      name: "keeps an absent summary unknown",
      value: {
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "report",
        state: "unknown",
      },
    },
    {
      name: "keeps a malformed summary unknown",
      value: {
        issue_summary: null,
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "report",
        state: "unknown",
      },
    },
    {
      name: "rejects another artifact kind as a governance report",
      value: {
        issue_summary: { blocker_count: 0 },
        report_ref: {
          artifact_id: "other-report",
          kind: "scientist.other_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
    {
      name: "rejects an inconsistent top-level report kind",
      value: {
        issue_summary: { blocker_count: 0 },
        report_kind: "scientist.other_report",
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
    {
      name: "rejects fractional counts",
      value: {
        issue_summary: { blocker_count: 1.5 },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "report",
        state: "unknown",
      },
    },
    {
      name: "rejects negative counts",
      value: {
        issue_summary: { blocker_count: -1 },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "report",
        state: "unknown",
      },
    },
    {
      name: "rejects numeric strings",
      value: {
        issue_summary: { blocker_count: "0" },
        report_ref: {
          artifact_id: "report-1",
          kind: "scientist.governance_report",
        },
      },
      expected: {
        blockerCount: null,
        source: "report",
        state: "unknown",
      },
    },
    {
      name: "rejects an empty report reference",
      value: {
        issue_summary: { blocker_count: 0 },
        report_ref: { artifact_id: "  " },
      },
      expected: {
        blockerCount: null,
        source: "unavailable",
        state: "unknown",
      },
    },
  ])("$name", ({ value, expected }) => {
    expect(resolveGovernanceBlockerProjection(value)).toMatchObject(expected);
  });
});
