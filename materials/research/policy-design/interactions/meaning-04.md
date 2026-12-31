# Claim-linked applicability for HTE reuse

*Candidate research, not an authority grant. Relevant patterns are P03, P04, P05, P08, P09, P10, P19, P37 and P38.*

## Decision

Keep an aggregate HTE estimate available for its declared and evaluated scope. Add a separate applicability projection attached to the proposed use. Missing or disputed grounding in one subgroup, place or period limits that use while preserving grounded siblings. A single warning on the whole result is simpler, but hides the difference between an unchanged aggregate finding and local reuse that lacks support.

Trial participation and effect evidence do not decide personal treatment, benefit or program eligibility. PolicyOS can project a rule and disposition supplied by the responsible institution. The institution makes the individual ruling.

## Observed path

`BuildDecisionPacketNode.execute` and `_build_completed_hte_source_section` in `policy-engine/src/polisyos/scientist/nodes/builtins/decide/decision_packet/builder.py` bind the summary. `policy-engine/src/polisyos/scientist/nodes/builtins/decide/decision_packet/basis_sections.py::_completed_hte_basis_dependencies` records owner association and completion event, labels it `candidate_method_evidence`, and sets publication authorization to `not_established`.

`policy-engine/src/polisyos/runtime/http/routes/runs.py::get_run_candidate_hte_packet` resolves the exact packet profile and owner before `project_candidate_hte_packet` returns a `candidate_only` projection. `policy-engine/apps/runtime-dashboard/src/features/runs/routes/tabs/CausalTab.tsx` mounts `RunPacketHteSummary` for a completed run and exact packet. The component labels candidate evidence and shows `live_source_currentness=not_established`. The artifact card reads through `policy-engine/apps/runtime-dashboard/src/shared/lib/domain/decisionPacketHte.ts::parseDecisionPacketHTEProjection` and `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/HTEOutcomeView.tsx`. `policy-engine/src/polisyos/core/contracts/decision_packet_hte.py::DecisionPacketLegacyHTEPreview` has an `n_subgroups` count and target, conditional and population coverage marked not established.

`policy-engine/src/polisyos/core/contracts/runtime.py::DirectMethodExecutionHTESummary` computes a mean over `selected_evaluation_rows` and compares requested scope with those rows. The row set and legacy subgroup count cannot establish a proposed population, subgroup, site or period. Treating them as local applicability would be a P38 proxy. The generic warning is a P03/P09 surface and lifecycle gap. `runs.py` has parallel edits, so this is source inspection only. `estimands-00.md` already covers assignment, uptake and outcome estimands. This note focuses on local reuse and affected readers.

## Evidence and operational examples

Pearl and Bareinboim formalize transport through causal differences and assumptions about what remains invariant. Their Los Angeles to New York example combines age-specific effects with the target population’s covariate distribution. A shared population label cannot establish transport when causal context differs. ([Pearl and Bareinboim, “Transportability of Causal and Statistical Relations”](https://ftp.cs.ucla.edu/pub/stat_ser/r372-aaai-corrected-reprint.pdf))

Stuart and colleagues analyze a schoolwide prevention program. A trial of 37 volunteer Maryland elementary schools is compared with 717 non-trial schools that had not adopted the program. Trial and state schools differed on observed features. Weighting trial controls with statewide data helped reproduce statewide outcomes, with extrapolation and modeling assumptions still relevant. ([Stuart et al., “The use of propensity scores to assess the generalizability of results from randomized trials”](https://academic.oup.com/jrsssa/article-pdf/174/2/369/49526358/jrsssa_174_2_369.pdf))

Dahabreh and colleagues identify effects for all trial-eligible people using baseline covariates from that full cohort, although treatment and outcome data come only from randomized participants. The target is that eligible cohort, not everyone later served by a program. ([Dahabreh et al., “Generalizing causal inferences from individuals in randomized trials to all trial-eligible individuals”](https://onlinelibrary.wiley.com/doi/abs/10.1111/biom.13009)) CONSORT asks authors to distinguish prespecified from post hoc subgroup analyses and compare subgroup effects with interaction estimates and intervals. Significance within one group does not establish that its effect differs from another group. ([CONSORT Item 28](https://www.consort-spirit.org/item28-ancillaryanalyses))

NHLBI explains that clinical-trial eligibility criteria select and protect research participants and define the trial population. SPRINT’s 2015 estimate is for a defined group without diabetes; NIH records additional exclusions and 102 U.S. sites enrolling from 2010 to 2013. Those facts bound the evidence and do not decide personal care eligibility. ([NHLBI, “Who Can Participate”](https://www.nhlbi.nih.gov/research/clinical-trials/participating); [SPRINT Research Group, 2015](https://www.nejm.org/doi/full/10.1056/NEJMoa1511939); [NHLBI SPRINT study record](https://www.nhlbi.nih.gov/science/systolic-blood-pressure-intervention-trial-sprint-study))

## Recommendation and falsifier

Inputs are the exact claim and audience, intervention and comparator, outcome and unit, source population, subgroup definition, geography, policy and observation periods, and resolved evidence for each target. Reuse the composed status lattice. The adopter’s declared use is `consumer_asserted` and cannot establish coverage. Missing target data remain `not_established`. Conflicting records stay `contested` until a verifier resolves them. Show rule time, observation time, reader time and packet freshness separately.

Attach an inline “Use boundary” section to the result. Show the estimate first, then study population and dates, selected rows, and the status of each proposed use. Offer “Compare intended use” and “Open supporting evidence.” Use text labels and links rather than color alone. Keyboard users should reach and expand details. No animation is needed. Affected-reader copy should distinguish study inclusion from eligibility under a program and name the institution responsible for that decision.

Mixed case: the aggregate result remains intact for the analyzed schools. A district proposes current use, but local data are unavailable and a disability subgroup’s applicability is contested. Mark only that district-period use unresolved, preserve a supported neighboring subgroup, and offer a local evidence request. Missing subgroup evidence does not become an adverse effect or service exclusion.

A semantic integration check should compare this case with an exact-scope case. Change only the subgroup evidence from supported to missing or conflicting. Its linked use status should change while the aggregate estimate and unrelated supported siblings remain stable. Changing study enrollment criteria must not change institutional eligibility. Falsifiers are a broad warning suppressing the aggregate, an unknown subgroup blocking unrelated uses, or study inclusion flowing into a person-level decision. If no adopter action changes after comparison, keep the current HTE surface and record local applicability as out of scope.

For this extension, claim-bound target evidence is `artifact_missing`, the audience-specific use boundary is `surface_missing`, and `semantic_test_missing` remains until the mixed case is exercised. This is a reuse-scope gap, not a reason to erase the source estimate.
