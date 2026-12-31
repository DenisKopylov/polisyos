# Exact influence-diagram width can bound a candidate calculation

## Decision

Keep `runtime/quality/policy_trajectory.py` as the runtime producer for named Foundry programs and deterministic replay. If a grounded task needs a contingent policy over a finite stochastic model, prototype exact influence-diagram evaluation as supplementary candidate analysis, then replay any returned program through this producer. Use bounded tree or cutset conditioning when exact factors exceed a memory budget, preserving open branches. No current factor input or consumer on this route justifies a solver.

## Confirmed path and missing link

`execute_policy_trajectory` accepts 2–12 Foundry alternatives, computes daily calendars, and persists a receipt. `_calendar` allocates cohorts against admitted capacity. `_transition` models a future suffix after observation admission, target feasibility, and scoped legal applicability. `read_policy_trajectory` replays the projection.

`TrajectoryObservation` separates measured, received, and verified times. `_observation` selects signed observations verified by `request.as_of`. Forecast and latent rows cannot authorize switching. `test_selected_trajectory_has_a_qualified_future_only_switch` covers delayed evidence in source. I did not run it.

`runtime/quality/rollout_evaluation.py::_project` consumes the replayed trajectory, derives candidate costs/study arms, and returns a qualifying minimum. `runtime/http/services/run_design_workspace.py` executes and reads that evaluation. `_compare_verified_trajectory_plans` schedules materialized plans with `run_finite_program_search`. Its controller counts completed trials, and a separate pass computes the Pareto frontier. No factor-based stochastic policy optimization occurs here.

For that additional capability, the typed transition/utility factor bundle, probability producer, and replay bridge are `artifact_missing`, `producer_missing`, and `bridge_missing`. Factor-law verification, a consumer, a surface, and a semantic test are `verification_missing`, `consumer_missing`, `surface_missing`, and `semantic_test_missing` on this route. Deterministic comparison already has a persisted artifact, reader, and candidate-only boundary.

## What the methods buy

Shachter's influence-diagram algorithm uses decision arcs to specify information available at each action and exploits conditional independence. It also notes that asymmetric decision trees can sometimes save more. I read its model and ordering discussion, not a PolicyOS implementation. [Shachter, “Evaluating Influence Diagrams” (1986)](https://cs.ru.nl/~peterl/BN/shachter1987.pdf#page=2)

Dechter's introduction and width/conditioning sections cover expected-utility elimination, exponential time and space, and a memory-for-time tradeoff. Width misses cardinality: domains 8, 2, and 4 require 64 cells. [Dechter, “Bucket Elimination” (1999)](https://ics.uci.edu/~dechter/publications/r76A.pdf#page=2)

Lauritzen and Nilsson's introduction and diagram sections define limited-memory decisions through their observed parents and discuss growing multistage POMDP complexity. [Lauritzen and Nilsson (2001)](https://web.math.ku.dk/~lauritzen/papers/limids.pdf#page=1)

I read pyAgrum 3.5.1's model docs and LIMID tutorial. Decision parents define available information, and the no-forgetting example has larger policy tables. [decision model](https://pyagrum.readthedocs.io/en/stable/infdiagModel.html) · [LIMID example](https://pyagrum.readthedocs.io/en/latest/notebooks/21-Models_InfluenceDiagram.html)

pgmpy's `VariableElimination.induced_width` returns largest clique size minus one. Its doctest returns 3 for a five-variable network. The helper does not weight by cardinality or enforce decision timing. [pgmpy source and doctest](https://pgmpy.org/_modules/pgmpy/inference/ExactInference.html)

## Distinguishing numerical case

Let shared regime `H` be good or bad with probability 0.5 each. Action A returns 8 under good and −4 under bad, for expected value 2. Action B returns 1 in either state. A perfect signal `X=H` is measured at 08:00, received at 12:00, and verified at 12:30. A 09:00 decision cannot use X and chooses A at value 2. At 13:00, a contingent rule choosing A on good and B on bad yields 4.5 if H persists into the future outcome. If that outcome instead has an independent regime with the same marginals, X does not change action values and A remains at 2.

For the later binary model, the permitted order sums over H, optimizes action separately for each X, then sums over X. Factors `P(H)`, `P(X|H)`, `U(action,H)`, and policy rows indexed by X produce a three-variable clique. The induced width for this order is 2 and its dense table has 8 cells. Larger domains increase cost. Splitting H into independent observation and outcome variables reduces the graph to width 1 with a four-cell factor and erases information value.

Vary verification time and whether H is shared while holding marginals and utility tables fixed. Expected values should be 2 before verification, 4.5 after verification with shared H, and 2 with independent future H. Factor or candidate-row permutation is the neutral control. A 09:00 policy that branches on X falsifies the timing rule. A shared-H model returning 2 falsifies the coupling. The replay was not run.

## Inputs, surface, and measurement

A future evaluator needs a content-bound finite model, factor domains, observation/transition tables, shared-latent identity, utility units and owner, decision information arcs, provenance, clocks, and rule version. Its candidate surface should show exact or budget-limited status, policy values and action rows, maximum clique, weighted cells, and unresolved inputs. Reviewers can inspect factors, compare deterministic replay, and expand or leave a branch open. Keyboard and text status carry the same information. The result cannot authorize an act, causal claim, protected action, or publication.

Compare the hand fixture with brute-force enumeration and current replay. Measure induced width, maximum factor cells/bytes, peak memory, materialized policy rows, cold load/elimination, reused-structure query, and repeated `read_policy_trajectory` replay. Report branch-tree cost separately. No benchmark was run.

## Pattern pass

P01/P02 cover the missing factor artifact and bridge. P04/P05 require composed exact, limited, stale, and contested states under candidate-only authority. P07/P08 require rule replay and distinct observation/decision times. P10/P16/P17 require a shared-versus-independent regime probe. P14 prevents duplicate evidence inflation. P13/P25 require proportional cost, budget cutoffs, and frontier completeness. P37/P38 require bound, distinguishing predicates. Accept on oracle equality, no future branch, permutation invariance, and an open cutoff. Existing support ends the case for a new evaluator. A grounded need beyond the 12-program replay triggers the prototype. Falsify exact elimination if the legal-order solve exceeds time/memory budgets or fails oracle/action-legality controls while a bounded tree passes.
