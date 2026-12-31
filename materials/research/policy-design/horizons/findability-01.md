# Make a quoted passage land in its cited edition

## Decision

Extend Lex’s existing provision candidate search into a read-only passage preview. For a paraphrased or copied quotation, the reader should see the exact passage in a named source edition, its jurisdiction and applicable date range, a stable provision locator, and enough surrounding text to expose omissions or conflicting clauses. Keep target-finding separate from deciding whether the passage is current law, applies to a case, or warrants a policy claim.

## Confirmed path and prior work

In the dashboard, `LexKnowledgeGraphPage` calls `useLexSearch`, which posts to `/api/v1/control/lex/search`. `LexPipelineMixin.search_lex_graph` returns `LegalFactResult` candidates. The table shows extracted `fact_text`, document name, provision citation, and extraction confidence; JSON export carries richer source quote, version, jurisdiction, and anchor fields. The inspected route has no selected passage view.

A closer owner already exists in `polisyos.lex.knowledge.search::LegalKnowledgeGraph.search_provisions_trace`. Deterministic modes include exact reference and literal text. The call accepts jurisdiction and as-of filters and returns snapshot binding, candidate counts, status, `doc_id`, `version_id`, `anchor_path`, `citation_label`, dates, and `source_quote` from `lex_provisions.provision_text`. Its `provision_text_preview` is capped at 300 characters. An inspected unit test covers exact-reference text, filters, a temporally unresolved limited result, and a replay-key change when the source snapshot changes. This is a reusable candidate producer, not an externally verified edition or reader surface.

Earlier retrieval work surfaced conflicts between independent official sources. The archives notes bound what a partial or absent record can answer. The fragments work anchors a claim inside its issued record. None supplies an edition-bound passage reader.

## External practice and alternatives

The W3C Web Annotation model’s TextQuoteSelector records an exact quotation with prefix and suffix; TextPositionSelector records a half-open character range but is brittle when text changes. It specifies normalized Unicode code-point positions and says multiple surviving matches should remain multiple rather than silently selecting one. Combine quote context with the exact source version and provision anchor, not a position alone. [W3C Web Annotation Data Model](https://www.w3.org/TR/annotation-model/)

Scholarly critical editions make edition boundaries explicit: TEI’s apparatus links variants to a base text and names witness readings, while allowing responsibility and certainty for an editorial choice to be recorded. This is a better pattern for showing rival readings than silently replacing one version with another. [TEI P5 Critical Apparatus](https://www.tei-c.org/Vault/P5/2.1.0/doc/tei-p5-doc/en/html/TC.html)

A generated answer or document-level snippet is fast, but can preserve a convincing paraphrase while hiding a missing exception, duplicate quotation, or stale edition. A quote-plus-context selector resolved against an edition and locator is more reviewable. Reuse `search_provisions_trace` for discovery, then show the stored exact text and context with its snapshot and limits. Let a model expand paraphrases into candidate queries only. It must not choose the controlling edition or certify applicability.

## Interaction and thought test

Inputs are the reader’s wording or quotation, optional prefix/suffix, source hint, jurisdiction, and as-of date. A short candidate list shows edition, scope, date interval, locator, and whether the match is exact, a paraphrase candidate, ambiguous, partial/limited, or unavailable. “Open passage” reveals the target and surrounding text with the match highlighted. Missing date or jurisdiction keeps versions visible for reader selection; it never silently chooses today’s text. A difference preview places unmatched words or nearby exceptions next to the passage. Use keyboard-operable controls, visible focus, stable reading order, and no motion-dependent transition.

A concrete gold target is Human Rights Act 1998, section 6(4), as enacted: “In subsection (3) ‘Parliament’ does not include the House of Lords in its judicial capacity.” The official enacted PDF contains that exact locator and text. The revised section page records subsection 6(4) as repealed on 1 October 2009. Legislation.gov.uk provides point-in-time views for primary legislation it revises, while warning that revised text may not yet include every known effect. [Original Human Rights Act 1998, p. 4](https://www.legislation.gov.uk/ukpga/1998/42/pdfs/ukpga_19980042_en.pdf#page=6), [Section 6 and amendment history](https://www.legislation.gov.uk/ukpga/1998/42/section/6), [Point-in-time search](https://www.legislation.gov.uk/search/point-in-time)

Replay “Parliament excludes the Lords when acting judicially” with jurisdiction UK and as-of 30 September 2009. The gold target is section 6(4), not a generated answer or nearby general rule in 6(1). Repeat for 1 October 2009: show the old match only as a historical edition and mark it absent/repealed in the selected version, with the amendment note. A 300-character preview that omits the amendment annotation is partial even if the stored full provision is available. As a negative control, section 6(1)’s sentence should resolve across both dates. This thought test is proposed and unrun.

## Pattern pass

P02, P03, P04, P05, P07, P08, P10, P15, P25, P32, and P38 apply. The producer is reusable; the known-passage reader is `surface_missing`. Acceptance requires the exact historical target, visible stale/partial status for the later date, and no claim that locating the passage proves legal applicability or evidence admissibility.
