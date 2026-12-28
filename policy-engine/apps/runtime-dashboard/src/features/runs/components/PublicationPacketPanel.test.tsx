import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { DecisionCardViewModel } from "@/shared/lib/domain/decision";
import type { RunEvidenceContext } from "@/shared/lib/domain/evidence";
import type { GovernanceIssueView } from "@/shared/lib/domain/governance";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";
import {
  epochNonreceipt,
  type EpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import {
  epochStalenessAbsenceFixture,
  epochStalenessPositiveFixture,
} from "@/test/fixtures/epochStaleness";
import { renderWithProviders } from "@/test/render";
import type { PolicyDesignCaseProjection } from "@polisyos/runtime-api-client";

import { admitEpochStalenessResponseBytes } from "../domain/epochStaleness";
import {
  buildPublicDecisionPacket as buildPublicDecisionPacketRaw,
  type PublicDecisionPacketInput,
} from "../domain/publicationPacket";
import { epochSemanticsFromProjection } from "./EpochStalenessView";
import { PublicationPacketPanel } from "./PublicationPacketPanel";

type PacketTestInput = Omit<PublicDecisionPacketInput, "epochSemantics"> & {
  epochSemantics?: EpochSemantics;
};

function buildPublicDecisionPacket(input: PacketTestInput) {
  return buildPublicDecisionPacketRaw({
    ...input,
    epochSemantics: input.epochSemantics ?? epochNonreceipt(),
  });
}

const baseDecisionView: DecisionCardViewModel = {
  confidence: "HIGH",
  diagnosticsBadges: [],
  distributional: null,
  generatedAt: "2026-05-19T10:00:00.000Z",
  interventionCount: 1,
  issues: {
    blockedPasses: [],
    blockerCount: 0,
    infoCount: 0,
    warningCount: 0,
  },
  keyMetrics: [
    {
      ciLevel: 0.95,
      ciLower: 0.8,
      ciUpper: 1.4,
      formatted: "+1.20",
      name: "Outcome",
      unit: "%",
      value: 1.2,
    },
  ],
  metricComparisons: [],
  metricValidationFamilyAdjustment: null,
  policySummary: "Approve with published safeguards.",
  runId: "trust-framing-run",
  sourceKind: "decision_packet",
  totalDurationMs: 1200,
  verdict: "APPROVE",
};

const tracedEvidenceContext: RunEvidenceContext = {
  dataNeeds: [],
  dataSnapshotRef: {
    artifact_id: "snapshot-traced",
    kind: "data_snapshot",
  },
  dataViewRequestProfileStatus: "not_established",
  dataViewRequestRef: null,
  fabricRetrievalTraceRef: null,
  materializationRefs: {},
  productionDataEvidenceContext: {},
  evidenceBundleRef: {
    artifact_id: "bundle-traced",
    kind: "evidence_bundle",
  },
  executionPlanRef: null,
  fetchPlans: [],
  inputBindingsRef: {
    artifact_id: "bindings-traced",
    kind: "input_bindings",
  },
  promotionCandidates: [],
  relatedArtifacts: [],
  runId: "trust-framing-run",
  sourceKind: "core_run",
  warnings: [],
};

function ownerProjection(primaryState: string): PolicyDesignCaseProjection {
  return {
    audience: "public",
    audit_refs: [],
    authoritative_for: [],
    capability_reality_state: "implemented",
    contested_records: [],
    contract_verification_refs: [],
    contract_verification_status: "not_verified",
    deficit_register: [],
    labels: [],
    may_be_used_for: [],
    omission_manifest: [],
    participation_requirements: [],
    projection_gaps: [],
    redacted: false,
    schema_version: "policyos.runtime.policy_design_case.projection.v1",
    authority_role: "projection_only",
    closeout_truth: {
      blocker_codes: [],
      blockers: [],
      can_closeout: false,
      contested_state: "not_contested",
      limitation_codes: [],
      omission_codes: [],
      status: "owner-limited",
      verdict: "owner-contested",
    },
    evidence_class: "owner-extension",
    generated_at: "2026-05-19T10:00:00.000Z",
    may_not_be_used_for: ["scorecard_authority"],
    primary_state: primaryState,
    projection_policy: "reads_policy_design_case_only",
    provenance_kind: "runtime_projection",
    states: [primaryState],
    surface: "public_decision",
  };
}

function governanceIssue(): GovernanceIssueView {
  return {
    code: "public_rebuttal",
    durationMs: 10,
    message: "Public rebuttal remains open.",
    passId: "governance-pass",
    path: null,
    raw: {},
    severity: "warning",
  };
}

describe("PublicationPacketPanel trust framing", () => {
  it("keeps all metrics available through explicit explanation pages", () => {
    const metrics = Array.from({ length: 5 }, (_, index) => ({
      ciLevel: null,
      ciLower: null,
      ciUpper: null,
      formatted: String(index + 1),
      name: index === 4 ? "Critical legal restriction" : `Outcome ${index + 1}`,
      unit: "",
      value: index + 1,
    }));
    const packet = buildPublicDecisionPacket({
      decisionView: { ...baseDecisionView, keyMetrics: metrics },
      runId: "run-five-metrics",
    });

    expect(packet.deterministicExplanations).toHaveLength(5);
    renderWithProviders(<PublicationPacketPanel packet={packet} />);

    expect(
      screen.getByTestId("deterministic-explanation-range"),
    ).toHaveTextContent("Showing 1–4 of 5 metrics");
    expect(
      screen.queryByText("Critical legal restriction is 5 because"),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Next metrics" }));

    expect(
      screen.getByTestId("deterministic-explanation-range"),
    ).toHaveTextContent("Showing 5–5 of 5 metrics");
    expect(
      screen.getByText(/Critical legal restriction is 5 because/u),
    ).toBeVisible();
  });

  it("keeps the packet and issuance when the owner epoch becomes unestablished", async () => {
    const runId = "R_core_api_001";
    const input = {
      decisionView: { ...baseDecisionView, runId },
      evidenceContext: { ...tracedEvidenceContext, runId },
      runId,
    };
    const [current, refused] = await Promise.all(
      [epochStalenessPositiveFixture(), epochStalenessAbsenceFixture()].map(
        async (fixture) => {
          const bytes = new TextEncoder().encode(JSON.stringify(fixture));
          const { response } = await admitEpochStalenessResponseBytes(bytes);
          return response.projection;
        },
      ),
    );
    expect(current.run_id).toBe(runId);
    expect(refused.run_id).toBe(runId);
    const { rerender } = renderWithProviders(
      <PublicationPacketPanel
        packet={buildPublicDecisionPacket({
          ...input,
          epochSemantics: epochSemanticsFromProjection(current),
        })}
        publicMode
      />,
    );
    const shell = screen.getByTestId("publication-packet-panel");
    const summary = within(shell).getByTestId("signed-public-summary");
    const time = within(shell).getByTestId("signed-epoch-semantics");
    const clock = within(time);
    const epochRef = "sha256:" + "c".repeat(64);
    const ownerAsOf = "2026-02-11T12:00:00Z";
    const packetClocks = {
      "payload-as-of": "2026-05-19T10:00:00.000Z",
      "valid-at": "unknown",
      "tx-at": "unknown",
    };
    function expectClockValues(values: Record<string, string>) {
      for (const [field, value] of Object.entries(values)) {
        expect(clock.getByTestId(`time-semantics-${field}`)).toHaveTextContent(
          value,
        );
      }
    }

    expect(summary).toHaveTextContent("Approve with published safeguards.");
    expectClockValues({
      ...packetClocks,
      "epoch-status": "current",
      epoch: epochRef,
      "as-of": ownerAsOf,
      validity: "Active",
    });

    rerender(
      <PublicationPacketPanel
        packet={buildPublicDecisionPacket({
          ...input,
          epochSemantics: epochSemanticsFromProjection(refused),
        })}
        publicMode
      />,
    );

    expect(screen.getByTestId("publication-packet-panel")).toBe(shell);
    expect(within(shell).getByTestId("signed-public-summary")).toBe(summary);
    expect(summary).toHaveTextContent("Approve with published safeguards.");
    expect(within(shell).getByTestId("publication-unverified")).toBeVisible();
    expect(within(shell).getByTestId("signed-epoch-semantics")).toBe(time);
    expectClockValues({
      ...packetClocks,
      "epoch-status": "not established",
      epoch: "Epoch not established",
      "as-of": "Time not established by the owner",
      validity: "not established",
    });
    expect(clock.queryByText(epochRef)).not.toBeInTheDocument();
    expect(clock.queryByText(ownerAsOf)).not.toBeInTheDocument();
    expect(clock.queryByText("Active")).not.toBeInTheDocument();
    expect(clock.getByTestId("time-semantics-as-of")).toHaveAttribute(
      "data-raw-value",
      "owner_time_not_established",
    );
  });

  it("preserves a novel confidence label without minting a trust scenario", () => {
    const packet = buildPublicDecisionPacket({
      decisionView: {
        ...baseDecisionView,
        confidence: "future-owner-confidence",
      },
      evidenceContext: tracedEvidenceContext,
      runId: "opaque-confidence",
    });

    renderWithProviders(<PublicationPacketPanel packet={packet} publicMode />);

    expect(screen.getByText("future-owner-confidence")).toBeVisible();
    expect(
      screen.queryByTestId("trust-framing-low_confidence"),
    ).not.toBeInTheDocument();
    expect(packet.trustFraming.scenarioCaveats).toEqual([]);
  });

  it("renders an opaque owner projection state without a local trust scenario", () => {
    const packet = buildPublicDecisionPacket({
      decisionView: baseDecisionView,
      evidenceContext: tracedEvidenceContext,
      policyDesignCaseProjection: ownerProjection("future_owner_state"),
      runId: "opaque-owner-state",
    });

    renderWithProviders(<PublicationPacketPanel packet={packet} publicMode />);

    expect(
      screen.getByTestId("publication-projection-semantics"),
    ).toHaveTextContent("future_owner_state");
    expect(packet.trustFraming.scenarioCaveats).toEqual([]);
  });

  it.each([
    { context: null, label: "no evidence context" },
    {
      context: {
        ...tracedEvidenceContext,
        dataNeeds: [
          {
            geography: "Planned region",
            granularity: "monthly",
            matchedPlanIds: ["plan-1", "plan-2"],
            metric: "income",
            needId: "coverage-need",
            notes: [],
            purpose: "publication",
            qualityMin: 0.9,
            timeEnd: null,
            timeStart: null,
          },
        ],
      },
      label: "plan thresholds and matching IDs",
    },
  ])("shows unavailable coverage with $label", ({ context }) => {
    const packet = buildPublicDecisionPacket({
      decisionView: baseDecisionView,
      evidenceContext: context,
      policyDesignCaseProjection: ownerProjection("owner_review_required"),
      runId: "coverage-preview",
    });

    renderWithProviders(<PublicationPacketPanel packet={packet} publicMode />);

    const coverage = within(screen.getByTestId("coverage-caveat-panel"));
    expect(coverage.getByText("Unavailable")).toHaveAttribute(
      "data-interaction-state",
      "unavailable",
    );
    const coverageNote = coverage.getByText(
      "Source coverage has not been materialized yet.",
    );
    expect(coverageNote).toBeVisible();
    expect(coverageNote).toHaveClass("text-muted-foreground");
    expect(coverage.queryByText(/^(?:0|0[.,]\d+)$/u)).not.toBeInTheDocument();
    expect(coverage.queryByText("Planned region")).not.toBeInTheDocument();
    const argument = within(screen.getByTestId("argument-map-panel"));
    expect(argument.getByText("Finding verification")).toBeVisible();
    expect(argument.getByText("Not established")).toBeVisible();
    expect(argument.getByText("Preview grounds")).toBeVisible();
    expect(screen.getByTestId("publication-unverified")).toBeVisible();
    expect(
      screen.getByTestId("publication-projection-semantics"),
    ).toHaveTextContent("owner_review_required");
  });

  it("renders missing threshold evaluation as unavailable instead of measured zeros", () => {
    const packet = buildPublicDecisionPacket({
      decisionView: baseDecisionView,
      evidenceContext: tracedEvidenceContext,
      runId: "threshold-unavailable",
    });

    renderWithProviders(<PublicationPacketPanel packet={packet} publicMode />, {
      initialEntries: ["/runs/preview/overview"],
    });

    const thresholdPanel = screen.getByTestId("threshold-contract-panel");

    expect(
      within(thresholdPanel).getByTestId("threshold-evaluation-unavailable"),
    ).toHaveTextContent("Unknown");
    expect(
      within(thresholdPanel).queryByTestId("threshold-near-count"),
    ).not.toBeInTheDocument();
    expect(
      within(thresholdPanel).queryByTestId("threshold-above-count"),
    ).not.toBeInTheDocument();
    expect(
      within(thresholdPanel).queryByTestId("threshold-below-count"),
    ).not.toBeInTheDocument();
  });

  it.each([
    {
      evidenceContext: tracedEvidenceContext,
      governanceIssues: [governanceIssue()],
      label: "issues-and-refs",
    },
    {
      evidenceContext: null,
      governanceIssues: [],
      label: "no-issues-or-refs",
    },
  ])(
    "renders an unsigned preview without a publication link for $label",
    ({ evidenceContext, governanceIssues, label }) => {
      const packet = buildPublicDecisionPacket({
        decisionView: baseDecisionView,
        evidenceContext,
        governanceIssues,
        runId: `integrity-framing-${label}`,
      });

      renderWithProviders(<PublicationPacketPanel packet={packet} />, {
        initialEntries: ["/runs/preview/overview"],
      });

      const caveats = screen.getByTestId("trust-framing-caveats");
      const integrityNotice = within(caveats).getByTestId(
        "frontend-integrity-signature-notice",
      );
      expect(
        screen.queryByTestId("frontend-integrity-signature-token"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: /open public viewer/i }),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("publication-unverified")).toHaveTextContent(
        "Verification unavailable",
      );

      expect(integrityNotice).toBeVisible();
      expect(integrityNotice).toHaveAttribute("data-kind", "neutral");
      expect(integrityNotice).toHaveTextContent(
        "This unsigned preview has no publication verification and is not trust, approval, publication, or closeout authority.",
      );
      expect(caveats).toHaveTextContent(
        "Frontend signatures, badges, labels, and projections are not closeout authority.",
      );
      expect(caveats).toHaveTextContent("runtime_closeout_authority");
      expect(caveats).not.toHaveTextContent(/closeout authority granted/i);
      expect(caveats).not.toHaveTextContent(/approval granted/i);
      expect(caveats).not.toHaveTextContent(/disputed|untraced/i);
    },
  );

  it("renders threshold evaluation as unavailable without a producer contract", () => {
    const packet = buildPublicDecisionPacket({
      decisionScore: untracedDecisionQuantity({
        metricId: "test.threshold-score",
        point: 0.72,
        reasonCode: "test_owner_score",
      }),
      decisionView: {
        ...baseDecisionView,
        distributional: {
          breakdowns: [
            {
              dimensionLabel: "Cohort",
              rows: [
                {
                  cohortLabel: "Near line",
                  direction: "negative",
                  isVulnerable: false,
                  populationShare: 0.5,
                  primaryDelta: -0.2,
                },
              ],
            },
          ],
          giniAfter: 0.3,
          giniBefore: 0.3,
          giniDelta: 0,
          losersCount: 0,
          losersShare: 0,
          vulnerableLosersCount: 0,
          winnersCount: 0,
          winnersShare: 0,
        },
      },
      runId: "neutral-threshold",
    });

    renderWithProviders(<PublicationPacketPanel packet={packet} publicMode />);

    const thresholdPanel = screen.getByTestId("threshold-contract-panel");
    expect(
      within(thresholdPanel).getByTestId("threshold-evaluation-unavailable"),
    ).toBeVisible();
    expect(
      within(thresholdPanel).queryByTestId("threshold-edge-case"),
    ).not.toBeInTheDocument();
    expect(thresholdPanel).toHaveTextContent("producer threshold contract");
  });
});
