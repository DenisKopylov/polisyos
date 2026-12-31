# Positive arm probabilities do not prove pair support

*Candidate research. No product test or trial reanalysis was run.*

## Decision

Should the interference consumer treat positive unit-level arm probabilities as enough for a design-based standard error or a joint exposure claim? Only the requested mean may use first-order probabilities. Variance and joint exposure conclusions need the assignment law’s relevant second-order probabilities.

## A real restricted cluster design

Dickinson et al. describe two pragmatic cluster randomized trials. In the first, 16 Colorado counties were allocated between population-based and practice-based reminder-recall approaches for childhood immunization. Their protocol used rural/urban strata and retained about the best 10% of allocations on pre-randomization covariate balance before randomly selecting one allocation. The design preserves random assignment while removing allocations from the support. [Dickinson et al., full article](https://www.jabfm.org/content/jabfp/28/5/663.full.pdf#page=1)

I read the direct `cvcrand` implementation and its worked vignette using Dickinson’s county data. `cvrall()` selects from the acceptable allocation set, can persist that set with the selected row marked, and its `check_validity` path counts how often each cluster pair lands in the same arm. A reported zero is a real pair-support hole in that enumerated set. The vignette uses 16 counties, 8 treatment clusters, an `l2` balance score, and a 0.1 cutoff. [cvcrand `cvrall()` source](https://github.com/hengshiyu/cvcrand/blob/master/R/cvrall.R#L480-L563), [pair audit](https://github.com/hengshiyu/cvcrand/blob/master/R/cvrall.R#L617-L672), [matching vignette](https://github.com/hengshiyu/cvcrand/blob/master/vignettes/cvcrand.Rmd#L37-L53)

`cptest()` reads the saved constrained assignment matrix and compares its adjusted cluster-residual contrast with the contrasts induced by that same matrix. This is a design-valid route to a permutation p-value for a sharp null when the saved support and random draw law are complete. Li et al. likewise study randomization inference under constrained allocation and warn that using the wrong permutation distribution changes inference. `cptest()` returns a p-value, not a confidence interval. [cvcrand `cptest()` source](https://github.com/hengshiyu/cvcrand/blob/master/R/cptest.R#L127-L209), [Li et al., original study](https://pmc.ncbi.nlm.nih.gov/articles/PMC4826850/)

## Same mean, different variance support

For four clusters, assign exactly two to treatment. Law A chooses uniformly from `{12, 34, 14, 23}`. Law B chooses uniformly from all six two-cluster subsets. Under both laws each cluster has `P(Zᵢ=1)=P(Zᵢ=0)=0.5`. Yet the treated-pair probability for clusters 1 and 3 is 0 under A and `1/6` under B.

Let treated potential outcomes be `(1,0,1,0)` and control outcomes all zero. Under the shared realized allocation `{12}`, the Horvitz–Thompson ATE is `0.50` in either law. Its design expectation is also `0.50` in either law. Across assignments, Law A always yields `0.50`, so its randomization variance is zero. Law B yields `0.50, 1, 0.50, 0.50, 0, 0.50`, with variance `1/12`. Under A, treated outcomes for clusters 1 and 3 are never observed together. The ordinary Horvitz–Thompson variance estimator therefore lacks an observable term for their cross-product and cannot be generally unbiased. Aronow and Samii derive this non-measurable-design problem and a conservative correction. [Aronow and Samii, zero-pair inclusion result](https://www150.statcan.gc.ca/n1/pub/12-001-x/2013001/article/11831-eng.htm)

This separates three claims. **Estimability** asks whether the named contrast follows from the chosen functional model. **Assignment support** asks whether the versioned allocation law gives positive probability to every unit, arm, pair, or exposure event needed by that estimator. **Receipt/exposure** asks what treatment or contact was actually delivered and observed. A randomized offer does not prove uptake, and an uptake record does not reconstruct the assignment law.

## Local consumer and recommendation

The real local consumer is `foundry/methods/catalog/causal/interference/identification.py::_design_positivity_declared`, which feeds `InterferenceCertificate.estimability_checks["exposure_positivity"]`. The helper accepts a truthy declaration or a nonempty list/map whose listed probabilities are all positive. It does not derive pair probabilities from a complete accepted-allocation set. The existing topology test asserts `exposure_positivity == "pass"` for its fixture, which tests that declared gate. This is not a reproduced product failure. Second-order assignment support is `absent/unallocated` on the inspected path.

Two choices are to keep the current marginal gate and use a generic standard error, or to reuse this certificate consumer with a resolved, versioned assignment-law artifact. Recommend the latter. Bind the cluster roster and unit, strata and baseline rule version, the complete accepted allocation set or replayable generator, selection probabilities, selected allocation, and derived first- and second-order probabilities. Keep observed receipt, exposure-map version, and exposure time in separate evidence. If the set is partial or stale, report assignment support as not established. An unknown receipt may limit a received-treatment estimand while leaving a correctly randomized assignment effect available.

For a fully resolved support, use restricted-set permutation inference for a sharp null. If the requested interval needs a pair with zero joint inclusion, withhold the ordinary design-based standard error and interval unless a stated conservative bound or model supplies them. The institution authorizes and executes the allocation. PolicyOS can verify the recorded law and limit the inferential claim.

**Numerical control.** Replay Laws A and B with the same potential outcomes and common `{12}` assignment. The point estimate must stay `0.50`; the pair-support and variance result must change. A stale allocation file must not turn a missing pair into zero support. This is a proposed source-level semantic test and was not run. The recommendation is falsified if the production consumer already recomputes the full accepted set, derives required pair probabilities, and withholds variance in Law A while retaining it in Law B.

**Pattern pass.** P04 separates status from support, P10 requires the support predicate to be semantically tested, P17 blocks unsupported joint composition, P37 rejects a declared positivity premise as recomputation, and P38 names the divergent proxy: identical marginals with different `π₁₃`. The prior [joint-arm support](couplingtest-07.md) and [spillover estimand](../interactions/refute-05.md) notes cover missing intervention cells and exposure interpretation. This note isolates second-order assignment support and variance identifiability.
