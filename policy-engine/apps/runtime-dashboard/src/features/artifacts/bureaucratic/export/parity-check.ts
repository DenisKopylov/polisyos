import {
  flattenBureaucraticBlocks,
  type BureaucraticBlock,
  type BureaucraticDocumentAST,
} from "../ast/bureaucratic-document-ast";
import { numberBureaucraticBlocks } from "../ast/numbering";
import { readDeclaredLanguage } from "@/shared/i18n/locale";
import {
  BUREAUCRATIC_PRINT_CSS,
  describeBureaucraticBlock,
  describeBureaucraticHtml,
  type VisibleSource,
} from "./export-html";

export type BureaucraticParityReport = {
  passed: boolean;
  missingBlockIds: string[];
  watermarkPresent: boolean;
};

type ElementCheck = (node: Element) => boolean;

type ExportLabels = ReturnType<typeof describeBureaucraticHtml>["labels"];

export function checkBureaucraticExportParity(
  document: BureaucraticDocumentAST,
  renderedHtml: string,
): BureaucraticParityReport {
  const parsed = new DOMParser().parseFromString(renderedHtml, "text/html");
  const actualIds = new Set(
    Array.from(parsed.querySelectorAll("section[data-block-id]"), (node) =>
      node.getAttribute("data-block-id"),
    ),
  );
  const blocks = flattenBureaucraticBlocks(document);
  const missingBlockIds = blocks
    .filter((block) => !actualIds.has(block.id))
    .map((block) => block.id);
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
  const article = parsed.body.firstElementChild;
  const watermark = article?.querySelector(":scope > header > p[role='note']");
  const watermarkPresent =
    Boolean(watermark && matchesText(watermark, "P", draftNotice)) &&
    metaMatches(parsed, "watermark", document.watermark);
  const blockChecks = numberBureaucraticBlocks(document.blocks, locale).map(
    (block): ElementCheck =>
      (section) =>
        blockMatches(document, block, section, labels),
  );
  const legendMatches: ElementCheck = (map) =>
    map.tagName === "SECTION" &&
    map.getAttribute("aria-labelledby") === "epistemic-map" &&
    map.getAttribute("data-block-id") === "epistemic-map" &&
    matchesChildren(map, [
      (heading) =>
        matchesText(heading, "H2", labels.epistemicLegend) &&
        heading.id === "epistemic-map",
      (list) =>
        list.tagName === "DL" &&
        matchesChildren(list, definitionChecks(legend)),
    ]);
  const articleMatches =
    article?.tagName === "ARTICLE" &&
    article.getAttribute("aria-labelledby") === "document-title" &&
    article.getAttribute("data-document-status") === document.status &&
    matchesChildren(article, [
      (header) =>
        header.tagName === "HEADER" &&
        matchesChildren(header, [
          (note) =>
            matchesText(note, "P", draftNotice) &&
            note.getAttribute("role") === "note",
          (template) =>
            matchesText(
              template,
              "P",
              `${document.template.id} / ${document.template.version}`,
            ),
          (list) =>
            list.tagName === "DL" &&
            matchesChildren(list, [
              (term) => matchesText(term, "DT", labels.packet),
              (value) =>
                value.tagName === "DD" &&
                matchesSource(value, packet, labels.sourceLinkUnavailable),
              ...definitionChecks(details),
            ]),
        ]),
      (title) =>
        matchesText(title, "H1", document.title) &&
        title.id === "document-title",
      ...blockChecks.slice(0, -1),
      (endmatter) =>
        endmatter.tagName === "DIV" &&
        endmatter.className === "document-endmatter" &&
        matchesChildren(endmatter, [...blockChecks.slice(-1), legendMatches]),
      ...(document.annexes.length
        ? [
            (annex: Element) =>
              annex.tagName === "SECTION" &&
              annex.getAttribute("aria-labelledby") === "annexes" &&
              matchesChildren(annex, [
                (heading) =>
                  matchesText(heading, "H2", supplementHeading) &&
                  heading.id === "annexes",
                ...numberBureaucraticBlocks(document.annexes, locale).map(
                  (block): ElementCheck =>
                    (section) =>
                      blockMatches(document, block, section, labels),
                ),
              ]),
          ]
        : []),
    ]);

  const titleIds = Array.from(
    parsed.querySelectorAll("[id]"),
    (node) => node.id,
  );
  const unexpectedPresentation = parsed.querySelector(
    "base, link, script, template, [hidden], [inert], [style], [aria-hidden='true']",
  );
  const styles = parsed.querySelectorAll("style");
  const printStyle = styles[0];
  const titles = parsed.head.querySelectorAll("title");
  return {
    passed:
      Boolean(articleMatches) &&
      watermarkPresent &&
      missingBlockIds.length === 0 &&
      new Set(blocks.map((block) => block.id)).size === blocks.length &&
      new Set(titleIds).size === titleIds.length &&
      !unexpectedPresentation &&
      styles.length === 1 &&
      printStyle.parentElement === parsed.head &&
      printStyle.attributes.length === 1 &&
      printStyle.getAttribute("media") === "print" &&
      printStyle.textContent === BUREAUCRATIC_PRINT_CSS &&
      parsed.documentElement.lang === document.language &&
      document.title.trim().length > 0 &&
      titles.length === 1 &&
      titles[0].textContent === document.title &&
      parsed.body.childElementCount === 1 &&
      parsed.body.getAttribute("data-document-id") === document.id &&
      parsed.body.getAttribute("data-template-id") === document.template.id &&
      Object.entries(metadata).every(([name, value]) =>
        metaMatches(parsed, name, value),
      ),
    missingBlockIds,
    watermarkPresent,
  };
}

function blockMatches(
  document: BureaucraticDocumentAST,
  block: BureaucraticBlock,
  section: Element,
  labels: ExportLabels,
): boolean {
  if (
    section.tagName !== "SECTION" ||
    section.getAttribute("data-block-id") !== block.id ||
    section.getAttribute("data-epistemic-origin") !== block.epistemic_origin ||
    section.getAttribute("data-raw-source-refs") !==
      (block.raw_source_refs ?? []).join(" ")
  ) {
    return false;
  }
  const { originLabel, quantity, sources, provenance } =
    describeBureaucraticBlock(document, block);
  const checks: ElementCheck[] = [];
  const { title, text, number } = block;
  if (title) {
    const heading = `H${Math.min(6, Math.max(2, block.level + 1))}`;
    checks.push((node) => numberedTextMatches(node, heading, title, number));
  }
  checks.push(
    (node) =>
      node.tagName === "P" &&
      node.getAttribute("data-epistemic-origin-label") ===
        block.epistemic_origin &&
      node.textContent === labels.blockOrigin + ": " + originLabel,
  );
  if (text) {
    const language = readDeclaredLanguage(block.metadata?.citation_language);
    checks.push(
      (node) =>
        numberedTextMatches(node, "P", text, title ? null : number) &&
        node.getAttribute("lang") === (language ?? null),
    );
  }
  if (quantity) {
    checks.push(
      (node) =>
        matchesText(node, "P", quantity.text) &&
        Object.entries(quantity.attributes).every(
          ([key, value]) => node.getAttribute(key) === value,
        ),
      ...quantity.intervals.map(
        ({ level, text: interval }): ElementCheck =>
          (node) =>
            matchesText(node, "P", interval) &&
            node.getAttribute("data-confidence-level") === String(level),
      ),
    );
  }
  const items = block.items ?? [];
  if (items.length) {
    checks.push(
      (list) =>
        list.tagName === "UL" &&
        matchesChildren(
          list,
          items.map((item) => (node) => matchesText(node, "LI", item)),
        ),
    );
  }
  if (sources.length) {
    checks.push((node) =>
      sourceListMatches(
        node,
        labels.sources,
        sources,
        labels.sourceLinkUnavailable,
      ),
    );
  }
  if (provenance.length) {
    checks.push((node) =>
      sourceListMatches(
        node,
        labels.provenance,
        provenance,
        labels.sourceLinkUnavailable,
      ),
    );
  }
  checks.push(
    ...(block.children ?? []).map(
      (child): ElementCheck =>
        (node) =>
          blockMatches(document, child, node, labels),
    ),
  );
  return matchesChildren(section, checks);
}

function sourceListMatches(
  list: Element,
  label: string,
  sources: readonly (VisibleSource & { kind?: string })[],
  unavailable: string,
): boolean {
  return (
    list.tagName === "UL" &&
    list.getAttribute("aria-label") === label &&
    matchesChildren(
      list,
      sources.map(
        (source) => (node) =>
          node.tagName === "LI" &&
          node.getAttribute("data-source-ref") === source.ref &&
          node.getAttribute("data-provenance-kind") === (source.kind ?? null) &&
          matchesSource(node, source, unavailable),
      ),
    )
  );
}

function matchesSource(
  node: Element,
  source: VisibleSource,
  unavailable: string,
): boolean {
  const checks: ElementCheck[] = [];
  const expectedText = [source.label];
  if (source.href) {
    checks.push(
      (link) =>
        matchesText(link, "A", source.label) &&
        link.getAttribute("href") === source.href,
    );
  }
  if (source.ref && source.ref !== source.label) {
    const ref = source.ref;
    expectedText.push(ref);
    checks.push((code) => matchesText(code, "CODE", ref));
  }
  if (source.ref && !source.href) {
    expectedText.push(unavailable);
    checks.push((reason) => matchesText(reason, "SPAN", unavailable));
  }
  return (
    matchesChildren(node, checks, true) &&
    node.textContent === expectedText.join(" ")
  );
}

function numberedTextMatches(
  node: Element,
  tag: string,
  text: string,
  number?: string | null,
): boolean {
  if (!number) return matchesText(node, tag, text);
  return (
    node.tagName === tag &&
    node.textContent === `${number} ${text}` &&
    matchesChildren(
      node,
      [
        (label) =>
          matchesText(label, "SPAN", number) &&
          label.classList.contains("number"),
      ],
      true,
    )
  );
}

function metaMatches(parsed: Document, key: string, expected: string): boolean {
  const matches = parsed.head.querySelectorAll(`meta[name="polisyos:${key}"]`);
  return (
    matches.length === 1 && matches[0].getAttribute("content") === expected
  );
}

function definitionChecks(rows: readonly string[][]): ElementCheck[] {
  return rows.flatMap(([label, value]) => [
    (node: Element) => matchesText(node, "DT", label),
    (node: Element) => matchesText(node, "DD", value),
  ]);
}

function matchesChildren(
  node: Element,
  checks: readonly ElementCheck[],
  textCheckedSeparately = false,
): boolean {
  const children = Array.from(node.children);
  return (
    children.length === checks.length &&
    checks.every((check, index) => check(children[index])) &&
    (textCheckedSeparately ||
      !Array.from(node.childNodes).some(
        (child) =>
          child.nodeType === Node.TEXT_NODE && child.textContent?.trim(),
      ))
  );
}

function matchesText(node: Element, tag: string, expected: string): boolean {
  return (
    node.tagName === tag &&
    node.childElementCount === 0 &&
    node.textContent === expected
  );
}
