import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createHash } from "node:crypto";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  BureaucraticDraftVersion,
  BureaucraticRenderResponse,
} from "@/api/validators";
import type { BureaucraticRenderRequest } from "@/api/hooks/useBureaucraticRender";

const {
  exportCapturedResponseBytesMock,
  fetchBureaucraticDraftExportMock,
  readInArtifactScopeMock,
  saveBureaucraticDraftVersionMock,
  useArtifactReadScopeMock,
  useBureaucraticDraftVersionMock,
} = vi.hoisted(() => ({
  exportCapturedResponseBytesMock: vi.fn(),
  fetchBureaucraticDraftExportMock: vi.fn(),
  readInArtifactScopeMock: vi.fn(async (_scope, read) => read()),
  saveBureaucraticDraftVersionMock: vi.fn(),
  useArtifactReadScopeMock: vi.fn(),
  useBureaucraticDraftVersionMock: vi.fn(),
}));

vi.mock("@/api/hooks/useBureaucraticRender", () => ({
  fetchBureaucraticDraftExport: (...args: unknown[]) =>
    fetchBureaucraticDraftExportMock(...args),
  saveBureaucraticDraftVersion: (...args: unknown[]) =>
    saveBureaucraticDraftVersionMock(...args),
  useBureaucraticDraftVersion: (...args: unknown[]) =>
    useBureaucraticDraftVersionMock(...args),
}));

vi.mock("@/api/hooks/useArtifactReadScope", () => ({
  readInArtifactScope: (scope: unknown, read: () => Promise<unknown>) =>
    readInArtifactScopeMock(scope, read),
  useArtifactReadScope: (...args: unknown[]) =>
    useArtifactReadScopeMock(...args),
}));

vi.mock("@/shared/ui/dataExport", () => ({
  exportCapturedResponseBytes: (...args: unknown[]) =>
    exportCapturedResponseBytesMock(...args),
}));

import { BureaucraticDraftEditor } from "./BureaucraticDraftEditor";

const sourceRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "scientist.decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};

const reader = {
  generation: 1,
  tenantId: "tenant-a",
  cellId: "cell-a",
  userId: "analyst-1",
  principalType: "human",
  mfaVerified: true,
  roles: ["analyst"],
  permissions: ["artifacts.render"],
};

const request: BureaucraticRenderRequest = {
  genre: "postanova_kmu" as const,
  jurisdiction: "ua",
  templateVersion: "1.0.0",
  language: "uk" as const,
  temporalScope: null,
  trustView: false,
};

beforeEach(() => {
  useArtifactReadScopeMock.mockReset().mockReturnValue(reader);
  useBureaucraticDraftVersionMock.mockReset().mockImplementation(() => ({
    data: undefined,
    isError: false,
    isLoading: false,
  }));
  saveBureaucraticDraftVersionMock.mockReset();
  fetchBureaucraticDraftExportMock.mockReset();
  readInArtifactScopeMock.mockClear();
  exportCapturedResponseBytesMock.mockReset();
});

describe("BureaucraticDraftEditor", () => {
  it("saves a new bounded version, reopens the exact ref, and exports saved bytes", async () => {
    const version = draftVersionResponse();
    saveBureaucraticDraftVersionMock.mockResolvedValue(version);
    useBureaucraticDraftVersionMock.mockImplementation(
      (_source: unknown, ref: unknown) => ({
        data: ref ? version : undefined,
        isError: false,
        isLoading: false,
      }),
    );
    const bytes = new TextEncoder().encode("<html>saved</html>");
    fetchBureaucraticDraftExportMock.mockResolvedValue({
      receipt: {
        filename: "saved.html",
        content_type: "text/html;charset=utf-8",
      },
      bytes,
    });
    const onDraftDocumentChange = vi.fn();
    const user = userEvent.setup();
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={onDraftDocumentChange}
      />,
    );

    const field = screen.getByRole("textbox", { name: "Editable text" });
    await user.clear(field);
    await user.type(field, "New operator note");
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );

    await screen.findByText("Saved draft version 1.");
    expect(saveBureaucraticDraftVersionMock).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceRef,
        request,
        edit: {
          block_id: "operator_note",
          field: "text",
          base_sha256: digest("Base operator note"),
          text: "New operator note",
          language: "uk",
        },
        parentDraftRef: undefined,
      }),
    );
    expect(useBureaucraticDraftVersionMock).toHaveBeenLastCalledWith(
      sourceRef,
      version.draft_ref,
    );
    await waitFor(() =>
      expect(onDraftDocumentChange).toHaveBeenCalledWith(version.document),
    );

    await user.click(screen.getByRole("button", { name: "Download HTML" }));
    expect(fetchBureaucraticDraftExportMock).toHaveBeenCalledWith(
      sourceRef,
      version.draft_ref,
      "html",
      version,
    );
    expect(exportCapturedResponseBytesMock).toHaveBeenCalledWith(
      "saved.html",
      bytes,
      "text/html;charset=utf-8",
    );
  });

  it("keeps the edit visible after a conflict and does not retry automatically", async () => {
    saveBureaucraticDraftVersionMock.mockRejectedValue({
      status: 409,
      code: "bureaucratic_draft_conflict",
    });
    const user = userEvent.setup();
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={vi.fn()}
      />,
    );
    const field = screen.getByRole("textbox", { name: "Editable text" });
    await user.clear(field);
    await user.type(field, "Keep this text");
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The source or draft changed.",
    );
    expect(field).toHaveValue("Keep this text");
    expect(saveBureaucraticDraftVersionMock).toHaveBeenCalledOnce();

    const firstAuthoredAt =
      saveBureaucraticDraftVersionMock.mock.calls[0]?.[0].authoredAt;
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );
    expect(saveBureaucraticDraftVersionMock).toHaveBeenCalledTimes(2);
    expect(saveBureaucraticDraftVersionMock.mock.calls[1]?.[0].authoredAt).toBe(
      firstAuthoredAt,
    );
  });

  it("preserves local text and identifies a decision that needs review on save", async () => {
    saveBureaucraticDraftVersionMock.mockRejectedValue({
      status: 409,
      code: "bureaucratic_draft_decision_not_current",
    });
    const user = userEvent.setup();
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={vi.fn()}
      />,
    );
    const field = screen.getByRole("textbox", { name: "Editable text" });
    await user.clear(field);
    await user.type(field, "Keep this text for review");
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This decision needs review or its current status could not be confirmed.",
    );
    expect(field).toHaveValue("Keep this text for review");
    expect(saveBureaucraticDraftVersionMock).toHaveBeenCalledOnce();
  });

  it.each([
    [
      "source_profile_changed",
      "This draft uses a stale source profile and cannot be exported as current.",
    ],
    [
      "decision_validity_not_current",
      "This decision needs review or its current status could not be confirmed. The saved version remains in history; editing and export are unavailable.",
    ],
  ] as const)(
    "keeps a stale draft (%s) in history and disables its actions",
    async (reason, expectedMessage) => {
      const version = draftVersionResponse();
      const stale: BureaucraticDraftVersion = {
        ...version,
        editable_paths: [],
        currentness: "stale",
        currentness_reason: reason,
        recheck_status: reason,
      };
      saveBureaucraticDraftVersionMock.mockResolvedValue(version);
      useBureaucraticDraftVersionMock.mockImplementation(
        (_source: unknown, ref: unknown) => ({
          data: ref ? stale : undefined,
          isError: false,
          isLoading: false,
        }),
      );
      const onDraftDocumentChange = vi.fn();
      const user = userEvent.setup();
      render(
        <BureaucraticDraftEditor
          sourceRef={sourceRef}
          rendered={renderedResponse()}
          request={request}
          onLanguageChange={vi.fn()}
          onDraftDocumentChange={onDraftDocumentChange}
        />,
      );

      await user.clear(screen.getByRole("textbox", { name: "Editable text" }));
      await user.type(
        screen.getByRole("textbox", { name: "Editable text" }),
        "A note saved before review",
      );
      await user.click(
        screen.getByRole("button", { name: "Save as a new draft version" }),
      );

      expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Draft version 1" }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Download HTML" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Download editable DOCX" }),
      ).toBeDisabled();
      expect(fetchBureaucraticDraftExportMock).not.toHaveBeenCalled();
      await waitFor(() =>
        expect(onDraftDocumentChange).toHaveBeenLastCalledWith(null),
      );
    },
  );

  it("maps a decision-status export denial without creating a file", async () => {
    const version = draftVersionResponse();
    saveBureaucraticDraftVersionMock.mockResolvedValue(version);
    useBureaucraticDraftVersionMock.mockImplementation(
      (_source: unknown, ref: unknown) => ({
        data: ref ? version : undefined,
        isError: false,
        isLoading: false,
      }),
    );
    fetchBureaucraticDraftExportMock.mockRejectedValue({
      status: 409,
      code: "bureaucratic_draft_decision_not_current",
    });
    const user = userEvent.setup();
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={vi.fn()}
      />,
    );
    await user.clear(screen.getByRole("textbox", { name: "Editable text" }));
    await user.type(
      screen.getByRole("textbox", { name: "Editable text" }),
      "A saved note",
    );
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );
    await screen.findByText("Saved draft version 1.");
    await user.click(screen.getByRole("button", { name: "Download HTML" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This decision needs review or its current status could not be confirmed.",
    );
    expect(exportCapturedResponseBytesMock).not.toHaveBeenCalled();
  });

  it("distinguishes a source authority denial from a stale draft and exports no bytes", async () => {
    const version = draftVersionResponse();
    saveBureaucraticDraftVersionMock.mockResolvedValue(version);
    useBureaucraticDraftVersionMock.mockImplementation(
      (_source: unknown, ref: unknown) => ({
        data: ref ? version : undefined,
        isError: false,
        isLoading: false,
      }),
    );
    fetchBureaucraticDraftExportMock.mockRejectedValue({
      status: 409,
      code: "authority_surface_admission_blocked",
      problem: {
        extensions: {
          authority_surface_decision: {
            reason: "authority_purpose_forbidden",
            may_not_use_for: ["publication", "policy_recommendation"],
          },
        },
      },
    });
    const user = userEvent.setup();
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={vi.fn()}
      />,
    );

    const field = screen.getByRole("textbox", { name: "Editable text" });
    await user.clear(field);
    await user.type(field, "Keep this saved note");
    await user.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );
    await screen.findByText("Saved draft version 1.");

    await user.click(screen.getByRole("button", { name: "Download HTML" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This source does not authorize exporting this saved draft. No file was created.",
    );
    expect(screen.queryByText(/stale source profile/u)).not.toBeInTheDocument();
    expect(exportCapturedResponseBytesMock).not.toHaveBeenCalled();
  });

  it("does not expose an editable control without the server permission", () => {
    useArtifactReadScopeMock.mockReturnValue({
      ...reader,
      permissions: [],
    });
    render(
      <BureaucraticDraftEditor
        sourceRef={sourceRef}
        rendered={renderedResponse()}
        request={request}
        onLanguageChange={vi.fn()}
        onDraftDocumentChange={vi.fn()}
      />,
    );

    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.getByText(/does not permit this edit/)).toBeInTheDocument();
  });
});

function renderedResponse(): BureaucraticRenderResponse {
  return {
    meta: {
      request_id: "render-1",
      generated_at: "2026-06-16T10:00:00Z",
      source_kinds: [],
    },
    document: {
      id: "document-1",
      packet_id: sourceRef.artifact_id,
      packet_hash: sourceRef.artifact_id.slice("sha256:".length),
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
      title: "Test document",
      language: "uk",
      watermark:
        "Generated by PolicyOS / Draft / Not an official state document",
      trust_view: false,
      blocks: [noteBlock("Base operator note")],
      annexes: [],
      metadata: {
        source_artifact_kind: sourceRef.kind,
        source_media_type: sourceRef.media_type,
        source_manifest_profile_sha256: sourceRef.manifest_profile_sha256,
      },
    },
    editable_paths: [
      {
        block_id: "operator_note",
        field: "text",
        base_sha256: digest("Base operator note"),
        language: "uk",
      },
    ],
  } as unknown as BureaucraticRenderResponse;
}

function draftVersionResponse(): BureaucraticDraftVersion {
  const draftRef = {
    artifact_id: `sha256:${"c".repeat(64)}`,
    kind: "runtime.bureaucratic_draft",
    media_type: "application/json",
    manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
  };
  const noteText = "New operator note";
  const document = {
    ...renderedResponse().document,
    blocks: [noteBlock(noteText)],
  };
  return {
    meta: { request_id: "draft-1", generated_at: "2026-06-16T10:00:00Z" },
    draft_ref: draftRef,
    draft_version: 1,
    schema_version: "bureaucratic-draft.v1",
    source_ref: sourceRef,
    source_packet_sha256: `sha256:${document.packet_hash}`,
    parent_draft_ref: null,
    document,
    template_ref: document.template,
    rule_version_ref: null,
    rule_version_status: "not_established",
    changed_fields: [
      {
        block_id: "operator_note",
        field: "text",
        before_sha256: digest(""),
        after_sha256: digest(noteText),
        language: "uk",
      },
    ],
    editable_paths: [
      {
        block_id: "operator_note",
        field: "text",
        base_sha256: digest(noteText),
        language: "uk",
      },
    ],
    actor_sub: "analyst-1",
    actor_role: "analyst",
    authored_at: "2026-06-16T10:00:00Z",
    created_at: "2026-06-16T10:00:01Z",
    currentness: "current",
    currentness_reason: "source_profile_matches",
    recheck_status: "selected_source_rechecked",
  } as BureaucraticDraftVersion;
}

function noteBlock(text: string) {
  return {
    id: "operator_note",
    kind: "paragraph" as const,
    title: "Operator note",
    text,
    level: 1,
    epistemic_origin: "operator_filled" as const,
    metadata: { content_language: "uk" },
  };
}

function digest(value: string) {
  return `sha256:${createHash("sha256").update(value, "utf8").digest("hex")}`;
}
