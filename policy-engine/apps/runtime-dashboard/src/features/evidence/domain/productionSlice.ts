import type { ConnectorsListResponse } from "@/api/hooks/useConnectors";
import type { SourceProfilesListResponse } from "@/api/hooks/useSourceProfiles";
import type { RunEvidenceContext } from "@/shared/lib/domain/evidence";
import {
  createInteractionState,
  type InteractionState,
} from "@/shared/lib/domain/statusOwnership";
import { untracedDecisionQuantity } from "@/shared/ui/quantity";
import type { QuantityValueOutput } from "@polisyos/runtime-api-client";

export type FreshnessBraidThread = {
  connectorId: string;
  derivedFactCount: number;
  governing: boolean;
  label: string;
  lagMs: number | null;
  lastObservedAt: string | null;
  profileIds: string[];
  slaMs: number;
  state: InteractionState;
  volume: number;
};

export type FreshnessBraidView = {
  generatedAt: string | null;
  governingLagMs: number | null;
  governingThreadId: string | null;
  joinNodes: Array<{
    id: string;
    label: string;
    sourceCount: number;
  }>;
  threads: FreshnessBraidThread[];
};

export type ConnectorCharacterCard = {
  connectorId: string;
  datasetCount: number | null;
  errorBudgetBurn: QuantityValueOutput;
  loaded: boolean | null;
  namespace: string;
  profileCount: number;
  profileIds: string[];
  version: string;
};

type ConnectorProjection = {
  braidAvailable: boolean;
  braidDatasetCount: number;
  connectorId: string;
  datasetCount: number | null;
  lastHealthCheck: string | null;
  loaded: boolean | null;
  namespace: string;
  profileIds: string[];
  version: string;
};

const DEFAULT_SLA_MS = 6 * 60 * 60 * 1000;
const SLOW_SLA_MS = 24 * 60 * 60 * 1000;

function timestampLagMs(
  timestamp: string | null | undefined,
  now: Date,
): number | null {
  if (!timestamp) {
    return null;
  }
  const parsed = Date.parse(timestamp);
  if (!Number.isFinite(parsed)) {
    return null;
  }
  return Math.max(0, now.getTime() - parsed);
}

function freshnessState(lagMs: number | null, slaMs: number): InteractionState {
  if (lagMs === null) {
    return createInteractionState("unknown", "diagnostic_display");
  }
  if (lagMs <= slaMs) {
    return createInteractionState("ok", "diagnostic_display");
  }
  if (lagMs <= slaMs * 2) {
    return createInteractionState("warn", "diagnostic_display");
  }
  return createInteractionState("fail", "diagnostic_display");
}

function connectorProfiles(
  connectorId: string,
  namespace: string | null | undefined,
  profiles: SourceProfilesListResponse["profiles"] = [],
) {
  return profiles.filter(
    (profile) =>
      profile.connector_family === namespace ||
      profile.connector_family === connectorId,
  );
}

function uniqueStrings(values: Array<string | null | undefined>) {
  return values.filter(
    (value, index): value is string =>
      Boolean(value) && values.indexOf(value) === index,
  );
}

function connectorProjections(
  connectors: ConnectorsListResponse["connectors"] = [],
  profiles: SourceProfilesListResponse["profiles"] = [],
): ConnectorProjection[] {
  if (connectors.length > 0) {
    return connectors.map((connector) => {
      const connectorNamespace = connector.namespace || connector.connector_id;
      const matchedProfiles = connectorProfiles(
        connector.connector_id,
        connectorNamespace,
        profiles,
      );
      const datasetCount = connector.known_datasets?.length ?? null;

      return {
        braidAvailable: connector.loaded,
        braidDatasetCount:
          datasetCount ??
          matchedProfiles.reduce(
            (total, profile) => total + (profile.estimated_datasets ?? 0),
            0,
          ),
        connectorId: connector.connector_id,
        datasetCount,
        lastHealthCheck: connector.last_health_check ?? null,
        loaded: connector.loaded,
        namespace: connectorNamespace,
        profileIds: uniqueStrings([
          ...(connector.available_profiles ?? []),
          ...matchedProfiles.map((profile) => profile.profile_id),
        ]),
        version: connector.version || "unknown",
      };
    });
  }

  const groupedProfiles = new Map<string, ConnectorProjection>();
  for (const profile of profiles) {
    const connectorId = profile.connector_family || profile.profile_id;
    const current = groupedProfiles.get(connectorId) ?? {
      braidAvailable: false,
      braidDatasetCount: 0,
      connectorId,
      datasetCount: null,
      lastHealthCheck: null,
      loaded: null,
      namespace: connectorId,
      profileIds: [],
      version: "profile",
    };

    groupedProfiles.set(connectorId, {
      ...current,
      braidAvailable: current.braidAvailable || profile.connector_available,
      braidDatasetCount:
        current.braidDatasetCount + (profile.estimated_datasets ?? 0),
      profileIds: uniqueStrings([...current.profileIds, profile.profile_id]),
    });
  }

  return Array.from(groupedProfiles.values());
}

function promotionCountForConnector(
  connectorId: string,
  runContext: RunEvidenceContext | null | undefined,
) {
  return (
    runContext?.promotionCandidates.filter(
      (candidate) => candidate.connectorId === connectorId,
    ).length ?? 0
  );
}

function planCountForConnector(
  connectorId: string,
  runContext: RunEvidenceContext | null | undefined,
) {
  return (
    runContext?.fetchPlans.filter((plan) => plan.connectorId === connectorId)
      .length ?? 0
  );
}

export function buildFreshnessBraidView(input: {
  connectors?: ConnectorsListResponse["connectors"];
  generatedAt?: string | null;
  now?: Date;
  profiles?: SourceProfilesListResponse["profiles"];
  runContext?: RunEvidenceContext | null;
}): FreshnessBraidView {
  const now = input.now ?? new Date();
  const connectors = connectorProjections(
    input.connectors ?? [],
    input.profiles ?? [],
  );

  const threads = connectors.map<FreshnessBraidThread>((connector) => {
    const derivedFactCount =
      promotionCountForConnector(connector.connectorId, input.runContext) +
      planCountForConnector(connector.connectorId, input.runContext);
    const lastObservedAt =
      connector.lastHealthCheck ?? input.generatedAt ?? null;
    const lagMs = timestampLagMs(lastObservedAt, now);
    const slaMs = connector.braidAvailable ? DEFAULT_SLA_MS : SLOW_SLA_MS;

    return {
      connectorId: connector.connectorId,
      derivedFactCount,
      governing: false,
      label: connector.namespace,
      lagMs,
      lastObservedAt,
      profileIds: connector.profileIds,
      slaMs,
      state: connector.braidAvailable
        ? freshnessState(lagMs, slaMs)
        : createInteractionState("fail", "diagnostic_display"),
      volume: Math.max(1, connector.braidDatasetCount + derivedFactCount),
    };
  });

  const governingThread =
    threads
      .filter((thread) => thread.lagMs !== null)
      .sort((a, b) => (b.lagMs ?? 0) - (a.lagMs ?? 0))[0] ?? null;

  return {
    generatedAt: input.generatedAt ?? null,
    governingLagMs: governingThread?.lagMs ?? null,
    governingThreadId: governingThread?.connectorId ?? null,
    joinNodes: [
      {
        id: "run-evidence-join",
        label: input.runContext ? "run evidence context" : "evidence fabric",
        sourceCount: threads.length,
      },
    ],
    threads: threads.map((thread) => ({
      ...thread,
      governing: thread.connectorId === governingThread?.connectorId,
    })),
  };
}

export function buildConnectorCharacterCards(input: {
  connectors?: ConnectorsListResponse["connectors"];
  profiles?: SourceProfilesListResponse["profiles"];
}): ConnectorCharacterCard[] {
  return connectorProjections(input.connectors, input.profiles).map(
    (connector) => ({
      connectorId: connector.connectorId,
      datasetCount: connector.datasetCount,
      errorBudgetBurn: untracedDecisionQuantity({
        label: "Error budget burn",
        metricId: `connector.${connector.connectorId}.error_budget_burn`,
        point: null,
        reasonCode: "connector_projection_without_runtime_quantity",
        trackingIssue: "ATLAS-DS4-C06",
        unit: { code: "1", display: "ratio", system: "ucum" },
      }),
      loaded: connector.loaded,
      namespace: connector.namespace,
      profileCount: connector.profileIds.length,
      profileIds: connector.profileIds,
      version: connector.version,
    }),
  );
}
