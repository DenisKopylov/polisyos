# Buy the next joint arm only when it can change a policy choice

**Decision.** When a public programme has more than two components and each joint run is costly, should PolicyOS buy a broad fractional design or the smallest direct comparison that can settle a choice? Prefer an explicit feasible-arm set and rank check. Use pairwise covering for screening. Add a foldover when several aliased effects matter. Add a targeted arm when one named contrast can cross an authorized decision threshold.

## Confirmed PolicyOS path

`JointSimulationRequest` in `policy-engine/src/polisyos/runtime/quality/joint_simulation_horizon.py` binds a world record, atoms, outcomes, horizon, engine plan, comparator, seed and replication count. `JointSimulationHorizonController.run` executes individual atoms, every pair and one all-atoms scope through `_atom_subsets`. It checks trajectory coverage and derives an aggregate higher-order residual by subtracting singleton and pair effects from the all-atoms result. `JointSimulationResult` remains `K_sim` candidate output.

`policy-engine/tests/unit/remediation/test_sim_03.py` checks a three-atom residual and a four-atom cancellation. In the latter, a triple term is nonzero in a world query but cancels against a four-way term in the all-atoms result. Numeric interaction is marked unsupported and only orders one and two as checked. This guards against treating pair coverage or one aggregate residual as complete joint behavior. The request has no field for a reduced arm design, feasible-set denominator, model-term matrix or alias report. Constrained arm selection is `absent/unallocated` at this seam. Existing execution, persistence and consumers are present.

## Evidence and limits

The Haryana immunization study was led by the state Department of Health and Family Welfare. Its authors cross-randomized incentives, ambassadors and SMS variants across 915 villages, with assignment nested at public-health-centre, sub-centre and village levels. They report 75 potential policies and chose a fully crossed design because they expected interactions. The reported highest-impact bundle raised immunizations by 44 percent, while a different bundle raised immunizations per dollar by 9.1 percent. This is a real public implementation where the choice of bundle matters. Its nested assignments and local setting do not establish that a smaller pairwise design would preserve the choice. [Haryana factorial immunization study, assignment and policy variants](https://web.stanford.edu/~arungc/TVA.pdf#page=27)

NIST describes resolution III designs as screening tools and resolution V designs as suitable for interaction estimates. A mirror foldover breaks main-effect aliases with two-factor terms. Alternative foldovers can target selected aliases. [NIST guidance on fractional-factorial use](https://itl.nist.gov/div898/handbook/pri/section3/pri3345.htm) · [NIST foldover and alias examples](https://itl.nist.gov/div898/handbook/pri/section3/pri3381.htm) NIST defines t-way covering by the presence of each declared t-factor setting and also notes that faults can require more than two factors. This is software fault-detection evidence, not a guarantee of policy-effect identification. [NIST ACTS FAQ](https://csrc.nist.gov/Projects/automated-combinatorial-testing-for-software/faqs)

I inspected `FrF2` 2.3-5’s 2-level foldover documentation and its `fold.design` implementation. The function mirrors all or selected factor columns and adds a fold label. Its `foldtest.R` script constructs full and partial folds, then prints generators and alias metadata. One negative-generator partial fold is annotated with a “wrong sign in design.info” comment. Reuse the generator-aware idea with independent matrix-rank and alias checks. [FrF2 2.3-5 manual](https://cran.r-project.org/web/packages/FrF2/FrF2.pdf#page=38) · [fold.design implementation](https://github.com/cran/FrF2/blob/master/R/fold.design.R#L654-L749) · [matching foldtest.R cases](https://github.com/cran/FrF2/blob/master/tests/foldtest.R#L365-L483)

## Exact oracle and recommendation

For three binary components coded −1/+1, the arms `---`, `-++`, `+-+`, `++-` cover every pair of levels once. Each has `ABC = −1`. The model matrix for intercept, three main effects, three two-factor terms and `ABC` has rank 4 on these four arms. Pairwise coverage leaves a four-dimensional model unresolved.

Two synthetic models give the same values, 82, 92, 96 and 98, on all four arms:

```text
Y₀ = 92 + 5A + 3B + 2C
Y₁ = 100 + 5A + 3B + 2C + 8ABC
```

At `+++`, they predict 102 and 118. Against the common no-action arm `---`, which gives 82 in both, gains are 20 and 36. A hypothetical authorized threshold of 30 units selects different bundles. For that single contrast, add `+++` against the existing control. To report separate interaction effects, add complementary foldover arms or another design full rank for the named terms. Repeating the same four arms reduces noise and leaves the rank-4 alias intact.

Inputs should name the actor, permitted levels, feasible arms, assignment unit, population, outcome, horizon, budget, comparator and decision threshold. A stale shared-capacity record leaves affected arms unresolved until an authorized source establishes feasibility. Show the full allowed-arm denominator and exclusions. Bind the matrix, rank, aliases, costs and predictions to the N5 run, then let the existing value-of-information or decision consumer select the next arm. `K_sim` remains a candidate forecast and establishes no observed programme effect or publication authority.

**Pattern pass.** P02 connects the design to the consumer. P10 and P17 require semantic adequacy and grounded joint coupling. P13 keeps added machinery proportional to decision value. P25 exposes budget-truncated search. P29 recomputes rank and aliases from replayed runs. P35 names the complete feasible-arm denominator. P37 labels each premise `recomputed`, `independently_reconciled`, `consumer_asserted`, `institutionally_supplied` or `not_established`, then degrades when one of the last three decides. Falsify the recommendation if a rank-sufficient reduced design changes the choice found by a cost-matched full design, or if the targeted arm fails to separate the competing forecasts. A disconnected outcome fixed at 7 is the negative control and must stay 7 when `+++` is added. No product tests or experiments were run.

The [AgriPoliS factorial prior](../simworld-02.md) already covers five-factor policy sensitivity. The [withheld-intervention case](resolution-03.md) tests model adequacy, and the [N5 interaction audit](../interactions/versions-05.md) covers current pairwise and aggregate behavior. This note adds constrained arm selection and alias-driven follow-up.
