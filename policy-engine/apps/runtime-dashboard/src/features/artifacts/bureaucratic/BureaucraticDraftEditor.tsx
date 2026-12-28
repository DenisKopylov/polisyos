import { useEffect, useMemo, useState } from "react";

import { classifyRuntimeApiError, isRuntimeApiRequestError } from "@/api/http";
import {
  fetchBureaucraticDraftExport,
  saveBureaucraticDraftVersion,
  useBureaucraticDraftVersion,
  type BureaucraticRenderRequest,
} from "@/api/hooks/useBureaucraticRender";
import {
  readInArtifactScope,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import type { BureaucraticRenderResponse } from "@/api/validators";
import type { EvidenceArtifactRef } from "@/shared/lib/domain/evidence";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import { Button } from "@polisyos/atlas-ui";

import type { BureaucraticDocumentAST } from "./ast/bureaucratic-document-ast";

type FailureKey =
  | "pages.artifacts.bureaucratic.draftAccessRevoked"
  | "pages.artifacts.bureaucratic.draftConflict"
  | "pages.artifacts.bureaucratic.draftDecisionNotCurrent"
  | "pages.artifacts.bureaucratic.draftExportAuthorityBlocked"
  | "pages.artifacts.bureaucratic.draftForbidden"
  | "pages.artifacts.bureaucratic.draftInvalid"
  | "pages.artifacts.bureaucratic.draftNetworkError"
  | "pages.artifacts.bureaucratic.draftNotFound"
  | "pages.artifacts.bureaucratic.draftReopenError"
  | "pages.artifacts.bureaucratic.draftSaveError"
  | "pages.artifacts.bureaucratic.draftSourceStale";

type BureaucraticDraftEditorProps = {
  sourceRef?: EvidenceArtifactRef;
  rendered: BureaucraticRenderResponse;
  request: BureaucraticRenderRequest;
  onLanguageChange: (language: "en" | "uk") => void;
  onDraftDocumentChange: (document: BureaucraticDocumentAST | null) => void;
};

type DraftContextState = {
  history: Array<{
    artifactRef: EvidenceArtifactRef;
    version: number;
  }>;
  selectedRef: EvidenceArtifactRef | null;
};

type EditState = {
  contextKey: string;
  text: string;
  touched: boolean;
};

type AuthoredAtState = {
  operationKey: string;
  authoredAt: string;
};

const EXACT_PROFILE = /^sha256:[0-9a-f]{64}$/u;

export function BureaucraticDraftEditor({
  sourceRef,
  rendered,
  request,
  onLanguageChange,
  onDraftDocumentChange,
}: BureaucraticDraftEditorProps) {
  const { t } = useOptionalI18n();
  const reader = useArtifactReadScope();
  const language = request.language === "en" ? "en" : "uk";
  const contextKey = useMemo(
    () =>
      JSON.stringify([
        sourceRef ? evidenceArtifactRefKey(sourceRef) : null,
        request.genre,
        request.jurisdiction ?? "unselected",
        request.templateVersion ?? rendered.document.template.version,
        language,
        request.temporalScope ?? null,
        request.trustView ?? false,
      ]),
    [language, rendered.document.template.version, request, sourceRef],
  );
  const [contexts, setContexts] = useState<Record<string, DraftContextState>>(
    {},
  );
  const [editState, setEditState] = useState<EditState | null>(null);
  const [authoredAtState, setAuthoredAtState] =
    useState<AuthoredAtState | null>(null);
  const [saving, setSaving] = useState(false);
  const [exporting, setExporting] = useState<"html" | "docx" | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [failureKey, setFailureKey] = useState<FailureKey | null>(null);
  const [exportFailureKey, setExportFailureKey] = useState<FailureKey | null>(
    null,
  );
  const context = contexts[contextKey] ?? { history: [], selectedRef: null };
  const selectedRef = context.selectedRef;
  const draftQuery = useBureaucraticDraftVersion(sourceRef, selectedRef);
  const selectedDraft = draftQuery.data;
  const selectedDraftPending = Boolean(selectedRef && draftQuery.isLoading);
  const selectedDraftFailed = Boolean(selectedRef && draftQuery.isError);
  const currentnessIsStale = selectedDraft?.currentness === "stale";
  const editablePaths = currentnessIsStale
    ? []
    : (selectedDraft?.editable_paths ?? rendered.editable_paths ?? []);
  const editablePath = editablePaths.find(
    (path) => path.block_id === "operator_note" && path.field === "text",
  );
  const baseDocument = selectedDraft?.document ?? rendered.document;
  const note = findOperatorNote(baseDocument);
  const noteRequiresReentry = Boolean(
    note.text && note.contentLanguage && note.contentLanguage !== language,
  );
  const editForContext =
    editState?.contextKey === contextKey ? editState : null;
  const baseText = noteRequiresReentry ? "" : note.text;
  const text = editForContext?.text ?? baseText;
  const reentryRequired = noteRequiresReentry && !editForContext?.touched;
  const exactSourceSelected = Boolean(
    sourceRef &&
    sourceRef.artifact_id === rendered.document.packet_id &&
    EXACT_PROFILE.test(sourceRef.manifest_profile_sha256 ?? ""),
  );
  const hasEditPermission = Boolean(
    reader &&
    reader.roles.some((role) => role === "analyst" || role === "admin") &&
    reader.permissions?.includes("artifacts.render"),
  );
  const mayEdit = Boolean(
    request.jurisdiction === "ua" &&
    exactSourceSelected &&
    hasEditPermission &&
    editablePath &&
    !currentnessIsStale &&
    !selectedDraftPending &&
    !selectedDraftFailed,
  );
  const hasUnsavedChanges = text !== note.text;
  const canSave = Boolean(
    mayEdit && hasUnsavedChanges && !reentryRequired && !saving,
  );
  const saveOperationKey = JSON.stringify([
    sourceRef ? evidenceArtifactRefKey(sourceRef) : null,
    request.genre,
    request.jurisdiction ?? "unselected",
    request.templateVersion ?? rendered.document.template.version,
    request.temporalScope ?? null,
    request.trustView ?? false,
    language,
    selectedDraft?.draft_ref ?? null,
    editablePath?.base_sha256 ?? null,
    text,
  ]);
  const canExportSavedDraft = Boolean(
    exactSourceSelected &&
    reader &&
    selectedRef &&
    selectedDraft?.currentness === "current" &&
    !exporting,
  );

  useEffect(() => {
    if (draftQuery.isError) {
      setFailureKey(failureFor(draftQuery.error, "read"));
      onDraftDocumentChange(null);
    } else if (draftQuery.data) {
      setFailureKey(null);
      onDraftDocumentChange(
        draftQuery.data.currentness === "current"
          ? (draftQuery.data.document as BureaucraticDocumentAST)
          : null,
      );
    } else if (!selectedRef) {
      setFailureKey(null);
      onDraftDocumentChange(null);
    }
  }, [
    draftQuery.data,
    draftQuery.error,
    draftQuery.isError,
    onDraftDocumentChange,
    selectedRef,
  ]);

  function updateContext(update: Partial<DraftContextState>) {
    setContexts((previous) => ({
      ...previous,
      [contextKey]: {
        ...(previous[contextKey] ?? { history: [], selectedRef: null }),
        ...update,
      },
    }));
  }

  function changeText(nextText: string) {
    setEditState({ contextKey, text: nextText, touched: true });
    setFailureKey(null);
    setExportFailureKey(null);
    setStatusMessage(null);
  }

  async function saveVersion() {
    if (
      !canSave ||
      request.jurisdiction !== "ua" ||
      !sourceRef ||
      !reader ||
      !editablePath
    ) {
      return;
    }
    const authoredAt =
      authoredAtState?.operationKey === saveOperationKey
        ? authoredAtState.authoredAt
        : new Date().toISOString();
    setAuthoredAtState({ operationKey: saveOperationKey, authoredAt });
    setSaving(true);
    setFailureKey(null);
    setStatusMessage(null);
    try {
      const saved = await readInArtifactScope(reader, () =>
        saveBureaucraticDraftVersion({
          sourceRef,
          request: {
            ...request,
            language,
            templateVersion:
              request.templateVersion ?? rendered.document.template.version,
          },
          edit: {
            block_id: "operator_note",
            field: "text",
            base_sha256: editablePath.base_sha256,
            text,
            language,
          },
          authoredAt,
          parentDraftRef:
            selectedDraft?.currentness === "current"
              ? selectedDraft.draft_ref
              : undefined,
        }),
      );
      const savedRef = saved.draft_ref;
      const savedRefKey = evidenceArtifactRefKey(savedRef);
      const existing = context.history.some(
        (entry) => evidenceArtifactRefKey(entry.artifactRef) === savedRefKey,
      );
      updateContext({
        history: existing
          ? context.history
          : [
              ...context.history,
              { artifactRef: savedRef, version: saved.draft_version },
            ],
        selectedRef: savedRef,
      });
      setEditState(null);
      setAuthoredAtState(null);
      onDraftDocumentChange(saved.document as BureaucraticDocumentAST);
      setStatusMessage(
        t("pages.artifacts.bureaucratic.draftSaved", {
          version: saved.draft_version,
        }),
      );
    } catch (error) {
      setFailureKey(failureFor(error, "save"));
    } finally {
      setSaving(false);
    }
  }

  async function exportSavedVersion(format: "html" | "docx") {
    if (
      !canExportSavedDraft ||
      !sourceRef ||
      !selectedRef ||
      !selectedDraft ||
      !reader
    ) {
      return;
    }
    setExporting(format);
    setExportFailureKey(null);
    try {
      const exported = await readInArtifactScope(reader, () =>
        fetchBureaucraticDraftExport(
          sourceRef,
          selectedRef,
          format,
          selectedDraft,
        ),
      );
      exportCapturedResponseBytes(
        exported.receipt.filename,
        exported.bytes,
        exported.receipt.content_type,
      );
    } catch (error) {
      setExportFailureKey(failureFor(error, "export"));
    } finally {
      setExporting(null);
    }
  }

  const languageSelectId = "bureaucratic-document-language";
  const noteId = "bureaucratic-operator-note";
  const selectedVersion = selectedDraft?.draft_version;

  return (
    <section
      aria-labelledby="bureaucratic-editor-title"
      className="border-line bg-panel space-y-3 rounded-lg border p-3"
    >
      <h4 id="bureaucratic-editor-title" className="font-semibold">
        {t("pages.artifacts.bureaucratic.editorTitle")}
      </h4>
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor={languageSelectId} className="text-sm font-medium">
          {t("pages.artifacts.bureaucratic.documentLanguage")}
        </label>
        <select
          id={languageSelectId}
          value={language}
          disabled={saving || exporting !== null}
          onChange={(event) =>
            onLanguageChange(event.target.value === "en" ? "en" : "uk")
          }
          className="border-line bg-panel rounded-md border px-2 py-1 text-sm"
        >
          <option value="en">
            {t("pages.artifacts.bureaucratic.documentLanguageOptions.en")}
          </option>
          <option value="uk">
            {t("pages.artifacts.bureaucratic.documentLanguageOptions.uk")}
          </option>
        </select>
      </div>

      {context.history.length > 0 ? (
        <div
          className="flex flex-wrap items-center gap-2"
          aria-label={t("pages.artifacts.bureaucratic.editorTitle")}
        >
          <Button
            size="sm"
            type="button"
            variant={selectedRef ? "ghost" : "primary"}
            disabled={saving || exporting !== null}
            onClick={() => {
              onDraftDocumentChange(null);
              updateContext({ selectedRef: null });
            }}
          >
            {t("pages.artifacts.bureaucratic.rendered")}
          </Button>
          {context.history.map((entry) => {
            const refKey = evidenceArtifactRefKey(entry.artifactRef);
            return (
              <Button
                key={refKey}
                size="sm"
                type="button"
                variant={
                  selectedRef && evidenceArtifactRefKey(selectedRef) === refKey
                    ? "primary"
                    : "ghost"
                }
                disabled={saving || exporting !== null}
                onClick={() => {
                  onDraftDocumentChange(null);
                  updateContext({ selectedRef: entry.artifactRef });
                }}
              >
                {t("pages.artifacts.bureaucratic.draftVersion", {
                  version: entry.version,
                })}
              </Button>
            );
          })}
        </div>
      ) : null}

      {draftQuery.isLoading ? (
        <p className="text-muted text-sm">
          {t("pages.artifacts.bureaucratic.loading")}
        </p>
      ) : null}
      {draftQuery.isError ? (
        <div className="flex flex-wrap items-center gap-2">
          <p role="alert" className="text-danger text-sm">
            {t(failureKey ?? "pages.artifacts.bureaucratic.draftReopenError")}
          </p>
          <Button
            size="sm"
            type="button"
            variant="ghost"
            onClick={() => void draftQuery.refetch()}
          >
            {t("common.retry")}
          </Button>
        </div>
      ) : null}
      {currentnessIsStale ? (
        <p role="status" className="text-danger text-sm">
          {t(
            selectedDraft.currentness_reason === "decision_validity_not_current"
              ? "pages.artifacts.bureaucratic.draftDecisionNotCurrent"
              : "pages.artifacts.bureaucratic.draftSourceStale",
          )}
        </p>
      ) : null}

      {mayEdit && editablePath ? (
        <>
          <label htmlFor={noteId} className="text-sm font-medium">
            {t("pages.artifacts.bureaucratic.editableText")}
          </label>
          <textarea
            id={noteId}
            value={text}
            disabled={!mayEdit || saving || exporting !== null}
            onChange={(event) => changeText(event.target.value)}
            rows={4}
            className="border-line bg-panel w-full rounded-md border p-2 text-sm"
          />
          {reentryRequired ? (
            <p role="status" className="text-muted text-sm">
              {t("pages.artifacts.bureaucratic.draftLanguageReentry")}
            </p>
          ) : null}
          {hasUnsavedChanges ? (
            <p role="status" className="text-muted text-sm">
              {t("pages.artifacts.bureaucratic.unsavedDraft")}
            </p>
          ) : null}
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              type="button"
              variant="primary"
              disabled={!canSave}
              onClick={() => void saveVersion()}
            >
              {saving
                ? t("pages.artifacts.bureaucratic.savingDraft")
                : t("pages.artifacts.bureaucratic.saveDraft")}
            </Button>
            <Button
              size="sm"
              type="button"
              variant="ghost"
              disabled={!hasUnsavedChanges || saving || exporting !== null}
              onClick={() => {
                setEditState(null);
                setFailureKey(null);
                setStatusMessage(null);
              }}
            >
              {t("pages.artifacts.bureaucratic.cancelDraftEdits")}
            </Button>
          </div>
        </>
      ) : hasEditPermission &&
        !currentnessIsStale &&
        !selectedDraftPending &&
        !selectedDraftFailed ? (
        <p className="text-muted text-sm">
          {t("pages.artifacts.bureaucratic.noEditableFields")}
        </p>
      ) : !hasEditPermission ? (
        <p className="text-muted text-sm">
          {t("pages.artifacts.bureaucratic.draftForbidden")}
        </p>
      ) : null}

      {failureKey && !draftQuery.isError ? (
        <p role="alert" className="text-danger text-sm">
          {t(failureKey)}
        </p>
      ) : null}
      {statusMessage ? (
        <p role="status" className="text-muted text-sm">
          {statusMessage}
        </p>
      ) : null}

      {selectedDraft ? (
        <div className="flex flex-wrap items-center gap-2 border-t pt-3">
          <span className="text-muted mr-1 text-sm">
            {t("pages.artifacts.bureaucratic.draftVersion", {
              version: selectedDraft.draft_version,
            })}
          </span>
          <Button
            size="sm"
            type="button"
            variant="ghost"
            disabled={!canExportSavedDraft}
            onClick={() => void exportSavedVersion("html")}
          >
            {exporting === "html"
              ? t("pages.artifacts.bureaucratic.savingDraft")
              : t("pages.artifacts.bureaucratic.htmlDownload")}
          </Button>
          <Button
            size="sm"
            type="button"
            variant="ghost"
            disabled={!canExportSavedDraft}
            onClick={() => void exportSavedVersion("docx")}
          >
            {exporting === "docx"
              ? t("pages.artifacts.bureaucratic.docxPreparing")
              : t("pages.artifacts.bureaucratic.docxDownload")}
          </Button>
        </div>
      ) : null}
      {exportFailureKey ? (
        <p role="alert" className="text-danger text-sm">
          {t(exportFailureKey)}
        </p>
      ) : null}
    </section>
  );
}

function findOperatorNote(document: { blocks?: unknown; annexes?: unknown }) {
  const matches: Array<{ text?: unknown; metadata?: unknown }> = [];
  const visit = (blocks: unknown) => {
    if (!Array.isArray(blocks)) return;
    for (const value of blocks) {
      if (typeof value !== "object" || value === null) continue;
      const block = value as {
        id?: unknown;
        text?: unknown;
        metadata?: unknown;
        children?: unknown;
      };
      if (block.id === "operator_note") matches.push(block);
      visit(block.children);
    }
  };
  visit(document.blocks);
  visit(document.annexes);
  const block = matches[0];
  const metadata =
    typeof block?.metadata === "object" && block.metadata !== null
      ? (block.metadata as Record<string, unknown>)
      : undefined;
  const rawLanguage = metadata?.content_language;
  return {
    text: typeof block?.text === "string" ? block.text : "",
    contentLanguage: typeof rawLanguage === "string" ? rawLanguage : undefined,
  };
}

function failureFor(
  error: unknown,
  operation: "read" | "save" | "export",
): FailureKey {
  if (isRuntimeApiRequestError(error)) {
    if (error.code === "bureaucratic_draft_decision_not_current") {
      return "pages.artifacts.bureaucratic.draftDecisionNotCurrent";
    }
    if (
      operation === "export" &&
      error.code === "authority_surface_admission_blocked"
    ) {
      return "pages.artifacts.bureaucratic.draftExportAuthorityBlocked";
    }
    if (error.status === 0 || classifyRuntimeApiError(error) === "network") {
      return "pages.artifacts.bureaucratic.draftNetworkError";
    }
    if (error.status === 401) {
      return "pages.artifacts.bureaucratic.draftAccessRevoked";
    }
    if (error.status === 403) {
      return operation === "save"
        ? "pages.artifacts.bureaucratic.draftForbidden"
        : "pages.artifacts.bureaucratic.draftAccessRevoked";
    }
    if (error.status === 404) {
      return "pages.artifacts.bureaucratic.draftNotFound";
    }
    if (error.status === 409) {
      return operation === "export"
        ? "pages.artifacts.bureaucratic.draftSourceStale"
        : "pages.artifacts.bureaucratic.draftConflict";
    }
    if (error.status === 400 || error.status === 422) {
      return "pages.artifacts.bureaucratic.draftInvalid";
    }
  }
  return operation === "save"
    ? "pages.artifacts.bureaucratic.draftSaveError"
    : "pages.artifacts.bureaucratic.draftReopenError";
}
