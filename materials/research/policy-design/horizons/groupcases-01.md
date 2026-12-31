# A joined judgment can carry different docket dispositions

**Decision.** Keep judicial grouping as a retrieval and shared-analysis relation while binding each operative clause to the dockets and PolicyOS claims it actually reaches. The group relation alone should not assign one final status or multiply the weight of a common legal rationale.

## Confirmed record

Article 54 of the Court of Justice Rules permits connected cases of the same type and subject matter to be joined for the written phase, oral phase, or closing judgment. It also allows disjoinder. The procedural record must therefore say which phase was joined. [Rules of Procedure, Article 54](https://eur-lex.europa.eu/LexUriServ/LexUriServ.do?uri=OJ:L:2012:265:0001:0042:en:PDF#page=18)

In *IMG v Commission*, the Court joined two appeals for judgment. Both were lodged by IMG on 19 November 2020, but they challenged different General Court decisions. C-619/20 P concerned the order in T-645/19 about IMG’s challenge to the Commission’s 18 July 2019 information request and a damages claim. C-620/20 P concerned the judgment in T-381/15 RENV on damages alleged from the Commission’s 8 May 2015 decision not to enter new indirect-management agreements. The Official Journal notices identify the separate appealed decisions and requested relief. ([C-619/20 P appeal notice](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:62020CN0619), [C-620/20 P appeal notice](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:62020CN0620), [joined judgment, ECLI:EU:C:2022:722](https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=ecli:ECLI:EU:C:2022:722))

The operative clauses dismiss the appeal in C-619/20 P; set aside the T-381/15 RENV judgment only for its rejection of the material-damage claim; dismiss the remainder of the C-620/20 P appeal; dismiss the non-material-damage claim; and send the material-damage claim back to the General Court. The joined judgment’s preamble says C-619/20 P proceeded without an Advocate General’s Opinion and records the Opinion in C-620/20 P at the 3 March 2022 sitting. The judgment was joined for judgment; the record does not establish one common oral hearing. The remand leaves material harm for later adjudication. It awards no compensation.

A common-result control is *Buono and STM*. The Court’s order joined C-12/13 P and C-13/13 P for written and oral procedure and judgment. Its operative part dismisses both appeals, while assigning costs separately to each appellant group. This is a genuine common merits disposition with member-specific costs. [Buono and STM, ECLI:EU:C:2014:2284](https://eur-lex.europa.eu/legal-content/en/TXT/?uri=CELEX:62013CJ0012)

## Closest PolicyOS path

`src/polisyos/lex/normpack/legal_authority.py::build_legal_authority_report` evaluates candidate norms against individual recommendation claims and legal requirements. It emits `legal_authority_records`, `claim_legal_anchors`, and issues keyed to claim IDs. `_authority_record` carries claim, norm-version, source-provenance, legal-time, and contestability references. `runtime/quality/producer_pipeline.py::_lex_requirement_report` calls that producer; `runtime/quality/semantic_binding.py::_lex_legal_authority_fields` projects the claim records; the claim registry keeps a norm candidate blocked when its claim-to-source relation has no qualified receipt.

This is a real claim-scoped consumer path. In the inspected chain, a docket-group to operative-clause to claim binding is `absent/unallocated`; the exact missing link is a content-bound record mapping each official case member and operative span to the claims it supports or remands. This inspection does not establish repository-wide absence.

## Inference and proposal

Two designs compete. A single group record with one disposition is cheaper to retrieve, but it would hide the C-619 dismissal and the narrower C-620 remand behind one status. A group relation with separate docket members, appealed acts, operative spans, claim links, and lifecycle states preserves the judgment’s actual structure. Reuse the existing claim-scoped authority path and extend the smallest missing binding.

The reviewer surface can show “joined for judgment” as the group header, then two docket rows with the appealed act, exact operative text, and outcome: dismissed, partly set aside, or remanded. A shared-rationale panel should name its source span and claims whose interpretation depends on it. Opening a row navigates to its source and claim links; it does not change authority. Use text labels for each state and keep the pending material-damage claim visible. No motion behavior is needed.

Inputs are the official judgment version and issuer evidence, joinder order and phase, court and jurisdiction, docket number, appealed act, party, claim/remedy scope, operative paragraph, legal effect and publication times, plus a resolved relation to each PolicyOS claim. A parsed or model-suggested scope remains candidate until that evidence is verified. The Court owns its judgment. PolicyOS owns only the resulting claim-scoped assessment and later reissue reaction; a local Lex admissibility grade does not authenticate the court source.

## Replay, control, and falsifier

Replay C-619/20 P and C-620/20 P as two members of one judgment. Removing the clause that remands material damages must leave C-619/20 P dismissed and C-620/20 P unresolved on that material claim; it must not create a damages award. The non-material claim remains dismissed. Run the common-result control with C-12/13 P and C-13/13 P: both appeal rows stay dismissed, and their costs remain separately attributed. Removing the join relation should remove only the group presentation, not either member’s source-bound outcome. These semantic probes are proposed and were not run.

The pattern pass is P02, P03, P04, P05, P08, P10, P14, P15, P32, and P35. The target pattern keeps one procedural group edge, member-specific authority and status, distinct legal time roles, and resolved source-to-claim bindings. P14 means two docket IDs from one judgment do not count as two independent decisions. The denominator here is exactly two appeals named in the judgment and their two Official Journal notices. Falsify this extension if the existing runtime reader already resolves those exact clauses, binds the member scopes to claims, preserves the partial remand through consumers, and passes the removal and common-result controls. The evidence is CJEU-specific; it does not establish how other jurisdictions join cases.
