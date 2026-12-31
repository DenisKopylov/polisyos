# Registered-frame blink does not establish policy metric identity

## Decision

Drop timed A/B blink from `PolicyDiffView`. Use the closest existing direction, [visualcraft-06.md](visualcraft-06.md), for producer-established matches. Keep metric, Run A, difference, and Run B in a static row group with the current URL selection. Consider manual blink only if a future task shows the table fails.

## Confirmed path and identity limit

`PolicyDiffView::PolicyDiffView` resolves URL or local `metric_id` selection, then passes one `deltas` list to both `RunComparePane`s and `CausalDeltaStrip`. Each pane shows a value or unavailable text for the same ordered rows, with side-plus-`metric_id` keys. The selected row adds `Quantity` and `delta_absolute` in each pane. `ComparisonFramePanel` keeps warnings visible.

`CompareService.build_compare` creates maps keyed by `metric_id`, falling back to display label. `_quantity_map` prefers higher lineage trace rank and the first equal-rank record. The producer intersects maps, checks unit compatibility, and sorts deltas. `_lineage_delta` reports source, method, hash, freshness, and verification changes. Population, measurement period, method, and desired direction remain warnings. These are source observations, not a verified miscomparison. One-sided keys disappear and no ambiguous or unmatched state is returned. A label or duplicate ID can still stand in for same-quantity identity. That is the missing link for an unavailable-match row.

This metric-correspondence case is distinct from `motion-06.md`, which concerns cohort-member continuity.

## Evidence and alternatives

SAOImage DS9 documents blink cycling through image frames at a configurable interval. Its XPA reference exposes coordinate-system matching and locking. The official X-ray/DSS example matches frames by WCS before using both images. In the pinned v8.7 source, `BlinkTimer` increments the active-frame index and calls `GotoFrame`. This is a registered image sequence, not a policy-row identity rule. ([DS9 interface guide](https://ds9.si.edu/doc/user/gui/index.html), [XPA frame and blink reference](https://ds9.si.edu/doc/ref/xpa.html), [official WCS matching example](https://ds9.si.edu/doc/user/scripts/index.html), [SAOImageDS9 v8.7 `frame.tcl`](https://github.com/SAOImageDS9/SAOImageDS9/blob/v8.7/ds9/library/frame.tcl))

Rensink, O’Regan, and Clark's natural-scene flicker experiment used brief blanks. Meaningful changes took an average 17.1 alternations, versus 1.4 when blanks were removed. This change-detection result comes from different images and timing. Brehmer and colleagues compared animated scatterplots with static small multiples on phones. Across 96 participants and nine trend tasks, small multiples were faster on seven tasks. Accuracy depended on task and reported confidence was slightly lower. Those chart tasks do not establish evidence-table performance. ([Rensink et al., 1997](https://www2.psych.ubc.ca/~rensink/publications/download/PsychSci97-RR.pdf#page=3), [Brehmer et al., 2019](https://arxiv.org/pdf/1907.03919#page=3))

The alternatives are a timed pane switch that leaves one value visible, or a static row group keeping metric, A, difference, and B together. Choose the static group. It keeps a persistent reference for all three values and leaves each side's units, status, and provenance attached to its quantity. Movement or color establishes neither authority nor improvement.

## Proposed synthetic replay

Use unique IDs, compatible units, and known lineage. Reverse the input order between runs while keeping IDs, values, and lineage identical. Expect zero deltas and unchanged associations. Then change a metric from 10% to 14% on the same basis. Expect `+4.00` percentage points and preserve `desired_direction_not_established`. A false-change control uses different run IDs with identical metric values and bases. A missed-change control moves the changed row to another input position. Both should follow the unique ID, not position or run-name novelty.

Change matched lineage while holding the value at 10%. Numeric delta stays zero while `source_changed` or the relevant basis status remains visible. For a partial case, keep A = 10% and set B's point to null with stale lineage. Preserve A and label B and the delta unavailable. Do not render zero. Separately remove B's metric ID. Current intersection behavior omits the row, so the consumer cannot say whether it was unmatched or unresolved. Finally, reverse two equal-rank fallback-label records with different values. Current code keeps the first. Expected semantics are ambiguous and need a typed producer result.

These synthetic API and consumer replays are proposed, not run. Check A/B assignment, false and missed numeric changes, basis disclosure, and refusal to invent absent or ambiguous matches. Keep frame warnings and run epochs fixed. No product test or human study was performed.

## Accessibility and pattern pass

Use a native table with a caption, metric row headers, and Run A, difference, and Run B column headers. A static table needs no grid keyboard model. Existing metric-selection buttons and provenance actions remain in ordinary tab order. Keep unavailable text distinct from zero. WAI-ARIA APG distinguishes a static table from an interactive grid. WCAG requires a way to disable non-essential interaction-triggered motion. Any blink prototype should be explicit, keyboard-operated, stoppable, and off under `prefers-reduced-motion`. ([WAI-ARIA APG Table Pattern](https://www.w3.org/WAI/ARIA/apg/patterns/table/), [WCAG 2.2 SC 2.3.3](https://www.w3.org/WAI/WCAG22/Understanding/animation-from-interactions.html))

P04 keeps numeric and basis states separate. P05 keeps the descriptive view outside admissibility and publication authority. P08 preserves freshness and comparison-time roles. P10 requires semantic replay. P13 weighs a second interaction against the static reader. P38 catches `metric_id`, labels, or row positions used as proxies for same-quantity identity. This view has `semantic_test_missing` for false and missed correspondence. An explicit unmatched or ambiguous result is `artifact_missing` and `producer_missing`. The recommendation is falsified if the static row yields fewer correct classifications in a real task, or if an existing producer resolves unique matches and its consumer passes the adversarial identity replay. Neither condition is established here.
