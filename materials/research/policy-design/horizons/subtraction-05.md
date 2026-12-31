# Keep pairing inside the comparison workspace

## Decision

Keep the paired-receipt precondition in `prepare_design_workspace_launch` for this comparison route. Generic S2 search can run without the pair, but it does not bind the opening receipt. The profile’s “counterexample” is an alternative-assumption scenario, not an observed falsification.

This timing question is distinct from `interactions/refute-01.md` on estimand identity and `interactions/refute-05.md` on spillover. The earlier [counterexample studies](counterexample-00.md) through [counterexample-07](counterexample-07.md) ask what separates rival causal answers. This note asks when the rival receipt must exist.

## Confirmed path

In `run_design_workspace.py`, `RunDesignWorkspaceProfile` requires two distinct exact rollout refs. `prepare_design_workspace_launch` validates owner, run, case and source, then calls `_read_comparison_pair` for either scenario. It also binds the opening incumbent’s snapshot to the selected source and verifies owner lineage. A missing or stale pair refuses the specialized launch. This is the current contract, not a reproduced defect.

`persist_design_workspace_launch_claims` writes a selection and two claims. The opening side is an internal-only implementation candidate. The rival is contested and review-required, with the opposite receipt in `counterevidence_refs` and a reason to verify comparison-group exposure. Spillover edits an assumption and replays it from the opening receipt. It does not measure exposure, so it is not an observed falsification.

The supported caller is `workspace_loop_transition.py::_execute_s2_design_search_operation`. It starts with `workspace_launch=None`; only `design_workspace_*` parameters invoke the preparer. Without a launch, `s2_design_search_operation.py::execute_s2_design_search_operation` persists a DesignRecord, SearchLedger, binding and manifest, then emits four S2 events with `candidate_only=1` and `authority_bearing=0`. Control progress keeps `approval_projection.eligible=false`. This records a candidate without an external policy action, but creates no paired claims or workspace selection and does not bind opening receipt `O`.

The reviewer route projects `local_candidate_review`, requires same-tenant/cell review access and always holds release. The executor requires an appointment and exposes a candidate only for a complete workspace. Reads are audited and `Cache-Control` is `no-store`. Existing integration coverage checks paired launch, scope refusals, held release and missing/mixed projections. The unpaired unit test checks its candidate-only trace. No inspected integration covers an opening-only workspace. No product tests were run for this note.

## External evidence and alternatives

The 2026 UK Green Book stages option generation and longlist appraisal before shortlist appraisal. Earlier appraisal uses indicative ranges; business-as-usual is a required shortlist benchmark. This supports early option work while preserving a comparison for detailed appraisal, though it is UK central-government guidance. ([Green Book 2026, §§2.15–2.17 and chapter 5](https://assets.publishing.service.gov.uk/media/698dbcd17da91680ad7f4308/The_Green_Book_2026.pdf#page=32))

The 2026 Magenta Book places evaluation before, during and after implementation and describes pilots as a way to reduce uncertainty. The FSA plan puts scoping alongside policy development and notes impact evaluation often needs comparison groups. Both support early planning with distinct learning and accountability questions. ([Magenta Book 2026](https://www.gov.uk/government/publications/the-magenta-book/magenta-book-central-government-guidance-on-evaluation-html), [FSA Evaluation Action Plan](https://www.gov.uk/government/publications/evaluation-action-plan-for-the-food-standards-agency/evaluation-action-plan))

The Magenta Book’s Test and Learn guidance describes small tests before resource-intensive evaluation and requires agreed success criteria before scaling. It supports staged candidate work, not policy authority. ([Test and Learn guidance](https://www.gov.uk/government/publications/the-magenta-book/test-and-learn-html))

DoWhy’s `CausalModel.refute_estimate` takes an existing estimate and separately selected method. Its tests exercise a refutation object built from an estimate. This is an OSS precedent for separable candidate and challenge steps, not a public-policy authority gate. ([DoWhy source](https://github.com/py-why/dowhy/blob/main/dowhy/causal_model.py#L2331-L2393), [DoWhy test](https://github.com/py-why/dowhy/blob/main/tests/test_causal_model.py#L3810-L3870))

An alternative is to accept an opening alone, persist one claim and project a mixed state until a counterexample arrives. That changes the selection contract and claim writer, so it needs a one-sided semantic test. For now, use the unpaired lane for generic search and reserve this function for the pair it writes.

## Distinguishing sequence and controls

Freeze source `F`, opening receipt `O`, case, scope and S2 search input. First run without workspace parameters while `C` is missing or stale. Expect the generic candidate record and non-authority trace, with no paired selection or claim. This run does not bind `O`. Next supply exact, current adjacent `C` with the same case and scope. The pair may create both candidate claims and a complete reviewer projection, but release remains held.

If the product removes the early precondition, an integration test must replay that sequence through the real control caller and both readers. With only `O`, the reviewer must show an opening candidate and `counterexample_claim` missing, while the executor has no candidate action and requests authorized review. Adding `C` may fill that field without changing the S2 search input or candidate result. The negative control changes only `C` to a stale or wrong-scope ref. It must not alter the opening candidate or grant review completeness. Wrong tenant, source or case remains a refusal. A current `C` must still leave release held. These are proposed tests, not executed results.

This recommendation is falsified if a production reader already consumes an unpaired opening as a mixed workspace with no rival claim and held release, or an integration test proves those semantics without a second candidate path.

**Pattern pass.** No defect is established in the paired route. P02/P03 cover the search-to-workspace bridge and reader. P04/P05 preserve mixed status and the candidate-to-authority boundary. P07/P08 protect exact revision and time roles. P10/P32/P37/P38 require semantic, content-bound predicates and a divergent missing/stale case. P13 favors reuse of the existing generic candidate lane. For an opening-only workspace, the one-sided selection artifact, claim bridge and semantic test remain `artifact_missing`, `bridge_missing` and `semantic_test_missing`. Acceptance would require `O` to remain visible when `C` is absent, with release held, no executor candidate action and the same tenant/source/case protections.
