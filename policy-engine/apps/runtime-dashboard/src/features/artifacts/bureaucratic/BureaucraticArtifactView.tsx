import {
  useCallback,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Download, FileCheck2, Printer } from "lucide-react";

import {
  readInArtifactScope,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import {
  fetchBureaucraticEditableDocx,
  fetchBureaucraticRender,
  useBureaucraticRender,
  type BureaucraticRenderRequest,
} from "@/api/hooks/useBureaucraticRender";
import type { EvidenceArtifactRef } from "@/shared/lib/domain/evidence";
import { fromApiTemporalScope } from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "@/shared/ui/temporal/TemporalRuntimeBridge";
import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import { Button, Checkbox } from "@polisyos/atlas-ui";

import {
  type BureaucraticDocumentAST,
  type BureaucraticGenre,
} from "./ast/bureaucratic-document-ast";
import { validateBureaucraticDocumentAST } from "./ast/bureaucratic-document-ast";
import { BureaucraticGenrePicker } from "./BureaucraticGenrePicker";
import { exportBureaucraticCsv } from "./export/export-csv";
import { decodeBureaucraticDocx } from "./export/export-docx";
import { exportBureaucraticHtml } from "./export/export-html";
import { printBureaucraticHtml } from "./export/export-pdf";
import { checkBureaucraticExportParity } from "./export/parity-check";
import { BureaucraticDraftEditor } from "./BureaucraticDraftEditor";
import { AnalitichnaZapyskaRenderer } from "./renderers/AnalitichnaZapyskaRenderer";
import { ExpertVysnovokRenderer } from "./renderers/ExpertVysnovokRenderer";
import { PostanovaKMURenderer } from "./renderers/PostanovaKMURenderer";
import { ZakonoproektRenderer } from "./renderers/ZakonoproektRenderer";

type BureaucraticArtifactViewProps =
  | { artifactRef: EvidenceArtifactRef; artifactId?: never }
  | { artifactId: string; artifactRef?: never };

export function BureaucraticArtifactView({
  artifactRef,
  artifactId,
}: BureaucraticArtifactViewProps) {
  const renderSource = artifactRef ?? artifactId;
  const sourceArtifactId =
    typeof renderSource === "string" ? renderSource : renderSource.artifact_id;
  const [genre, setGenre] = useState<BureaucraticGenre>("postanova_kmu");
  const [jurisdiction, setJurisdiction] = useState<"ua" | null>(null);
  const [language, setLanguage] = useState<"en" | "uk">("uk");
  const [trustView, setTrustView] = useState(false);
  const [selectedDraftDocument, setSelectedDraftDocument] = useState<{
    key: string;
    document: BureaucraticDocumentAST;
  } | null>(null);
  const { t } = useOptionalI18n();
  const readScope = useArtifactReadScope();
  const temporal = useMaybeTemporalCursor();
  const instanceId = useId();
  const jurisdictionSelectId = `bureaucratic-jurisdiction-${instanceId}`;
  const jurisdictionHelpId = `${jurisdictionSelectId}-help`;
  const request: BureaucraticRenderRequest = {
    genre,
    jurisdiction,
    language,
    temporalScope: temporal?.effectiveScope ?? null,
    trustView,
  };
  const query = useBureaucraticRender(renderSource, {
    ...request,
  });
  const renderedDocument = jurisdiction
    ? (query.data?.document as BureaucraticDocumentAST | undefined)
    : undefined;
  const editorKey = JSON.stringify([
    typeof renderSource === "string"
      ? [renderSource, null, null, null]
      : [
          renderSource.artifact_id,
          renderSource.kind ?? null,
          renderSource.media_type ?? null,
          renderSource.manifest_profile_sha256 ?? null,
        ],
    genre,
    jurisdiction,
    language,
    temporal?.effectiveScope ?? null,
    trustView,
  ]);
  const document =
    selectedDraftDocument?.key === editorKey
      ? selectedDraftDocument.document
      : renderedDocument;
  const printTargetId = `bureaucratic-document-${sourceArtifactId.replace(/[^a-z0-9_-]+/gi, "-")}`;
  const htmlSource = useMemo(
    () => (document ? exportBureaucraticHtml(document) : ""),
    [document],
  );
  const parity = useMemo(
    () =>
      document
        ? checkBureaucraticExportParity(document, htmlSource)
        : undefined,
    [document, htmlSource],
  );
  const validation = useMemo(
    () => (document ? validateBureaucraticDocumentAST(document) : undefined),
    [document],
  );
  const canExport = Boolean(
    !query.isError && validation?.valid && parity?.passed,
  );
  const selection =
    jurisdiction === "ua" &&
    artifactRef?.manifest_profile_sha256 &&
    document &&
    readScope
      ? {
          source: artifactRef,
          request: {
            genre,
            jurisdiction,
            templateVersion: document.template.version,
            language,
            temporalScope: fromApiTemporalScope(document.temporal_scope),
            trustView,
          },
          reader: readScope,
        }
      : null;
  const onDraftDocumentChange = useCallback(
    (nextDocument: BureaucraticDocumentAST | null) =>
      setSelectedDraftDocument(
        nextDocument ? { key: editorKey, document: nextDocument } : null,
      ),
    [editorKey],
  );

  return (
    <section className="border-line bg-panel space-y-4 rounded-xl border p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-muted text-xs uppercase">
            {t("pages.artifacts.bureaucratic.renderAs")}
          </p>
          <h3 className="text-lg font-semibold">
            {t("pages.artifacts.bureaucratic.title")}
          </h3>
        </div>
        <label className="flex items-center gap-2 text-sm font-semibold">
          <Checkbox
            checked={trustView}
            onChange={(event) => setTrustView(event.target.checked)}
          />
          {t("pages.artifacts.bureaucratic.trustView")}
        </label>
      </div>

      <BureaucraticGenrePicker value={genre} onChange={setGenre} />

      <div className="space-y-1">
        <label htmlFor={jurisdictionSelectId} className="text-sm font-medium">
          {t("pages.artifacts.bureaucratic.jurisdiction")}
        </label>
        <select
          id={jurisdictionSelectId}
          aria-describedby={jurisdictionHelpId}
          aria-required="true"
          value={jurisdiction ?? ""}
          onChange={(event) =>
            setJurisdiction(event.target.value === "ua" ? "ua" : null)
          }
          className="border-line bg-panel rounded-md border px-2 py-1 text-sm"
        >
          <option value="" disabled={jurisdiction !== null}>
            {t("pages.artifacts.bureaucratic.jurisdictionPlaceholder")}
          </option>
          <option value="ua">
            {t("pages.artifacts.bureaucratic.jurisdictions.ua")}
          </option>
        </select>
        <p id={jurisdictionHelpId} className="text-muted text-xs">
          {t("pages.artifacts.bureaucratic.jurisdictionSupport")}
        </p>
      </div>

      {jurisdiction === null ? (
        <p role="status" className="text-muted text-sm">
          {t("pages.artifacts.bureaucratic.jurisdictionRequired")}
        </p>
      ) : null}

      {jurisdiction !== null && query.isLoading ? (
        <p className="text-muted text-sm">
          {t("pages.artifacts.bureaucratic.loading")}
        </p>
      ) : null}
      {jurisdiction !== null && query.isError ? (
        <p className="text-danger text-sm">
          {t("pages.artifacts.bureaucratic.error")}
        </p>
      ) : null}

      {document ? (
        <>
          <div className="flex flex-wrap items-center gap-2 print:hidden">
            <BureaucraticExportActions
              key={JSON.stringify([selection, canExport])}
              document={document}
              html={htmlSource}
              canExport={canExport}
              selection={selection}
            />
            <span className="text-muted inline-flex items-center gap-1 text-xs">
              <FileCheck2 className="size-4" aria-hidden="true" />
              {t("pages.artifacts.bureaucratic.htmlValidationStatus", {
                ast: validation?.valid
                  ? t("pages.artifacts.bureaucratic.valid")
                  : t("pages.artifacts.bureaucratic.needsReview"),
                parity: parity?.passed
                  ? t("pages.artifacts.bureaucratic.passed")
                  : t("pages.artifacts.bureaucratic.needsReview"),
              })}
            </span>
          </div>
          <div
            id={printTargetId}
            className="overflow-x-auto rounded-md bg-white p-2"
          >
            <RendererForGenre document={document} />
          </div>
          {jurisdiction !== null && query.data ? (
            <div className="print:hidden">
              <BureaucraticDraftEditor
                sourceRef={artifactRef}
                rendered={query.data}
                request={{
                  ...request,
                  jurisdiction,
                  templateVersion: renderedDocument?.template.version,
                }}
                onLanguageChange={setLanguage}
                onDraftDocumentChange={onDraftDocumentChange}
              />
            </div>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

type BureaucraticExportSelection = {
  source: EvidenceArtifactRef;
  request: BureaucraticRenderRequest;
  reader: NonNullable<ReturnType<typeof useArtifactReadScope>>;
};

type LocalFormat = "html" | "print" | "csv";
type DraftFormat = LocalFormat | "docx";

function BureaucraticExportActions({
  document,
  html,
  selection,
  canExport,
}: {
  document: BureaucraticDocumentAST;
  html: string;
  selection: BureaucraticExportSelection | null;
  canExport: boolean;
}) {
  const { t } = useOptionalI18n();
  const pending = useRef<AbortController | null>(null);
  const [working, setWorking] = useState<DraftFormat | null>(null);
  const [failure, setFailure] = useState<DraftFormat | null>(null);
  const roles = selection?.reader.roles ?? [];
  const canEdit =
    !roles.includes("service") &&
    roles.some((role) => role === "analyst" || role === "admin");

  useLayoutEffect(() => () => pending.current?.abort(), []);

  async function exportDraft(format: DraftFormat) {
    if (pending.current || !canExport) return;
    if (!selection) {
      if (format === "print" || format === "html")
        exportLocal(format, document, html);
      return;
    }
    const { source, request, reader } = selection;
    const controller = new AbortController();
    pending.current = controller;
    setWorking(format);
    setFailure(null);
    try {
      if (format === "docx") {
        const { file, bytes } = await readInArtifactScope(reader, async () => {
          const file = await fetchBureaucraticEditableDocx(
            source,
            request,
            controller.signal,
          );
          return { file, bytes: await decodeBureaucraticDocx(file) };
        });
        controller.signal.throwIfAborted();
        exportCapturedResponseBytes(file.filename, bytes, file.content_type);
      } else {
        const rendered = await readInArtifactScope(reader, () =>
          fetchBureaucraticRender(source, request, {
            signal: controller.signal,
          }),
        );
        controller.signal.throwIfAborted();
        const fresh = rendered.document as BureaucraticDocumentAST;
        const checkedHtml = exportBureaucraticHtml(fresh);
        if (
          !validateBureaucraticDocumentAST(fresh).valid ||
          !checkBureaucraticExportParity(fresh, checkedHtml).passed
        ) {
          throw new Error("The fresh draft did not pass export validation");
        }
        exportLocal(format, fresh, checkedHtml);
      }
    } catch {
      if (!controller.signal.aborted) setFailure(format);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setWorking(null);
    }
  }

  return (
    <>
      <Button
        size="sm"
        type="button"
        variant="ghost"
        disabled={!canExport || working !== null}
        onClick={() => void exportDraft("print")}
      >
        <Printer className="size-4" aria-hidden="true" />
        {t("pages.artifacts.bureaucratic.print")}
      </Button>
      <Button
        size="sm"
        type="button"
        variant="ghost"
        disabled={!canExport || working !== null}
        onClick={() => void exportDraft("html")}
      >
        <Download className="size-4" aria-hidden="true" />
        {t("pages.artifacts.bureaucratic.htmlDownload")}
      </Button>
      {canEdit ? (
        <Button
          size="sm"
          type="button"
          variant="ghost"
          disabled={!canExport || working !== null}
          onClick={() => void exportDraft("csv")}
        >
          <Download className="size-4" aria-hidden="true" />
          {t("pages.artifacts.bureaucratic.csvDownload")}
        </Button>
      ) : null}
      <Button
        size="sm"
        type="button"
        variant="ghost"
        disabled={!canEdit || !canExport || working !== null}
        onClick={() => void exportDraft("docx")}
      >
        {canEdit && canExport ? (
          <Download className="size-4" aria-hidden="true" />
        ) : null}
        {t(
          !canEdit || !canExport
            ? "pages.artifacts.bureaucratic.docxUnavailable"
            : working === "docx"
              ? "pages.artifacts.bureaucratic.docxPreparing"
              : "pages.artifacts.bureaucratic.docxDownload",
        )}
      </Button>
      {failure ? (
        <span role="alert" className="text-danger text-sm">
          {t(
            failure === "docx"
              ? "pages.artifacts.bureaucratic.docxError"
              : "pages.artifacts.bureaucratic.exportError",
          )}
        </span>
      ) : null}
    </>
  );
}

function exportLocal(
  format: LocalFormat,
  document: BureaucraticDocumentAST,
  html: string,
) {
  if (format === "print") {
    printBureaucraticHtml(html);
  } else if (format === "csv") {
    exportBureaucraticCsv(document);
  } else {
    exportCapturedResponseBytes(
      `${document.genre}-${document.packet_hash.slice(0, 12)}.html`,
      new TextEncoder().encode(html),
      "text/html;charset=utf-8",
    );
  }
}

function RendererForGenre({ document }: { document: BureaucraticDocumentAST }) {
  if (document.genre === "zakonoproekt") {
    return <ZakonoproektRenderer document={document} />;
  }
  if (document.genre === "expert_vysnovok") {
    return <ExpertVysnovokRenderer document={document} />;
  }
  if (document.genre === "analitichna_zapyska") {
    return <AnalitichnaZapyskaRenderer document={document} />;
  }
  return <PostanovaKMURenderer document={document} />;
}
