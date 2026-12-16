import {
  asArray,
  asNumber,
  asRecord,
  asString,
  toDisplayLabel,
} from "../parsing";

export type GovernanceIssueView = {
  code: string;
  message: string;
  severity: string | null;
  passId: string | null;
  path: string | null;
  durationMs: number | null;
  raw: Record<string, unknown>;
};

export type GovernanceSummary = {
  byOwnerLabel: Record<string, number>;
  total: number;
  unlabeled: number;
};

export type GovernanceBlockerState =
  | "unknown"
  | "no_blockers_reported"
  | "blocked";

export type GovernanceBlockerSource =
  | "unavailable"
  | "report"
  | "packet_fallback";

export type GovernanceBlockerProjection = {
  blockerCount: number | null;
  infoCount: number | null;
  source: GovernanceBlockerSource;
  state: GovernanceBlockerState;
  unknownCount: number | null;
  warningCount: number | null;
};

function nonNegativeInteger(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : null;
}

/**
 * Resolve the report-backed blocker state without converting missing data to zero.
 *
 * A linked report may establish zero only without unclassified findings. Positive counts
 * remain blocking when the runtime identifies a decision-packet fallback.
 */
export function resolveGovernanceBlockerProjection(
  value: unknown,
): GovernanceBlockerProjection {
  const payload = asRecord(value);
  const reportRef = asRecord(payload?.report_ref);
  const artifactId = reportRef?.artifact_id;
  const governanceReportKind = "scientist.governance_report";
  const reportKindIsConsistent =
    payload === null ||
    !Object.hasOwn(payload, "report_kind") ||
    payload.report_kind === governanceReportKind;
  const hasReport =
    typeof artifactId === "string" &&
    artifactId.trim().length > 0 &&
    reportRef?.kind === governanceReportKind &&
    reportKindIsConsistent;
  const packetFallback = payload?.fallback_from_decision_packet === true;
  const source: GovernanceBlockerSource = packetFallback
    ? "packet_fallback"
    : hasReport
      ? "report"
      : "unavailable";
  const issueSummary = asRecord(payload?.issue_summary);
  const reportedBlockerCount = nonNegativeInteger(issueSummary?.blocker_count);

  let state: GovernanceBlockerState = "unknown";
  let blockerCount: number | null = null;
  if (reportedBlockerCount !== null) {
    if (reportedBlockerCount > 0 && source !== "unavailable") {
      state = "blocked";
      blockerCount = reportedBlockerCount;
    } else if (
      reportedBlockerCount === 0 &&
      source === "report" &&
      issueSummary !== null &&
      (!Object.hasOwn(issueSummary, "unknown_count") ||
        issueSummary.unknown_count === 0)
    ) {
      state = "no_blockers_reported";
      blockerCount = 0;
    }
  }

  const countWhenSourced = (count: unknown) =>
    source === "unavailable" ? null : nonNegativeInteger(count);

  return {
    blockerCount,
    infoCount: countWhenSourced(issueSummary?.info_count),
    source,
    state,
    unknownCount: countWhenSourced(issueSummary?.unknown_count),
    warningCount: countWhenSourced(issueSummary?.warning_count),
  };
}

function readPath(issue: Record<string, unknown>): string | null {
  const directPath = asString(issue.path);
  if (directPath) {
    return directPath;
  }

  const pathArray = asArray(issue.path);
  if (pathArray.length > 0) {
    const path = pathArray
      .map((part) => asString(part) ?? String(part))
      .filter((part) => part.length > 0)
      .join(".");
    return path.length > 0 ? path : null;
  }

  return null;
}

export function normalizeGovernanceIssues(
  value: unknown,
): GovernanceIssueView[] {
  return asArray(value)
    .map((item, index) => {
      const issue = asRecord(item);
      if (!issue) {
        return null;
      }

      const code =
        asString(issue.code) ??
        asString(issue.issue_code) ??
        `issue_${index + 1}`;
      const message =
        asString(issue.message) ??
        asString(issue.msg) ??
        asString(issue.description) ??
        toDisplayLabel(code);
      const severity =
        asString(issue.severity) ??
        asString(issue.level) ??
        asString(issue.type);

      const passId =
        asString(issue.pass_id) ??
        asString(issue.check_id) ??
        asString(issue.stage) ??
        asString(issue.scope);

      return {
        code,
        message,
        severity,
        passId,
        path: readPath(issue),
        durationMs: asNumber(issue.duration_ms),
        raw: issue,
      };
    })
    .filter((item): item is GovernanceIssueView => item !== null);
}

export function summarizeGovernanceIssues(
  issues: GovernanceIssueView[],
): GovernanceSummary {
  const byOwnerLabel: Record<string, number> = {};
  let unlabeled = 0;
  for (const issue of issues) {
    if (issue.severity === null) {
      unlabeled += 1;
      continue;
    }
    byOwnerLabel[issue.severity] = (byOwnerLabel[issue.severity] ?? 0) + 1;
  }
  return { byOwnerLabel, total: issues.length, unlabeled };
}
