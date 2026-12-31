# Editorial tone can invite scrutiny without implying approval

## Decision

Decide whether to adjust hierarchy in the authenticated decision-packet reader so its governing qualification shares the first scan with the summary. Test one small hierarchy and weight variation using existing roles. Keep a change only if readers find the review condition sooner without attributing approval to the page more often. `interactions/visual-00.md` and `interactions/visual-01.md` already cover reading role, glyph coverage, and fallback. `horizons/visualcraft-00.md` addresses qualification placement. `synthesis.md` has no typography decision. `followup.md` points to visual hierarchy and fragment-copy checks.

## Observed path

`DecisionCardView` renders `MonographLayout` behind a reading-view toggle when the packet can use it. The document builder may set the H1 from `executive_summary` and repeat that exact text in the Recommendation lede. The section body then displays recorded verdict and confidence, followed by a review message that distinguishes a recorded requirement from an unestablished one. The story fixture says “Reject the current package until source coverage is closed,” and includes an unresolved approval annex with `needs_expert_review: true`. It is a preview with no authority.

The H1 sits in a sticky sidebar. The lede is larger than the ordinary paragraph containing the review qualification. The prose measure is `68ch` with a `17px` base and `1.65` leading. CSS `ch` measures the used font's zero glyph, so it does not promise a character count across fonts and locales ([CSS Values and Units Level 4](https://www.w3.org/TR/css-values-4/)). The view has table-of-contents navigation, scroll progress, and parent toggle and print actions. The toggle changes view mode, and the navigation links move through sections. It has no approval action. No animation or authority transition is proposed. Keep the Janus identity of this authenticated surface stable.

## Evidence and alternatives

Jeanne-Louise Moys tested six controlled magazine contents pages through paired judgments on 13 descriptors by 12 volunteers without design training. Moderate layouts were often judged academic, formal, professional, and serious. Low layouts were often judged calm. Some low and moderate examples overlapped. The study held typeface and body size constant, with regular/bold treatment consistent across the set. This isolates layout clusters from font personality. Its rapid descriptor task tested first impressions of static print pages, not comprehension or judgments of a governing policy claim. The pseudo-English extract also appeared in different amounts as spacing and columns changed, so the study does not isolate line measure or legibility. [Moys, “Typographic Layout and First Impressions”](https://journals.uc.edu/index.php/vl/article/download/5879/4743#page=7)

Hazlett et al. found limited typeface-tone effects in a page-glimpse study with 22 valid participants. The display lasted 700 ms, and readers could see only a few words. Similar Georgia and Arial faces differed on one trait after correction. This supports measuring impressions separately from reading. [Hazlett et al., “Two studies on how a typeface congruent with content can enhance onscreen communication”](https://doi.org/10.1075/idj.20.3.02haz)

Childers and Jass kept ad copy, images, and brand names constant while changing typeface. Their 96 university students shifted perceived product benefits with the typeface. The commercial print-ad setting limits transfer to policy, but it gives a clear reason to test whether visual voice alters readers' interpretation of the same summary. [Childers and Jass, “All Dressed Up With Something to Say”](https://doi.org/10.1207/S15327663JCP1202_03)

Kaspar et al. report faster reading with sans-serif text and higher evaluation ratings with serif text in online scientific-abstract studies. The PubMed record summarizes two university-student samples. It supports measuring fluency and evaluation separately. [Kaspar et al., “A matter of font type”](https://pubmed.ncbi.nlm.nih.gov/25704872/)

The first approach retains today's hierarchy and tests whether its explicit headings already support the scan. The rival gives the existing review line more typographic weight while keeping copy, sequence, scope, and actions fixed. Prefer this limited visual test. A separate content-first rival would remove the repeated H1 and lede and label the summary by its producer-bound status. That needs confirmed source semantics, so keep it outside the visual comparison.

## Distinguishing test and limits

Compare a frozen story fixture in the current layout and a candidate that changes only weight and spacing around the review line. Keep measure, wording, order, source references, and affordances fixed. Run a separate measure-only comparison. Ask a scanning operator and a detail reviewer separately what character and reading invitation the page suggests, whether it appears to approve the recommendation, and whether they can find the verdict, review requirement, and unresolved legal basis. One “trust” score blurs these outcomes.

Repeat with English and Ukrainian renderings. Inspect browser zoom and user text-spacing overrides. W3C Reflow requires text to fit within the equivalent of a 320 CSS-pixel viewport. Its Text Spacing criterion protects content when users override authored spacing. Check the heading tree, keyboard table-of-contents path, screen-reader order, and print text. [WCAG 2.2 Reflow](https://www.w3.org/WAI/WCAG22/Understanding/reflow.html) [WCAG 2.2 Text Spacing](https://www.w3.org/WAI/WCAG22/Understanding/text-spacing)

The negative control omits `needs_expert_review`. Preserve “This preview does not establish whether expert review is required.” Distinguish it from a false value. Reject the visual default if the qualification gets harder to find, mistaken endorsement rises, or zoom, locale, or reading aids break the hierarchy. Keep today's layout when the candidate gives no clear scan gain. No reader study or product test was run.

## Pattern pass

P03 and P04 keep review and verdict facts separately visible. P05 and P15 prevent typography from lending authority to a packet summary. P08 keeps generated time distinct from currentness. P10 identifies `semantic_test_missing` for impression and scan adequacy. P13 favors reuse of the current layout over another font or status subsystem. The code already renders the qualification, so `surface_missing` is not established.
