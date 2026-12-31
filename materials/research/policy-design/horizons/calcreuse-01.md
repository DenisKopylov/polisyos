# Reuse an LP only after checking the whole weight vector

*Candidate research. This note does not grant decision authority.*

## Decision

For an unchanged continuous LP, should two weight edits reuse the prior solve? Reuse its basis only after checking the complete new cost vector against the basis reduced-cost signs. If it remains dual feasible, reprice the unchanged primal solution. Otherwise warm reoptimize with simplex from the basis, with a cold solve as fallback. Independent one-coordinate ranges do not certify a joint change.

Keep the existing two-criterion PolicyOS comparison as owner for its normalized share. A multi-dimensional certificate matters only for an actual LP consumer. Do not add scalar ranking to the finite design portfolio.

## Confirmed PolicyOS path

`ResourceLP._solve` prefers OR-Tools. Its `_solve_scipy` branch rebuilds `c`, constraints, and bounds, then calls a fresh `linprog(..., method="highs")`. It returns an `OptimizationResult` and solver summary without retaining a HiGHS instance, basis, or ranging artifact. `test_resource_lp_known_answer_or_graceful_error` checks one answer, not sensitivity.

`BudgetMILP` is discrete. `test_budget_milp_matches_independent_complete_enumeration` compares a small knapsack with every bounded assignment. That is useful evidence for the fixture, not a license to transfer continuous-LP ranges to an integer model. Its stopped-incumbent test preserves an unknown bound as unknown.

`design_search_portfolio.py` stores selected native trials and computes a Pareto frontier over declared axes. `read_design_search_portfolio` reopens inputs and recomputes that bounded frontier. `read_joint_portfolio_comparison` recomputes selected singleton, pair, joint, and resource comparisons. Neither consumer uses objective weights.

The closest value-choice owner is `runtime/quality/design_axes/value_comparison.py`. It persists exact measured-decision and world references, rebuilds a two-coordinate frontier, uses `Fraction` interval scores, and computes pairwise switch weights. For its normalized two-criterion schedule, `w2 = 1 - scenario_weight`; the domain is one-dimensional. `test_signed_revisions_reverse_preference_without_changing_limits` changes a signed schedule from `.2/.8` to `.8/.2`, reverses the selected alternative while preserving limits and frontier, and blocks stale or contested authority. This already covers every joint move in that two-criterion simplex. `interactions/veto-05.md` identifies this owner and rejects a general scorecard. `proofreuse-00.md` covers revalidating warrant after numerical reuse, while `rankchoice-00.md` covers roster-dependent ranking.

## HiGHS evidence and a counterexample

HiGHS defines cost ranging for continuous LPs. In v1.15.1, `TestRanging.cpp` establishes a basis and calls `getRanging`, then changes each column cost separately, reinstalls the basis, resolves, and restores that cost. The [test setup](https://github.com/ERGO-Code/HiGHS/blob/v1.15.1/check/TestRanging.cpp#L100-L113) and [one-column endpoint loop](https://github.com/ERGO-Code/HiGHS/blob/v1.15.1/check/TestRanging.cpp#L160-L211) verify each coordinate endpoint, not simultaneous edits. The [ranging implementation](https://github.com/ERGO-Code/HiGHS/blob/v1.15.1/highs/lp_data/HighsRanging.cpp#L262-L344) constructs separate cost ranges per column. The [HiGHS sensitivity definition](https://ergo-code.github.io/HiGHS/stable/terminology/#sensitivity) describes these ranges for continuous LPs.

Consider the exact LP

    max w1*x1 + w2*x2
    subject to x1 + x2 = 1, x1 >= 0, x2 >= 0

| Costs | Result |
| --- | --- |
| `(1.10, 1.00)` | `x1=1`, value `1.10` |
| Change only `w1` to `1.04` | `x1=1`, value `1.04` |
| Change only `w2` to `1.06` | `x1=1`, value `1.10` |
| Change both to `(1.04, 1.06)` | `x2=1`, value `1.06` |

Each single change preserves the old basis. Together they reverse the winner because that basis is optimal only while `w1 >= w2`. A full-vector check catches the violated inequality. With unchanged constraints, the basis point stays primal feasible, so a valid basis can be repriced with `c'·x*`. A reduced-cost sign crossing tolerance requires reoptimization.

## Recommendation and boundary

HiGHS documents multi-column cost edits and basis hot-starts. Only simplex can warm-start this way. It also says a cold IPM solve can be better when edits are large or presolve can shrink the model. See the [hot-start guide](https://ergo-code.github.io/HiGHS/stable/guide/further/#hot-start), the [SciPy `linprog` contract](https://docs.scipy.org/doc/scipy/reference/generated/scipy.optimize.linprog.html), the HiGHS v1.15.1 [basis-validity Python example](https://github.com/ERGO-Code/HiGHS/blob/v1.15.1/examples/call_highs_from_python_highspy.py#L33-L50), and [multi-column mutation test](https://github.com/ERGO-Code/HiGHS/blob/v1.15.1/check/TestLpModification.cpp#L830-L842). These document why the current one-shot wrapper would need a solver-facing extension.

A proposed certificate would bind the exact model and feasible-set hash, objective definitions, full new weight vector, basis identity, solver version, and tolerances. A consumer recomputes reduced-cost signs and returns `basis_valid_repriced`, `reoptimization_required`, or `not_established`. It cannot authorize weights or claim optimality outside the supplied feasible set. A changed constraint invalidates the basis. An omitted candidate limits any broader portfolio claim even if the LP remains optimal for its declared set.

This applies only to a continuous LP with fixed `A`, `b`, bounds, variables, objective meaning, and model version. Discrete models need a discrete optimality proof or a fresh MIP solve with its bound and gap. A finite frontier remains scoped to selected candidates and models.

The deciding replay should solve the example once, obtain individual ranges, check each single edit, then compare joint certification, warm simplex, and cold solve on the combined vector. Require all three to return `x2=1`, value `1.06`. As a control, scale both original costs by two. `x1` must remain selected and the value must double. Falsify the recommendation if the joint check accepts `(1.04, 1.06)`, rejects a vector satisfying every reduced-cost inequality, or certificate and verification costs erase reuse benefit on a real repeated workload. No solver experiment or product test was run.

Pattern pass: P02/P27 point to existing owners, P04/P05 preserve mixed status and authority purpose, P07 binds rule and solver versions, P10 requires the adversarial joint edit, P13 prices reuse, P20 keeps weights with their authorized source, and P25 bounds frontier claims. For this proposed multiweight capability, the typed certificate is `artifact_missing`, the consuming bridge is `bridge_missing`, and the distinguishing semantic test is `semantic_test_missing`.
