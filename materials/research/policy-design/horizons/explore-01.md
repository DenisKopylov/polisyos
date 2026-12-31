# Separate observation brushing from causal intervention

## Decision

A drag in causal diagnosis should create an inspectable, transient selection over stable observation IDs. It may highlight linked views and report the selected count. Filtering the analysis cohort requires a separately named action. Constructing a `do()` query requires its own explicit intervention action. The decision for a future chart is whether to expose that filter action beside the brush. The brush itself should never assign a policy variable.

## Confirmed local path

`CausalGraphSvg.handleNodeClick` and `handleEdgeClick` toggle one graph node or edge in `GraphInteractionState`. Keyboard Enter or Space invokes node selection, and Escape clears the current selection. `CausalTabContent` uses those IDs for `NodeDetailPanel` and `EdgeDetailPanel`; selecting a path highlights its edges. These are local graph inspection affordances. I found no point or row selector, chart filter, or intervention request from them.

`CausalTabContent` reads a run with `useRunDetails`. Draft graph edits are saved by `createCausalDraftPersistence` in authority-scoped browser storage, and the page labels the editor as a draft. `runs.review` only gates the packet review scope. A separate `WorkflowComposerSection.submit` calls `useLaunchRun`, whose control-plane request is `POST /api/v1/control/runs` dispatched as `runs.launch`. That creates a workflow run, not a `do()` query for the selected graph. The missing link for a hypothetical brush is therefore `bridge_missing` from selected row IDs to a typed filter or intervention query. The graph click path itself is not a demonstrated defect.

## Evidence and a distinguishing case

Vega-Lite distinguishes discrete point selection from drag-defined interval selection, and lets a selection feed highlight rules or a filter transform. Its v5.23.0 `parseSelectionPredicate` makes an empty selection match every datum unless the predicate sets `empty: false`. The matching `parse.test.ts` checks the emitted empty-selection expression. The original layered crossfilter example keeps gray all-data bars and overlays filtered selected bars. That is a useful visual contract for a brush, but the default empty-means-all rule would be dangerous if it silently defined a causal analysis cohort. [Selection parameters](https://vega.github.io/vega-lite/docs/selection.html) · [v5.23.0 implementation](https://github.com/vega/vega-lite/blob/v5.23.0/src/compile/selection/parse.ts) · [matching test](https://github.com/vega/vega-lite/blob/v5.23.0/test/compile/selection/parse.test.ts) · [layered crossfilter example](https://github.com/vega/vega-lite/blob/v5.23.0/examples/specs/interactive_layered_crossfilter.vl.json).

North and Shneiderman’s original study defines brushing-and-linking as highlighting the same selected items in other views. Their 18-person within-subject study found coordinated overview/detail views faster on most of nine state-census lookup tasks. It measured correct task time, not causal understanding, policy authority, or whether a selected cohort supports an effect claim. [Full paper](https://www.cs.umd.edu/~ben/papers/North2000Snapa.pdf). Hernán and Robins distinguish confounding from common causes from selection bias caused by conditioning on common effects. That makes a cohort filter a causal choice with assumptions, not a visual convenience. [What If, Chapter 8](https://www.hsph.harvard.edu/miguel-hernan/wp-content/uploads/sites/1268/2024/01/hernanrobins_WhatIf_2jan24.pdf#page=104).

Use this synthetic reference. Severity is the sole confounder, treatment is consistent, and within-severity treatment is exchangeable.

| Severity | Observed treated recovered | Observed control recovered |
| --- | ---: | ---: |
| Low | 72/80 = 90% | 16/20 = 80% |
| High | 6/20 = 30% | 16/80 = 20% |

Brushing the 100 observed treated records shows 78% recovered. The untreated records show 32%, a crude +46 percentage points. Filtering to low-severity records changes the analysis population and gives +10 points. Standardizing `do(T=1)` and `do(T=0)` to a fixed 50/50 low/high target gives 60% versus 50%, also +10 points. The numbers are constructed, not empirical estimates. The result diverges because observed treatment selection changes severity composition while intervention replaces treatment assignment.

## Proposal and falsifier

Keep all-data values visible as a stable baseline. Dragging or keyboard range entry should highlight selected rows in accent, report `selected / eligible` and the source version, and leave the existing estimate unchanged. An explicit “Use selection as analysis cohort” action can bind a filter to stable IDs, field mapping, time window, and dataset digest, then show the changed denominator and limitations. A separate “Specify intervention” action should bind operator, target slot, direct effects, intended effect, and model version. Its result remains a candidate simulation. Neither selection nor filtering grants authority to publish.

Use a textual table or list for the selected IDs and counts, keyboard operation, visible focus, and an announcement of the changed selection. WCAG 2.2 requires keyboard access to functionality and permits disabling motion animation triggered by interaction. Keep brushing free of animated reflow or honor reduced-motion preferences. [WCAG 2.2](https://www.w3.org/TR/WCAG22/).

A negative control is a visual-only brush: selected points and count change, while the full-frame denominator and 55% overall recovery rate stay fixed. Reordering points, changing colors, or changing chart bins must not change selection membership or the causal result. If 10 of 80 selected rows have stale or missing outcomes, show 70 resolved and 10 unresolved and mark the selected estimate partial. Bind each request to run ID, dataset digest, and a selection generation so a late response for an older brush cannot overwrite the current frame. The recommendation is falsified if direct brush-to-filter interaction produces the same exact frame, estimate, provenance, and stale-input behavior, with no increase in mistaken cohort or intervention interpretation.

Pattern pass: `P01/P02` name the missing producer-to-consumer bridge, `P03/P04` require a visible composed result, `P05` keeps run launch and candidate intervention outside gesture authority, `P07/P08` bind rule version and time scope, `P10` requires the numeric discriminator above, and `P13` favors a small explicit filter step. A proposed brush capability remains `bridge_missing` and `semantic_test_missing` until a real row producer, typed filter/intervention consumer, and removal-sensitive semantic test exist. No product test or participant study was run.
