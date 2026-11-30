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
  /** Time of the connector health check, not the selected data's source time. */
  connectorHealthCheckedAt: string | null;
  connectorHealthLagMs: number | null;
  /** Diagnostic connector health only; this does not establish source freshness. */
  connectorHealthState: InteractionState;
  governing: boolean;
  label: string;
  profileIds: string[];
  /** The current connector/profile APIs do not carry a selected source as-of. */
  sourceAsOf: string | null;
  connectorHealthSlaMs: number;
  /** Count of this connector's candidates and plans in the selected run, if known. */
  runAcquisitionItemCount: number | null;
  /** Relative display weight for bar width only; not a measured source volume. */
  layoutWeight: number;
};

export type FreshnessBraidView = {
  /** API projection generation time, not source observation time. */
  projectionGeneratedAt: string | null;
  governingConnectorHealthLagMs: number | null;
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

function connectorHealthStateForLag(
  lagMs: number | null,
  slaMs: number,
): InteractionState {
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
    const runAcquisitionItemCount = input.runContext
      ? promotionCountForConnector(connector.connectorId, input.runContext) +
        planCountForConnector(connector.connectorId, input.runContext)
      : null;
    const connectorHealthCheckedAt = connector.lastHealthCheck ?? null;
    const connectorHealthLagMs = timestampLagMs(connectorHealthCheckedAt, now);
    const connectorHealthSlaMs = connector.braidAvailable
      ? DEFAULT_SLA_MS
      : SLOW_SLA_MS;

    return {
      connectorId: connector.connectorId,
      connectorHealthCheckedAt,
      connectorHealthLagMs,
      connectorHealthState: connector.braidAvailable
        ? connectorHealthStateForLag(connectorHealthLagMs, connectorHealthSlaMs)
        : createInteractionState("fail", "diagnostic_display"),
      governing: false,
      label: connector.namespace,
      profileIds: connector.profileIds,
      sourceAsOf: null,
      connectorHealthSlaMs,
      runAcquisitionItemCount,
      layoutWeight: Math.max(
        1,
        connector.braidDatasetCount + (runAcquisitionItemCount ?? 0),
      ),
    };
  });

  const governingThread =
    threads
      .filter((thread) => thread.connectorHealthLagMs !== null)
      .sort(
        (a, b) => (b.connectorHealthLagMs ?? 0) - (a.connectorHealthLagMs ?? 0),
      )[0] ?? null;

  return {
    projectionGeneratedAt: input.generatedAt ?? null,
    governingConnectorHealthLagMs:
      governingThread?.connectorHealthLagMs ?? null,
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
