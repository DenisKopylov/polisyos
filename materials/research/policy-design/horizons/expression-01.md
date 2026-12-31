# Voluntary short lines can keep an exception beside its scope

Candidate research.

## Decision

Extend the existing monograph reader with an optional narrow-lines setting. Keep wording and source order unchanged. Show a scope bracket only for a unique source-bound span. When the relation is missing, stale or ambiguous, retain the current flow and label the link unavailable. Do not infer a rule from punctuation or generated prose.

## Existing path and gap

`DecisionCardView` calls `buildDecisionPacketDocument` and renders `MonographLayout`. Its Reading View toggle switches between the default card and monograph. `prose.css` caps prose at `68ch` without a separate width choice. In `reading-view-tokens.ts`, `ReadingViewParagraph.content` is a string and `ReadingViewMarginNote` anchors to a lede or whole paragraph. Wide screens place notes in a side margin; narrower layouts put them after the paragraph flow.

`MonographLayout.test.tsx` confirms that a diagnostic caveat appears in evidence and recommendation copy. It does not bind a qualification to an exact subspan or test the reading order of such a relation. This is a limit of the inspected model, not evidence of a lost caveat on a live page.

`../interactions/meaning-08.md` covers reviewed rewrites across language and reading modes. This case keeps exact wording. [Reread-05](reread-05.md) studies print pagination. `../followup.md` compares a decision card with an opened example, but does not isolate line width from exception-to-scope anchoring.

Pattern pass: `P03` and `P05` keep the external display legible without granting it authority. `P10` calls for a semantic task beyond a layout snapshot. `P32` favors resolved, content-bound evidence. The current path has no exact-span qualifier relation. For the proposed capability, the missing states are `artifact_missing`, `producer_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `surface_missing` and `semantic_test_missing`. This note does not claim that capability is built.

## Evidence and alternatives

WCAG 2.2 SC 1.4.8 makes user-adjustable text presentation relevant and gives 80 characters or glyphs, or 40 for CJK, as width limits. SC 1.3.2 calls for a meaningful sequence to remain programmatically determinable when order affects meaning. These support optional reflow with retained DOM order. They do not establish that shorter lines improve everyone's comprehension. [WCAG 2.2, SC 1.4.8 and 1.3.2](https://www.w3.org/TR/WCAG22/#visual-presentation).

Dyson and Haselgrove's 2001 experiment assigned 36 local university volunteers to normal or fast reading and compared 25, 55 and 100 characters per line. The 55-character condition had the highest comprehension and was faster than short lines. Post-hoc comparisons found 55 better than 100. Participants read edited magazine articles and answered recall questions. This study does not test policy exceptions or heterogeneous public audiences. It cautions against making the shortest width the default. [Dyson and Haselgrove, “The influence of reading speed and line length on the effectiveness of reading from screen”](https://doi.org/10.1006/ijhc.2001.0458).

The W3C Web Annotation model describes exact text with prefix and suffix, and position offsets that can become brittle after edits. Bind any display relation to the exact source representation and version. If its span is absent, changed or duplicated, keep the paragraph and show a “scope link unavailable for this version” state. [Web Annotation Data Model, Text Quote and Text Position Selectors](https://www.w3.org/TR/annotation-model/#text-quote-selector).

Hypothesis's OSS `anchor()` tries Range and TextPosition selectors first, checking selected text against the stored quote through `maybeAssertQuote`. Its TextQuote and MediaTime fallbacks do not use that same check. The integration example tests simple and nested quote highlights by comparing highlighted text. This generic annotation pattern does not bind a relation to policy source version or establish legal scope. A policy reader should require a source-version-bound exact range and refuse re-anchoring when stale or ambiguous. [Hypothesis source](https://github.com/hypothesis/client/blob/main/src/annotator/anchoring/html.ts) and [anchoring integration example](https://github.com/hypothesis/client/blob/main/src/annotator/test/integration/anchoring-test.js).

Width-only wrapping is the smaller approach. It preserves text and order and fits ordinary paragraphs, but cannot show which clause an exception qualifies. A semantic link can keep the same wording together, but a guessed link can overstate the source. Offer both narrowly: a user-selected width and a non-color bracket only for a unique, source-bound relation. Current flow is better for cross-paragraph arguments, tables, overlapping qualifications or text without a reliable span.

## Distinguishing exercise

Use this synthetic source text in all three renderings: “An eligible resident may receive one pass if an accessible seat remains. This permission excludes residents in households that already hold a pass.”

Exact reference answer: Ada, eligible with no household pass and a seat available, may receive one pass. Bo, eligible with a seat available but whose household holds a pass, is excluded. Cy, eligible with no household pass and unknown seat availability, has an unresolved seat condition. “May” remains permission, not an entitlement. Compare current 68ch flow, narrow CSS-only flow and narrow flow with the source-bound bracket. Wording, order, source identity and answer key stay identical.

Use a no-exception sentence as the unchanged control. Its eligibility and seat result must stay the same across views. For a stale or duplicated target, remove the bracket and retain the paragraph. This proposed experiment is unrun. A future voluntary, counterbalanced comparison could measure exact scope errors and time to answer without inferring anyone's reading ability. If CSS-only wrapping performs equally, or the bracket raises errors, drop the relation layer.

The toggle should preserve focus and scroll position and avoid motion during reflow. Keep text in one logical DOM order and make the bracket visible without color. Check screen-reader order, zoomed reflow and WCAG text-spacing overrides beyond screenshots. The view may display a source relation already supplied by a reviewed artifact. It cannot decide legal scope, change admissibility or make a candidate authoritative.
