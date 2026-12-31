# Conditional BIC witnesses with exact context reduction

**Decision.** Extend finite BIC verification with lossless context grouping and a strongest-gain witness, keeping exhaustive replay as the oracle. Omitted-context bounds require exact residual mass and payoff limits. An interval crossing zero is `inconclusive`.

## Confirmed PolicyOS path

`policy-engine/src/polisyos/scientist/validation/verification/ic/service.py::_normalize_finite_mechanism` enumerates report profiles and parses utility and prior quantities as `Fraction`. `_conditional_support` uses product marginals or conditions `joint_exact_table` on the tested player’s true type. `_find_finite_negative_witness` accumulates exact posterior-weighted utility gains. For the first profitable type/report pair it retains every context’s probability, truthful utility, deviating utility, and weighted gain. It does not rank multiple profitable reports. Pass records exhaustive zero regret.

`verify_incentive_compatibility` persists reports and certificates with request inputs. `IncentiveCompatibilityPass::_issues_for_report` maps a negative result to a strict blocker or a warning. Phase 3 reads report verdicts when deciding whether a mechanism-family case is unsupported. `test_verify_incentive_compatibility_returns_bic_expectation_witness` checks a persisted witness with gain `1` and two context terms. The correlated-prior route is wired. Maximum-gain reporting is absent, with no false positive established.

Zero-mass types need a semantic choice. The prior contract allows zero entries. For `independent_exact`, the service still uses other players’ marginals for a zero-mass own type. For `joint_exact_table`, it raises and persists `semantic_validation_failure`. A zero-mass type has no posterior identified by the joint prior. The branches therefore extend off-support types differently. Undeclared type labels fail structure validation. `MechanismPriorSpec.validate_prior` requires listed joint probabilities to sum to one, but permits sparse support and does not require every profile to be listed. Omitted cells therefore have exact zero mass in this representation, and the two-cell synthetic prior is valid. An unnormalized truncation fails validation. A source that drops positive mass then renormalizes may still pass the shape and sum checks, so schema validity alone never proves source coverage or authorizes an omitted-mass bound.

## Exact condition and reduction

For player `i`, true type `s`, other-type context `c`, and allowed report `r`, let `d(s,r,c) = u_i(s,r,c) - u_i(s,s,c)`. When `m_i(s) = sum_c pi(s,c) > 0`, the interim gain is `D(s,r) = sum_c pi(s,c)d(s,r,c)/m_i(s)`. The strongest conditional gain is `Gamma(s) = max_r D(s,r)`. BIC on the prior support requires `Gamma(s) <= 0` for each positive-mass type.

Give each context the exact vector `sigma_s(c) = (d(s,r,c))` across all deviations. Group only identical vectors, sum their conditional masses, and retain member context IDs and weights. This preserves every report gain and its argmax. Grouping by one report, outcome label, or unconditional mean is insufficient. For a strongest witness, evaluate every report, select the maximum, and preserve that report’s original context terms.

If observed weighted gain is `S`, omitted conditional mass is exactly `delta`, and omitted gains satisfy `L <= d <= U`, then the true gain lies in `[S + delta*L, S + delta*U]`. An upper endpoint at or below zero supports the row. A lower endpoint above zero proves a deviation. A straddling interval is `inconclusive`. Unknown mass or unbounded gain cannot certify. For `S=1/8`, `delta=1/4`, and omitted gains in `[-2,3]`, the interval is `[-3/8,7/8]`.

## Correlated counterexample and control

Let agent 1’s value be `v(s)=4s`, with type and report in `{0,1}`. Let `c` be agent 2’s type and report. Agent 2 has zero utility under all outcomes. The table gives agent 1’s allocation probability `x` and payment `p`:

| Context `c` | Report `0` `(x,p)` | Report `1` `(x,p)` |
|---|---:|---:|
| 0 | `(0,0)` | `(1,1)` |
| 1 | `(1,0)` | `(3/4,0)` |

For `pi(0,0)=pi(1,1)=1/2`, type `0` sees only context `0` and gains `-1` by reporting `1`. Type `1` sees only context `1` and gains `+1` by reporting `0`. Thus `Gamma(0)=-1` and `Gamma(1)=1`, so BIC fails. Averaging over the unconditional context marginal instead gives `-1/2` and `-1`, a false pass. The negative control keeps both marginals at `1/2` but uses four joint cells of mass `1/4`. Its gains are `-1/2` and `-1`, so the same mechanism is BIC under independence.

## Research, scope, and falsifier

Conitzer and Sandholm’s finite mechanism-design formulation takes a joint prior when types are dependent ([paper](https://www.cs.cmu.edu/~sandholm/www/complexity_of_mechanism_design.uai02.pdf)). McLean and Postlewaite show why conditional-belief differences matter and why correlation alone does not guarantee full-surplus extraction ([paper](https://www.econtheory.org/ojs/index.php/te/article/viewFile/20150923/13874/419)). Cai, Daskalakis, and Weinberg give reduced-form computation under specific independence assumptions, a useful rival for some workloads but not a generic reduction for correlated priors ([author’s paper page](https://www.cs.yale.edu/homes/cai/publication/cai-algorithmic-2012/)).

The OSS `tamnd/algorithm` `design` function builds exact `Fraction` BIC rows from prior-weighted truth-minus-report utility. Its matching test computes interim utility times type mass and checks correlated and independent-prior cases ([function](https://github.com/tamnd/algorithm/blob/main/nodes/algorithmic-game-theory/mechanism-design/automated-mechanism-design/impl/python/automated_mechanism_design.py#L486-L586), [test helper](https://github.com/tamnd/algorithm/blob/main/nodes/algorithmic-game-theory/mechanism-design/automated-mechanism-design/impl/python/test_automated_mechanism_design.py#L643-L653), [prior control](https://github.com/tamnd/algorithm/blob/main/nodes/algorithmic-game-theory/mechanism-design/automated-mechanism-design/impl/python/test_automated_mechanism_design.py#L792-L807)). Source was inspected but not run.

The FCC’s Auction 113 notice applies 47 CFR 1.2105(c) to its defined applicant set from the short-form deadline through the down-payment deadline. This is a scoped anti-collusion rule for that auction, not a general BIC test ([FCC notice, paragraphs 136–139](https://docs.fcc.gov/public/attachments/DA-25-1075A1.pdf#page=48)).

Recommendation: add grouping only when setup cost can be amortized or signatures can be derived cheaply from resolved payoff identities. First-query construction may cost as much as exhaustive scoring, so measure setup and payoff revalidation too. Invalidate cached signatures when utilities, reports, or the mechanism change. Keep exhaustive replay as oracle. Define zero-mass semantics. The product-marginal and split-context controls must match. Falsify grouping on any mismatch or no material savings. P04 sets the interval status. P10 requires the correlated and independent controls. P29/P37 require recomputation from bound semantics, complete prior mass, and payoff ranges. No code, tests, or experiments ran. Scope is finite BIC. Menus and payment existence are outside scope.
