export interface ParsedGlyphVocabulary {
  names: string[];
  entries: Array<{ term: string; glyph: string }>;
}

export function extractFromSpec(source: string): ParsedGlyphVocabulary;
export function extractFromVocabulary(source: string): ParsedGlyphVocabulary;
export function duplicateValues(values: string[]): string[];
