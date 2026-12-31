# Sharp event bounds with partial overlap and conditional denominators

**Decision.** Extend the existing finite-support transport LP when a policy claim depends on overlap restrictions or a conditional denominator. Use closed-form Fréchet or Boole bounds when marginals alone answer the question. Keep each endpoint attached to the feasible joint atom tables that attain it. The interval is candidate evidence about the declared model.

## Confirmed path and the gap

`src/polisyos/foundry/methods/catalog/causal/distributional_bounds.py::_event_probability_bounds_lp` builds a nonnegative transport table over empirical treated and control supports, fixes row and column marginals, then minimizes and maximizes an event indicator with SciPy HiGHS. `makarov_distributional_bounds` marks a single threshold sharp and multiple thresholds pointwise outer approximate. Its unit test expects `[0.5, 1.0]` for two equally weighted binary marginals.

The request path licenses `makarov_pointwise`, persists its `DistributionalBoundsBundle`, and reads the `DistributionalEffectBundle` in the decision packet. The packet exposes coupling status, bound count and proof refs. `_coupling_negative_certificate` keeps coupling scenario-only when only marginal laws are identified. Makarov's bundle has no endpoint atom witnesses or dual certificate. `compute_mobility_matrix_bounds` is a narrower reuse point for a partially observed joint table with row and column marginals.

The reviewed paths do not accept arbitrary overlap intervals on one common atom table, define conditional-denominator semantics, or expose conditional endpoints with witnesses. That extension is `absent/unallocated`; the existing Makarov and mobility kernels solve narrower problems. `review-interop.md` already covers unidentified individual transitions, `estimands-02.md` distinguishes population from selected-subgroup targets, and `interactions/charts-00.md` separates pointwise and joint path risk.

## Evidence and recommendation

Hailperin's Theorem 3.2 gives best-possible bounds for Boolean event expressions under interval restrictions on other events. The atom masses lie on a simplex and each event probability is linear, so LP extrema are sharp over the stated finite model. The number of atoms grows exponentially with event count. [Hailperin, “Probability Logic,” §§3.1–3.2](https://fitelson.org/topics/hailperin.pdf#page=1)

Makarov's 1982 result concerns a sum of two variables with fixed marginals, the special shape of the local Makarov path. The SIAM publisher record confirms that scope. Its full text was unavailable in the opened view. [Makarov, “Estimates for the Distribution Function of a Sum of Two Random Variables When the Marginal Distributions are Fixed”](https://epubs.siam.org/doi/10.1137/1126086)

Charnes and Cooper's full paper reduces linear-fractional optimization to LP and treats positive, vanishing and sign-changing denominators. This supports a conditional objective with an explicit zero-denominator branch. It gives no basis for substituting an arbitrary epsilon for missing eligible mass. [Charnes and Cooper, “An Explicit General Solution in Linear Fractional Programming,” §§II–III](https://iiif.library.cmu.edu/file/Cooper_box00011_fld00048_bdl0001_doc0001/Cooper_box00011_fld00048_bdl0001_doc0001.pdf#page=1)

Represent each admissible joint event pattern by mass `x_s ≥ 0` with `sum(x_s)=1`. Marginals and overlap facts become equality or interval constraints. Require them to share cohort, period, unit and outcome definition. Optimize the target event indicator over the feasible atom set. Closed-form Fréchet or Boole bounds are the cheap fallback when only marginals are supplied. A chosen copula or independence point is the rival approach. It adds an unverified coupling assumption and cannot exploit verified overlap restrictions.

For conditional `P(N | D)`, first check positive eligible mass. If every feasible atom table has `P(D) ≥ δ > 0`, use a linear-fractional transform or equivalent parametric LP. If `max P(D)=0`, report undefined. If positive mass is possible but the minimum is zero, use a solver that handles vanishing denominators or keep the conditional unidentified. Report numerator and denominator bounds separately.

Keep primal endpoint atom tables and dual bounds, then independently recompute feasibility and primal/dual gaps against the content-bound request. SciPy documents HiGHS status `1` as a limit, `2` as appearing infeasible, `3` as appearing unbounded and `4` as a solver problem. Its v1.18.1 test exercises these statuses separately. A finite-model sharp result is neither a sampling confidence interval nor proof of real-population transportability. [SciPy HiGHS documentation](https://docs.scipy.org/doc/scipy-1.18.0/reference/optimize.linprog-highs.html), [SciPy v1.18.1 status tests](https://github.com/scipy/scipy/blob/v1.18.1/scipy/optimize/tests/test_linprog.py#L2637-L2706)

## Hand-checkable policy oracle

On one fixed 100-household cohort and time window, let `A` be loss of evening access under the candidate route and `B` loss under the comparator. The finite oracle supplies `P(A)=0.40`, `P(B)=0.30`, and a verified partial-overlap interval `t=P(A∩B)∈[0.15,0.20]`. The four atom masses are `t`, `0.40−t`, `0.30−t`, and `0.30+t`. Two allowed tables keep both marginals fixed but yield 25 or 20 households in `A∩¬B`, so the complement is not identified.

`P(A | ¬B)=(0.40−t)/0.70` is sharply bounded by `[2/7, 5/14]`, about 28.6% to 35.7%. A rule requiring at most 30% remains unresolved. Removing only the overlap restriction permits `t∈[0,0.30]` and widens the range to `[1/7,4/7]`. Negative control: `P(A)=0.40` stays fixed. Point control: if `t=0.18`, return `11/35`, about 31.4%. Independence would set `t=0.12`, which contradicts the supplied overlap interval. A contradictory `t≥0.45` must be classified as incompatible with the marginals, which imply `t≤0.30`.

## Pattern pass and acceptance

P02/P03 cover orchestration and surface. P04/P05 keep solver and authority statuses composed. P10/P29/P32/P37 require semantic tests, recomputed endpoint evidence, content-bound overlap sources and constructed gate predicates. P14 prevents repeated marginal sources from becoming joint evidence by count. P35 requires the complete denominator. P38's diverging case is the same marginals with different feasible `t` values.

Acceptance is the oracle through a persisted bounds artifact and decision-packet readback, showing endpoint witnesses, denominator, evidence refs and solver state. Removing overlap evidence widens only dependent claims. The marginal control stays fixed. Incompatible input and time limit produce different outcomes. No test or experiment was run for this note. The recommendation is falsified if the existing route already resolves verified overlap intervals and denominator mass, recomputes endpoint certificates, and returns the conditional interval through its consumer.
