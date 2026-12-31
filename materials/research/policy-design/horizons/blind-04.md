# A fixed licensed menu can leave the next policy order unidentified

## Decision

When two evidence-compatible worlds imply different next actions, should the runtime keep ranking requests or report that the licensed menu cannot resolve the choice? Recommend a candidate-only “unidentified within this menu” result after comparing every channel in a complete, independently verified menu. Preserve the rival action orders and avoid repeat queries with exactly equal signal laws. It grants no new acquisition permission.

`synthesis.md` asks whether a question can change choice, and `followup.md` separates research permission from mandate authority. `indistinguishable-02.md` has an available timed discriminator. `couplingtest-01.md` plus its local test show zero-EVSI marginals with a positive-value joint signal. `interactions/autonomy-03.md` proposes selecting supplied experiments. Here the menu is exhaustive but lacks a licensed joint read. `optionvalue-00.md` treats choices that alter the future feasible menu. This case keeps channel laws fixed.

## Research and implementation

I read Bartók et al.’s definitions 4–6. Each action’s signal matrix maps outcome laws to signal probabilities. Global and local observability ask whether loss differences lie in spans of the available signals. Their result classifies finite repeated-game regret, not institutional menu completeness. [Bartók et al., *Partial Monitoring: Classification, Regret Bounds, and Algorithms*](https://sites.ualberta.ca/~szepesva/papers/partial_monitoring-mor.pdf#page=5)

I read §2 and Example 8 of Kirschner, Lattimore, and Krause. Their linear model separates action reward features from observation maps. Example 8 shows that uninformative feedback can still be harmless when constraints make one action always optimal, while a broader parameter set admits a different optimum. It supports checking action relevance alongside signal rank. It does not validate a causal model or grant policy authority. [*Linear Partial Monitoring*](https://www.jmlr.org/papers/volume24/22-1248/22-1248.pdf#page=6)

Alon et al.’s feedback graph has an edge from a chosen action to another action whose loss becomes observable. It fits feedback made of action losses. A source or survey channel with arbitrary categories needs a feedback matrix or signal map. [*Online Learning with Feedback Graphs*, §1](https://proceedings.mlr.press/v40/Alon15.pdf#page=2)

Upstream pmlib’s `ProblemClass` checks triviality, then global and local observability, to classify regret; `AppleTasting` gives constant feedback for selling and distinct feedback for tasting. Tutorial demonstrates the fixture and classification. No PolicyOS license or public consumer. [ProblemClass](https://github.com/TanguyUrvoy/pmlib/blob/master/pmlib/pmcells.py#L257-L270) · [AppleTasting](https://github.com/TanguyUrvoy/pmlib/blob/master/pmlib/games.py#L201-L220) · [tutorial](https://github.com/TanguyUrvoy/pmlib/blob/master/PmlibTutorial.py#L43-L85)

In `scientist/methods/discovery/active.py::ActiveDisambiguationPlanner._try_experiment_action`, the planner selects one preferred hypothesis and calls `propose_identification_experiment` on that graph. `available_intervention_costs` gives costs, not a licensed menu. `scientist/methods/search/measurement_voi.py::MeasurementExperiment` already carries state-conditional signal probabilities. `_signal_options` recomputes action choices per signal, `_rank_request` checks access, cost and timing, and `read_measurement_decision` recomputes the persisted projection. The existing `test_joint_portfolio_changes_choice_after_full_cost_and_reaches_reader` proves two zero-EVSI marginal channels can form a positive-value joint signal. The inspected gaps are `artifact_missing` for a complete authority-checked channel menu and `bridge_missing` from the retained rival set to a cross-model menu check. `semantic_test_missing` remains for an exact impossibility witness and its removal controls.

## Exact witness and boundary

Let outcomes be `00, 01, 10, 11`. Two candidate worlds have distributions `p+ = (.4,.1,.1,.4)` and `p- = (.1,.4,.4,.1)`. Each permitted query draws a fresh independent unit from the stationary world. The menu returns separate binary marginals for `x` or `y`, with no same-unit linkage:

```text
Sx = [[1,1,0,0], [0,0,1,1]]
Sy = [[1,0,1,0], [0,1,0,1]]
v  = [1,-1,-1,1]
Sx v = Sy v = 0; p+ - p- = .3v
```

Both reports are `(.5,.5)` in both worlds, so every adaptive repetition of these unchanged channels preserves equality. Suppose `A→B` losses are `[0,1,1,0]` and `B→A` losses are `[1,0,0,1]`. Expected losses are `.2/.8` under `p+` and `.8/.2` under `p-`. The preferred order reverses. With equal prior mass, either order has expected loss `.5` and maximum regret `.6`. A same-unit paired report is a distinct joint channel. Its identity signal map separates the pair. Any licensed pair must contribute its actual joint state-conditional law to the menu before a nullspace claim.

The negative control changes the order-loss difference to `x+y`, vector `[0,1,1,2]`. Both worlds give expected difference `1`, so the action choice is invariant and the disagreement result should disappear. A partial or stale menu record supports “equivalent over captured channels”; completeness stays unestablished. A channel with a small nonzero signal difference is sampling rarity (blind-05) and needs a power or EVSI calculation. A choice that changes later access or the channel law is the dynamic option-value problem (blind-06). This static nullspace witness covers neither case.

## Recommendation and falsifier

Inputs are rival state laws, decision loss vectors, named scope, and every permitted query’s resolved signal map, license, population, time, cost and provenance. Show the null direction, equal signal distributions, action reversal and common-action control. Put “same signals across the verified menu” beside each model’s preferred order. A reviewer can select a robust admissible action or request institutional review. Adding a joint channel remains a separate source and mandate decision. Valid signal mathematics does not authorize data acquisition.

Replay the numeric witness through the experiment producer and ordinary reader. Add a licensed joint signal as the positive control, an unlicensed joint signal as the authority control, and `x+y` as the action-invariance control. Falsify the recommendation if a current consumer already checks menu completeness and complete signal laws, or if a purportedly fixed channel changes its law by history. Pattern pass: P02, P04, P05, P10, P20, P22, P23, P25, P37 and P38. Target pattern is a complete menu check feeding the existing measurement-VOI reader. P37 requires recomputed or independently reconciled menu completeness. License and mandate remain institutionally supplied, so authority is unestablished here. No product experiment or test was run. This remains candidate research, not an acquisition or promotion decision.
