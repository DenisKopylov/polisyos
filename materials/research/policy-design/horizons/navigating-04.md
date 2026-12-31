# Resume a Finding Through Its Semantic Anchor

Candidate research. Local source and public primary-source review only. No product or human test was run.

## Decision

Carry the evidence-bearing finding from a split visual panel into the linear reader. Its identity is the artifact reference, edition or profile hash, and stable finding or metric reference, disambiguated by subgroup and period. The parent heading supplies orientation. Viewport coordinates and list position are presentation state. The attached action is `Open evidence` on the same resolved source. This is read navigation and cannot change recommendation status or publication.

Keep a persistent keyboard and switch operable `Resume at …` control. Opening or reflowing the page does not trigger speech or relocate the reading cursor. On activation, expose the finding with its claim, unit, population, period, status, and source in reading order. A stale edition keeps its saved revision label. Offer a current edition as a separate destination. Any LLM-written recap remains a candidate and cannot supply status or evidence.

## Confirmed path in this checkout

`MonographLayout::MonographLayout` renders an article with section IDs and headings. `TableOfContentsGlyphed` links by `section.id`. `useReadingProgress::useReadingProgress` derives the active section and visual percentage from scroll position. That component state is not a persisted finding-level target, and the active TOC class has no `aria-current`. `ReadingViewSection` has paragraph IDs and source refs, but margin anchors use paragraph indexes. The inspected path has no record connecting the selected visual finding to a resume action.

`DecisionCardView::reportedIntervals` validates `interval.envelopeRef` and its manifest profile hash before linking to the artifact. Reuse that source reference and the existing section for a resume target. Add a stable finding reference only where those fields cannot identify one. The local paths are `policy-engine/apps/runtime-dashboard/src/features/artifacts/reading-view/MonographLayout.tsx::MonographLayout`, `.../reading-view/hooks/useReadingProgress.ts::useReadingProgress`, and `.../components/DecisionCardView.tsx::reportedIntervals`.

## Evidence and competing approaches

WCAG requires a programmatically recoverable reading order where order affects meaning. It allows two-dimensional layout for a meaningful table while requiring cells to reflow. [WCAG 2.2 SC 1.3.2](https://www.w3.org/WAI/WCAG22/Understanding/meaningful-sequence.html) · [WCAG 2.2 SC 1.4.10](https://www.w3.org/WAI/WCAG22/Understanding/reflow.html). WAI says linked headers preserve context during cell navigation. A caption names a table. A summary can orient a complex table. A chart summary can introduce the result, followed by a headed table that retains row context. [WAI Tables Tutorial](https://www.w3.org/WAI/tutorials/tables/)

NVDA’s `QuickNavItem` separates label, report, move, and activate operations. Browse Mode adds heading and table navigation, with touch labels. A Chrome ARIA-details system test presses `NVDA+d` and checks speech and braille for the requested detail. This is an object-specific action precedent, not evidence for cross-layout resumption or every screen reader and braille display. [NVDA Browse Mode](https://github.com/nvaccess/nvda/blob/master/source/browseMode.py#L107-L151) · [NVDA details test](https://github.com/nvaccess/nvda/blob/master/tests/system/robot/chromeTests.py#L83-L117) · [Robot test registration](https://github.com/nvaccess/nvda/blob/master/tests/system/robot/chromeTests.robot#L61-L68)

A one-shot summary is a plausible recall cue. Three CHI 2021 mobile-reading pilots found mixed results across cohorts and passages. Post-interruption previews improved scores in two pilots, while some no-summary conditions outperformed other cues. The work did not test screen-reader or braille workflows or exact recovery of a decision object. [Srivastava et al., CHI EA 2021](https://arxiv.org/html/2104.06603). AutoVizuA11y reported 89% task success for 15 screen-reader users exploring keyboard-accessible charts. It supports structured exploration, with no bookmark-versus-summary comparison. [Duarte et al., AutoVizuA11y](https://onlinelibrary.wiley.com/doi/10.1111/cgf.15099)

Prefer the manual anchor as the return path and offer a short recap on request. A recap can orient the reader but may expire from a live region or omit the exact subgroup, denominator, status, or evidence action. Keep the target and recap as ordinary readable content for speech and braille. No sound cue or motion is needed. Reflow and reduced-motion settings preserve the same identity and evidence action.

## Distinguishing sequence and boundary

Use synthetic artifact `R7/H7` and finding `F-17`, “mobility-limited evening riders, Q2,” with `3/10` missed visits versus `4/10` in the baseline. Source `S-42` is stale, so status stays `limited`. After selecting `F-17` in a chart, interrupt and return in the linear view. Compare a one-shot summary with the manual anchor at equal text length. Record exact target, denominator, stale status, `Open evidence` destination, and speech/braille output separately.

Keep `R7/H7/F-17` unchanged at 320 CSS pixels, after locale changes, and in a stacked layout. As a negative control, place a different subgroup at the same row position in `R8`. The old target must show its saved revision or become unavailable, without opening the new row’s source. Repeat with a fresh source to isolate freshness. This check is proposed and unrun. The recommendation is falsified if the one-shot summary alone preserves exact target, denominator, status, and action when speech is unavailable and after reflow or reordering.

Pattern pass: P03, P05, P08, P10, and P15. In this traced path, finding-level resumption is `surface_missing`. Cross-mode same-object recovery is `semantic_test_missing`. [Interruption 05](../interactions/interruption-05.md) covers announcement chronology. [Motion 09](../interactions/motion-09.md) covers a shared reviewer’s remote focus target. [Transfer 00](../interactions/transfer-00.md) covers another reader’s authorized action and detached public output. This case stays with the same reader’s private location and read action.

Practical consequence. Reuse the exact evidence reference to resume one finding. The recommendation is disproved if the current reader already restores that same finding and action under stale, reordered, and reflowed conditions.
