import { describe, expect, it } from "vitest";

import type { BureaucraticBlock } from "./bureaucratic-document-ast";
import {
  labelAnnex,
  labelSection,
  numberBureaucraticBlocks,
} from "./numbering";

const base = {
  authorship: {
    author: "PolicyOS",
    author_role: "system",
    reviewed_by_human: false,
  },
  epistemic_origin: "model_generated" as const,
  level: 1,
};

describe("bureaucratic numbering", () => {
  it("labels sections, articles, clauses, subclauses and annexes", () => {
    const blocks: BureaucraticBlock[] = [
      { ...base, id: "s1", kind: "section", title: "One" },
      { ...base, id: "a1", kind: "article", title: "Article" },
      { ...base, id: "c1", kind: "clause", text: "Clause" },
      { ...base, id: "sc1", kind: "subclause", text: "Subclause" },
      { ...base, id: "annex", kind: "annex", title: "Annex" },
    ];

    const numbered = numberBureaucraticBlocks(blocks);

    expect(numbered.map((block) => block.number)).toEqual([
      "Розділ I",
      "Стаття 1",
      "1.",
      "1.1.",
      "Додаток 1",
    ]);
    expect(labelSection(2)).toBe("Розділ II");
    expect(labelAnnex(3)).toBe("Додаток 3");
  });

  it("localizes generated numbering and preserves supplied legal numbering", () => {
    const blocks: BureaucraticBlock[] = [
      { ...base, id: "s1", kind: "section", title: "One" },
      { ...base, id: "a1", kind: "article", title: "Article" },
      { ...base, id: "c1", kind: "clause", number: "4 bis.", text: "Clause" },
      { ...base, id: "annex", kind: "annex", title: "Annex" },
    ];

    expect(
      numberBureaucraticBlocks(blocks, "en").map(({ number }) => number),
    ).toEqual(["Section I", "Article 1", "4 bis.", "Annex 1"]);
    expect(
      numberBureaucraticBlocks(blocks, "ru").map(({ number }) => number),
    ).toEqual(["Раздел I", "Статья 1", "4 bis.", "Приложение 1"]);
  });

  it("displays an older generated annex number once", () => {
    const [annex] = numberBureaucraticBlocks([
      {
        ...base,
        id: "annex_provenance",
        kind: "annex",
        title: "Додаток 1. Епістемічна карта",
      },
    ]);
    expect(annex?.number).toBe("Додаток 1");
    expect(annex?.title).toBe("Епістемічна карта");
  });
});
