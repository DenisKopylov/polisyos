import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createHash } from "node:crypto";

import { createQueryHookHarness } from "@/test/queryHook";
import {
  mockRuntimeGetSuccess,
  mockRuntimePostSuccess,
} from "@/test/runtimeApi";

import {
  fetchBureaucraticDraftExport,
  fetchBureaucraticDraftVersion,
  fetchBureaucraticRender,
  saveBureaucraticDraftVersion,
  useBureaucraticRender,
} from "./useBureaucraticRender";
import type { BureaucraticDraftVersion } from "../validators";

const selectedRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "scientist.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};

const selectedScope = {
  validAt: "2026-06-15T00:00:00Z",
  txAt: "2026-06-16T09:30:00Z",
  branch: "main",
  snapshotId: "snap-shock",
  scenarioId: "scenario-17",
};

const selectedWireScope = {
  valid_at: "2026-06-15T00:00:00.000Z",
  tx_at: "2026-06-16T09:30:00.000Z",
  branch: "main",
  snapshot_id: "snap-shock",
  scenario_id: "scenario-17",
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useBureaucraticRender selected scope binding", () => {
  it("accepts a render whose full artifact ref and canonical temporal scope match", async () => {
    const postSpy = mockRuntimePostSuccess(renderResponse(selectedWireScope));
    const harness = createQueryHookHarness();
    const { result } = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "uk",
          temporalScope: selectedScope,
        }),
      { wrapper: harness.wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.document.temporal_scope).toEqual(
      selectedWireScope,
    );
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(postSpy.mock.calls[0]?.[1]).toMatchObject({
      body: {
        genre: "postanova_kmu",
        jurisdiction: "ua",
        language: "uk",
        manifest_profile_sha256: selectedRef.manifest_profile_sha256,
        temporal_scope: selectedWireScope,
      },
      params: { path: { packet_id: selectedRef.artifact_id } },
    });
  });

  it("does not send a render request before a jurisdiction is selected", () => {
    const postSpy = mockRuntimePostSuccess(renderResponse(null));
    const harness = createQueryHookHarness();
    renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: null,
          language: "uk",
          temporalScope: null,
        }),
      { wrapper: harness.wrapper },
    );

    expect(postSpy).not.toHaveBeenCalled();
  });

  it("refuses to synthesize a jurisdiction before sending a render", async () => {
    const postSpy = mockRuntimePostSuccess(renderResponse(null));
    await expect(
      fetchBureaucraticRender(selectedRef, {
        genre: "postanova_kmu",
        jurisdiction: null,
        language: "uk",
        temporalScope: null,
      }),
    ).rejects.toThrow(
      "An explicit bureaucratic document jurisdiction is required",
    );
    expect(postSpy).not.toHaveBeenCalled();
  });

  it("rejects a selected source response from a different temporal scope", async () => {
    const mismatchedScope = {
      ...selectedWireScope,
      valid_at: "2026-06-14T00:00:00Z",
    };
    mockRuntimePostSuccess(renderResponse(mismatchedScope));
    const harness = createQueryHookHarness();
    const { result } = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "uk",
          temporalScope: selectedScope,
        }),
      { wrapper: harness.wrapper },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error).toMatchObject({
      message: "Bureaucratic render does not match the selected temporal scope",
    });
  });

  it("does not accept the right scope when the rendered source profile differs", async () => {
    mockRuntimePostSuccess(
      renderResponse(selectedWireScope, {
        ...selectedRef,
        manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
      }),
    );
    const harness = createQueryHookHarness();
    const { result } = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "uk",
          temporalScope: selectedScope,
        }),
      { wrapper: harness.wrapper },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error).toMatchObject({
      message: "Bureaucratic render does not match the selected artifact ref",
    });
  });

  it("rejects a render response from a different jurisdiction", async () => {
    const response = renderResponse(null);
    response.document.jurisdiction = "de";
    response.document.template.jurisdiction = "de";
    mockRuntimePostSuccess(response);

    await expect(
      fetchBureaucraticRender(selectedRef, {
        genre: "postanova_kmu",
        jurisdiction: "ua",
        language: "uk",
        temporalScope: null,
      }),
    ).rejects.toThrow(
      "Bureaucratic render does not match the requested jurisdiction",
    );
  });

  it("accepts an unscoped render only when the request was also unscoped", async () => {
    mockRuntimePostSuccess(renderResponse(null));
    const harness = createQueryHookHarness();
    const { result } = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "uk",
          temporalScope: null,
        }),
      { wrapper: harness.wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.document.temporal_scope).toBeNull();
  });

  it("sends explicit language and rejects a silent language fallback", async () => {
    const postSpy = mockRuntimePostSuccess(
      renderResponse(selectedWireScope, selectedRef, "en"),
    );
    const harness = createQueryHookHarness();
    const { result } = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "en",
          temporalScope: selectedScope,
        }),
      { wrapper: harness.wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(postSpy.mock.calls[0]?.[1]).toMatchObject({
      body: { language: "en" },
    });

    mockRuntimePostSuccess(renderResponse(selectedWireScope));
    const fallbackHarness = createQueryHookHarness();
    const fallback = renderHook(
      () =>
        useBureaucraticRender(selectedRef, {
          genre: "postanova_kmu",
          jurisdiction: "ua",
          language: "en",
          temporalScope: selectedScope,
        }),
      { wrapper: fallbackHarness.wrapper },
    );
    await waitFor(() => expect(fallback.result.current.isError).toBe(true));
    expect(fallback.result.current.error).toMatchObject({
      message:
        "Bureaucratic render does not match the requested document language",
    });
  });

  it("requires the server editable path to bind the exact current note text", async () => {
    const emptyDigest = `sha256:${createHash("sha256").update("").digest("hex")}`;
    const validRender = {
      ...renderResponse(null),
      editable_paths: [
        {
          block_id: "operator_note",
          field: "text",
          base_sha256: emptyDigest,
          language: "uk",
        },
      ],
    };
    mockRuntimePostSuccess(validRender);
    await expect(
      fetchBureaucraticRender(selectedRef, {
        genre: "postanova_kmu",
        jurisdiction: "ua",
        language: "uk",
        temporalScope: null,
      }),
    ).resolves.toMatchObject({ editable_paths: validRender.editable_paths });

    mockRuntimePostSuccess({
      ...validRender,
      editable_paths: [
        {
          ...validRender.editable_paths[0],
          base_sha256: `sha256:${"0".repeat(64)}`,
        },
      ],
    });
    await expect(
      fetchBureaucraticRender(selectedRef, {
        genre: "postanova_kmu",
        jurisdiction: "ua",
        language: "uk",
        temporalScope: null,
      }),
    ).rejects.toThrow("Editable path does not bind the current note text");
  });

  it("saves an exact-source append-only version with the immediate parent ref", async () => {
    const parentRef = {
      artifact_id: `sha256:${"d".repeat(64)}`,
      kind: "runtime.bureaucratic_draft",
      media_type: "application/json",
      manifest_profile_sha256: `sha256:${"e".repeat(64)}`,
    };
    const postSpy = mockRuntimePostSuccess(
      draftVersionResponse({ parentDraftRef: parentRef, version: 2 }),
    );
    const saved = await saveBureaucraticDraftVersion({
      sourceRef: selectedRef,
      request: {
        genre: "postanova_kmu",
        jurisdiction: "ua",
        language: "uk",
        temporalScope: null,
        trustView: false,
      },
      edit: {
        block_id: "operator_note",
        field: "text",
        base_sha256: `sha256:${"f".repeat(64)}`,
        text: "Operator note v2",
        language: "uk",
      },
      authoredAt: "2026-06-16T10:00:00.000Z",
      parentDraftRef: parentRef,
    });

    expect(saved.draft_version).toBe(2);
    expect(saved.parent_draft_ref).toEqual(parentRef);
    expect(postSpy.mock.calls[0]?.[1]).toMatchObject({
      body: {
        authored_at: "2026-06-16T10:00:00.000Z",
        language: "uk",
        genre: "postanova_kmu",
        jurisdiction: "ua",
        manifest_profile_sha256: selectedRef.manifest_profile_sha256,
        parent_draft_ref: parentRef,
        temporal_scope: undefined,
      },
      params: { path: { packet_id: selectedRef.artifact_id } },
    });
  });

  it("refuses to save a draft without an explicit jurisdiction", async () => {
    const postSpy = mockRuntimePostSuccess(draftVersionResponse());
    await expect(
      saveBureaucraticDraftVersion({
        sourceRef: selectedRef,
        request: {
          genre: "postanova_kmu",
          jurisdiction: null,
          language: "uk",
          temporalScope: null,
        },
        edit: {
          block_id: "operator_note",
          field: "text",
          base_sha256: `sha256:${"f".repeat(64)}`,
          text: "Operator note",
          language: "uk",
        },
        authoredAt: "2026-06-16T10:00:00.000Z",
      }),
    ).rejects.toThrow(
      "An explicit supported jurisdiction is required to save a draft",
    );
    expect(postSpy).not.toHaveBeenCalled();
  });

  it("exports only the exact saved version after digest and byte-size checks", async () => {
    const expectedDraft = draftVersionResponse();
    const draftRef = expectedDraft.draft_ref;
    const content = "<html><body>saved draft</body></html>";
    const contentSha256 = `sha256:${createHash("sha256")
      .update(content, "utf8")
      .digest("hex")}`;
    const getSpy = mockRuntimeGetSuccess({
      meta: {
        request_id: "draft-export",
        generated_at: "2026-06-16T10:00:00Z",
      },
      draft_ref: draftRef,
      draft_version: expectedDraft.draft_version,
      schema_version: expectedDraft.schema_version,
      source_ref: selectedRef,
      source_packet_sha256: expectedDraft.source_packet_sha256,
      template_ref: expectedDraft.template_ref,
      rule_version_ref: expectedDraft.rule_version_ref,
      rule_version_status: expectedDraft.rule_version_status,
      changed_fields: expectedDraft.changed_fields,
      format: "html",
      content_type: "text/html;charset=utf-8",
      filename: "postanova-saved.html",
      content,
      content_sha256: contentSha256,
      byte_size: new TextEncoder().encode(content).byteLength,
      currentness: "current",
      recheck_status: "selected_source_rechecked",
    });

    const exported = await fetchBureaucraticDraftExport(
      selectedRef,
      draftRef,
      "html",
      expectedDraft,
    );

    expect(new TextDecoder().decode(exported.bytes)).toBe(content);
    expect(getSpy.mock.calls[0]?.[1]).toMatchObject({
      params: {
        path: {
          packet_id: selectedRef.artifact_id,
          draft_id: draftRef.artifact_id,
        },
        query: {
          manifest_profile_sha256: draftRef.manifest_profile_sha256,
          format: "html",
        },
      },
    });
  });

  it("rejects export provenance that does not match the selected saved version", async () => {
    const expectedDraft = draftVersionResponse();
    const content = "<html><body>saved draft</body></html>";
    const contentSha256 = `sha256:${createHash("sha256")
      .update(content, "utf8")
      .digest("hex")}`;
    mockRuntimeGetSuccess({
      meta: {
        request_id: "draft-export",
        generated_at: "2026-06-16T10:00:00Z",
      },
      draft_ref: expectedDraft.draft_ref,
      draft_version: expectedDraft.draft_version,
      schema_version: expectedDraft.schema_version,
      source_ref: selectedRef,
      source_packet_sha256: expectedDraft.source_packet_sha256,
      template_ref: expectedDraft.template_ref,
      rule_version_ref: expectedDraft.rule_version_ref,
      rule_version_status: expectedDraft.rule_version_status,
      changed_fields: [
        {
          ...expectedDraft.changed_fields[0],
          after_sha256: `sha256:${"f".repeat(64)}`,
        },
      ],
      format: "html",
      content_type: "text/html;charset=utf-8",
      filename: "postanova-saved.html",
      content,
      content_sha256: contentSha256,
      byte_size: new TextEncoder().encode(content).byteLength,
      currentness: "current",
      recheck_status: "selected_source_rechecked",
    });

    await expect(
      fetchBureaucraticDraftExport(
        selectedRef,
        expectedDraft.draft_ref,
        "html",
        expectedDraft,
      ),
    ).rejects.toThrow(
      "Bureaucratic export does not match the selected saved version",
    );
  });

  it("reopens one exact saved ref with its required profile selector", async () => {
    const response = draftVersionResponse();
    const getSpy = mockRuntimeGetSuccess(response);

    const reopened = await fetchBureaucraticDraftVersion(
      selectedRef,
      response.draft_ref,
    );

    expect(reopened).toMatchObject({
      draft_ref: response.draft_ref,
      source_ref: selectedRef,
      draft_version: 1,
    });
    expect(getSpy.mock.calls[0]?.[1]).toMatchObject({
      params: {
        path: {
          packet_id: selectedRef.artifact_id,
          draft_id: response.draft_ref.artifact_id,
        },
        query: {
          manifest_profile_sha256: response.draft_ref.manifest_profile_sha256,
        },
      },
    });
  });

  it("reopens a stale decision draft as read-only exact history", async () => {
    const current = draftVersionResponse();
    const stale = {
      ...current,
      editable_paths: [],
      currentness: "stale" as const,
      currentness_reason: "decision_validity_not_current" as const,
      recheck_status: "decision_validity_not_current" as const,
    };
    mockRuntimeGetSuccess(stale);

    await expect(
      fetchBureaucraticDraftVersion(selectedRef, stale.draft_ref),
    ).resolves.toMatchObject({
      draft_ref: stale.draft_ref,
      currentness: "stale",
      currentness_reason: "decision_validity_not_current",
      recheck_status: "decision_validity_not_current",
      editable_paths: [],
    });

    mockRuntimeGetSuccess({
      ...stale,
      editable_paths: [
        {
          block_id: "operator_note",
          field: "text",
          base_sha256: `sha256:${"e".repeat(64)}`,
          language: "uk",
        },
      ],
    });
    await expect(
      fetchBureaucraticDraftVersion(selectedRef, stale.draft_ref),
    ).rejects.toThrow("bureaucratic_stale_draft_has_editable_paths");

    mockRuntimeGetSuccess({
      ...stale,
      currentness_reason: "decision_validity_not_current",
      recheck_status: "source_profile_changed",
    });
    await expect(
      fetchBureaucraticDraftVersion(selectedRef, stale.draft_ref),
    ).rejects.toThrow("bureaucratic_draft_currentness_binding_invalid");
  });

  it("rejects draft history that does not bind the saved note text", async () => {
    const response = draftVersionResponse();
    response.changed_fields[0]!.after_sha256 = `sha256:${"f".repeat(64)}`;
    mockRuntimeGetSuccess(response);

    await expect(
      fetchBureaucraticDraftVersion(selectedRef, response.draft_ref),
    ).rejects.toThrow("Bureaucratic draft history does not bind its note text");
  });

  it("requires an exact source profile before reopening a draft", async () => {
    const response = draftVersionResponse();
    await expect(
      fetchBureaucraticDraftVersion(
        { ...selectedRef, manifest_profile_sha256: undefined },
        response.draft_ref,
      ),
    ).rejects.toThrow(
      "Bureaucratic draft source requires an exact manifest profile",
    );
  });
});

function renderResponse(
  temporalScope: Record<string, string> | null,
  sourceRef = selectedRef,
  language = "uk",
) {
  return {
    meta: {
      generated_at: "2026-06-16T09:30:00Z",
      request_id: "req-bureaucratic-render-scope",
      source_kinds: [],
    },
    document: {
      id: "doc-scope-bound",
      packet_id: sourceRef.artifact_id,
      genre: "postanova_kmu",
      jurisdiction: "ua",
      template: {
        id: "ua.kmu.postanova.v1",
        version: "1.0.0",
        genre: "postanova_kmu",
        jurisdiction: "ua",
        locale: "uk-UA",
        legal_review_status: "pending_external_review",
      },
      status: "draft",
      title: "Scope-bound decision",
      language,
      watermark:
        "Generated by PolicyOS / Draft / Not an official state document",
      render_timestamp: "2026-06-16T09:30:00Z",
      packet_hash: sourceRef.artifact_id.slice("sha256:".length),
      temporal_scope: temporalScope,
      trust_view: false,
      blocks: [],
      annexes: [],
      epistemic_summary: {
        evidence_filled: 0,
        model_generated: 0,
        operator_filled: 0,
        imported: 0,
      },
      metadata: {
        source_artifact_kind: sourceRef.kind,
        source_media_type: sourceRef.media_type,
        source_manifest_profile_sha256: sourceRef.manifest_profile_sha256,
      },
    },
    editable_docx: null,
  };
}

function draftVersionResponse({
  parentDraftRef = null,
  version = 1,
}: {
  parentDraftRef?: typeof selectedRef | null;
  version?: number;
} = {}): BureaucraticDraftVersion {
  const draftRef = {
    artifact_id: `sha256:${"c".repeat(64)}`,
    kind: "runtime.bureaucratic_draft",
    media_type: "application/json",
    manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
  } as unknown as BureaucraticDraftVersion["draft_ref"];
  const noteText = "Saved operator note";
  const noteSha256 = `sha256:${createHash("sha256")
    .update(noteText, "utf8")
    .digest("hex")}`;
  const document = {
    ...renderResponse(null).document,
    blocks: [
      {
        id: "operator_note",
        kind: "paragraph" as const,
        title: "Operator note",
        text: noteText,
        level: 1,
        epistemic_origin: "operator_filled" as const,
        authorship: {
          author: "Operator",
          author_role: "analyst",
          agent_version: null,
          timestamp: "2026-06-16T10:00:00Z",
          reviewed_by_human: false,
        },
        metadata: { content_language: "uk" },
      },
    ],
  };
  return {
    meta: {
      request_id: "draft-save",
      generated_at: "2026-06-16T10:00:00Z",
      source_kinds: [],
    },
    draft_ref: draftRef,
    draft_version: version,
    schema_version: "bureaucratic-draft.v1",
    source_ref: selectedRef,
    source_packet_sha256: `sha256:${document.packet_hash}`,
    parent_draft_ref: parentDraftRef,
    document: {
      ...document,
      metadata: {
        ...document.metadata,
        source_manifest_profile_sha256: selectedRef.manifest_profile_sha256,
      },
    },
    template_ref: document.template,
    rule_version_ref: null,
    rule_version_status: "not_established",
    changed_fields: [
      {
        block_id: "operator_note",
        field: "text",
        before_sha256: `sha256:${createHash("sha256").update("").digest("hex")}`,
        after_sha256: noteSha256,
        language: "uk",
      },
    ],
    editable_paths: [],
    actor_sub: "analyst-1",
    actor_role: "analyst",
    authored_at: "2026-06-16T10:00:00Z",
    created_at: "2026-06-16T10:00:01Z",
    currentness: "current",
    currentness_reason: "source_profile_matches",
    recheck_status: "selected_source_rechecked",
  } as BureaucraticDraftVersion;
}
