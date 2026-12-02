import {
  queryOptions,
  useQuery,
  useSuspenseQuery,
} from "@tanstack/react-query";

import {
  artifactRefForRequest,
  artifactRefMatchesResolvedView,
  ArtifactViewMismatchError,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";
import { runtimeApiClient } from "../client";
import { createRuntimeApiError, isRuntimeApiRequestError } from "../http";
import { queryKeys } from "../queryKeys";
import { artifactContentSchema } from "../validators";
import {
  readInArtifactScope,
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "./useArtifactReadScope";

async function fetchArtifactContent(
  expectedRef: EvidenceArtifactRef,
  maxBytes: number | null,
  signal: AbortSignal,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/artifacts/{artifact_id}/content",
    {
      params: {
        query: {
          max_bytes: maxBytes ?? undefined,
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
  if (!artifactRefMatchesResolvedView(expectedRef, parsed.artifact)) {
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
};

function artifactContentQueryOptions(
  expectedRef: EvidenceArtifactRef | undefined,
  maxBytes: number | null,
  scope: ReturnType<typeof useArtifactReadScope>,
) {
  if (!expectedRef) {
    throw new Error("Artifact content query requires an artifact reference");
  }
  return queryOptions({
    queryKey: scopedArtifactReadKey(
      queryKeys.artifactContent(expectedRef, maxBytes),
      scope,
    ),
    queryFn: async ({ client, queryKey, signal }) => {
      try {
        return await readInArtifactScope(scope, () =>
          fetchArtifactContent(expectedRef, maxBytes, signal),
        );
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

export function useArtifactContent(
  artifact: string | EvidenceArtifactRef | undefined,
  {
    enabled = true,
    maxBytes = null,
    manifestProfileSha256,
  }: UseArtifactContentOptions = {},
) {
  const expectedRef = artifactRefForRequest(artifact, manifestProfileSha256);
  const queryRef = expectedRef ?? { artifact_id: "unknown" };
  const scope = useArtifactReadScope();
  return useQuery({
    ...artifactContentQueryOptions(queryRef, maxBytes, scope),
    enabled: scope !== null && Boolean(expectedRef) && enabled,
  });
}

export function useSuspenseArtifactContent(
  artifact: string | EvidenceArtifactRef,
  {
    maxBytes = null,
    manifestProfileSha256,
  }: Omit<UseArtifactContentOptions, "enabled"> = {},
) {
  const scope = useArtifactReadScope();
  const expectedRef = artifactRefForRequest(artifact, manifestProfileSha256);
  return useSuspenseQuery(
    artifactContentQueryOptions(expectedRef, maxBytes, scope),
  );
}
