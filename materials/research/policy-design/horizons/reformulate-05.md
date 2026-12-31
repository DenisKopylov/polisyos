# Marginalizing a shared cause must retain the joint factor

## Decision

Should PolicyOS let a joint-risk consumer use a reduced model that preserves each surviving variable’s marginal after removing a shared cause? Keep the induced joint factor when it is available. When evidence supplies only the marginals, return a bound or a typed limitation. This decision sits at the model-to-joint-consumer seam, where a pair law can change a threshold while its marginals stay fixed.

## Exact witness and query boundary

Let `U` be a fair binary common cause and set `A = U`, `B = U`, and `Y = A × B`. Summing `U` out gives the following observational law.

| `A,B` | Exact sum over `U` | Product of preserved marginals |
| --- | ---: | ---: |
| `0,0` | 0.50 | 0.25 |
| `0,1` | 0.00 | 0.25 |
| `1,0` | 0.00 | 0.25 |
| `1,1` | 0.50 | 0.25 |

Both reduced marginals are `P(A=1)=P(B=1)=0.5`. For a simultaneous-harm rule using `P(Y=1) > 0.40`, exact marginalization gives 0.50 and holds the package for review. Factorizing the marginals gives 0.25 and clears it.

The observational conditional is `P(B=1 | A=1)=1`. Under the structural model, `P(B=1 | do(A=1))=0.5`, since the intervention fixes A while leaving U and B’s mechanism intact. `do(A=1,B=1)` gives `Y=1`. These are three different queries. A joint observational factor can answer the first risk question. It does not by itself supply the response to a policy intervention.

## Directly examined references

In pgmpy v1.0.0, `VariableElimination._variable_elimination` multiplies factors containing each eliminated variable, marginalizes that variable, and attaches the resulting factor to its remaining scope. With `joint=True`, it returns the joint factor over requested variables. `DiscreteFactor.product` aligns shared variable axes before multiplication, and `marginalize` sums over the removed axes. The matching `test_query_multiple_variable` asserts a two-variable joint table with four non-product cells. [Variable-elimination implementation](https://github.com/pgmpy/pgmpy/blob/v1.0.0/pgmpy/inference/ExactInference.py#L176-L205) · [factor marginalization](https://github.com/pgmpy/pgmpy/blob/v1.0.0/pgmpy/factors/discrete/DiscreteFactor.py#L314-L363) · [factor product implementation](https://github.com/pgmpy/pgmpy/blob/v1.0.0/pgmpy/factors/discrete/DiscreteFactor.py#L612-L688) · [matching inference test](https://github.com/pgmpy/pgmpy/blob/v1.0.0/pgmpy/tests/test_inference/test_ExactInference.py#L62-L80)

Pearl’s §2.2 describes a joint distribution as answering event and observation probabilities. A causal model adds stable structural equations, and an intervention alters selected equations while leaving others intact. The paper treats a common disturbance affecting multiple variables as a latent common cause. Its formal scope is an assumed causal diagram, not evidence that a specific public-policy graph is correct. [Pearl, “Causal Diagrams for Empirical Research,” §§2.2–2.3](https://ftp.cs.ucla.edu/pub/stat_ser/R218-B-L.pdf#page=7)

## Confirmed local path and seam

`ir/analytics/ncm.py::ExogenousSpec` has `is_shared` and `shared_with` fields documented for a hidden common cause. In `foundry/methods/catalog/causal/ncm_engine.py::_parallel_worlds`, fresh noise is sampled by endogenous node through `_sample_node_noise` and keyed by node. The inspected function does not read `exogenous_specs`. `_validate_markov_condition` collects shared exogenous specs but returns true for any acyclic NCM. This source observation is scoped to symbolic NCM execution.

The downstream route is real. `JointSimulationHorizonController._run_ncm_horizon` runs the selected NCM for intervention subsets. `_interaction_terms_from_fields` computes joint effect minus singleton effects. `test_two_atom_ncm_result_matches_independent_exact_do_enumeration` checks a model `1 + 2A + 3B + 5AB` and a pair residual of 5. That is a causal response cross-term from an authored equation. `test_parallel_worlds_k3_share_same_u` uses one chain and three X interventions. It does not test one U shared by two endogenous equations. The finite-state verifier in `ir/analytics/abstraction.py::verify_finite_state_exact_abstraction` also requires maps to cover all micro and macro variables and checks parent structure, so this route cannot certify deletion of U. The precise local states are `consumer_missing` for shared exogenous semantics in the inspected NCM execution and `bridge_missing` from an elimination-preservation certificate to the N5 joint request.

## Recommendation, limits, and falsifier

Two approaches compete. Replacing U with independent roots is cheap and preserves both marginals, but changes the joint risk in the witness. Reusing sum-product elimination preserves the pair factor and gives the exact observed risk. Prefer the second. Reuse the typed NCM and N5 path where possible, with an explicit artifact or runtime state for the factor, binding its source, graph and rule versions, variable map, population, time, outcome, and `observational` or `interventional` purpose. The current N5 output remains candidate simulation evidence and carries effect-basis blockers. It does not authorize publication or the institutional action.

If the shared-factor evidence is stale or unavailable while the two current marginals remain 0.5, the attainable `P(A=1,B=1)` range is `[0,0.5]`. The 0.40 threshold lies inside it, so retain the previous factor as historical and return a limited current result. Do not substitute the independent value as a default. The negative control uses independent `U_A` and `U_B`; exact elimination must then produce 0.25. A second control verifies that `do(A=1)` leaves B’s risk at 0.5. Proposed, not run: replay the shared and independent models through the source producer, N5 consumer, and result readback, then remove or stale only the shared-factor binding. The risk must change from 0.50 to unresolved, while both marginals and the independent control stay fixed. Falsify this recommendation if the ordinary route already consumes a content-bound shared factor, reproduces these results, and degrades after removal.

Pattern pass: P02, P04, P05, P10, P17, and P37. The scoped semantic test remains `semantic_test_missing`. `couplingtest-*` studies intervention-arm acquisition and decision value. `indistinguishable-01.md` studies cross-world mediator coupling, while `worldjoint-04.md` tests compatibility across supplied panels. `interactions/charts-06.md` concerns individual gain/loss pairing under equal marginals. `derive-02.md` proposes bounded parameter edits and `formation-06.md` studies context-bound historical splices. This case isolates the dependence factor created by eliminating a shared cause. No product tests or experiments were run.
