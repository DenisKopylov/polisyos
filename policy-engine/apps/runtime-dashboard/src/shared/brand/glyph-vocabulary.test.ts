import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  duplicateValues,
  extractFromSpec,
  extractFromVocabulary,
} from "../../../scripts/check-glyph-vocabulary.mjs";
import { resolveGlyphForTerm } from "./glyph-vocabulary";

const appRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../..",
);
const [specSource, vocabularySource] = await Promise.all([
  readFile(
    path.resolve(appRoot, "../../docs/brand/GLYPH_SPECIFICATION.md"),
    "utf8",
  ),
  readFile(
    path.resolve(appRoot, "src/shared/brand/glyph-vocabulary.ts"),
    "utf8",
  ),
]);

describe("glyph vocabulary source checks", () => {
  it("reads the current ten-radical table and preserves all domain mappings", () => {
    const spec = extractFromSpec(specSource);
    const code = extractFromVocabulary(vocabularySource);

    expect(spec.names).toHaveLength(10);
    expect(spec.names).toEqual(code.names);
    expect(
      new Map(spec.entries.map((entry) => [entry.term, entry.glyph])),
    ).toEqual(new Map(code.entries.map((entry) => [entry.term, entry.glyph])));
    expect(spec.entries).toHaveLength(29);

    const termsPerRadical = new Map(spec.names.map((name) => [name, 0]));
    for (const entry of spec.entries) {
      termsPerRadical.set(
        entry.glyph,
        (termsPerRadical.get(entry.glyph) ?? 0) + 1,
      );
    }
    expect(
      [...termsPerRadical.values()].every((count) => count >= 2 && count <= 3),
    ).toBe(true);
  });

  it("resolves valid terms while rejecting inherited object properties", () => {
    expect(resolveGlyphForTerm(" POLICY-ACTION ")).toBe("intervention");

    for (const invalidTerm of [
      "constructor",
      "__proto__",
      "toString",
      "hasOwnProperty",
    ]) {
      expect(resolveGlyphForTerm(invalidTerm)).toBeNull();
    }
  });

  it("accepts ordinary Markdown pipe-spacing changes in the specification", () => {
    const spacedTable = specSource.replace(
      /^\| #\s+\| Name\s+\| Anchor \| Vocabulary terms\s+\| Geometry\s+\|$/m,
      "|#|Name|Anchor|Vocabulary terms|Geometry|",
    );

    expect(spacedTable).not.toBe(specSource);
    expect(extractFromSpec(spacedTable).names).toEqual(
      extractFromSpec(specSource).names,
    );
  });

  it("does not accept a missing or renamed radical table", () => {
    const missingTable = specSource.replace(
      "| #   | Name              | Anchor | Vocabulary terms",
      "| Number | Radical            | Anchor | Vocabulary terms",
    );

    expect(() => extractFromSpec(missingTable)).toThrow(
      "Unable to find the '# | Name | ... | Vocabulary terms' table",
    );
  });

  it("reports duplicate terms or radical names rather than silently replacing them", () => {
    expect(duplicateValues(["evidence", "claim", "evidence", "claim"])).toEqual(
      ["evidence", "claim"],
    );
    expect(duplicateValues(["evidence", "claim"])).toEqual([]);
  });
});
