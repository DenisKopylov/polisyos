# Graph Zoom Needs Source-Unit and Estimand Binding

**Decision.** Should graph zoom roll up community counts and event probabilities? Extend the current graph and simulation artifacts with versioned multi-membership evidence, then recompute named summaries from source-unit IDs or aligned simulation draws. Client averages of nested community cards cannot establish a parent quantity.

## Confirmed path

`CommunityDetectionEstimator.pure_step` in `foundry/methods/catalog/network/analysis.py` symmetrizes adjacency, runs spectral clustering, and returns one label per node with modularity. It supplies a partition candidate, not overlapping memberships. Its unit test only checks for a dictionary result. `CausalGraphModel` in `ir/analytics/causal_graph.py` validates unique graph nodes and persists nodes and edges without community membership or a population denominator.

`CausalTab.tsx::extractCausalGraph` reads `causal_graph` or `causal_dag` from run details. `asCandidateCausalGraph` maps every node row; it filters only edges by unique edge IDs and resolvable endpoints, then marks retained edges unidentified. `CausalGraphSvg::visibleNodes` later dedupes nodes. Controls change layout, overlay, or geometric zoom. No semantic-level summary reaches this surface.

`JointSimulationController.run` consumes a bound world model and selected engine plan, then emits `JointSimulationResult` trajectories. `ReplicationSamplingSummary` binds samples to distinct seeds and recomputes standard errors. `InteractionTerm` is the joint-effect-minus-sum-of-individual-effects contrast, not a joint-event probability. `OutcomeAggregation` projects one population vector to a mean or weighted mean. Neither carries graph memberships or a population denominator. Runtime `runs.py::_resolved_n5_result` verifies and loads the selected result before projecting blockers. No community membership reaches that consumer or the graph view.

## Count and probability basis

Graph count is distinct variable or edge IDs per graph version; overlap can make memberships exceed distinct variables. Population count requires a separate set of eligible person or organization IDs. A simulation probability's denominator is the verified draw set from one exact joint simulation. If communities have source sets `{p1,p2}` and `{p2,p3}`, their four memberships cover three distinct source units.

Recompute a parent outcome rate over the union of resolved source-unit IDs when the question concerns the combined population. Pool child numerators and denominators only when units are disjoint and event, target, time window, and units match. Keep child summaries separate when those conditions fail. A missing denominator makes a rate unavailable.

Pair by draw ID within the same exact joint simulation, registry, estimand, evaluation population, and window; seeds can recur across runs. The four-draw oracle below keeps both marginals at 0.5 while changing their dependence:

| Matched draws `(X,Y)` | `P(X=1)` | `P(Y=1)` | `P(X=1,Y=1)` |
|---|---:|---:|---:|
| `(0,0),(0,0),(1,1),(1,1)` | 0.5 | 0.5 | 0.5 |
| `(0,1),(0,1),(1,0),(1,0)` | 0.5 | 0.5 | 0 |

Marginals do not identify the joint event. Unpaired or incomplete draws leave it partial or unavailable unless a grounded dependence model supplies bounds. These are probabilities under a declared simulation run. Cardinality supplies neither individual risk nor causal effect.

Ahn, Bagrow, and Lehmann’s primary link-community study describes nodes belonging to multiple link groups. It motivates explicit membership but does not supply PolicyOS membership or policy-unit evidence. [2010 paper](https://www.nature.com/articles/nature09182). The `dplyr` 1.1.4 `n_distinct` implementation and tests count unique aligned combinations and make missing-value treatment explicit. This is a deduplication primitive after the source universe is named. [Implementation](https://github.com/tidyverse/dplyr/blob/v1.1.4/R/n-distinct.R#L292-L380) · [tests](https://github.com/tidyverse/dplyr/blob/v1.1.4/tests/testthat/test-n-distinct.R#L278-L301). SciPy 1.18.0 `crosstab` counts aligned tuples. Its implementation and test preserve a joint table and explicit empty categories, while input completeness still needs separate proof. [Function](https://github.com/scipy/scipy/blob/v1.18.0/scipy/stats/_crosstab.py#L577-L878) · [tests](https://github.com/scipy/scipy/blob/v1.18.0/scipy/stats/tests/test_crosstab.py#L418-L575).

## Surface and discriminator

Add a semantic-level selector beside geometric zoom. Show graph hash, membership version, distinct-object count, named estimand, denominator, and separate coverage, freshness, and validity. Keep a keyboard-accessible member table synchronized with the graph. Selecting a community filters the view and preserves source references and the estimand. Keep optional motion compatible with reduced-motion preferences.

Complete/current/valid inputs can produce a parent summary. Partial membership keeps child summaries and names missing members. A stale binding retains its prior result as historical. A missing denominator makes the parent rate unavailable. Conflicting IDs or invalid bindings fail the aggregate.

Use `C1={v1,v2}` and `C2={v2,v3}` as an overlap fixture. The graph union is three variables and membership total is four. Feed both draw tables through the same parent summary. The joint probability must move from 0.5 to zero when pairing changes. Remove a membership binding or bind an older graph hash. Keep known children and withhold the current parent. As the unchanged control, reorder members and change only layout, geometric zoom, or arrival order. Counts and probabilities must stay fixed. These probes are proposed and unrun.

This differs from [zoom-05](zoom-05.md), which composes disjoint spatial children. [zoom-02](zoom-02.md) concerns continuous-feature occupancy. `../interactions/communities-00.md` covers strategic equilibrium and action scope. `../interactions/communities-02.md` compares establishment and enterprise units. `../interactions/communities-01.md` verifies structural abstraction and intervention preservation. Here the graph variables remain intact while counts and joint events transfer across overlapping display groups.

**Pattern pass.** P03 puts membership basis and status on the surface. P04 and P08 compose coverage, freshness, and time roles. P10 requires the dependence and missing-member probes. P14 prevents repeated views or shared draws from inflating support. P17 protects joint behavior. P19 blocks graph, population, and trial scope drift. P35 requires complete member and draw denominators. P37 requires recomputed or independently reconciled membership completeness. P38 treats node count and averaged marginals as possible proxies.

The overlapping-membership producer, typed artifact, bridge, consumer, verification, surfaced summary, and semantic test are missing. Capability labels are `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `surface_missing`, and `semantic_test_missing`. The recommendation is falsified by a consumer that resolves complete versioned memberships and matched draws, recomputes the named estimand, and degrades on stale or missing membership. No product tests or simulations were run.
