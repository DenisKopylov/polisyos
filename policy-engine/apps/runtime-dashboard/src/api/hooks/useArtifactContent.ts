import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  artifactRefForRequest,
  artifactRefMatchesResolvedView,
  ArtifactViewMismatchError,
  coreArtifactRefSchema,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError, isRuntimeApiRequestError } from "../http";
import { queryKeys } from "../queryKeys";
import {
  artifactContentSchema,
  type ArtifactContentPayload,
} from "../validators";
import {
  readInArtifactScope,
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "./useArtifactReadScope";

type InspectionEvidence = Readonly<{
  evidenceId: string;
  evidenceProfile: string;
}>;

type CandidateCausalPreviewMode = "only" | "fallback";

export function isExactDecisionPacketRef(ref?: EvidenceArtifactRef) {
  return (
    ref?.kind === "scientist.decision_packet" &&
    ref.media_type === "application/json" &&
    Boolean(ref.manifest_profile_sha256) &&
    coreArtifactRefSchema.safeParse(ref).success
  );
}

export function isCandidateCausalArtifactView(
  view: ArtifactContentPayload["artifact"] | undefined,
) {
  const sidecar = view?.decision_packet_preview;
  const status = sidecar?.causal_projection_status;
  const causal = sidecar?.causal;
  const coherentProjection =
    status === "reconciled"
      ? causal !== null && typeof causal === "object" && !Array.isArray(causal)
      : (status === "not_established" || status === "absent") &&
        causal === null;
  return Boolean(
    view?.kind === "scientist.decision_packet" &&
    view.preview === null &&
    view.canon_read_status === "declared_bytes_conformant" &&
    !view.truncated &&
    coherentProjection,
  );
}

async function fetchArtifactContent(
  expectedRef: EvidenceArtifactRef,
  maxBytes: number | null,
  signal: AbortSignal,
  candidate: boolean,
  inspection?: InspectionEvidence,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/artifacts/{artifact_id}/content",
    {
      params: {
        query: {
          max_bytes: maxBytes ?? undefined,
          ...(candidate ? { candidate_causal_preview: true } : {}),
          ...(inspection && {
            technical_inspection_evidence_id: inspection.evidenceId,
            technical_inspection_evidence_profile_sha256:
              inspection.evidenceProfile,
          }),
          manifest_profile_sha256:
            expectedRef.manifest_profile_sha256 ?? undefined,
        },
        path: {
          artifact_id: expectedRef.artifact_id,
        },
      },
      signal,
    },
  );

  signal.throwIfAborted();
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to load artifact content ${expectedRef.artifact_id}`,
    );
  }

  const parsed = artifactContentSchema.parse(data);
  if (
    !artifactRefMatchesResolvedView(expectedRef, parsed.artifact) ||
    (candidate && !isCandidateCausalArtifactView(parsed.artifact))
  ) {
    throw new ArtifactViewMismatchError("content");
  }
  return parsed;
}

function isTerminalArtifactReadError(error: unknown) {
  return (
    error instanceof ArtifactViewMismatchError ||
    (isRuntimeApiRequestError(error) &&
      ([401, 403, 404].includes(error.status) ||
        (error.status === 409 &&
          (error.code === "authority_surface_admission_blocked" ||
            error.code === "artifact_integrity_failed" ||
            error.code.startsWith("canon_profile_")))))
  );
}

type UseArtifactContentOptions = {
  enabled?: boolean;
  maxBytes?: number | null;
  manifestProfileSha256?: string | null;
  candidateCausalPreview?: CandidateCausalPreviewMode;
};

function artifactContentQueryOptions(
  expectedRef: EvidenceArtifactRef | undefined,
  maxBytes: number | null,
  scope: ReturnType<typeof useArtifactReadScope>,
  candidateMode?: CandidateCausalPreviewMode,
) {
  if (!expectedRef) {
    throw new Error("Artifact content query requires an artifact reference");
  }
  const contentKey = queryKeys.artifactContent(expectedRef, maxBytes);
  const requiresCurrentDecisionGradeRead = (query: {
    state: { data: ArtifactContentPayload | undefined };
  }) => {
    const cachedContent = query.state.data;
    return (
      candidateMode !== undefined ||
      expectedRef.kind === "scientist.decision_grade_export" ||
      cachedContent?.artifact.kind === "scientist.decision_grade_export"
    );
  };
  return queryOptions<ArtifactContentPayload>({
    queryKey: scopedArtifactReadKey(
      candidateMode ? [...contentKey, { candidateMode }] : contentKey,
      scope,
    ),
    staleTime: (query) =>
      requiresCurrentDecisionGradeRead(query) ? 0 : 30_000,
    refetchOnMount: (query) =>
      requiresCurrentDecisionGradeRead(query) ? "always" : true,
    queryFn: async ({ client, queryKey, signal }) => {
      const request = (candidate: boolean) =>
        readInArtifactScope(scope, () =>
          fetchArtifactContent(expectedRef, maxBytes, signal, candidate),
        );
      try {
        if (candidateMode === "only") {
          if (!isExactDecisionPacketRef(expectedRef)) {
            throw new ArtifactViewMismatchError("content");
          }
          return await request(true);
        }
        try {
          return await request(false);
        } catch (error) {
          if (
            candidateMode !== "fallback" ||
            !isExactDecisionPacketRef(expectedRef) ||
            !isRuntimeApiRequestError(error) ||
            error.status !== 409 ||
            error.code !== "authority_surface_admission_blocked"
          ) {
            throw error;
          }
          signal.throwIfAborted();
          return await request(true);
        }
      } catch (error) {
        if (!signal.aborted && isTerminalArtifactReadError(error)) {
          const entry = client.getQueryCache().find({ queryKey, exact: true });
          if (entry?.state.data !== undefined) {
            // Withdraw the earlier bytes and let Query handle the current refusal and retry.
            entry.setState({
              data: undefined,
              dataUpdatedAt: 0,
              status: "pending",
            });
          }
        }
        throw error;
      }
    },
  });
}

/** A proof selects one read-only preview. It cannot populate ordinary content caches. */
export function useTechnicalInspection(
  subject: EvidenceArtifactRef,
  evidence: InspectionEvidence,
  maxBytes: number,
) {
  const owner = useArtifactReadScope();
  const enabled =
    owner !== null && !owner.permissions.includes("artifacts.temporary_read");
  const query = useQuery({
    queryKey: scopedArtifactReadKey(
      [
        ...queryKeys.artifactContent(subject, maxBytes),
        { technicalInspection: evidence },
      ],
      owner,
    ),
    enabled,
    retry: false,
    gcTime: 0,
    staleTime: 0,
    refetchOnMount: "always",
    queryFn: ({ signal }) =>
      readInArtifactScope(owner, () =>
        fetchArtifactContent(subject, maxBytes, signal, false, evidence),
      ),
  });
  if (!enabled || query.isError) return { status: "refused" } as const;
  if (
    !query.isSuccess ||
    query.fetchStatus !== "idle" ||
    !query.isFetchedAfterMount ||
    query.isPlaceholderData
  ) {
    return { status: "loading" } as const;
  }
  const view = query.data.artifact;
  if (
    !artifactRefMatchesResolvedView(subject, view) ||
    view.truncated ||
    view.mode !== "json" ||
    view.preview == null
  ) {
    return { status: "refused" } as const;
  }
  return { status: "ready", preview: view.preview } as const;
}

export function useArtifactContent(
  artifact: string | EvidenceArtifactRef | undefined,
  {
    enabled = true,
    maxBytes = null,
    manifestProfileSha256,
    candidateCausalPreview,
  }: UseArtifactContentOptions = {},
) {
  const expectedRef = artifactRefForRequest(artifact, manifestProfileSha256);
  const queryRef = expectedRef ?? { artifact_id: "unknown" };
  const scope = useArtifactReadScope();
  return useQuery({
    ...artifactContentQueryOptions(
      queryRef,
      maxBytes,
      scope,
      candidateCausalPreview,
    ),
    enabled: scope !== null && Boolean(expectedRef) && enabled,
  });
}

export function useSuspenseArtifactContent(
  artifact: string | EvidenceArtifactRef,
  {
    maxBytes = null,
    manifestProfileSha256,
    candidateCausalPreview,
  }: Omit<UseArtifactContentOptions, "enabled"> = {},
) {
  const scope = useArtifactReadScope();
  const expectedRef = artifactRefForRequest(artifact, manifestProfileSha256);
  return useSuspenseQuery(
    artifactContentQueryOptions(
      expectedRef,
      maxBytes,
      scope,
      candidateCausalPreview,
    ),
  );
}
