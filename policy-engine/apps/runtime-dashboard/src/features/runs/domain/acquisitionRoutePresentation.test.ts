import type {
  AcquisitionBacklogProjectionV2,
  LegacyDescriptiveAcquisitionBacklogProjection,
} from "@/features/runs/api/acquisitionRouteValidators";

import {
  presentAcquisitionBacklog,
  presentConnectorAcquisitionScorecard,
} from "./acquisitionRoutePresentation";

type EstablishedBacklogProjection = Extract<
  AcquisitionBacklogProjectionV2,
  { score_status: "established" }
>;

function backlogRows(): EstablishedBacklogProjection[] {
  return Array.from(
    { length: 15 },
    (_, index): EstablishedBacklogProjection => ({
      authority_boundary: "ranking_only_not_voi",
      binding_count: 1,
      binding_confidence: 0,
      classification_basis:
        index === 7 ? "independently_reconciled" : "not_established",
      gap_class: index === 7 ? "data_gap" : "not_established",
      gap_kind: "connector_gap",
      rank: index + 1,
      ranking_method: "interim_binding_confidence_x_route_demand",
      ranking_score: 0,
      route_demand: index < 3 ? 2 : 1,
      score_status: "established",
      score_unavailable_reason: null,
      variable_id: index === 7 ? "government.balance" : `variable.${index + 1}`,
      voi_owner_fit: "metric_residual_granularity_not_supported",
      voi_owner_integration: "routed_to_gy_n13b",
      voi_owner_ref:
        "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
    }),
  );
}

function legacyV1Row(
  variableId: string,
  rank: number,
): LegacyDescriptiveAcquisitionBacklogProjection {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_confidence: null,
    classification_basis: "independently_reconciled",
    gap_class: "data_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: null,
    route_demand: 2,
    score_status: "not_established",
    score_unavailable_reason: "legacy_v1_unmatched_batch_database",
    source_version: "legacy_v1_descriptive_only",
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

describe("acquisition route presentation", () => {
  it("derives the complete zero-score basis instead of trusting source ordinals", () => {
    const rows = backlogRows();
    const visible = presentAcquisitionBacklog(rows);

    expect(visible.totalCount).toBe(15);
    expect(visible.zeroConfidenceCount).toBe(15);
    expect(visible.zeroScoreCount).toBe(15);
    expect(visible.scoredCount).toBe(15);
    expect(visible.demandTwoCount).toBe(3);
    expect(visible.demandOneCount).toBe(12);
    expect(visible.scoreSpread).toBe("tied");
    expect(visible.voiEstablished).toBe(false);

    const changedRows = rows.map((row) => ({ ...row }));
    const changed = changedRows[7];
    if (!changed) {
      throw new Error("fixture must contain the reconciled row");
    }
    changed.ranking_score = 0.25;
    changed.binding_confidence = 0.25;
    const recomputed = presentAcquisitionBacklog(changedRows);
    expect(recomputed.zeroScoreCount).toBe(14);
    expect(recomputed.zeroConfidenceCount).toBe(14);
    expect(recomputed.scoreSpread).toBe("varies");
  });

  it("distinguishes empty, singleton and tied-nonzero sets from a real spread", () => {
    expect(presentAcquisitionBacklog([])).toMatchObject({
      scoreSpread: "empty",
      scoredCount: 0,
      totalCount: 0,
      voiEstablished: false,
    });

    expect(presentAcquisitionBacklog([backlogRows()[0]!]).scoreSpread).toBe(
      "single",
    );

    const tiedRows = backlogRows().map((row) => ({
      ...row,
      binding_confidence: 0.25 / row.route_demand,
      ranking_score: 0.25,
    }));
    expect(presentAcquisitionBacklog(tiedRows)).toMatchObject({
      scoreSpread: "tied",
      scoredCount: tiedRows.length,
      zeroScoreCount: 0,
      tiedScoreGroupCount: 1,
      voiEstablished: false,
    });
  });

  it("keeps no-binding rows unestablished beside a measured zero score", () => {
    const measuredZero = backlogRows()[0]!;
    const noBinding: AcquisitionBacklogProjectionV2 = {
      ...measuredZero,
      binding_count: 0,
      binding_confidence: null,
      gap_kind: "binding_gap",
      rank: 2,
      ranking_score: null,
      score_status: "not_established",
      score_unavailable_reason: "no_binding",
      variable_id: "unbound.variable",
    };
    const visible = presentAcquisitionBacklog([measuredZero, noBinding]);

    expect(visible).toMatchObject({
      scoredCount: 1,
      totalCount: 2,
      unavailableCount: 1,
      zeroConfidenceCount: 1,
      zeroScoreCount: 1,
      scoreSpread: "not_established",
      tiedScoreGroupCount: 0,
    });
    expect(visible.rows[0]?.ranking_score).toBe(0);
    expect(visible.rows[1]?.ranking_score).toBeNull();
  });

  it("keeps legacy v1 descriptions ranked without treating its scores as data", () => {
    const rows = [legacyV1Row("rank.two", 2), legacyV1Row("rank.one", 1)];
    const visible = presentAcquisitionBacklog(rows, "variable_id");

    expect(visible).toMatchObject({
      localOrderOverride: true,
      scoreSpread: "not_established",
      scoredCount: 0,
      totalCount: 2,
      unavailableCount: 2,
      zeroConfidenceCount: 0,
      zeroScoreCount: 0,
      voiEstablished: false,
    });
    expect(visible.rows.map((row) => row.variable_id)).toEqual([
      "rank.one",
      "rank.two",
    ]);
    expect(visible.rows.map((row) => row.serverRank)).toEqual([1, 2]);
    expect(
      visible.rows.every(
        (row) => row.sourceVersion === "legacy_v1_descriptive_only",
      ),
    ).toBe(true);
    expect(visible.rows.every((row) => row.ranking_score === null)).toBe(true);
    expect(visible.rows.every((row) => row.binding_confidence === null)).toBe(
      true,
    );
  });

  it("requires one ranking method and finite scores before comparing spread", () => {
    const rows = backlogRows()
      .slice(0, 2)
      .map((row) => ({ ...row }));
    rows[0]!.binding_confidence = 0.25;
    rows[0]!.ranking_score = 0.25;
    rows[1]!.binding_confidence = 0.75;
    rows[1]!.ranking_score = 0.75;
    rows[1]!.ranking_method = "other_method";

    expect(presentAcquisitionBacklog(rows).scoreSpread).toBe("not_established");

    rows[1]!.ranking_method = rows[0]!.ranking_method;
    expect(presentAcquisitionBacklog(rows).scoreSpread).toBe("varies");
  });

  it("marks a declared transport tier as degraded when measured decay exists", () => {
    const healthyLooking = {
      carrier_disposition: "carrier_current_source_profile_mismatch",
      connector_id: "worldbank.wdi",
      execution_tier: "transport_ready",
      tier_decay_findings: [
        "execution_tier_decay:transport_ready:carrier_current_source_profile_mismatch",
      ],
    };

    expect(presentConnectorAcquisitionScorecard(healthyLooking).health).toBe(
      "degraded",
    );
    expect(
      presentConnectorAcquisitionScorecard({
        ...healthyLooking,
        carrier_disposition: "carrier_current",
        tier_decay_findings: [],
      }).health,
    ).toBe("observed_healthy");
  });

  it("keeps server rank immutable under a visible local ordering override", () => {
    const rows = backlogRows();
    const local = presentAcquisitionBacklog(rows, "variable_id");

    expect(local.localOrderOverride).toBe(true);
    expect(local.rows.map((row) => row.variable_id)).toEqual(
      [...rows].map((row) => row.variable_id).sort(),
    );
    expect(
      local.rows.find((row) => row.variable_id === "government.balance")
        ?.serverRank,
    ).toBe(8);
  });

  it("preserves server rank when scores differ", () => {
    const rows = backlogRows()
      .slice(0, 2)
      .map((row) => ({ ...row }));
    rows[0]!.binding_confidence = 0.25;
    rows[0]!.ranking_score = 0.25;
    rows[1]!.binding_confidence = 0.75;
    rows[1]!.ranking_score = 0.75;

    const visible = presentAcquisitionBacklog(rows);

    expect(visible.scoreSpread).toBe("varies");
    expect(visible.rows.map((row) => row.rank)).toEqual([1, 2]);
    expect(visible.rows.map((row) => row.serverRank)).toEqual([1, 2]);
    expect(visible.voiEstablished).toBe(false);
  });
});
