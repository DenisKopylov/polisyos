import { queryOptions, useQuery } from "@tanstack/react-query";

import {
  compareTemporalScopes,
  fromApiTemporalScope,
  toApiTemporalParams,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import {
  artifactRefForRequest,
  artifactRefMatchesResolvedView,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import type { components } from "../types";
import { bureaucraticRenderSchema } from "../validators";
import {
  readInArtifactScope,
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "./useArtifactReadScope";

export type BureaucraticRenderRequest = {
  genre: components["schemas"]["BureaucraticRenderRequest"]["genre"];
  jurisdiction?: string;
  templateVersion?: string | null;
  temporalScope?: TemporalScope | null;
  trustView?: boolean;
};

/** Read the selected preview without reusing a cached response. */
export async function fetchBureaucraticRender(
  expectedRef: EvidenceArtifactRef,
  request: BureaucraticRenderRequest,
  options: { editableDocx?: boolean; signal?: AbortSignal } = {},
) {
  const temporalScope = toApiTemporalParams(request.temporalScope);
  const body = {
    genre: request.genre,
    jurisdiction: request.jurisdiction ?? "ua",
    manifest_profile_sha256: expectedRef.manifest_profile_sha256 ?? undefined,
    template_version: request.templateVersion ?? undefined,
    temporal_scope: Object.keys(temporalScope).length
      ? temporalScope
      : undefined,
    trust_view: request.trustView ?? false,
    ...(options.editableDocx ? { include_editable_docx: true } : {}),
  };
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/artifacts/{packet_id}/render",
    {
      body,
      params: {
        path: {
          packet_id: expectedRef.artifact_id,
        },
      },
      signal: options.signal,
      cache: "no-store",
    },
  );

  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to render bureaucratic document ${expectedRef.artifact_id}`,
    );
  }

  const parsed = bureaucraticRenderSchema.parse(data);
  const metadata = parsed.document.metadata ?? {};
  const sourceKind = metadata.source_artifact_kind;
  const sourceMediaType = metadata.source_media_type;
  const sourceProfile = metadata.source_manifest_profile_sha256;
  if (
    (sourceKind !== undefined &&
      sourceKind !== null &&
      typeof sourceKind !== "string") ||
    (sourceMediaType !== undefined &&
      sourceMediaType !== null &&
      typeof sourceMediaType !== "string") ||
    (sourceProfile !== undefined &&
      sourceProfile !== null &&
      (typeof sourceProfile !== "string" ||
        !/^sha256:[0-9a-f]{64}$/u.test(sourceProfile)))
  ) {
    throw new Error("Bureaucratic render returned malformed source identity");
  }
  if (
    !artifactRefMatchesResolvedView(expectedRef, {
      artifact_id: parsed.document.packet_id,
      kind: typeof sourceKind === "string" ? sourceKind : null,
      media_type: typeof sourceMediaType === "string" ? sourceMediaType : null,
      manifest_profile_sha256:
        typeof sourceProfile === "string" ? sourceProfile : null,
    })
  ) {
    throw new Error(
      "Bureaucratic render does not match the selected artifact ref",
    );
  }
  if (
    !compareTemporalScopes(
      request.temporalScope,
      fromApiTemporalScope(parsed.document.temporal_scope),
    )
  ) {
    throw new TypeError(
      "Bureaucratic render does not match the selected temporal scope",
    );
  }
  return parsed;
}

/** Request fresh editable bytes for the exact selected preview. */
export async function fetchBureaucraticEditableDocx(
  expectedRef: EvidenceArtifactRef,
  request: BureaucraticRenderRequest,
  signal: AbortSignal,
) {
  if (!expectedRef.manifest_profile_sha256) {
    throw new Error("An editable draft requires an exact manifest profile");
  }
  const rendered = await fetchBureaucraticRender(expectedRef, request, {
    editableDocx: true,
    signal,
  });
  if (!rendered.editable_docx) {
    throw new Error("The exact editable draft is unavailable");
  }
  return rendered.editable_docx;
}

export function bureaucraticRenderQueryOptions(
  artifact: string | EvidenceArtifactRef,
  request: BureaucraticRenderRequest,
  owner: ReturnType<typeof useArtifactReadScope> = null,
) {
  const expectedRef = artifactRefForRequest(artifact);
  if (!expectedRef) {
    throw new Error("Bureaucratic rendering requires an artifact reference");
  }
  return queryOptions({
    queryKey: scopedArtifactReadKey(
      queryKeys.bureaucraticRender(expectedRef, request),
      owner,
    ),
    queryFn: ({ signal }) => {
      const read = () =>
        fetchBureaucraticRender(expectedRef, request, { signal });
      return owner ? readInArtifactScope(owner, read) : read();
    },
  });
}

export function useBureaucraticRender(
  artifact: string | EvidenceArtifactRef | undefined,
  request: BureaucraticRenderRequest,
  options: { enabled?: boolean } = {},
) {
  const expectedRef = artifactRefForRequest(artifact);
  const owner = useArtifactReadScope();
  return useQuery({
    ...bureaucraticRenderQueryOptions(
      expectedRef ?? { artifact_id: "unknown" },
      request,
      owner,
    ),
    enabled: Boolean(expectedRef) && (options.enabled ?? true),
  });
}
