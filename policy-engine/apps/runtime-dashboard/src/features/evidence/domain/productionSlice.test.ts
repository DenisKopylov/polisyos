import {
  buildConnectorCharacterCards,
  buildFreshnessBraidView,
} from "./productionSlice";

import type { ConnectorsListResponse } from "@/api/hooks/useConnectors";
import type { SourceProfilesListResponse } from "@/api/hooks/useSourceProfiles";
import type { RunEvidenceContext } from "@/shared/lib/domain/evidence";

const connectors = [
  {
    connector_id: "world-bank",
    known_datasets: ["cpi", "gdp", "jobs"],
    last_health_check: "2026-03-10T06:00:00Z",
    loaded: true,
    namespace: "warehouse",
    version: "1.4.0",
  },
  {
    connector_id: "tax-ledger",
    known_datasets: ["appeals"],
    last_health_check: "2026-03-09T08:00:00Z",
    loaded: true,
    namespace: "tax-ledger",
    version: "2.0.0",
  },
] satisfies NonNullable<ConnectorsListResponse["connectors"]>;

const profiles = [
  {
    auth_policy: "none",
    base_url: "https://example.test/world-bank",
    connector_available: true,
    connector_family: "warehouse",
    description: "Macro indicators",
    display_name: "World Bank",
    estimated_datasets: 4,
    profile_id: "macro-profile",
    source_organization: "World Bank",
  },
  {
    auth_policy: "oauth",
    base_url: "https://example.test/tax-ledger",
    connector_available: true,
    connector_family: "tax-ledger",
    description: "Appeals ledger",
    display_name: "Tax ledger",
    estimated_datasets: 1,
    profile_id: "appeals-profile",
    source_organization: "Revenue",
  },
] satisfies NonNullable<SourceProfilesListResponse["profiles"]>;

const runContext = {
  dataNeeds: [],
  dataSnapshotRef: null,
  dataViewRequestProfileStatus: "not_established",
  dataViewRequestRef: null,
  fabricRetrievalTraceRef: null,
  materializationRefs: {},
  productionDataEvidenceContext: {},
  evidenceBundleRef: null,
  executionPlanRef: null,
  fetchPlans: [
    {
      connectorId: "world-bank",
      datasetId: "cpi",
      dateEnd: null,
      dateStart: null,
      fallbackCount: 0,
      filters: {},
      granularity: "annual",
      matchedNeedIds: [],
      metricId: "inflation",
      notes: [],
      planId: "plan-1",
      profileId: "macro-profile",
      qualityMin: 0.8,
      sourceLane: "fastlane",
    },
    {
      connectorId: "tax-ledger",
      datasetId: "appeals",
      dateEnd: null,
      dateStart: null,
      fallbackCount: 0,
      filters: {},
      granularity: "daily",
      matchedNeedIds: [],
      metricId: "appeals",
      notes: [],
      planId: "plan-2",
      profileId: "appeals-profile",
      qualityMin: 0.7,
      sourceLane: "fastlane",
    },
  ],
  inputBindingsRef: null,
  promotionCandidates: [
    {
      confidence: 0.91,
      connectorId: "world-bank",
      createdAt: null,
      datasetId: "gdp",
      matchedPlanId: "plan-1",
      metadata: {},
      metricId: "growth",
      profileId: "macro-profile",
      promotionId: "promotion-1",
      signals: [],
      sourceLane: "explorelane",
      status: "pending",
    },
  ],
  relatedArtifacts: [],
  runId: "run-1",
  sourceKind: "core_run",
  warnings: [],
} satisfies RunEvidenceContext;

describe("Phase 3.2 production slice adapters", () => {
  it("separates projection time from source-as-of and connector health lag", () => {
    const view = buildFreshnessBraidView({
      connectors,
      generatedAt: "2026-03-10T12:00:00Z",
      now: new Date("2026-03-10T12:00:00Z"),
      profiles,
      runContext,
    });

    expect(view.threads).toHaveLength(2);
    expect(view.projectionGeneratedAt).toBe("2026-03-10T12:00:00Z");
    expect(view.governingThreadId).toBe("tax-ledger");
    expect(view.governingConnectorHealthLagMs).toBe(28 * 60 * 60 * 1000);
    expect(view.joinNodes[0]).toMatchObject({
      id: "run-evidence-join",
      sourceCount: 2,
    });
    expect(
      view.threads.find((thread) => thread.connectorId === "world-bank"),
    ).toMatchObject({
      connectorHealthCheckedAt: "2026-03-10T06:00:00Z",
      connectorHealthLagMs: 6 * 60 * 60 * 1000,
      connectorHealthState: expect.objectContaining({
        authorityPurpose: "diagnostic_display",
        label: "ok",
        purpose: "interaction_only",
      }),
      runAcquisitionItemCount: 2,
      governing: false,
      profileIds: ["macro-profile"],
      sourceAsOf: null,
      layoutWeight: 5,
    });
    expect(
      view.threads.find((thread) => thread.connectorId === "tax-ledger"),
    ).toMatchObject({
      connectorHealthCheckedAt: "2026-03-09T08:00:00Z",
      connectorHealthLagMs: 28 * 60 * 60 * 1000,
      connectorHealthState: expect.objectContaining({
        authorityPurpose: "diagnostic_display",
        label: "fail",
        purpose: "interaction_only",
      }),
      runAcquisitionItemCount: 1,
      governing: true,
      sourceAsOf: null,
      layoutWeight: 2,
    });
  });

  it("distinguishes missing run context from a selected run with zero items", () => {
    const withoutRunContext = buildFreshnessBraidView({
      connectors,
      profiles,
      now: new Date("2026-03-10T12:00:00Z"),
    });
    const emptySelectedRun = buildFreshnessBraidView({
      connectors,
      profiles,
      now: new Date("2026-03-10T12:00:00Z"),
      runContext: {
        ...runContext,
        fetchPlans: [],
        promotionCandidates: [],
      },
    });

    expect(
      withoutRunContext.threads.map((thread) => thread.runAcquisitionItemCount),
    ).toEqual([null, null]);
    expect(
      withoutRunContext.threads.every((thread) => thread.sourceAsOf === null),
    ).toBe(true);
    expect(
      emptySelectedRun.threads.map((thread) => thread.runAcquisitionItemCount),
    ).toEqual([0, 0]);
    expect(
      emptySelectedRun.threads.map((thread) => thread.layoutWeight),
    ).toEqual([3, 1]);
    expect(
      emptySelectedRun.threads.every((thread) => thread.sourceAsOf === null),
    ).toBe(true);
  });

  it("reports registered inventory and leaves unmeasured connector telemetry unknown", () => {
    const cards = buildConnectorCharacterCards({
      connectors,
      profiles,
    });

    expect(cards).toHaveLength(2);
    expect(cards[0]).toMatchObject({
      connectorId: "world-bank",
      datasetCount: 3,
      errorBudgetBurn: expect.objectContaining({
        metric_id: "connector.world-bank.error_budget_burn",
        point: null,
        time: null,
      }),
      loaded: true,
      profileCount: 1,
    });
    expect(cards[0]).not.toHaveProperty("retryProfile");
    expect(cards[0]).not.toHaveProperty("costTier");
    expect(cards[0]).not.toHaveProperty("latencyP50Ms");
    expect(cards[0]).not.toHaveProperty("latencyP95Ms");
    expect(cards[0]).not.toHaveProperty("factsThroughConnector");
    expect(cards[0]).not.toHaveProperty("lastGreenPull");
  });

  it("keeps a known zero and an explicit unloaded state without assigning burn", () => {
    const cards = buildConnectorCharacterCards({
      connectors: [
        {
          connector_id: "offline",
          known_datasets: [],
          last_health_check: null,
          loaded: false,
          namespace: "offline",
          version: "0.0.0",
        },
      ],
      profiles: [],
    });

    expect(cards[0]).toMatchObject({
      datasetCount: 0,
      errorBudgetBurn: expect.objectContaining({
        metric_id: "connector.offline.error_budget_burn",
        point: null,
        quantity_class: "decision",
      }),
      loaded: false,
    });
    expect(cards[0]).not.toHaveProperty("retryProfile");
  });

  it("does not promote a matching profile estimate to observed inventory", () => {
    const cards = buildConnectorCharacterCards({
      connectors: [
        {
          connector_id: "world-bank",
          loaded: true,
          namespace: "warehouse",
          version: "1.4.0",
        },
      ],
      profiles,
    });

    expect(cards[0]).toMatchObject({
      datasetCount: null,
      loaded: true,
      profileCount: 1,
    });
  });

  it("falls back to source-profile threads and cards when connector inventory is empty", () => {
    const braid = buildFreshnessBraidView({
      generatedAt: "2026-03-10T12:00:00Z",
      now: new Date("2026-03-10T12:00:00Z"),
      profiles,
      runContext,
    });
    const cards = buildConnectorCharacterCards({
      profiles,
    });

    expect(braid.threads.map((thread) => thread.connectorId)).toEqual([
      "warehouse",
      "tax-ledger",
    ]);
    expect(braid.projectionGeneratedAt).toBe("2026-03-10T12:00:00Z");
    expect(braid.threads[0]).toMatchObject({
      connectorHealthCheckedAt: null,
      connectorHealthLagMs: null,
      connectorHealthState: expect.objectContaining({
        authorityPurpose: "diagnostic_display",
        label: "unknown",
        purpose: "interaction_only",
      }),
      profileIds: ["macro-profile"],
      sourceAsOf: null,
      runAcquisitionItemCount: 0,
      layoutWeight: 4,
    });
    expect(cards[0]).toMatchObject({
      connectorId: "warehouse",
      datasetCount: null,
      loaded: null,
      profileCount: 1,
      version: "profile",
    });
  });
});
