import type { Locale } from "@/shared/i18n/locale";

import type { BureaucraticBlock } from "./bureaucratic-document-ast";

const ROMAN = [
  "",
  "I",
  "II",
  "III",
  "IV",
  "V",
  "VI",
  "VII",
  "VIII",
  "IX",
  "X",
] as const;

const NUMBERING_LABELS = {
  en: { annex: "Annex", article: "Article", section: "Section" },
  ru: { annex: "Приложение", article: "Статья", section: "Раздел" },
  uk: { annex: "Додаток", article: "Стаття", section: "Розділ" },
} satisfies Record<Locale, Record<"annex" | "article" | "section", string>>;

type Counters = {
  annex: number;
  article: number;
  clause: number;
  section: number;
  subclause: number;
};

export function numberBureaucraticBlocks(
  blocks: BureaucraticBlock[],
  locale: Locale = "uk",
): BureaucraticBlock[] {
  const counters: Counters = {
    annex: 0,
    article: 0,
    clause: 0,
    section: 0,
    subclause: 0,
  };

  return blocks.map((block) => numberBlock(block, counters, locale));
}

export function labelAnnex(index: number, locale: Locale = "uk"): string {
  return `${NUMBERING_LABELS[locale].annex} ${index}`;
}

export function labelSection(index: number, locale: Locale = "uk"): string {
  return `${NUMBERING_LABELS[locale].section} ${ROMAN[index] ?? index}`;
}

function numberBlock(
  block: BureaucraticBlock,
  counters: Counters,
  locale: Locale,
): BureaucraticBlock {
  const number = numberForKind(block, counters, locale);
  const label = block.number ?? number;
  // Older draft ASTs included the generated annex number in the title.
  const prefix =
    block.kind === "annex" && label ? `${label.replace(/\.$/u, "")}. ` : "";
  const children = block.children?.map((child) =>
    numberBlock(child, counters, locale),
  );
  return {
    ...block,
    children,
    number: label,
    title:
      prefix && block.title?.startsWith(prefix)
        ? block.title.slice(prefix.length)
        : block.title,
  };
}

function numberForKind(
  block: BureaucraticBlock,
  counters: Counters,
  locale: Locale,
): string | null {
  switch (block.kind) {
    case "annex":
      counters.annex += 1;
      return labelAnnex(counters.annex, locale);
    case "section":
      counters.section += 1;
      counters.article = 0;
      counters.clause = 0;
      counters.subclause = 0;
      return labelSection(counters.section, locale);
    case "article":
      counters.article += 1;
      counters.clause = 0;
      counters.subclause = 0;
      return `${NUMBERING_LABELS[locale].article} ${counters.article}`;
    case "clause":
      counters.clause += 1;
      counters.subclause = 0;
      return `${counters.clause}.`;
    case "subclause":
      counters.subclause += 1;
      return `${counters.clause}.${counters.subclause}.`;
    default:
      return null;
  }
}
