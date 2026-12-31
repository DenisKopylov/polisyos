# A moving point needs a cross-world identity receipt

*Candidate research. Read-only local trace. No experiments or tests were run.*

## Decision

Connect a simulated unit across policy scenarios only when both outputs carry a persisted, verified unit mapping bound to the model and run inputs. With marginals, row rank, array position, or seed reuse alone, retain separate endpoints and label transitions unavailable. Motion can help readers follow an established relation. It cannot establish that relation.

## Confirmed path and boundary

The run comparator reaches `DistributionDelta` from `PolicyDiffView` at `policy-engine/apps/runtime-dashboard/src/features/runs/compare/PolicyDiffView.tsx:215`. Backend `_delta_distribution` in `policy-engine/src/polisyos/runtime/http/services/compare.py:419` subtracts quantiles sharing a key, leaves `mean_shift` empty, and reports interval overlap. The frontend ends with an explicit paired-difference-unavailable message in `policy-engine/apps/runtime-dashboard/src/features/runs/compare/delta-widgets/DistributionDelta.tsx:81`.

An adjacent distribution producer persists an `OTCouplingSummary` through `_coupling_summary` in `policy-engine/src/polisyos/scientist/nodes/builtins/simulate/distributional_analysis_artifacts.py:255`. The strict model at `policy-engine/src/polisyos/ir/analytics/distributional.py:980` records support, a transport matrix, and diagnostics. It has no dedicated unit-key field. This is a real distribution-level artifact, not a per-unit witness, and the observed compare route projects neither. The gap is narrow: `artifact_missing` for a unit-pairing witness on this route, with `bridge_missing` from the coupling summary to any unit-flow projection.

A separate reusable chart, `HypotheticalOutcomePlot`, accepts `SampleRealization { id, points }` at `policy-engine/apps/runtime-dashboard/src/shared/charts/types.ts:54` and `HypotheticalOutcomePlot.tsx:32`. It draws points by array index, builds fan slices from values at matching indexes, and cycles which sample id is emphasized. It receives no scenario pair, unit namespace, or pairing receipt, and it is not used by the traced PolicyDiff page. Its existing test checks animation and a reduced-motion fallback, not cross-scenario identity. The risk below is a future-use hypothesis, not a finding that a current screen makes a false unit claim.

## Animation mechanism and interaction

D3 v3.0.0's `bindKey` matches old DOM nodes to new data by a caller-provided string, then classifies unmatched data as enter and unmatched nodes as exit. Its test updates nodes one and three, enters four, and exits two. `transition.attr` interpolates the chosen node's attribute after the join. These are effective rendering mechanisms when the key carries identity. D3 does not validate what that key means. ([D3 keyed-join documentation](https://github.com/d3/d3/blob/main/docs/d3-selection/joining.md), [v3.0.0 `bindKey` source](https://raw.githubusercontent.com/d3/d3-selection/v3.0.0/src/selection/data.js#L28-L67), [v3.0.0 keyed-join test](https://raw.githubusercontent.com/d3/d3-selection/v3.0.0/test/selection/data-test.js#L106-L117), [D3 `transition.attr` documentation](https://github.com/d3/d3/blob/main/docs/d3-transition/modifying.md))

Bostock's Census example tracks state marks across age-bracket views; state identity persists as rank and bracket membership change. It does not link people across counterfactual worlds. Heer and Robertson's 2007 controlled experiments found perception benefits for transitions between related graphics backed by shared data. Their result supports testing transitions where a real link exists, while leaving cross-world identity outside their task. ([Bostock, Object Constancy](https://bost.ocks.org/mike/constancy/), [Heer and Robertson, Animated Transitions in Statistical Data Graphics](https://idl.uw.edu/papers/animated-transitions))

Only offer animation after receipt resolution, behind a user-triggered "Show linked transitions" action with pause and step controls. Show matched-unit count and source/run identity. A partial, stale, or absent receipt leaves separate endpoint distributions and a text state such as "pairing unavailable; transitions unresolved"; draw no connecting lines. Reviewers can inspect receipt provenance. Reduced-motion and static modes show identical counts and provenance in a before/after table with four flow cells. W3C guidance distinguishes interaction-triggered from automatically initiated animation and supports disabling nonessential motion. ([W3C WCAG 2.2 SC 2.3.3 guidance](https://www.w3.org/WAI/WCAG22/Understanding/animation-from-interactions))

## Numerical discriminator and falsifier

Use binary outcome 1 for meeting a modeled threshold. In a linked four-unit fixture, baseline values for stable ids a-d are [0, 0, 1, 1], and policy values for those same ids are [0, 1, 0, 1]. Both marginals are 2/4, or 50 percent. A receipt bound to both run artifacts establishes one 0-to-1, one 1-to-0, one 0-to-0, and one 1-to-1. Label these simulated units at the declared model resolution, not real people.

In an unlinked fixture, both files contain [0, 0, 1, 1] after independent sorting and lack shared unit keys and a receipt. Rank matching invents zero changes. Another permutation consistent with the files has two gains and two losses. Show two 50 percent marginals and unavailable transitions. Seed reuse is insufficient unless the model gives it a stable per-unit cross-world meaning and the receipt binds that rule.

A prospective, unrun reader comparison should pit an explicitly paused keyed transition against an equally detailed static paired table for linked data and a discrete no-link view for unlinked data. Ask which action is justified and score false unit identity plus time to the correct action. Animation earns use only if it speeds or improves linked tasks without increasing false matches in the no-link case.

The deterministic semantic test removes only the receipt while preserving both marginal arrays. Each marginal must stay 2/4 as cross-unit flow becomes unavailable. A verified unchanged control reports four unchanged units; row reordering with ids intact preserves flow. Falsify this recommendation if the ordinary comparator already resolves a content-bound map, survives rank changes, and drops only flow when that receipt is removed. No experiment was run.

## Pattern pass and authority

P10 requires a semantic identity probe, P19 keeps claims at their evidence granularity, and P38 asks whether DOM keys or rank stand in for identity. A chart can explain a verified simulation trace. It cannot authorize individual causal effects, public loss rates, eligibility, or real-person linkage.
