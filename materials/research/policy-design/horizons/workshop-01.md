# Review the exact matched legislative pair

**Status.** Candidate research for consideration. No adoption or legal interpretation is implied.

## Decision

Should PolicyOS add paired English/French source review for federal co-drafting, or keep one-artifact inspection and leave counterpart exchange in existing office tools?

## Evidence

Justice Canada describes federal legislation as co-drafted by two drafters working together, one responsible for each language. The Library of Parliament describes paired law clerks and jurilinguists, and says both enacted versions carry equal authority. These accounts do not show current drafting software, review logs, or mismatch frequency. ([Justice Canada, Review on Official Languages 2023–24, Q. 114](https://justice.gc.ca/eng/rp-pr/csj-sjc/franc/2023_2024/index.html), [Library of Parliament, Official Languages and Parliament, “Co-drafting” and “Equal Authenticity Rule”](https://bdp.parl.ca/staticfiles/PublicWebsite/Home/ResearchPublications/HillStudies/PDF/2015-131-E.pdf#page=9))

A concrete case is **R. v. Daoust, 2004 SCC 6**, Criminal Code s. 462.31(1). The Supreme Court records the English catch-all “or otherwise deals with,” absent from the French list before it. The Crown argued legislative history supported the broader English scope. The Court treated the versions as clear but irreconcilable, declined to amend the text using that history, applied the narrower shared meaning in this penal case, and dismissed the appeal. ([Supreme Court of Canada, R. v. Daoust, paras. 26–37 and 44](https://decisions.scc-csc.ca/scc-csc/scc-csc/en/2117/1/document.do))

The checked consolidated Code snapshot includes a French catch-all and is current to March 17, 2026. Keep it distinct from the 1997 pair. The live consolidation URL may roll forward, and the snapshot does not show when or why that wording changed. ([Criminal Code, s. 462.31(1), p. 507](https://laws-lois.justice.gc.ca/PDF/C-46.pdf#page=574)) A counterexample in Justice Canada’s Legistics formula guide says different English/French conceptual wording can be consistent, so token diff alone is insufficient to decide meaning. ([Justice Canada, Legistics, “Formula Descriptions,” conclusion](https://canada.justice.gc.ca/fra/pr-rp/sjc-csj/redact-legis/legistics/p1p13.html)) For government bills, the Library of Parliament places bilingual drafting after Cabinet instructions, then describes sponsor-department and legal-services consultation followed by ministerial, House-leader, and Justice review. This is a general process description. It does not establish how a particular bill was reviewed and excludes private members’ bills. ([The Legislative Process, pp. 1–2](https://lop.parl.ca/staticfiles/PublicWebsite/Home/ResearchPublications/HillStudies/PDF/2025-13-E.pdf#page=7))

**Closest prior work.** `interactions/versions-00.md` and `versions-01.md` focus on intervention identity and HUD contrasts. `followup.md` § “Old basis after amendment” and the synthesis discuss versioned evidence more broadly. This case focuses on co-drafted legal source pairs.

## Local path and missing link

`context_source_claims.py:28 persist_context_source_claim_candidate` binds a typed assertion to one citation. `source_semantics.py:137 LegalApplicability` holds instrument, jurisdiction, effective window, group, and consequence. `:206 SourceClaimCandidate` has one representation ref and span. `:221 SourceClaimReview` reviews one candidate. `:319 persist_source_claim_review` signs it, and `:437 read_source_claim` rechecks source access and reviewer authority. `source_claims.py:52 SourceClaimReadSelection` selects one candidate/review. `:187 get_current_source_claim` exposes the recomputed claim and scoped result. The path can represent and recheck one legal source at a time. It lacks a counterpart language field and paired-provision relation. `:663 persist_source_claim_conflict_projection` is limited to causal estimates and rejects non-`CausalEstimate` inputs at `:706`.

`ArtifactInspectorPage.tsx:153 StandardArtifactInspector` parses one ref at `:160` and validates its manifest, content, and lineage against it. `citation_language.py:21 citation_source_language` reads language only for a citation with one source. The pair capability is `artifact_missing` (pair relation), `bridge_missing`, `surface_missing`, and `semantic_test_missing`. Relevant patterns are P01, P02, P03, P05, P07, P08, P10, and P12.

## Options and interaction

Keeping the Inspector singular and exchanging documents externally costs least and preserves the co-drafting workspace. Counterpart mapping and stale-pair detection remain manual. A narrow paired-review sidecar costs more and reuses exact refs, spans, rights, reviewer appointments, and signatures. Recommend extending the existing review path with a sidecar. The drafters keep their workspace while the sidecar shows a possible divergence or unresolved comparison. Its output remains a candidate observation. Legal authority remains with the relevant institutions.

Bind two exact refs, language tags, instrument/provision, edition/effective interval, one span per version, and separate review receipts. Show the matched provision above equally weighted English and Français panes with source refs, excerpts, and review state. Actions include “open source,” “add observation,” and “request independent review.” Missing, inaccessible, or mismatched editions show incomplete/stale and suppress the current comparison. Keep old single-source claims readable. Define mixed-outcome rules for support, refutation, and `unknown` before adding pair status.

Use headings, keyboard span navigation, linear reading order, `lang="en"` / `lang="fr"` excerpts, and text descriptions of highlights. Never rely on color. Stack panes on narrow screens. Reduced motion keeps the same actions without animated synchronization. Link court rulings as distinct court evidence with their own source and date.

## Replay and falsifier

A proposed, unrun synthetic replay would bind the historical Daoust English and French s. 462.31(1) texts to the 1997 charge-time edition. A drafter marks the English catch-all and French enumerated-list spans, an independent reviewer records “possible scope divergence,” and the SCC decision is linked separately. The view exposes sources and review history without adjudicating them. Removing the French ref makes the comparison unavailable, and the interface drops any prior aligned state. For the negative control, the Legistics formula example (“description of B” / “élément B de la formule”) stays a wording difference unless a reviewer supplies evidence of changed operation. No replay or user testing was run.

Reject this recommendation if the live API/viewer already binds two exact same-edition legal refs and paired reviews with stale/removal handling. Reject automatic divergence status if it flags the formula control or misses Daoust. The practical consequence is to extend evidence only if counterpart review becomes auditable while legal adjudication remains with the relevant institutions. Existing paired checks would disconfirm the missing-capability claim.
