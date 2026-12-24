import { buildArtifactHref } from "../../domain/searchParams";
import {
  bureaucraticEpochSemantics,
  flattenBureaucraticBlocks,
  type BureaucraticBlock,
  type BureaucraticDocumentAST,
} from "../ast/bureaucratic-document-ast";
import { computeEpistemicSummary } from "../ast/epistemic-map";
import { numberBureaucraticBlocks } from "../ast/numbering";
import { BUREAUCRATIC_WATERMARK } from "../renderers/shared/bureaucratic-tokens";
import { coreArtifactRefSchema } from "@/shared/lib/domain/evidence";
import { formatEpochSemanticsSummary } from "@/shared/lib/domain/epochSemantics";
import {
  readDeclaredLanguage,
  resolveLocale,
  type Locale,
} from "@/shared/i18n/locale";
import en from "@/shared/i18n/locales/en.json";
import ru from "@/shared/i18n/locales/ru.json";
import uk from "@/shared/i18n/locales/uk.json";
import { formatIcuMessage } from "@/shared/i18n/messages/icu-messages";
import { presentDecisionValidityStatus } from "@/shared/ui/temporal/decisionValidityPresentation";
import {
  fromApiTemporalScope,
  normalizeTemporalScope,
  toApiTemporalParams,
} from "@/shared/lib/domain/temporal";
import {
  finiteInterval,
  finitePoint,
} from "@/shared/ui/quantity/quantity-format";

const exportCatalogs = { en, ru, uk };

type BureaucraticExportLabels = Pick<
  typeof en.pages.artifacts.bureaucratic,
  keyof (typeof exportCatalogs)[Locale]["pages"]["artifacts"]["bureaucratic"]
>;

export const BUREAUCRATIC_PRINT_CSS = `
  body { margin: 0; font: 11pt/1.25 serif; overflow-wrap: anywhere; }
  h1, h2, h3, h4, h5, h6 { break-after: avoid; }
  h1 { font-size: 20pt; margin: 0.7em 0 0.4em; }
  h2 { font-size: 14pt; margin: 0.6em 0 0.35em; }
  p, ul, dl { margin-block: 0.35em 0.55em; }
  p { orphans: 2; widows: 2; }
  dl {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    gap: 0.2em 0.65em;
  }
  dt { font-weight: 600; }
  dd { margin: 0; }
  .document-endmatter { page-break-inside: avoid; break-inside: avoid; }
`;

export type VisibleSource = {
  ref: string | null;
  label: string;
  href: string | null;
};

function exportLocale(language: string): Locale {
  return /^ru(?:-ru)?$/iu.test(language) ? "ru" : resolveLocale(language);
}

function exportLabels(locale: Locale): BureaucraticExportLabels {
  return exportCatalogs[locale].pages.artifacts.bureaucratic;
}

function selectedArtifactHref(candidate: unknown, reference: string) {
  const parsed = coreArtifactRefSchema.safeParse(candidate);
  if (
    !parsed.success ||
    parsed.data.artifact_id !== reference ||
    !parsed.data.manifest_profile_sha256
  ) {
    return null;
  }
  const href = buildArtifactHref(reference, { artifactRef: parsed.data });
  if (typeof window === "undefined" || window.location.origin === "null") {
    return href;
  }
  return new URL(href, window.location.origin).href;
}

function sourceHref(
  document: BureaucraticDocumentAST,
  ref: string,
  block?: BureaucraticBlock,
): string | null {
  if (block?.authorship?.author_role === "citation") {
    const selectedCitation = selectedArtifactHref(
      block.metadata?.citation_source,
      ref,
    );
    if (selectedCitation) return selectedCitation;
  }
  const selectedQuantity = selectedArtifactHref(
    block?.quantity?.lineage.artifact_ref,
    ref,
  );
  if (selectedQuantity) return selectedQuantity;
  if (ref === document.packet_id) {
    const selected = selectedArtifactHref(
      {
        artifact_id: document.packet_id,
        kind: document.metadata?.source_artifact_kind,
        media_type: document.metadata?.source_media_type,
        manifest_profile_sha256:
          document.metadata?.source_manifest_profile_sha256,
      },
      ref,
    );
    if (selected) return selected;
  }
  if (!/^https?:\/\//iu.test(ref) || !URL.canParse(ref)) return null;
  const url = new URL(ref);
  return url.username || url.password ? null : ref;
}

function supplementHeading(
  document: BureaucraticDocumentAST,
  labels: BureaucraticExportLabels,
): string {
  const blocks = flattenBureaucraticBlocks({
    annexes: document.annexes,
    blocks: [],
  });
  const hasAppendix = blocks.some((block) => block.kind === "appendix");
  const hasAnnex = blocks.some((block) => block.kind === "annex");
  if (hasAppendix && !hasAnnex) return labels.appendices;
  if (hasAnnex && !hasAppendix) return labels.annexes;
  return labels.supplementaryMaterials;
}

function catalogString(locale: Locale, path: string): string {
  const catalog = exportCatalogs[locale] as unknown as Record<string, unknown>;
  let value: unknown = catalog;
  for (const segment of path.split(".")) {
    if (
      typeof value !== "object" ||
      value === null ||
      !Object.hasOwn(value, segment)
    ) {
      return path;
    }
    value = (value as Record<string, unknown>)[segment];
  }
  return typeof value === "string" ? value : path;
}

function decisionValidityLabel(
  status: string | null,
  locale: Locale,
): string | null {
  return presentDecisionValidityStatus(status, (path) =>
    catalogString(locale, path),
  ).label;
}

function templateReviewLabel(
  status: string,
  labels: BureaucraticExportLabels,
): string {
  const statusLabels = labels.templateReviewStatus as Record<string, string>;
  if (Object.hasOwn(statusLabels, status)) return statusLabels[status]!;
  const unknown = statusLabels.unrecognized ?? "Unrecognized review status";
  return unknown + ": " + status;
}

export function describeBureaucraticHtml(document: BureaucraticDocumentAST) {
  const locale = exportLocale(document.language);
  const labels = exportLabels(locale);
  const manifestProfile = document.metadata?.source_manifest_profile_sha256;
  const exactProfile =
    typeof manifestProfile === "string" &&
    /^sha256:[0-9a-f]{64}$/u.test(manifestProfile)
      ? manifestProfile
      : null;
  const profileDisplay =
    exactProfile ??
    (typeof manifestProfile === "string" && manifestProfile.trim()
      ? labels.manifestProfileNotEstablished + ": " + manifestProfile
      : labels.manifestProfileNotEstablished);
  const epoch = bureaucraticEpochSemantics(document);
  const selectedScope = describeSelectedTemporalScope(
    document.temporal_scope,
    labels,
  );
  const epochText =
    epoch.kind === "nonreceipt"
      ? labels.epochUnestablished
      : [
          epoch.currentEpochRef ?? labels.epochUnestablished,
          `${labels.epochAsOf} ${epoch.asOf ?? labels.asOfNotEstablished}`,
          labels.epochStatus[epoch.status],
          decisionValidityLabel(epoch.validityStatus, locale) ??
            labels.validityUnestablished,
          ...(epoch.revalidationRequired ? [labels.revalidationRequired] : []),
        ].join(" · ");
  return {
    labels,
    locale,
    draftNotice:
      document.watermark === BUREAUCRATIC_WATERMARK &&
      document.status === "draft"
        ? labels.draftNotice
        : document.watermark,
    packet: {
      ref: document.packet_id,
      label: document.packet_id,
      href: sourceHref(document, document.packet_id),
    },
    details: [
      [labels.packetHash, document.packet_hash],
      [labels.manifestProfile, profileDisplay],
      [
        labels.templateReviewStatusLabel,
        templateReviewLabel(document.template.legal_review_status, labels),
      ],
      [labels.rendered, document.render_timestamp],
      [labels.selectedTemporalScope, selectedScope.visible],
      [labels.epochValidity, epochText],
      [labels.status, labels.documentStatus[document.status]],
    ],
    supplementHeading: supplementHeading(document, labels),
    metadata: {
      "document-id": document.id,
      "packet-id": document.packet_id,
      "packet-hash": document.packet_hash,
      "source-manifest-profile-status": exactProfile
        ? "reported"
        : "not_established",
      ...(exactProfile
        ? { "source-manifest-profile-sha256": exactProfile }
        : {}),
      ...(!exactProfile && typeof manifestProfile === "string"
        ? { "source-manifest-profile-raw": manifestProfile }
        : {}),
      watermark: document.watermark,
      "template-id": document.template.id,
      "template-version": document.template.version,
      "legal-review-status": document.template.legal_review_status,
      "render-timestamp": document.render_timestamp,
      "selected-temporal-scope": selectedScope.value,
      "selected-temporal-scope-status": selectedScope.status,
      "epoch-semantics": formatEpochSemanticsSummary(epoch),
      "epoch-semantic-hash": epoch.projectionSemanticHash ?? "not_established",
    },
    legend: Object.entries(computeEpistemicSummary(document)).map(
      ([origin, share]) => [
        labels.epistemicOrigins[origin as keyof typeof labels.epistemicOrigins],
        `${Math.round(share * 100)}%`,
      ],
    ),
  };
}

function describeSelectedTemporalScope(
  apiScope: BureaucraticDocumentAST["temporal_scope"],
  labels: BureaucraticExportLabels,
) {
  const scope = normalizeTemporalScope(fromApiTemporalScope(apiScope));
  if (!scope) {
    return {
      status: "not_selected",
      value: "null",
      visible: labels.noTemporalScopeSelected,
    };
  }
  const selected = toApiTemporalParams(scope);
  return {
    status: "selected",
    value: JSON.stringify(selected),
    visible: JSON.stringify(selected),
  };
}

export function describeBureaucraticBlock(
  document: BureaucraticDocumentAST,
  block: BureaucraticBlock,
) {
  const locale = exportLocale(document.language);
  const labels = exportLabels(locale);
  const formatter = new Intl.NumberFormat(locale, {
    maximumSignificantDigits: 21,
    useGrouping: false,
  });
  const quantity = block.quantity;
  const intervals = ([95, 80] as const).flatMap((level) => {
    const bounds = finiteInterval(
      level === 95
        ? quantity?.uncertainty?.ci_95
        : quantity?.uncertainty?.ci_80,
    );
    return bounds
      ? [
          {
            level,
            text: formatIcuMessage(labels.confidenceInterval, locale, {
              level,
              lower: formatter.format(bounds[0]),
              upper: formatter.format(bounds[1]),
            }),
          },
        ]
      : [];
  });
  const refs = block.raw_source_refs ?? [];
  const lineageRef = quantity?.lineage.artifact_ref?.artifact_id;
  const sourceRefs =
    lineageRef && !refs.includes(lineageRef) ? [...refs, lineageRef] : refs;
  return {
    originLabel: labels.epistemicOrigins[block.epistemic_origin],
    quantity: quantity
      ? {
          text: `${finitePoint(quantity.point) ? formatter.format(quantity.point) : "-"} ${quantity.unit.display ?? quantity.unit.code}`,
          attributes: {
            "data-quantity-metric": quantity.metric_id ?? "",
            "data-lineage-id": quantity.lineage.id,
            "data-quantity-class": quantity.quantity_class ?? "decision",
            "data-quantity-unit-code": quantity.unit.code,
            "data-quantity-unit-system": quantity.unit.system,
          },
          intervals,
        }
      : null,
    sources: sourceRefs.map((ref) => ({
      ref,
      label: ref,
      href: sourceHref(document, ref, block),
    })),
    provenance: (block.provenance ?? []).map((item) => ({
      ref: item.id ?? null,
      kind: item.kind,
      label: item.label,
      href: item.id ? sourceHref(document, item.id, block) : null,
    })),
  };
}

export function exportBureaucraticHtml(
  document: BureaucraticDocumentAST,
): string {
  const {
    labels,
    locale,
    draftNotice,
    packet,
    details,
    metadata,
    legend,
    supplementHeading,
  } = describeBureaucraticHtml(document);
  const numberedBlocks = numberBureaucraticBlocks(document.blocks, locale);
  const numberedAnnexes = numberBureaucraticBlocks(document.annexes, locale);
  const blockIds = flattenBureaucraticBlocks({
    annexes: numberedAnnexes,
    blocks: numberedBlocks,
  })
    .map((block) => block.id)
    .join(",");
  const renderBlock = (block: BureaucraticBlock) =>
    renderBlockHtml(document, block, labels);
  return `<!doctype html>
<html lang="${escapeHtml(document.language)}">
<head>
  <meta charset="utf-8">
  ${Object.entries(metadata)
    .map(
      ([key, value]) =>
        `<meta name="polisyos:${key}" content="${escapeHtml(value)}">`,
    )
    .join("\n  ")}
  <title>${escapeHtml(document.title)}</title>
  <style media="print">${BUREAUCRATIC_PRINT_CSS}</style>
</head>
<body data-document-id="${escapeHtml(document.id)}" data-template-id="${escapeHtml(document.template.id)}" data-block-ids="${escapeHtml(blockIds)}">
  <article aria-labelledby="document-title" data-document-status="${escapeHtml(document.status)}">
    <header>
      <p role="note">${escapeHtml(draftNotice)}</p>
      <p>${escapeHtml(document.template.id)} / ${escapeHtml(document.template.version)}</p>
      <dl>
        <dt>${escapeHtml(labels.packet)}</dt><dd>${renderSource(packet, labels)}</dd>
        ${renderDetails(details)}
      </dl>
    </header>
    <h1 id="document-title">${escapeHtml(document.title)}</h1>
    ${numberedBlocks.slice(0, -1).map(renderBlock).join("\n")}
    <div class="document-endmatter">
      ${numberedBlocks.slice(-1).map(renderBlock).join("")}
      <section aria-labelledby="epistemic-map" data-block-id="epistemic-map">
        <h2 id="epistemic-map">${escapeHtml(labels.epistemicLegend)}</h2>
        <dl>${renderDetails(legend)}</dl>
      </section>
    </div>
    ${
      numberedAnnexes.length
        ? `<section aria-labelledby="annexes"><h2 id="annexes">${escapeHtml(supplementHeading)}</h2>${numberedAnnexes
            .map(renderBlock)
            .join("\n")}</section>`
        : ""
    }
  </article>
</body>
</html>`;
}

function renderDetails(details: readonly string[][]): string {
  return details
    .map(
      ([label, value]) =>
        `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`,
    )
    .join("\n");
}

function renderBlockHtml(
  document: BureaucraticDocumentAST,
  block: BureaucraticBlock,
  labels: BureaucraticExportLabels,
): string {
  const heading = Math.min(6, Math.max(2, block.level + 1));
  const title = block.title
    ? `<h${heading}>${renderNumber(block.number)}${escapeHtml(block.title)}</h${heading}>`
    : "";
  const language = readDeclaredLanguage(block.metadata?.citation_language);
  const languageAttribute = language ? ` lang="${escapeHtml(language)}"` : "";
  const text = block.text
    ? `<p${languageAttribute}>${block.title ? "" : renderNumber(block.number)}${escapeHtml(block.text)}</p>`
    : "";
  const { originLabel, quantity, sources, provenance } =
    describeBureaucraticBlock(document, block);
  const values = quantity
    ? `<p ${Object.entries(quantity.attributes)
        .map(([key, value]) => `${key}="${escapeHtml(value)}"`)
        .join(" ")}>${escapeHtml(quantity.text)}</p>${quantity.intervals
        .map(
          ({ level, text: interval }) =>
            `<p data-confidence-level="${level}">${escapeHtml(interval)}</p>`,
        )
        .join("\n")}`
    : "";
  const items = block.items?.length
    ? `<ul>${block.items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>`
    : "";
  const sourceList = sources.length
    ? `<ul aria-label="${escapeHtml(labels.sources)}">${sources
        .map(
          (source) =>
            `<li data-source-ref="${escapeHtml(source.ref)}">${renderSource(source, labels)}</li>`,
        )
        .join("")}</ul>`
    : "";
  const provenanceList = provenance.length
    ? `<ul aria-label="${escapeHtml(labels.provenance)}">${provenance
        .map(
          (source) =>
            `<li data-provenance-kind="${escapeHtml(source.kind)}"${source.ref ? ` data-source-ref="${escapeHtml(source.ref)}"` : ""}>${renderSource(source, labels)}</li>`,
        )
        .join("")}</ul>`
    : "";
  const children = block.children?.length
    ? block.children
        .map((child) => renderBlockHtml(document, child, labels))
        .join("\n")
    : "";
  return `<section data-block-id="${escapeHtml(block.id)}" data-epistemic-origin="${escapeHtml(block.epistemic_origin)}" data-raw-source-refs="${escapeHtml((block.raw_source_refs ?? []).join(" "))}">
    ${title}
    <p data-epistemic-origin-label="${escapeHtml(block.epistemic_origin)}">${escapeHtml(labels.blockOrigin)}: ${escapeHtml(originLabel)}</p>
    ${text}
    ${values}
    ${items}
    ${sourceList}
    ${provenanceList}
    ${children}
  </section>`;
}

function renderSource(
  source: VisibleSource,
  labels: BureaucraticExportLabels,
): string {
  const label = escapeHtml(source.label);
  const name = source.href
    ? `<a href="${escapeHtml(source.href)}">${label}</a>`
    : label;
  const reference =
    source.ref && source.ref !== source.label
      ? ` <code>${escapeHtml(source.ref)}</code>`
      : "";
  const disposition =
    source.ref && !source.href
      ? ` <span>${escapeHtml(labels.sourceLinkUnavailable)}</span>`
      : "";
  return `${name}${reference}${disposition}`;
}

function renderNumber(number?: string | null): string {
  return number ? `<span class="number">${escapeHtml(number)}</span> ` : "";
}

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
