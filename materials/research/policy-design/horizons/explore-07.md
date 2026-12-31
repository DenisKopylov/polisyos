# From an acceptable outcome region to conditional policy preimages

*Candidate research. The fixture is analytic. No product tests or experiments were run.*

## Decision

Keep the bounded search and Pareto registry. Add a candidate-only query that projects a named outcome region over source-verified evaluations and displays every observed match, including dominated policies, grouped by model and scope. Keep the Pareto front separate. The search-control best candidate is not a unique policy answer, and no match in a bounded run does not establish that the continuous policy space has no solution. Consider guided inverse search only if this query reveals missed preimages.

`designlab-04.md` covers open option generation. `interactions/charts-04.md` covers frontier comparison. This note studies the outcome-to-policy preimage step between them.

## Confirmed local path

In `policy-engine/src/polisyos/scientist/policy_design/search.py`, `HierarchicalSearchCoordinator.generate_structure_candidates` starts with a base policy and can add fallback, transfer, rollout-mutation, and hybrid candidates. `build_optimizer_objective_spec` derives objective names and directions from `ObjectiveStack`. `run_parameter_search` runs `MOBayesianOptimizer` with a configurable cap, 12 iterations by default, Stage A and Stage B evaluation. Scores require source-verified policy evaluations. Its `best_candidate` tuple uses feasibility, policy value, employment, and blocker count to seed later proposals. That is search control.

`ParetoRegistry.update` stores candidate and evaluation refs. `ParetoRegistrySnapshot.project_view` assesses complete or partial coverage of the declared eligible-entry set. `PolicyArtifactBuilder._build_frontier_report` persists global and candidate rows, and `load_policy_frontier_report` reopens the report. `TranslatorComplianceView` lists the rows. `CompareService.build_compare` compares two runs and warns when population, period, method, or direction is not established. I found no outcome-region query in this route. Complete frontier coverage does not cover all parameter combinations.

## Research and implementation boundary

Lempert, Bryant, and Bankes threshold model outputs, then use PRIM and CART to describe uncertain input combinations. Their 2008 comparison tests known shapes and a lake-model dataset, finds both methods useful but imperfect, and measures coverage, density, and interpretability. These are useful region-quality checks. The direction differs from policy inversion because the inputs are uncertain worlds, not policy actions. [Comparing Algorithms for Scenario Discovery](https://www.rand.org/content/dam/rand/pubs/working_papers/2008/RAND_WR557.pdf)

Watson and Kasprzyk compare multi-scenario MORDM formulations in a Lower Rio Grande Valley water-planning model. Scenario-conditioned tradeoff sets remain visible, and scenario choices change candidate policies. This supports conditional sets for review. It is one simulation case, not real-world causal evidence or authority to choose an objective. [Incorporating deeply uncertain factors into the many objective search process](https://doi.org/10.1016/j.envsoft.2016.12.001)

Pymoo 0.6.1.5 `NSGA2._set_optimum` returns all rank-zero feasible survivors, or the least constraint-violating point when none is feasible. Its matching test asserts no result fields by default in that case and constraint violation 1.0 when least-infeasible return is requested. The source compares raw objective vectors without a per-axis direction field. Callers must normalize maximize objectives or express target bounds as inequalities. This is a set-valued solver precedent, not a guarantee of disconnected-preimage coverage. [Pinned NSGA-II source](https://github.com/anyoptimization/pymoo/blob/0.6.1.5/pymoo/algorithms/moo/nsga2.py#L18-L98) · [matching test](https://github.com/anyoptimization/pymoo/blob/0.6.1.5/tests/algorithms/test_algorithms.py#L32-L63)

EMA Workbench's PRIM API and flu example show a user selecting boxes along a coverage-density trajectory. The example classifies whether model deaths exceed a threshold from an uncertainty table. This is scenario discovery, not inverse action search. Applying PRIM directly to policy controls changes the method's meaning. [PRIM API](https://emaworkbench.readthedocs.io/en/latest/ema_documentation/analysis/prim.html) · [flu example](https://emaworkbench.readthedocs.io/en/latest/examples/sd_prim_flu.html)

## Numerical discriminator

Let policy parameter `x ∈ [0, 4]`. Model A predicts `gap = (x − 1)(x − 3)` and `cost = 10 + x`. Acceptable outcomes require `gap ∈ [−0.1, 0.1]` and `cost ∈ [11, 13.1]`. The exact preimage is `[1, 1.0513] ∪ [2.9487, 3.0488]`. Both separated bands meet the goal. If Pareto axes are absolute gap and minimized cost, `x = 1` dominates `x = 3` even though both are acceptable. A frontier-only query loses the second branch.

Treat Model B's `gap = (x − 1)(x − 3) + 0.3` as an unverified stress model. Its preimage is `[1.1056, 1.2254] ∪ [2.7746, 2.8944]`, disjoint from A's. At `x = 1` and `x = 3`, A returns gap 0 and B returns 0.3. If only A is evaluated, its matches are model-conditional and B is unassessed. As a negative control, set B's offset to zero and require the preimages to coincide. Removing B evidence must remove a cross-model claim while preserving A's matches.

## Interaction and authority

Bind target metrics, units, inclusive bounds, direction, population, baseline, period, parameter domain, model versions, evaluation refs, and search budget. The authorized decision owner supplies the region. A draft or LLM-suggested region stays a candidate. Offer a two-axis brush, equivalent labeled bound fields, and an add-region action for disconnected areas. List all observed matches with policy parameters, outputs, model scope, evidence, and assessment. Say “no observed match in this run” when none appears. Missing, partial, or stale evaluations remain unassessed rather than outside the region.

Numeric fit does not establish an identified effect, feasible intervention, authorized objective, or publishability. Make brushing keyboard-operable through bound fields and the table. Announce counts and statuses with text, avoid color-only distinctions, and keep selection updates static or respect reduced-motion preferences. [WCAG 2.2](https://www.w3.org/TR/WCAG22/)

Pattern pass: P01/P02/P03 cover the artifact-to-reader chain. P04/P10/P25/P32/P37 cover mixed status, region semantics, search scope, resolved evidence, and gate predicates. P05/P15/P20 preserve candidate and value authority. P13 limits work to queries that change review. This capability is `artifact_missing` for the region definition, `bridge_missing` for region-to-evaluation binding, `surface_missing` for the reader, `verification_missing` for coverage claims, and `semantic_test_missing` for the disconnected-preimage case. Falsify the recommendation if an existing consumer binds a versioned authorized region to resolved evaluations, returns all matching candidates including dominated ones, and degrades rows with missing or stale evidence.
