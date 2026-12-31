# Top coding can reverse the sign of finite-mean welfare

## Decision

Should a packet report the sign of an uncapped mean welfare contribution from top-coded records? Report it only when current, source-bound tail evidence or a valid bound identifies the sign. Keep an explicitly authorized capped estimand separate. A Pareto fit may inform a candidate estimate, not establish a sign by itself.

## Confirmed local path

`policy-engine/src/polisyos/scientist/nodes/builtins/simulate/welfare_node.py::_persist_welfare_run` persists a `WelfareBundle` with a point estimate, intervals, status, warnings, and sample reference. `policy-engine/src/polisyos/ir/analytics/welfare.py::WelfareSampleBundle` stores finite simulation draws. `policy-engine/src/polisyos/scientist/nodes/builtins/decide/decision_packet/outcome_sections.py::_build_welfare_section` projects the estimate, intervals, status, warnings, and sample reference. These inspected symbols have no typed coding threshold, signed exceedance rule, tail evidence, or bound for determining whether the point estimate represents an uncapped mean. This is scoped inspection. The empirical uncapped-sign capability is `absent/unallocated` in this path.

## Exact counterexample

Let `Pareto(m, 2)` have survival `P(Q > x) = (m/x)^2` for `x >= m`, with mean `2m`. Define two laws for the same signed welfare measure and population:

- A: 90% zero, 5% `Pareto(100, 2)`, 5% `-Pareto(10, 2)`. Its mean is `0.05(200) - 0.05(20) = +9`.
- B: 90% zero, 5% `Pareto(10, 2)`, 5% `-Pareto(100, 2)`. Its mean is `0.05(20) - 0.05(200) = -9`.

At threshold `T = 10`, observe `clip(X, -10, 10)`, plus flags for `X > 10` and `X < -10`. Both laws yield 90% zero, 5% +10, and 5% -10, with 5% in each exceedance class. The coarsened population laws are identical, but the uncapped means have opposite signs. The capped mean is zero. Shape 2 gives both laws finite means and infinite variances. A single Pareto tail with shape at or below 1 has infinite mean magnitude. With both positive and negative tails in that regime, the signed expectation is undefined because its positive and negative parts are both infinite.

Complete uncapped observations induce different laws. A finite sample can still be inconclusive: an all-zero sample of size `n` has probability `0.9^n` under both. That is sampling uncertainty, not population-level coarsening equivalence.

## Recommendation

Two approaches compete. Fitting a parametric tail is inexpensive and may produce a conditional candidate, but the sign can reverse when the family or cutoff is wrong. Requiring uncapped tail contributions or a source-validated support bound costs acquisition time and keeps the claim tied to observed evidence. Use the second for an authority-bearing sign. Bind the welfare measure and authorized weights, policy and baseline, population, period, coding rule, threshold, both exceedance counts, and tail provenance.

A verified tail census can return weighted sums for values above +10 and below -10. For sampled tails, uncertainty requires a justified sampling design and suitable tail-family, support, or moment restrictions. A parametric tail family is one option, not a universal requirement. Peng derives mean intervals under regular-variation assumptions with tail indices above one, and explains the non-normal sample-mean limit for indices between one and two. A top-code flag alone establishes none of these assumptions. [Peng, 2004](https://projecteuclid.org/journals/annals-of-statistics/volume-32/issue-3/empirical-likelihood-based-confidence-interval-for-the-mean-with-a/10.1214/009053604000000328.pdf).

Show the capped result and uncapped interval as separate targets. With a hypothetical source-validated bound of [-100, 100], the same observed coded law gives an uncapped mean range of [-4.5, +4.5] under a different completion class. This bound excludes the displayed Pareto laws, whose support is unbounded, and the sign remains unresolved. Statistical sign does not select the objective or social weights. Incidence claims also need their own identified measure.

## Discriminator and pattern pass

Proposed, not run: use `T = 10`, `n = 1,000` per synthetic replication, and 1,000 paired replications. Share mixture-category draws across A and B, then draw Pareto severities independently. Coded records must match row for row. The analytic uncapped reference means are +9 and -9. A finite replication may not recover the sign, so the test must not demand that every sample do so.

The negative control is the coded distribution and capped mean. They must stay fixed as hidden tail severities change. If one tail extract is missing or bound to an older baseline or period, mark the uncapped sign partial or stale and withhold it. Keep the capped estimate if its own authority is current. Falsify this recommendation if the existing consumer already verifies current tail evidence or bounds and withholds sign when either tail is absent or stale.

Pattern pass: P04/P05 require composed status and scoped authority. P07/P08 bind rule and observation time. P10/P14 cover semantic adequacy and effective source independence. P37/P38 distinguish a real tail-mean predicate from an exceedance-rate proxy. Target pattern: a source-bound tail artifact consumed by the existing welfare packet path. Acceptance signal: removing or staling either tail source withholds the uncapped sign while leaving the capped estimand unchanged.

The 2023 ACS PUMS technical file lists top-coded income variables and replaces above-threshold values with state means. Its threshold and mean are documented outside the public microdata, so this fixed-clipping example does not describe every top-code operation. [Census Bureau, 2023 PUMS top-coded values](https://www2.census.gov/programs-surveys/acs/tech_docs/pums/top_coded_values/2023PUMS_top_coded_values.pdf#page=2). The PUMS are disclosure-protected records with selected geographies. [Census Bureau, ACS PUMS](https://www.census.gov/programs-surveys/acs/microdata.html). Armour, Burkhauser, and Larrimore use less-censored internal CPS data and Pareto estimates to improve top-coded earnings means. Their U.S. earnings findings depend on source access, cutoff, and population restrictions. [Armour et al., NBER Working Paper 19846](https://www.nber.org/system/files/working_papers/w19846/revisions/w19846.rev0.pdf).

This differs from `followup.md`'s fully observed finite burden distribution and TOPSIS rank reversal. Those concern distributional thresholds and candidate-set sensitivity. The `horizons/incidence-*` notes concern rights, resources, and proof burdens. `incidence-05.md` studies a WTO burden transition, not a statistical tail mean.
