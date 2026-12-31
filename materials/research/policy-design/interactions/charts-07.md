# Claim support and source provenance in separate lanes

**Candidate research.**

## Decision

Start from the claim. Show an evidence ledger and open dependencies on demand. Keep epistemic support and document provenance as distinct relations.

## Observed path

Scholar search resolves selected pages and citation spans against captured CAS artifacts. It adds candidate edges only for visible repost or summary cues, a link to exactly one selected page, and a bound snippet covering the phrase (`policy-engine/src/polisyos/scholar/search/service.py:875-902`, `policy-engine/src/polisyos/scholar/search/source_relations.py:132-145`). Schema includes `correction_of` and `supersedes`, while extraction handles reposts and summaries only (`policy-engine/src/polisyos/scholar/search/models.py:286-305`, `policy-engine/src/polisyos/scholar/search/source_relations.py:26-33`).

`ClaimSupportLink` ties a claim to snippets and sources. Bundle validation checks target selection, basis-snippet ownership and support-row membership (`policy-engine/src/polisyos/scholar/search/models.py:650-681, 1054-1142`). `ScholarSourceLineageProjection` binds the bundle hash, endpoints, basis snippet and related claims. It marks byte/snippet binding recomputed, the relation candidate-unverified, dependency overlap-unknown, and independent evidence credit zero (`policy-engine/src/polisyos/scholar/search/source_lineage.py:18-127`). The binding identifies captured bytes and excerpt. Relation truth and independence remain unverified.

Source-family records group by independence tag with raw/effective counts and optional collapse reasons (`policy-engine/src/polisyos/scholar/_impl/evidence.py:269-272, 1656-1696`). `DeepResearchJobManager.read_current_support` verifies the report/checkpoint link and source binding, rebuilds the report, then compares canonical bytes (`policy-engine/src/polisyos/scholar/search/jobs.py:226-304`). The PDC boundary and scorecard consume report status, issues and blockers (`policy-engine/src/polisyos/runtime/quality/scholar_academic_evidence.py:60-118`, `policy-engine/src/polisyos/runtime/quality/scorecard.py:3028-3109`). Targeted dashboard search found no frontend consumer of lineage rows, so the detail UI is `consumer_missing` and `surface_missing` in this path.

## Interaction evidence

OpenLineage's Lineage Job Facet maps actual inputs to each target and prevents false input-output edges ([OpenLineage Lineage Job Facet](https://openlineage.io/docs/spec/facets/job-facets/lineage/)). Marquez's UI issue says full graphs can overwhelm readers and proposes opening lineage from item details, expanding upstream and selecting nodes for detail. Release 0.45.0 records zoom-to-selected-node and manual dataset collapse ([Marquez UI issue](https://github.com/MarquezProject/marquez-web/issues/53), [release 0.45.0](https://github.com/MarquezProject/marquez/releases)).

Cochrane GRADE's Summary of Findings uses outcome rows with effect, certainty and explanations, with a linked evidence profile for detail ([Cochrane Handbook, Chapter 14](https://www.cochrane.org/authors/handbooks-and-manuals/handbook/current/chapter-14)). Crossmark surfaces correction or retraction status one click from an item. Crossref recommends separate notices for significant updates to preserve the earlier record ([Crossmark](https://www.crossref.org/documentation/crossmark/), [Crossref update examples](https://support.crossref.org/hc/en-us/articles/115000501246-Crossmark-registering-updates)). That status relies on depositor reporting. DataCite Event Data exposes typed DOI-to-DOI and DOI-to-URL relations queryable by source, relation and time ([DataCite Event Data](https://support.datacite.org/docs/eventdata-guide)). W3C PROV distinguishes derivation, quotation and revision between records. Those relations describe source history and leave claim support to a separate assessment ([W3C PROV-O](https://www.w3.org/TR/prov-o/)).

## Proposed view

Show one claim at a time. Each evidence row displays its exact excerpt, source snapshot, publication/fetch times, support or conflict relation, and whether bytes and span were recomputed. An unsupported row names missing evidence or unavailable coverage. Draw support from snippet to claim. A separate lane draws source provenance with its verb, basis excerpt and assertion status. A correction edge cannot create another support row.

“Open excerpt” reopens the captured snapshot. “Compare versions” pairs an old record with its update notice and preserves what the decision saw. “Compare dependencies” expands shared study, dataset, authorship or institution. Group duplicates by named lineage basis and show raw/effective counts plus collapse reasons. Keep broken targets visible as unresolved, with identifier and time. Use distinct text labels and icons for candidate relations, bound excerpts, unresolved dependencies and unsupported claims.

“Challenge relation” submits a typed review request with relation ID, target and excerpt. It changes no evidence status until a source or reviewer record resolves the dispute. This proposed action needs a producer and orchestration consumer. This inspection view cannot promote claims.

Example: an old evaluation supports a claim that an evening clinic change reduced missed visits. A ministry PDF repeats its study and dataset. A correction notice changes the denominator. Group the documents into one known family, connect the correction to the earlier version, and mark the claim for impact review until corrected evidence is replayed. The correction relation does not determine new support. A separate claim backed by an independent service record stays unchanged.

Full graphs expose distant dependencies and can inflate apparent independence. Flat tables hide why rows collapse. Prefer the claim ledger with a small expandable dependency view. Avoid animated layout changes. Preserve keyboard focus after expansion, make edge and excerpt actions keyboard-accessible, and expose relation type and binding state to screen readers.

## Experiment and pattern pass

Use a pinned bundle with an old evaluation, its mirror under the same family tag, a correction notice and one unrelated supported claim. Inject a synthetic candidate `correction_of` relation for UI acceptance because default extraction does not produce one. Replay through `read_current_support`. Duplicating the mirror should raise raw count while effective count stays collapsed. Removing the basis excerpt or target should make replay refuse the unbound relation. Keep independence credit at zero while showing the unresolved state. Challenging the relation leaves it candidate-unverified. The unrelated claim is the negative control and must retain prior support. Verify the rendered rows and version comparison through the real consumer path with keyboard-only use.

Relevant patterns are P03 for external visibility, P05/P15 for authority, P08 for publication, fetch and correction times, P10 for semantic adequacy, P14 for independence inflation, and P29/P32 for replayed, resolved evidence. The correction/supersedes producer is `producer_missing` in this extraction path. Detailed UI lineage is `consumer_missing` and `surface_missing`. A correction or dispute action needs a typed event and orchestration consumer before it can affect a claim or scorecard.

**Practical consequence:** put claims and exact excerpts first, with source ancestry one controlled expansion away. The recommendation is unnecessary if the current dashboard already lets reviewers compare source revisions and inspect claim-specific effects after replay.
