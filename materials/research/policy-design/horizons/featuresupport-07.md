# An additive mean can leave a policy safety tail undecided

*Candidate research. Local source and primary literature were inspected. Examples are synthetic oracles. No tests or experiments were run.*

## Decision

For a new joint bundle, should an additive mean or matching median carry a threshold-specific safety claim? Keep the claim conditional until evidence identifies that bundle’s CDF, tail probability, or quantile. A policy outcome marginal and the distribution of unit-level treatment effects are different targets.

## Same mean and median, opposite choice

Suppose losses are nonnegative. Supported factorial cells have `μ00=20`, `μ10=μ01=15`. Assume additive means are valid for the population, versions, and horizon, so new bundle `11` has mean 10. Two uncensored `L11` laws have that mean and median zero:

- A: 90% at 0, 10% at 100. `P(L11≥50)=.10`, and its 95th percentile is 100.
- B: 60% at 0, 40% at 25. `P(L11≥50)=0`, and its 95th percentile is 25.

At an authorized tail ceiling of .05, A fails and B passes. Mean-only Markov bounds are `[0,.20]`, crossing the ceiling. A supported `00` marginal can also have median 0, so an equal median does not resolve the new bundle tail. This single-policy risk is defined from the `11` marginal alone. No cross-world pairing enters.

A different estimand is ITE harm `P(Y11−Y00≤−5)`. Suppose both logged marginals put 60% at 0 and 40% at 10. Both means are 4 and medians are 0. Identity pairing gives tail 0, while countermonotone pairing gives .40. Marginals alone yield sharp pointwise bounds `[0,.40]`, crossing a .10 rule. The missing evidence is within-unit pairing, separate from the bundle marginal above. Makarov bounds address the ITE tail, while the single-policy tail uses one marginal.

## Local path and methods

`scientist/nodes/builtins/simulate/run_distributional_analysis.py::RunDistributionalAnalysisNode.execute` consumes baseline and simulated `agents.income` vectors and persists a `DistributionalEffectBundle` and requested `DistributionalBoundsBundle`s. In `scientist/nodes/builtins/simulate/distributional_analysis_artifacts.py`, `_tail_summary` and `_quantile_summary` persist marginal exceedance / expected-shortfall deltas and quantile shifts. `ir/analytics/distributional.py::load_tail_risk_delta_summary` and `load_quantile_shift_summary` read them. `ir/analytics/distributional.py::load_distributional_bounds_bundle` reads typed bounds. The packet reader is `scientist/nodes/builtins/decide/decision_packet/outcome_sections.py::_build_distributional_section`. It projects proof/justification, readiness, and bound count. I did not find the new bundle’s axis-specific tail interval or threshold decision in this section.

`foundry/methods/catalog/causal/distributional_bounds.py::makarov_distributional_bounds` takes both outcome marginals and bounds ITE CDF, tail risk, or quantiles. One threshold is sharp. A grid warns that pointwise bounds are not uniform. Supported reference control: `tests/unit/foundry/methods/catalog/causal/test_distributional_bounds.py::test_makarov_pointwise_ite_tail_risk_bounds_are_sharp_for_single_threshold` supplies both marginals `(0,1)` and expects `[.5,1]` at harm threshold zero. `tests/unit/scientist/nodes/builtins/simulate/test_run_distributional_analysis.py::test_makarov_distributional_bounds_require_licensed_marginals_and_warn_pointwise` exercises producer-to-bundle readback and warning propagation, but supplies `marginal_law_status="identified"` inline. `scientist/nodes/builtins/simulate/distributional_analysis_bounds.py::_makarov_marginals_licensed` accepts that request/config string or boolean. Independent source-bound law verification was not established by this route’s control. Treat this as scoped `verification_missing` evidence, with systemwide status unresolved. A simulated new-cell law remains candidate evidence.

Exact-cell distribution bounds under source-backed constraints are the conservative first path. They can leave a choice unresolved, as `[0,.20]` does. A verified threshold-specific response model could be narrower if assignments, covariates, outcomes, calibration, and transport to the bundle support that threshold. Distributional OPE can estimate the target-policy CDF from logs under action support. Chaudhari et al.’s SUnO requires factorized logging and additive conditional-CDF structure. That condition is stronger than additive means. Absent joint-action support blocks ordinary reweighting. [*Distributional Off-Policy Evaluation for Slate Recommendations*](https://doi.org/10.1609/aaai.v38i8.28667).

Firpo’s QTE estimator identifies marginal quantiles under selection on observables and overlap. A QTE is a difference of marginal quantiles. An ITE quantile is a quantile of unit-level differences. [Firpo, 2007](https://doi.org/10.1111/j.1468-0262.2007.00738.x). Fan and Park give sharp bounds and inference for the binary-treatment effect distribution. [Fan and Park, 2010](https://doi.org/10.1017/S0266466609990168). The OSS `qte::unc_qte` function implements IPW, regression, or AIPW QTE/QTT under unconfoundedness. Its Lalonde example requests an AIPW QTT curve with `probs`. This is a matching example for marginal quantiles under unconfoundedness. It does not establish a novel factorial-cell law or an ITE quantile. [Function source](https://github.com/bcallaway11/qte/blob/master/R/unc_qte.R#L1520-L1709) · [QTT example](https://github.com/bcallaway11/qte#quick-start--unconfoundedness).

## Recommendation and controls

Reuse the typed distributional bundles and packet path. Add a source-bound new-cell marginal and expose threshold, unit, population, horizon, interval, and evidence status. Start with distribution bounds. Admit response-model or OPE results only with independently verified support and threshold assumptions. If an interval spans the institution’s ceiling, keep the recommendation conditional. PolicyOS reports candidate evidence and limits. The institution sets the safety threshold and owns the choice.

Proposed discriminator, not run: hold `00/10/01` means fixed and compare the two `11` laws above. The tail and 95th percentile must differ while mean and median stay fixed. Keep the existing Makarov `(0,1)` reference result `[.5,1]` unchanged after adding a single-policy query. A change falsifies separation of estimands. If `11` logs are stale, retain historical results with stale status and withhold current choice. Current source-bound logs may resolve it.

`couplingtest-07.md` studies authorized support and acquisition value for a missing cell. `inverse-07.md` compares static and conditional CVaR at review when laws are specified. `indistinguishable-05.md` concerns top-coded welfare means. `../interactions/charts-06.md` separates group marginals from individual loss.

Pattern pass: P01/P02 (producer and bridge), P04/P05 (status and authority), P07/P08 (rule/time), P10 (estimand adequacy), P14 (independence), P29/P32/P37 (source-bound verification and recomputed predicate), P38 (tail divergence despite matching mean/median). Scoped labels: `producer_missing` for an observed new-cell marginal, `verification_missing` for source-bound admission in the inspected Makarov request path, `surface_missing` for threshold-specific output in the inspected packet section. A current producer and consumer that reject stale/unsupported tails would falsify these scoped findings.
