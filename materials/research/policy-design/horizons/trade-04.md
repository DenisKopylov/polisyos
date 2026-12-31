# Make the PEM corridor a conditional supplier option

## Decision

When a policy design compares a supplier or production route that depends on diagonal cumulation, should PolicyOS show the route as usable because the latest PEM matrix names the parties, or keep it as a candidate until the exact rule set, every bilateral edge, and the shipment’s proof join? I recommend a staged supplier option whose use is conditional on a rule-versioned, dated path check.

## Confirmed case

The Commission’s 13 November 2025 notice defines “C” for 2012 rules, “R” for 2023 revised rules, and “T” for transitional rules. It requires the relevant mark at every pair intersection. In its dated EU–Tunisia–Switzerland example, EU–Tunisia has C, R, and T; EU–Switzerland has C and R; Tunisia–Switzerland has C only. The C triangle exists, while an R triangle does not follow from the first two R entries. The notice separately allows a 2012-origin material to be used in 2023-rule cumulation through the 2024 permeability provision. That path has its own conditions and does not make the missing R edge disappear. [Commission notice C/2025/6212, Tables 1–2](https://eur-lex.europa.eu/eli/C/2025/6212/oj/eng)

The pair changed on a documented schedule. The notice dates the older EU–Tunisia route to 1 August 2006, the Tunisia–Switzerland link to 1 June 2005, the EU–Tunisia protocol change to 22 January 2025, and revised EU–Tunisia rules to 1 March 2025. Decision No 1/2025 replaced Protocol 4 with Convention rules plus an alternative set based on the revision. [EU–Tunisia Decision No 1/2025](https://eur-lex.europa.eu/eli/dec/2025/324/oj) · [Commission PEM update](https://taxation-customs.ec.europa.eu/customs/preferential-arrangements/pan-euro-mediterranean-cumulation-and-pem-convention_en)

Decision No 2/2024 kept the 2012 Appendix I in parallel with the 2023 revision through 31 December 2025 and allows cumulation between sets where possible. Revised-rule EUR.1 certificates or origin declarations carry “REVISED RULES” through that period. Regulation 2025/1728 requires an EU supplier to identify which legal framework establishes origin when more than one applies. If absent from a declaration made through 31 December 2025, the default is the original 2012 rules. The exporter still checks the selected rule and proof. These sources establish the rule and proof framework, not whether a particular HS product meets its product-specific origin rule. [Decision No 2/2024](https://eur-lex.europa.eu/eli/dec/2025/17/oj) · [Commission Implementing Regulation 2025/1728](https://eur-lex.europa.eu/eli/reg_impl/2025/1728/oj/eng)

## Local path and inference

In `scientist/evidence/claims/source_semantics.py`, `persist_source_claim_candidate` and `persist_source_claim_review` write bound candidate and independent review artifacts. `read_source_claim_view` resolves them and returns a fresh `ClaimRecord` with a scoped result. `runtime/http/routes/source_claims.py::get_current_source_claim` serves it after rechecking source rights and reviewer authority. The integration fixture in `tests/integration/scientist/governance/test_live_source_claims.py` exercises support, refusal, exact scope and an unaffected adjacent claim.

That path can carry a reviewed claim about one legal instrument. Its `LegalApplicability` fields do not bind a product, rule edition, three pairwise agreements, proof chain, or permeability. I found no PEM-specific producer and consumer for that conjunction in this path. For a route option, that capability is `absent/unallocated` in the inspected path. This is a scoped code observation, not a complete repository census. `crossborder-00.md` covers counterpart roles and evidence; `interactions/vintage-00.md` covers selected releases.

## Proposed option

One approach routes on a regional “revised rules active” flag or latest matrix row. The other evaluates separate 2012 and 2023 lanes. Choose the second, extending the current source-claim flow only if needed to bind one typed route assessment to its consumer. Bind origin, processing and destination roles; HS rule; each pair’s mark and effective date; rule edition; supplier and final proof refs; and issue, coverage, export and import times. Show the three edges and missing or stale input. Actions request proof, select another supplier, or preserve a conditional branch. Keep the summary in the API/audit read, with an ordered accessible edge table and no motion dependency.

The option artifact may support a planning choice such as “reserve this supplier subject to proof.” `authoritative_for` is that scoped option assessment. `may_not_use_for` includes customs origin determination, tariff entitlement, and release of goods. Unresolved predicates should be visibly limited. Do not invent a new universal status before composing it with claim support, freshness, publishability, and the reviewer action.

## Deciding replay

Synthetic procurement test only. One offer saves €2,000 across 100 industrial parts if the EU → Tunisia → Switzerland route can be supported. Hold classification, process record, edges and prices fixed. Replay the 13 November 2025 matrix with an EU supplier declaration whose coverage ended 30 September. The stale declaration cannot support the lot. The C route remains a candidate pending current proof. A 2023 route cannot be selected from the two R edges alone. The consumer must test the missing Tunisia–Switzerland R edge and evaluate any claimed permeability path against the exact provisions and proof. Removing only the EU declaration must limit this route assessment.

As the negative control, keep a direct Tunisia → Switzerland route whose product, proof and 2012 basis do not use the EU material. Removing the EU declaration must not change it. If one matrix update changes both, the projection is too broad. The semantic replay compares the all-C route, the incomplete-R route with claimed permeability, and stale-proof removal. It has not been run. If the existing consumer already replays these paths with content-bound proof and the control, drop the extension.

Pattern pass: P01/P02 mark the route producer, artifact, bridge and consumer absent from this path; P04/P05 require composed route state and a purpose-scoped authority boundary; P07/P08 require rule-version and time-role replay; P10/P32/P37/P38 require semantic tests of resolved, bound edges and proof predicates; P14 means the Commission page and notice are one lineage, not independent confirmations.
