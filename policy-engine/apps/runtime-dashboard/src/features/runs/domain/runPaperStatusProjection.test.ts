import {
  availableRunPaperCaseFixture,
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";

import {
  buildRunPaperStatusProjection,
  renderRunPaperStatusMarkdown,
  type RunPaperStatusProjection,
} from "./runPaperStatusProjection";

describe("run-paper status projection", () => {
  it("preserves mixed statuses, authority limits, unknown linkage and exact refs", () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
      case_record: availableRunPaperCaseFixture(),
    });
    const original = JSON.stringify(packet);
    const projection = buildRunPaperStatusProjection(packet);

    expect(projection.runId).toBe(packet.run.run_id);
    expect(projection.packetSchemaVersion).toBe(packet.packet_schema_version);
    expect(projection.projectionHash).toBe(packet.projection_hash);
    expect(projection.projectionRuleVersion).toBe(
      packet.projection_rule_version,
    );
    expect(projection.intendedAudiences).toEqual(packet.intended_audiences);
    expect(projection.facts).toContainEqual({
      path: "/run/status",
      value: packet.run.status,
    });
    expect(projection.facts).toContainEqual({
      path: "/case_record/availability",
      value: "available",
    });
    expect(projection.facts).toContainEqual({
      path: "/case_record/grounding_state/state",
      value: "current_valid",
    });
    expect(projection.facts).toContainEqual({
      path: "/case_record/admission_state/state",
      value: "admitted_to_claim",
    });
    expect(projection.facts).toContainEqual({
      path: "/case_record/promotion_state/state",
      value: "governed_promoted",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/authority_purpose",
      value: "decision_packet_claim_head_linkage",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/decision_validity_evaluated_at",
      value: "2026-08-21T10:00:45Z",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/decision_validity_status",
      value: "active",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/binding_status",
      value: "limited",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/claim_currentness",
      value: "not_established",
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/claim_head_ref",
      value: null,
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/may_authorize",
      value: false,
    });
    expect(projection.facts).toContainEqual({
      path: "/basis_binding/decision_packet_ref/artifact_id",
      value: packet.basis_binding?.decision_packet_ref?.artifact_id,
    });
    expect(projection.facts).toContainEqual({
      path: "/case_record/blockers/0/source_bindings/0/source_digest",
      value: "sha256:" + "f".repeat(64),
    });
    expect(JSON.stringify(packet)).toBe(original);
    expect(
      projection.facts.some((fact) => fact.path === "/overall_status"),
    ).toBe(false);
  });

  it("renders packet identity, uncertainty and references into the Markdown sidecar", () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
    });
    const projection = buildRunPaperStatusProjection(packet);
    const markdown = renderRunPaperStatusMarkdown(projection);

    expect(markdown).toContain("Run ID: run-1");
    expect(markdown).toContain(
      "Packet schema: " + packet.packet_schema_version,
    );
    expect(markdown).toContain(
      "Projection rule: " + packet.projection_rule_version,
    );
    expect(markdown).toContain("Projection hash: " + packet.projection_hash);
    expect(markdown).toContain("Intended audiences: reviewer, expert");
    expect(markdown).toContain("/basis_binding/binding_status");
    expect(markdown).toContain("limited");
    expect(markdown).toContain("/basis_binding/claim_currentness");
    expect(markdown).toContain("not_established");
    expect(markdown).toContain("/basis_binding/claim_head_ref");
    expect(markdown).toContain("null");
    expect(markdown).toContain(
      packet.basis_binding?.decision_packet_ref?.artifact_id,
    );
    expect(markdown).toContain("does not grant authority");
  });

  it("preserves changed issue statements and caveats in the emitted sidecar", () => {
    const first = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    const firstRecord = first.case_record as ReturnType<
      typeof availableRunPaperCaseFixture
    >;
    firstRecord.blockers[0]!.statement =
      "The reported effect is +12 points for the sampled population.";
    firstRecord.limitations[0]!.statement =
      "The estimate excludes residents under age 18.";

    const firstProjection = buildRunPaperStatusProjection(first);
    const firstMarkdown = renderRunPaperStatusMarkdown(firstProjection);
    expect(firstProjection.facts).toContainEqual({
      path: "/case_record/blockers/0/statement",
      value: firstRecord.blockers[0]!.statement,
    });
    expect(firstMarkdown).toContain(firstRecord.blockers[0]!.statement);
    expect(firstMarkdown).toContain(firstRecord.limitations[0]!.statement);

    const revised = structuredClone(first);
    const revisedRecord = revised.case_record as typeof firstRecord;
    revisedRecord.blockers[0]!.statement =
      "The reported effect is +9 points for the sampled population.";
    revisedRecord.limitations[0]!.statement =
      "The estimate excludes residents under age 21.";

    const revisedMarkdown = renderRunPaperStatusMarkdown(
      buildRunPaperStatusProjection(revised),
    );
    expect(revisedMarkdown).toContain(revisedRecord.blockers[0]!.statement);
    expect(revisedMarkdown).toContain(revisedRecord.limitations[0]!.statement);
    expect(revisedMarkdown).not.toContain(firstRecord.blockers[0]!.statement);
    expect(revisedMarkdown).not.toContain(
      firstRecord.limitations[0]!.statement,
    );

    expect(revisedMarkdown).toContain("Intended audiences: reviewer, expert");
  });

  it("keeps contested and blocked facts distinct across projection revisions", () => {
    const firstRevision: RunPaperStatusProjection = {
      packetSchemaVersion: "policyos.runtime.run_paper_packet.v1",
      projectionHash: "sha256:" + "1".repeat(64),
      projectionRuleVersion: "policyos.runtime.run_paper.v1",
      runId: "projection-only-run",
      intendedAudiences: ["reviewer", "expert"],
      facts: [
        { path: "/decision/status", value: "contested" },
        { path: "/publication/status", value: "blocked" },
        { path: "/decision/support", value: "ready" },
        { path: "/authority/may_authorize", value: false },
        { path: "/basis/claim_currentness", value: "not_established" },
      ],
    };
    const revisedFacts = firstRevision.facts.map((fact) =>
      fact.path === "/decision/status" ? { ...fact, value: "blocked" } : fact,
    );
    const secondRevision: RunPaperStatusProjection = {
      ...firstRevision,
      projectionHash: "sha256:" + "2".repeat(64),
      facts: revisedFacts,
    };

    const firstMarkdown = renderRunPaperStatusMarkdown(firstRevision);
    const secondMarkdown = renderRunPaperStatusMarkdown(secondRevision);

    expect(secondRevision.runId).toBe(firstRevision.runId);
    expect(secondRevision.projectionHash).not.toBe(
      firstRevision.projectionHash,
    );
    expect(firstMarkdown).toContain('| /decision/status | "contested" |');
    expect(firstMarkdown).toContain('| /publication/status | "blocked" |');
    expect(firstMarkdown).toContain('| /decision/support | "ready" |');
    expect(secondMarkdown).toContain(
      "Projection hash: " + secondRevision.projectionHash,
    );
    expect(secondMarkdown).toContain('| /decision/status | "blocked" |');
    expect(secondMarkdown).toContain('| /publication/status | "blocked" |');
    expect(secondMarkdown).toContain("| /authority/may_authorize | false |");
    expect(secondMarkdown).toContain(
      '| /basis/claim_currentness | "not_established" |',
    );
    expect(secondMarkdown).not.toContain('| /decision/status | "contested" |');
  });
});
