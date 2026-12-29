import {
  RuntimeApiClient,
  type AcquisitionRouteMutationRequest,
} from "@polisyos/runtime-api-client";

import {
  acquisitionDecisionRequestResponseSchema,
  acquisitionExecutionResponseSchema,
  acquisitionGrowthInvalidV2BatchPacketSchema,
  acquisitionGrowthPacketSchema,
  acquisitionGrowthPacketV2Schema,
  asLegacyDescriptiveAcquisitionGrowthPacket,
  acquisitionRouteListResponseSchema,
  acquisitionRouteProjectionSchema,
  type AcquisitionDecisionRequestResponseCurrent,
  type AcquisitionExecutionResponseCurrent,
  type AcquisitionGrowthInvalidV2BatchPacket,
  type AcquisitionGrowthPacketV2,
  type AcquisitionGrowthPayloadV2,
  type LegacyDescriptiveAcquisitionGrowthPacket,
  type LegacyDescriptiveAcquisitionGrowthPayload,
  type AcquisitionRouteListResponse,
  type AcquisitionRouteProjection,
} from "@/features/runs/api/acquisitionRouteValidators";
import {
  governedQueryOptions,
  useGovernedQuery,
} from "@/api/governedQueryPolicy";
import { queryKeys } from "@/api/queryKeys";
import { authAwareRuntimeFetch } from "@/app/auth/authSession";
import { API_BASE_URL } from "@/shared/lib/constants";

type CapturedResponse<T> = Readonly<{
  packet: T;
  rawPacketBytes: Uint8Array;
}>;

type CapturedGrowthResponse<T> = CapturedResponse<T> &
  Readonly<{ httpStatus: number }>;

export type AcquisitionGrowthProjection =
  | Readonly<{
      kind: "typed_v2";
      packet: AcquisitionGrowthPacketV2;
      payload: AcquisitionGrowthPayloadV2;
      rawPacketBytesV2: Uint8Array;
    }>
  | Readonly<{
      fallbackReason: "unmatched_batch_database";
      kind: "legacy_v1_descriptive_only";
      legacyV1RawPacketBytes: Uint8Array;
      packet: LegacyDescriptiveAcquisitionGrowthPacket;
      payload: LegacyDescriptiveAcquisitionGrowthPayload;
      rejectedV2Packet: AcquisitionGrowthInvalidV2BatchPacket;
      rejectedV2RawPacketBytes: Uint8Array;
    }>;

export type AcquisitionGrowthRequest = Readonly<{
  artifactContentHash?: string;
  payloadSchemaVersion: "v1" | "v2";
  sourceAsOf?: string;
}>;

export type AcquisitionRouteCollection =
  CapturedResponse<AcquisitionRouteListResponse>;
export type AcquisitionRouteDetail =
  CapturedResponse<AcquisitionRouteProjection>;

export type AcquisitionRoutesClient = Readonly<{
  getAcquisitionGrowth: (
    request: AcquisitionGrowthRequest,
  ) => Promise<CapturedGrowthResponse<unknown>>;
  getAcquisitionRoute: (
    runId: string,
    routeId: string,
  ) => Promise<CapturedResponse<unknown>>;
  listAcquisitionRoutes: (runId: string) => Promise<CapturedResponse<unknown>>;
}>;

function runtimeApiBaseUrl(): string {
  const applicationOrigin =
    typeof window === "undefined" ? "http://localhost" : window.location.origin;
  return API_BASE_URL
    ? new URL(API_BASE_URL, applicationOrigin).toString()
    : applicationOrigin;
}

async function captureRuntimeResponse<T>(
  invoke: (client: RuntimeApiClient) => Promise<T>,
): Promise<CapturedGrowthResponse<T>> {
  let rawPacketBytes: Uint8Array | null = null;
  let httpStatus: number | null = null;
  const client = new RuntimeApiClient({
    baseUrl: runtimeApiBaseUrl(),
    fetchImpl: async (input, init) => {
      const response = await authAwareRuntimeFetch(new Request(input, init));
      httpStatus = response.status;
      rawPacketBytes = new Uint8Array(await response.clone().arrayBuffer());
      return response;
    },
  });
  const packet = await invoke(client);
  if (rawPacketBytes === null || httpStatus === null) {
    throw new TypeError(
      "contract_error: acquisition response metadata was not captured",
    );
  }
  return Object.freeze({
    httpStatus,
    packet,
    rawPacketBytes: new Uint8Array(rawPacketBytes),
  });
}

const runtimeAcquisitionRoutesClient: AcquisitionRoutesClient = Object.freeze({
  getAcquisitionGrowth: ({
    artifactContentHash,
    payloadSchemaVersion,
    sourceAsOf,
  }) =>
    captureRuntimeResponse((client) =>
      client.getGovernedProjection({
        artifact_content_hash: artifactContentHash,
        payload_schema_version: payloadSchemaVersion,
        projection_id: "acquisition-growth",
        source_as_of: sourceAsOf,
      }),
    ),
  getAcquisitionRoute: (runId, routeId) =>
    captureRuntimeResponse((client) =>
      client.getRunAcquisitionRoute({ route_id: routeId, run_id: runId }),
    ),
  listAcquisitionRoutes: (runId) =>
    captureRuntimeResponse((client) =>
      client.listRunAcquisitionRoutes({ run_id: runId }),
    ),
});

function requireCapturedBytes(rawPacketBytes: Uint8Array) {
  if (rawPacketBytes.byteLength === 0) {
    throw new TypeError("contract_error: acquisition response bytes are empty");
  }
  return new Uint8Array(rawPacketBytes);
}

export function narrowAcquisitionGrowthProjection(
  response: CapturedGrowthResponse<unknown>,
): AcquisitionGrowthProjection {
  if (response.httpStatus !== 200) {
    throw new TypeError(
      "contract_error: acquisition growth response status was not 200",
    );
  }
  const packet = acquisitionGrowthPacketV2Schema.parse(response.packet);
  return Object.freeze({
    kind: "typed_v2",
    packet,
    payload: packet.payload,
    rawPacketBytesV2: requireCapturedBytes(response.rawPacketBytes),
  });
}

function sameSourceIdentity(
  rejected: AcquisitionGrowthInvalidV2BatchPacket,
  legacy: ReturnType<typeof acquisitionGrowthPacketSchema.parse>,
) {
  const source = rejected.source;
  const legacySource = legacy.source;
  return (
    rejected.projection_id === legacy.projection_id &&
    rejected.as_of === legacy.as_of &&
    legacy.freshness.source_as_of === rejected.as_of &&
    source.relative_path === legacySource.relative_path &&
    source.artifact_content_hash === legacySource.artifact_content_hash &&
    source.declared_content_hash === legacySource.declared_content_hash &&
    source.artifact_content_hash ===
      legacySource.validation.bound_artifact_content_hash &&
    rejected.source_schema_version === legacy.source_schema_version &&
    rejected.source_rule_version === legacy.source_rule_version &&
    legacySource.validation.status === "passed"
  );
}

async function acquireGrowthProjection(
  client: AcquisitionRoutesClient,
): Promise<AcquisitionGrowthProjection> {
  const v2Response = await client.getAcquisitionGrowth({
    payloadSchemaVersion: "v2",
  });
  const parsedV2 = acquisitionGrowthPacketV2Schema.safeParse(v2Response.packet);
  if (parsedV2.success) {
    return narrowAcquisitionGrowthProjection({
      ...v2Response,
      packet: parsedV2.data,
    });
  }

  const rejectedV2 = acquisitionGrowthInvalidV2BatchPacketSchema.safeParse(
    v2Response.packet,
  );
  if (!rejectedV2.success || v2Response.httpStatus !== 200) {
    return narrowAcquisitionGrowthProjection(v2Response);
  }

  const legacyResponse = await client.getAcquisitionGrowth({
    artifactContentHash: rejectedV2.data.source.artifact_content_hash,
    payloadSchemaVersion: "v1",
    sourceAsOf: rejectedV2.data.as_of,
  });
  const legacyWirePacket = acquisitionGrowthPacketSchema.parse(
    legacyResponse.packet,
  );
  if (
    legacyResponse.httpStatus !== 200 ||
    !sameSourceIdentity(rejectedV2.data, legacyWirePacket)
  ) {
    throw new TypeError(
      "contract_error: legacy v1 fallback source identity mismatch",
    );
  }

  const packet = asLegacyDescriptiveAcquisitionGrowthPacket(legacyWirePacket);
  return Object.freeze({
    fallbackReason: "unmatched_batch_database",
    kind: "legacy_v1_descriptive_only",
    legacyV1RawPacketBytes: requireCapturedBytes(legacyResponse.rawPacketBytes),
    packet,
    payload: packet.payload,
    rejectedV2Packet: rejectedV2.data,
    rejectedV2RawPacketBytes: requireCapturedBytes(v2Response.rawPacketBytes),
  });
}

export function narrowAcquisitionRouteCollection(
  runId: string,
  response: CapturedResponse<unknown>,
): AcquisitionRouteCollection {
  const packet = acquisitionRouteListResponseSchema.parse(response.packet);
  if (packet.run_id !== runId) {
    throw new TypeError("contract_error: acquisition route list run mismatch");
  }
  return Object.freeze({
    packet,
    rawPacketBytes: requireCapturedBytes(response.rawPacketBytes),
  });
}

export function narrowAcquisitionRouteDetail(
  runId: string,
  routeId: string,
  response: CapturedResponse<unknown>,
): AcquisitionRouteDetail {
  const packet = acquisitionRouteProjectionSchema.parse(response.packet);
  if (packet.run_id !== runId || packet.route_id !== routeId) {
    throw new TypeError(
      "contract_error: acquisition route detail binding mismatch",
    );
  }
  return Object.freeze({
    packet,
    rawPacketBytes: requireCapturedBytes(response.rawPacketBytes),
  });
}

export function acquisitionGrowthQueryOptions(
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
) {
  return {
    queryFn: async () => acquireGrowthProjection(client),
    queryKey: [
      ...queryKeys.acquisitionGrowth(),
      { payloadSchemaVersion: "v2" },
    ] as const,
  };
}

export function acquisitionRoutesQueryOptions(
  runId: string,
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
  authorityScopeKey?: string,
) {
  return {
    queryFn: async () =>
      narrowAcquisitionRouteCollection(
        runId,
        await client.listAcquisitionRoutes(runId),
      ),
    queryKey: queryKeys.runAcquisitionRoutes(runId, authorityScopeKey),
  };
}

export function acquisitionRouteQueryOptions(
  runId: string,
  routeId: string,
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
  authorityScopeKey?: string,
) {
  return {
    queryFn: async () =>
      narrowAcquisitionRouteDetail(
        runId,
        routeId,
        await client.getAcquisitionRoute(runId, routeId),
      ),
    queryKey: queryKeys.runAcquisitionRoute(runId, routeId, authorityScopeKey),
  };
}

export function acquisitionAuthorityQueryPolicy() {
  return { kind: "never_cache_authority" } as const;
}

export function useAcquisitionGrowth(
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
) {
  return useGovernedQuery(
    governedQueryOptions(
      acquisitionGrowthQueryOptions(client),
      acquisitionAuthorityQueryPolicy(),
    ),
  );
}

export function useAcquisitionRoutes(
  runId: string,
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
  authorityScopeKey?: string,
) {
  return useGovernedQuery(
    governedQueryOptions(
      acquisitionRoutesQueryOptions(runId, client, authorityScopeKey),
      acquisitionAuthorityQueryPolicy(),
    ),
  );
}

export function useAcquisitionRoute(
  runId: string,
  routeId: string,
  client: AcquisitionRoutesClient = runtimeAcquisitionRoutesClient,
  authorityScopeKey?: string,
) {
  return useGovernedQuery(
    governedQueryOptions(
      acquisitionRouteQueryOptions(runId, routeId, client, authorityScopeKey),
      acquisitionAuthorityQueryPolicy(),
    ),
  );
}

export async function requestAcquisitionDecision(
  runId: string,
  routeId: string,
  body: AcquisitionRouteMutationRequest,
): Promise<AcquisitionDecisionRequestResponseCurrent> {
  const response = await captureRuntimeResponse((client) =>
    client.requestRunAcquisitionDecision({
      body,
      route_id: routeId,
      run_id: runId,
    }),
  );
  return acquisitionDecisionRequestResponseSchema.parse(response.packet);
}

export async function executeAcquisitionRoute(
  runId: string,
  routeId: string,
  body: AcquisitionRouteMutationRequest,
): Promise<AcquisitionExecutionResponseCurrent> {
  const response = await captureRuntimeResponse((client) =>
    client.executeRunAcquisitionRoute({
      body,
      route_id: routeId,
      run_id: runId,
    }),
  );
  return acquisitionExecutionResponseSchema.parse(response.packet);
}
