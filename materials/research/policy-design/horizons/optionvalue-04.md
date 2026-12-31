# Contracted parallel design branches need separate entitlement records

*Candidate research. LA Metro is an analytic case, not an agency recommendation.*

## Decision

Should a scored design branch inherit a procurement contract’s right to continue? Track technical evidence, feasibility, proposer ranking, entitlement, and approval as separate facts. Contracts buy defined work. Terms may grant continuation authority or proposal eligibility. Neither status is an invitation, agreement, or construction approval.

## Observed sequence

The 2019 RFP sought up to two teams. Metro scored four 2021 proposals on work approach and disadvantaged-business participation, qualifications and capacity, and price. The Board authorized firm-fixed-price PDA contracts for LA SkyRail Express’s monorail concept at $63,605,132 and STCP-Bechtel’s heavy-rail concept at $69,882,427, with 25% contract modification authority for each. These ceilings price defined services. They do not prove amounts transferred. ([Metro Board Report 2021-0072](https://boardagendas.metro.net/board-report/2021-0072/))

The five-phase contract allowed up to two teams through Phase 3, then one team for Phase 4 and Phase 5. A contract expired after Phase 3 if its transit solution concept was not selected as the Locally Preferred Alternative (LPA). Metro could continue the selected team and, at its discretion with Board approval, request an implementation proposal from that contractor. The phase-price table lists Phase 5 proposal work at $0 and no separate option premium. Earlier-phase consideration is priced against services. The zero line does not establish whether earlier prices included option value. ([Metro Board Report 2021-0072](https://boardagendas.metro.net/board-report/2021-0072/))

The 2025 Draft Environmental Impact Report (DEIR) carried five build alternatives after removing one. Alternatives 1 and 3 came from LASRE, 4 and 5 from STCP, and Alternative 6 was designed at Metro’s direction. Metro used Alternative 6 as a stable proposed-project comparison basis and evaluated all alternatives at equal detail. Environmental feasibility and effects remain separate from contractor scores and continuation rights. ([DEIR Project Description, §§2.2–2.3](https://libraryarchives.metro.net/dpgtl/eirs/sepulveda-transit-corridor-project/2025-06-STCP-deir-05-project-description.pdf#page=7); [DEIR Comparison of Alternatives, §4.1](https://www.metro.net/documents/2025/10/stc_deir_4_comparison_of_alternatives.pdf/#page=1))

In January 2026 the Board selected Modified Alternative 5, combining elements of Alternatives 5 and 6. In December 2026 it approved Modification 14 to the STCP contract, adding $29,645,334.25 for design and project development and raising the contract value to $116,998,368. The scope advances design toward 30%, refines cost and risk, and develops delivery strategy and contract packaging. This authorizes further design under the selected PDA. It does not execute an Implementation Agreement or authorize construction. Metro’s project page still lists planning and environmental review as the current phase. ([Metro Board Report 2025-1062](https://boardagendas.metro.net/board-report/2025-1062/); [Metro Board Report 2026-0754 and attachments](https://datamade-metro-pdf-merger.s3.amazonaws.com/2026-0754.pdf); [Sepulveda Transit Corridor project status](https://www.metro.net/projects/sepulvedacorridor/))

## Existing PolicyOS path

`policy-engine/src/polisyos/runtime/quality/program_composition.py::candidate_program_review` binds candidate bundles to exact source text and ordered lever membership. `CandidateProgramReview.authority_purpose` is `candidate_review_only`, and `complete_options()` returns authored alternatives without selecting one. `policy-engine/src/polisyos/runtime/http/services/control/generation_cycle.py:2920` calls this helper and routes a declared composition to review. The test `test_live_compiler_keeps_extra_offered_lever_out_of_whole_bundles` confirms an ungrouped lever leaves no complete bundle. In this inspected path, a typed current branch-entitlement artifact is `artifact_missing`, and the bridge from signed contract terms to branch-selection eligibility is `bridge_missing`. The Board contract record is external evidence, not a wired PolicyOS artifact.

## Approaches

Ranking one branch and negotiating with its incumbent spends less on parallel engineering. It can give the funded team more project-specific information and access to the next stage. A score can silently become a continuation preference when the reader sees the rank without the contract condition.

A bounded parallel path pays for engineering that distinguishes material branch uncertainties. Preserve each branch’s owner, accepted work, price basis, contract version, work-product rights, phase notices, expiry, and proposal eligibility. Show these beside a shared evidence cut and score. Renewal, invitation, implementation agreement, and construction authorization have separate states. Use this path when competition value justifies another phase. P13 requires the marginal-cost test. Modification authority is capacity to amend a contract, not a payment or premium.

## Distinguishing test

Create two branches with identical evidence, expected cost, and technical score of 80/100. Change only the entitlement record. Branch A has a resolved, current, signed continuation clause and rights to reuse accepted drawings. Branch B has the same quality evidence but no clause, or an expired clause. Scores and feasibility remain fixed. The consumer should show A as conditionally eligible for a proposal and B as `not_established`. A separate event records an invitation. Board approval of an Implementation Agreement and the agreement’s actual execution are separate facts. Neither branch has construction approval in this test. Removing A’s clause should change only procedural eligibility. A common ridership update applied equally to both branches is a negative control and should not change contract rights. This proposed test was not run.

## Authority, limitations, and patterns

Metro’s Board and contracting authority own procurement choices and construction authorization. PolicyOS could custody verified contract terms and evidence for its own branch-comparison claim. The Board summary does not establish cash disbursement, final IP ownership, or an executed implementation agreement. I found no signed LASRE closeout in the records reviewed. STCP’s later design authorization does not establish physical feasibility for construction. Relevant patterns are P02 for the missing bridge, P04 and P05 for status and authority separation, P10 for semantic adequacy, P13 for proportional cost, and P25 for bounded search-frontier claims.

## Practical consequence

Show branch score alongside current contract entitlement and usable work-product rights. Give invitation, agreement, and construction approval separate states.

## Disconfirming observation

An executed record showing equal continuation and work-product rights for both teams, followed by an independent competitive implementation procurement, would weaken the incumbent-preference concern.
