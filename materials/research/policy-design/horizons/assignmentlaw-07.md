# Solver feasibility does not establish randomization mass

*Candidate note. Local path, prior notes, register, OSS sources and study inspected. No tests or experiments run.*

## Decision

When a proposed policy design has executable allocation constraints too large to list, should a solver witness count as evidence that the allocation can arise in the experiment? Keep solver feasibility separate from support under a declared sampling law, then report exact mass or bounded uncertainty when the law permits it.

## Local path and scope

`ExperimentPlan` in `policy-engine/src/polisyos/ir/analytics/experiment_plan.py` carries a causal query, proposed interventions, cost, adjustment set, rationale and stage count. `propose_identification_experiment` in `policy-engine/src/polisyos/foundry/methods/catalog/causal/optimal_design.py` checks identification, then may propose the required direct intervention with a hypothetical dataset reference and explicitly unverified data availability and global cost optimality. `test_only_proven_experimental_plan_reaches_designer` confirms an offered alternative cannot replace the required treatment. The DTO has no assignment units, law/version, assignment mass or solver termination. `d_optimal_design` returns covariate weights, not allocation masses.

This differs from `featuresupport-07.md` on outcome tails, `couplingtest-02.md` on arm choice and `feasible-02.md` on scenario weights. Here the object is assignment-vector law. At the inspected seam, an allocation-law support producer is `producer_missing`; source-bound mass verification is `verification_missing`.

## What the research and implementations show

Branson, Dasgupta and Rubin analyze a New York City Department of Education plan with five incentive programs, 32 factorial combinations and about 50 pre-treatment covariates. Their rerandomization method improves balance across combinations. This is an application to a planned study, not evidence that all combinations were implemented. It illustrates why the accepted randomization rule matters alongside policy feasibility. [Branson et al., NYC DOE factorial design and rerandomization](https://doi.org/10.1214/16-AOAS959).

OR-Tools v9.14 `search_for_all_solutions_sample_sat` enables `enumerate_all_solutions` and counts callback witnesses. The CP-SAT guide’s example finds 18 satisfying assignments. This establishes feasibility and, only after complete enumeration, a count. It defines no draw law; stopping after a solution or time limit leaves completeness unresolved. [OR-Tools sample](https://github.com/google/or-tools/blob/v9.14/ortools/sat/samples/search_for_all_solutions_sample_sat.py#L384-L437) · [CP-SAT guide](https://developers.google.com/optimization/cp/cp_solver).

In `randomizr::complete_ra`, `m_each` fixes arm counts and `sample` permutes the labels. Matching tests check those counts. Its guarantee guide separates exact per-draw constraints from probability promises subject to Monte Carlo error. Marginal unit probabilities alone do not establish a joint assignment-vector distribution. The package also exposes permutation enumeration and per-assignment probabilities. [Implementation](https://github.com/DeclareDesign/randomizr/blob/main/R/complete_ra.R#L1272-L1294) · [tests](https://github.com/DeclareDesign/randomizr/blob/main/tests/testthat/test-complete_ra.R#L640-L768) · [guarantee guide](https://cran.r-project.org/web/packages/randomizr/vignettes/randomizr_guarantees.html).

## Numerical discriminator

Suppose 12 clinics are assigned to three program variants A, B and C, exactly four clinics per variant. Under the explicit law `complete_ra(N=12, m_each=c(4,4,4))`, the sampler uniformly permutes four copies of each label. There are `12!/(4!^3) = 34,650` distinct assignment vectors, so one named allocation has exact mass `1/34,650`. A solver witness for that allocation is in support, but 100 independent draws miss it with probability `(34,649/34,650)^100 ≈ 99.71%`. A short simulation with zero hits is therefore weak evidence about this state, not proof of zero support.

Negative control: ask for five A, four B and three C assignments under the same fixed-count law. The complete constraints make this unsatisfiable; an exhaustive solver refusal is the correct impossibility result. If enumeration times out or returns only a partial set, the result is unresolved. A separate law can have narrower support than the policy constraints: with an explicitly declared two-column permutation matrix, a policy-feasible allocation absent from both listed assignment vectors has law mass exactly zero. A solver cannot promote it into the randomizer’s support.

## Recommendation, boundary and pattern pass

Two approaches compete. Enumerating every policy-feasible allocation and treating them as equiprobable is simple and exact for small sets, but fails when the declared randomizer is nonuniform or supports only a subset. A solver plus a separate law interpreter costs more but preserves positive mass, law-specific zero and incomplete search. Prefer the second approach, using exact enumeration as an oracle when the support is small.

Reuse the experiment-plan path. Bind assignment units, versioned constraints, randomizer and parameters, blocking or balance rule, and solver completion. Report feasible witness, proven infeasibility, positive mass, zero mass under the law, or unresolved search distinctly. For large support, use analytic counting or weighted enumeration where available. If Monte Carlo is necessary, retain sampler identity, seed, draw count and interval. With zero hits, show an upper bound. LLM-suggested constraints remain candidates until source and execution semantics are bound.

This is design-time evidence only. A solver proves facts about the supplied constraint model. It cannot verify the institution’s legal mandate, real capacity, causal effect or authority to randomize. The institution owns the allocation rule and any acceptance threshold. A future consumer must use the law-bound result before the plan can describe an allocation as supported.

Pattern pass: P01/P02 require a producer-to-plan bridge and a real consumer; P10/P17 require semantic adequacy for joint composition; P13 keeps the mechanism proportional; P25 keeps partial search from looking exhaustive; P29 requires replayable proof from the live constraints; P35 requires the full assignment denominator and who computed it; P37 classifies constraint and law premises by provenance; P38 requires a SAT witness with zero law mass or the rare positive state above. Scoped capability labels are `producer_missing` and `verification_missing` at the inspected seam. A distinguishing test should retain exact mass `1/34,650`, reject the five-A control, preserve zero for a feasible allocation excluded by a declared law, and keep timeout as unresolved. Removing one law column must update its mass; permuting law columns must leave every probability unchanged. A current consumer that recomputes these results from bound source bytes would falsify the gap. The tests and numerical examples here were not run.
