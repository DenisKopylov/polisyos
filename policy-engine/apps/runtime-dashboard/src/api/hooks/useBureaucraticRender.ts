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
  evidenceArtifactRefKey,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";

import { runtimeApiClient } from "../client";
import { createRuntimeApiError } from "../http";
import { queryKeys } from "../queryKeys";
import type { components } from "../types";
import {
  bureaucraticDraftExportSchema,
  bureaucraticDraftVersionSchema,
  bureaucraticRenderSchema,
  type BureaucraticDraftExport,
  type BureaucraticDraftVersion,
} from "../validators";
import {
  readInArtifactScope,
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "./useArtifactReadScope";

export type BureaucraticRenderRequest = {
  genre: components["schemas"]["BureaucraticRenderRequest"]["genre"];
  jurisdiction: "ua" | null;
  templateVersion?: string | null;
  language: NonNullable<
    components["schemas"]["BureaucraticRenderRequest"]["language"]
  >;
  temporalScope?: TemporalScope | null;
  trustView?: boolean;
};

export type BureaucraticDraftEdit =
  components["schemas"]["BureaucraticDraftEdit"];

export type BureaucraticDraftSaveInput = {
  sourceRef: EvidenceArtifactRef;
  request: BureaucraticRenderRequest;
  edit: BureaucraticDraftEdit;
  authoredAt: string;
  parentDraftRef?: EvidenceArtifactRef | null;
  signal?: AbortSignal;
};

export type BureaucraticDraftFormat = "html" | "docx";

const EXACT_PROFILE = /^sha256:[0-9a-f]{64}$/u;

function canonicalLanguage(
  language: BureaucraticRenderRequest["language"],
): "en" | "uk" {
  if (language === "en") return "en";
  if (language === "uk" || language === "uk-UA") {
    return "uk";
  }
  throw new TypeError("Unsupported bureaucratic document language");
}

function requireExactRef(ref: EvidenceArtifactRef, label: string): string {
  const profile = ref.manifest_profile_sha256;
  if (typeof profile !== "string" || !EXACT_PROFILE.test(profile)) {
    throw new Error(`${label} requires an exact manifest profile`);
  }
  return profile;
}

function toExactApiRef(ref: EvidenceArtifactRef, label: string) {
  const manifestProfileSha256 = requireExactRef(ref, label);
  if (!ref.kind || !ref.media_type) {
    throw new Error(`${label} requires kind and media type`);
  }
  return {
    artifact_id: ref.artifact_id,
    kind: ref.kind,
    media_type: ref.media_type,
    manifest_profile_sha256: manifestProfileSha256,
  };
}

function assertResolvedRef(
  expected: EvidenceArtifactRef,
  actual: EvidenceArtifactRef,
  label: string,
) {
  requireExactRef(expected, label);
  if (!artifactRefMatchesResolvedView(expected, actual)) {
    throw new Error(`${label} does not match the selected artifact ref`);
  }
}

function sameTemplateRef(
  left: components["schemas"]["BureaucraticTemplateRef"],
  right: components["schemas"]["BureaucraticTemplateRef"],
) {
  return (
    left.id === right.id &&
    left.version === right.version &&
    left.genre === right.genre &&
    left.jurisdiction === right.jurisdiction &&
    left.locale === right.locale &&
    left.legal_review_status === right.legal_review_status
  );
}

function sameChangedFields(
  left: components["schemas"]["BureaucraticDraftChange"][],
  right: components["schemas"]["BureaucraticDraftChange"][],
) {
  return (
    left.length === right.length &&
    left.every((change, index) => {
      const other = right[index];
      return (
        other !== undefined &&
        change.block_id === other.block_id &&
        change.field === other.field &&
        change.before_sha256 === other.before_sha256 &&
        change.after_sha256 === other.after_sha256 &&
        change.language === other.language
      );
    })
  );
}

async function sha256(bytes: Uint8Array): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest(
    "SHA-256",
    new Uint8Array(bytes).buffer,
  );
  const hex = [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
  return `sha256:${hex}`;
}

function findOperatorNoteText(document: {
  blocks?: unknown;
  annexes?: unknown;
}) {
  const matches: Array<{ text?: unknown }> = [];
  const visit = (blocks: unknown) => {
    if (!Array.isArray(blocks)) return;
    for (const value of blocks) {
      if (typeof value !== "object" || value === null) continue;
      const block = value as {
        id?: unknown;
        text?: unknown;
        children?: unknown;
      };
      if (block.id === "operator_note") matches.push(block);
      visit(block.children);
    }
  };
  visit(document.blocks);
  visit(document.annexes);
  if (matches.length > 1) {
    throw new Error("Bureaucratic render contains duplicate operator notes");
  }
  return typeof matches[0]?.text === "string" ? matches[0].text : "";
}

async function verifyEditablePaths(
  document: { blocks?: unknown; annexes?: unknown },
  editablePaths: components["schemas"]["BureaucraticEditablePath"][],
) {
  if (editablePaths.length === 0) return;
  const currentText = findOperatorNoteText(document);
  const digest = await sha256(new TextEncoder().encode(currentText));
  for (const path of editablePaths) {
    if (path.base_sha256 !== digest) {
      throw new Error("Editable path does not bind the current note text");
    }
  }
}

async function verifyDraftVersionBindings(draft: BureaucraticDraftVersion) {
  await verifyEditablePaths(draft.document, draft.editable_paths);
  const noteDigest = await sha256(
    new TextEncoder().encode(findOperatorNoteText(draft.document)),
  );
  if (draft.changed_fields[0]?.after_sha256 !== noteDigest) {
    throw new Error("Bureaucratic draft history does not bind its note text");
  }
}

/** Read the selected preview without reusing a cached response. */
export async function fetchBureaucraticRender(
  expectedRef: EvidenceArtifactRef,
  request: BureaucraticRenderRequest,
  options: { editableDocx?: boolean; signal?: AbortSignal } = {},
) {
  if (request.jurisdiction === null) {
    throw new TypeError(
      "An explicit bureaucratic document jurisdiction is required",
    );
  }
  if (request.jurisdiction !== "ua") {
    throw new TypeError("Unsupported bureaucratic document jurisdiction");
  }
  const language = canonicalLanguage(request.language);
  const temporalScope = toApiTemporalParams(request.temporalScope);
  const body = {
    genre: request.genre,
    jurisdiction: request.jurisdiction,
    language,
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
  if (parsed.document.jurisdiction !== request.jurisdiction) {
    throw new Error(
      "Bureaucratic render does not match the requested jurisdiction",
    );
  }
  if (parsed.document.language !== language) {
    throw new Error(
      "Bureaucratic render does not match the requested document language",
    );
  }
  await verifyEditablePaths(parsed.document, parsed.editable_paths);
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

/** Save one bounded operator note as an append-only exact-source draft. */
export async function saveBureaucraticDraftVersion({
  sourceRef,
  request,
  edit,
  authoredAt,
  parentDraftRef,
  signal,
}: BureaucraticDraftSaveInput): Promise<BureaucraticDraftVersion> {
  if (request.jurisdiction !== "ua") {
    throw new TypeError(
      "An explicit supported jurisdiction is required to save a draft",
    );
  }
  const manifestProfileSha256 = requireExactRef(
    sourceRef,
    "Bureaucratic draft save",
  );
  const language = canonicalLanguage(request.language);
  if (edit.language !== language || edit.block_id !== "operator_note") {
    throw new Error("Bureaucratic draft edit does not match the selected path");
  }
  if (parentDraftRef) requireExactRef(parentDraftRef, "Parent draft");
  const temporalScope = toApiTemporalParams(request.temporalScope);
  const { data, error, response } = await runtimeApiClient.POST(
    "/api/v1/artifacts/{packet_id}/drafts",
    {
      body: {
        authored_at: authoredAt,
        edit,
        genre: request.genre,
        jurisdiction: request.jurisdiction,
        language,
        manifest_profile_sha256: manifestProfileSha256,
        parent_draft_ref: parentDraftRef
          ? toExactApiRef(parentDraftRef, "Parent draft")
          : undefined,
        template_version: request.templateVersion ?? undefined,
        temporal_scope: Object.keys(temporalScope).length
          ? temporalScope
          : undefined,
        trust_view: request.trustView ?? false,
      },
      params: { path: { packet_id: sourceRef.artifact_id } },
      signal,
      cache: "no-store",
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to save bureaucratic draft ${sourceRef.artifact_id}`,
    );
  }
  const parsed = bureaucraticDraftVersionSchema.parse(data);
  assertResolvedRef(sourceRef, parsed.source_ref, "Draft source");
  await verifyDraftVersionBindings(parsed);
  if (parentDraftRef) {
    if (!parsed.parent_draft_ref) {
      throw new Error("Saved child draft omitted its parent ref");
    }
    assertResolvedRef(parentDraftRef, parsed.parent_draft_ref, "Draft parent");
  } else if (parsed.parent_draft_ref != null) {
    throw new Error("Initial bureaucratic draft unexpectedly has a parent");
  }
  return parsed;
}

/** Read one exact immutable draft version and recheck its source binding. */
export async function fetchBureaucraticDraftVersion(
  sourceRef: EvidenceArtifactRef,
  draftRef: EvidenceArtifactRef,
  signal?: AbortSignal,
): Promise<BureaucraticDraftVersion> {
  requireExactRef(sourceRef, "Bureaucratic draft source");
  const draftProfile = requireExactRef(draftRef, "Bureaucratic draft read");
  if (
    draftRef.kind !== "runtime.bureaucratic_draft" ||
    draftRef.media_type !== "application/json"
  ) {
    throw new Error("Bureaucratic draft read requires a draft artifact ref");
  }
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/artifacts/{packet_id}/drafts/{draft_id}",
    {
      params: {
        path: {
          packet_id: sourceRef.artifact_id,
          draft_id: draftRef.artifact_id,
        },
        query: { manifest_profile_sha256: draftProfile },
      },
      signal,
      cache: "no-store",
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to read bureaucratic draft ${draftRef.artifact_id}`,
    );
  }
  const parsed = bureaucraticDraftVersionSchema.parse(data);
  assertResolvedRef(sourceRef, parsed.source_ref, "Draft source");
  assertResolvedRef(draftRef, parsed.draft_ref, "Draft version");
  await verifyDraftVersionBindings(parsed);
  return parsed;
}

/** Reopen a saved version through a reader-scoped exact-ref query. */
export function useBureaucraticDraftVersion(
  sourceRef: EvidenceArtifactRef | undefined,
  draftRef: EvidenceArtifactRef | null | undefined,
) {
  const owner = useArtifactReadScope();
  const draft = draftRef ?? undefined;
  const sourceProfile = sourceRef?.manifest_profile_sha256;
  const draftProfile = draft?.manifest_profile_sha256;
  return useQuery({
    queryKey: scopedArtifactReadKey(
      [
        "runtime",
        "bureaucratic-draft",
        sourceRef ? evidenceArtifactRefKey(sourceRef) : "unknown-source",
        draft ? evidenceArtifactRefKey(draft) : "unselected-version",
      ],
      owner,
    ),
    queryFn: ({ signal }) => {
      if (!sourceRef || !draft) {
        throw new Error("An exact source and draft ref are required");
      }
      return readInArtifactScope(owner, () =>
        fetchBureaucraticDraftVersion(sourceRef, draft, signal),
      );
    },
    enabled: Boolean(
      owner &&
      sourceRef &&
      draft &&
      typeof sourceProfile === "string" &&
      EXACT_PROFILE.test(sourceProfile) &&
      typeof draftProfile === "string" &&
      EXACT_PROFILE.test(draftProfile),
    ),
  });
}

/** Retrieve a saved HTML/DOCX version and verify its exact response bytes. */
export async function fetchBureaucraticDraftExport(
  sourceRef: EvidenceArtifactRef,
  draftRef: EvidenceArtifactRef,
  format: BureaucraticDraftFormat,
  expectedDraft: BureaucraticDraftVersion,
  signal?: AbortSignal,
): Promise<{ receipt: BureaucraticDraftExport; bytes: Uint8Array }> {
  requireExactRef(sourceRef, "Bureaucratic draft export source");
  const draftProfile = requireExactRef(draftRef, "Bureaucratic draft export");
  if (
    draftRef.kind !== "runtime.bureaucratic_draft" ||
    draftRef.media_type !== "application/json"
  ) {
    throw new Error("Bureaucratic draft export requires a draft artifact ref");
  }
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/artifacts/{packet_id}/drafts/{draft_id}/export",
    {
      params: {
        path: {
          packet_id: sourceRef.artifact_id,
          draft_id: draftRef.artifact_id,
        },
        query: { manifest_profile_sha256: draftProfile, format },
      },
      signal,
      cache: "no-store",
    },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(
      response,
      error,
      `Failed to export bureaucratic draft ${draftRef.artifact_id}`,
    );
  }
  const receipt = bureaucraticDraftExportSchema.parse(data);
  if (receipt.format !== format) {
    throw new Error("Bureaucratic export format differs from the request");
  }
  assertResolvedRef(sourceRef, receipt.source_ref, "Draft export source");
  assertResolvedRef(draftRef, receipt.draft_ref, "Draft export version");
  assertResolvedRef(
    expectedDraft.draft_ref,
    receipt.draft_ref,
    "Saved draft version",
  );
  assertResolvedRef(
    expectedDraft.source_ref,
    receipt.source_ref,
    "Saved draft source",
  );
  if (
    expectedDraft.currentness !== "current" ||
    receipt.draft_version !== expectedDraft.draft_version ||
    receipt.schema_version !== expectedDraft.schema_version ||
    receipt.source_packet_sha256 !== expectedDraft.source_packet_sha256 ||
    receipt.rule_version_status !== expectedDraft.rule_version_status ||
    (receipt.rule_version_ref ?? null) !==
      (expectedDraft.rule_version_ref ?? null) ||
    !sameTemplateRef(receipt.template_ref, expectedDraft.template_ref) ||
    !sameChangedFields(receipt.changed_fields, expectedDraft.changed_fields)
  ) {
    throw new Error(
      "Bureaucratic export does not match the selected saved version",
    );
  }
  const bytes =
    format === "html"
      ? new TextEncoder().encode(receipt.content ?? "")
      : Uint8Array.from(atob(receipt.content_base64 ?? ""), (char) =>
          char.charCodeAt(0),
        );
  if (
    bytes.byteLength !== receipt.byte_size ||
    (await sha256(bytes)) !== receipt.content_sha256
  ) {
    throw new Error("Bureaucratic export bytes do not match the receipt");
  }
  if (
    format === "docx" &&
    (bytes[0] !== 0x50 ||
      bytes[1] !== 0x4b ||
      bytes[2] !== 0x03 ||
      bytes[3] !== 0x04)
  ) {
    throw new Error("Bureaucratic DOCX export is not an OOXML package");
  }
  return { receipt, bytes };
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
    enabled:
      Boolean(expectedRef) &&
      request.jurisdiction !== null &&
      (options.enabled ?? true),
  });
}
