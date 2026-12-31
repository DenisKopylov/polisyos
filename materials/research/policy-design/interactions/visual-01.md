# A durable reading role is missing from Atlas typography

Candidate research. This note proposes a decision for the runtime dashboard and reading view. It does not admit a production token or claim a readability result.

## Decision

Keep an editorial reading voice distinct from interface text and technical metadata across English and Ukrainian. Retain Manrope for interface controls, headings, and dense dashboard text, and IBM Plex Mono for references, timestamps, and aligned values. Add one explicit role for sustained decision prose. Source Serif 4 is the first candidate to evaluate. Russian UI remains frozen under D4-A1 in `policy-engine/docs/brand/ATLAS_SOURCE_OF_TRUTH.md`; Russian source content remains a separate read-only concern.

## Confirmed path

The live Atlas baseline assigns Manrope to body, headings, metrics, and controls, and Plex Mono to IDs, timestamps, and status grammar. `policy-engine/apps/runtime-dashboard/src/styles.css` defines those two family tokens. `policy-engine/apps/runtime-dashboard/src/shared/ui/tokens/designTokens.ts` exposes `sans`, `mono`, and size steps without a reading role. In `policy-engine/apps/runtime-dashboard/src/features/artifacts/reading-view/prose.css`, `.prose` uses Manrope at 17px, 1.65 leading, and 68ch. The reading view therefore changes measure and leading but shares the interface face.

Pull quotes in `prose.css` and citation blocks in `AuthoredText` use Instrument Serif. `policy-engine/apps/runtime-dashboard/src/main.tsx` imports Manrope and Plex Mono but does not load Instrument Serif, leaving the displayed serif dependent on installed system fonts. `policy-engine/docs/brand/TYPOGRAPHY_UA_RU.md` records missing Ukrainian glyphs, reserves Instrument Serif for `PolicyPropositionMark`, and calls for Manrope italic on Cyrillic. The quote and citation rules do not make that switch. `policy-engine/docs/brand/ATLAS_DESIGN_SYSTEM.md` permits serif in reading prose, so the gap is a missing reading role and a glyph-rule mismatch.

`policy-engine/apps/runtime-dashboard/src/styles/print.css` restyles the document while retaining its family selection. The inspected Playwright glyph specimen in `policy-engine/apps/runtime-dashboard/e2e/a11y/font-glyph-subsets.spec.ts` checks Manrope and Plex subsets and their fallback, but does not cover reading prose or browser-generated PDF output. The proposed role is currently `surface_missing`; its print and reading-font fallback evidence is `verification_missing`.

## Evidence and alternatives

W3C CSS Fonts defines a prioritized family list and selects an available face containing each character. It uses known content language for OpenType language behavior and supports numerical forms such as proportional and tabular figures. A partial family can therefore produce mixed glyph runs, and platform availability can change the actual font. [CSS Fonts Module Level 4](https://www.w3.org/TR/css-fonts-4/)

USWDS is a useful implementation comparator because it separates role-based families for body, UI, code, heading, and alternate from underlying font types. Apple pairs San Francisco with New York and defines named text styles to maintain hierarchy. Microsoft documents Segoe UI as an on-screen interface face with Cyrillic and digit support. These primary platform sources show why fallbacks vary. They do not establish that a browser’s generic `system-ui` or `serif` metrics will match across systems. [USWDS font-family tokens](https://designsystem.digital.gov/design-tokens/typesetting/font-family/), [Apple typography guidance](https://developer.apple.com/design/human-interface-guidelines/typography), [Microsoft Segoe UI documentation](https://learn.microsoft.com/en-us/typography/font-list/segoe-ui)

A broad reface could move all roles to a platform or new font system. The smaller extension preserves Atlas’s current interface and metadata voices, then adds a reading role. Source Serif 4 is a plausible candidate because its official metadata lists Cyrillic and extended Cyrillic, optical-size and weight axes, and the Open Font License. Adobe describes it as a companion to Source Sans for screen and paper text. Those records establish coverage and design intent, not superior reading performance. Instrument Serif’s official registry lists Latin and Latin-extended subsets only. [Source Serif 4 metadata](https://github.com/google/fonts/blob/main/ofl/sourceserif4/METADATA.pb), [Adobe Source Serif notes](https://github.com/adobe-fonts/source-serif/wiki/Source-Serif-Readme), [Instrument Serif metadata](https://github.com/google/fonts/blob/main/ofl/instrumentserif/METADATA.pb)

## Recommended contract

When the Atlas token owner admits the role, evaluate Source Serif 4 with a complete serif fallback stack for Monograph prose, ledes, quotations, and citations. Keep document chrome and section labels in Manrope. Keep references and timestamps in Plex Mono. Use tabular numerals for aligned quantities, with proportional numerals in running prose. Do not let a font, weight, or serif treatment imply authority. `AuthoredText` source, review, author, and candidate posture stay explicit in semantic attributes and announcements. No new control, motion, or authority transition is needed. The visible states are a loaded reading face, its system fallback, and the print rendition; text and references must remain selectable and usable.

Calibrate the reading measure with actual English and Ukrainian text. The current 68ch is between the UA/RU note’s 72-character English and 65-character Cyrillic guidance, but `ch` measures a zero glyph rather than counting letters. [CSS Values and Units Module Level 4](https://www.w3.org/TR/css-values-4/) Test translated headings and long references after choosing the face. Preserve declared `lang` on source quotations so language-aware shaping remains available.

## Distinguishing experiment

Compare one unchanged packet in EN and UK using current typography and the proposed reading role. Include `Ґ ґ Ї ї Є є`, the Ukrainian apostrophe, minus, percent and currency values, plus short and long artifact references. Inspect the used face per glyph in a real browser, then inspect text and font lists from that browser’s print-to-PDF path. Repeat with the reading font unavailable. The test should examine actual font use, line breaks, copy/search behavior, and PDF output rather than deciding from a screenshot.

The control is that claim values, author and source labels, `data-authority-posture`, statuses, and actions remain unchanged. Pass only if the reading voice is distinct, glyphs remain present, fallback does not create conspicuous mixed runs, long references remain intact, and browser and PDF preserve hierarchy. A missing glyph, broken fallback, or obscured reference falsifies Source Serif 4. Keep the role and evaluate another complete face. Pattern pass: P03, P05, P10, P13, P15. Typography is presentation only and cannot promote candidate text to an authoritative claim.
