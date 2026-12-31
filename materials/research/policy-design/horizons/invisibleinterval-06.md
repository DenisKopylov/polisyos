# Let a Repeated State Expose Its Hidden Interval

## Decision

Extend the reviewer card with a static interval summary when an old bookmark reads A again after intervening events. Keep the temporal scrubber for exact-time inspection; state what admitted records establish and what coverage leaves unknown. Do not make readers scrub or play to discover it.

## Existing path

`policy-engine/apps/runtime-dashboard/src/app/layout/AppShell.tsx` mounts `ConnectedTemporalScrubber`. `useTemporalRange(runId)` fetches `/api/v1/temporal/capabilities` without cache; the wrapper passes capabilities after a successful matching-run read. `TemporalScrubber.tsx` uses a native range input and `ValidityTicks` from event points, debounces commits and updates the URL. Its polite live region reports cursor changes. Backend `TemporalService.build_capabilities` emits timestamped trace points. A timestamp does not establish an effective suspension span, dependent action or complete action history. Surface capabilities can carry gaps, but the scrubber does not show them.

The nearby `EpochStalenessView.tsx`, mounted by `RunDetailLayout.tsx`, is a stable card for current/revalidation status and exact lineage references. Its projection has previous/current epoch and transition/trigger refs, but no suspension interval or action-coverage summary. Its endpoint requires `RUNS_REVIEW`. Scrubber tests cover keyboard/Home/End, reduced motion, debounce, missing boundaries and timestamp-only points; a separate suite checks axe. Epoch card tests cover status, lineage and absence. Neither tests A→suspended→A. These are code observations. The composed relation of verified suspension + linked action receipt + coverage is `absent/unallocated`; its content-level consumer test is `semantic_test_missing`.

## Approaches and recommendation

Scrubber-led explanation reuses exact-time navigation, but discovery depends on manual movement and current event points cannot prove an interval or coverage. The alternative is a static row in the reviewer card with the scrubber as optional drill-down. Use the second. Show endpoint snapshots, a bounded suspension band, a linked action receipt as one mark, and a source-backed coverage statement. Never draw a continuous state line across the gap or interpolate an intermediate state.

In Hollingworth and Henderson’s controlled scene-rotation experiment, observers could notice a return to the initial scene after incremental changes they did not report. This supports exposing a return comparison, with limits from its laboratory visual task and participant pool ([original 2004 study](https://link.springer.com/content/pdf/10.3758/BF03194974.pdf#page=6)). Heer and Robertson found animation could improve perception when views transition over a shared data table; that does not establish useful motion where the source provides no state correspondence ([original study](https://idl.uw.edu/papers/animated-transitions)). Observable Plot’s missing-year example uses a rectangle to expose a gap rather than infer a value. Its pinned v0.6.17 `rect` source uses explicit `x1`/`x2` range channels, exercised by its matching test ([marks and example](https://observablehq.github.io/plot/features/marks), [v0.6.17 `rect` source](https://github.com/observablehq/plot/blob/v0.6.17/src/marks/rect.js), [matching `rect` test](https://github.com/observablehq/plot/blob/v0.6.17/test/marks/rect-test.js)). These ground range geometry, not timeline semantics or accessible behavior.

## Inputs and interaction

Require exact scope for each endpoint; an independently admitted suspension record with effective bounds, recorded/transaction time, scope and verifier provenance; a dependent action receipt with event time and dependency ref; and source-backed action-history coverage. Keep effective and record times distinct. If coverage is unknown, show the located receipt and say coverage is unknown. Do not imply it was the only action.

Example: A at 09:00 and A at 09:24, a suspension verified effective 09:12–09:24, and “U-1, verified receipt, 09:18.” Show “one linked action located; other action history coverage unknown.” Each reference opens only evidence authorized for that role. The card summarizes evidence; it does not adjudicate or make the action admissible. Preserve the `RUNS_REVIEW` gate and build narrower projections from those audiences’ own authorized evidence.

Keep the row static. Native links and disclosures expose the ordered endpoint, interval, action and coverage to keyboard and switch users. Include a linear text/event-list equivalent so SVG position, hatch and color convey no unique meaning. Reflow at 320 CSS pixels and 400% zoom. Avoid forced animation. Any optional nonessential highlight after an accepted changed read must settle to the same state with reduced motion. Announce one deduplicated changed summary through a polite atomic status message without moving focus. WCAG 2.2 addresses keyboard, reflow and interaction animation; W3C says status messages should not require focus movement ([WCAG 2.2](https://www.w3.org/TR/WCAG22/), [status-message guidance](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html)).

## Distinguishing experiment

Compare scrubber-led discovery with the static card within the same role, scope and authorized evidence projection. A narrower role never receives reviewer-only identifiers. Case: bookmark 09:00 A, return 09:24 A, verify S-3 effective 09:12–09:24 and linked U-1 at 09:18; action-history coverage is incomplete. Correct reading: two A endpoints, a suspension interval, one evidenced action, unknown total coverage. Neutral control: same endpoints plus an unrelated trace event; no suspension band, use marker or warning. If only action-coverage evidence is missing, keep the verified suspension and U-1 visible while count and extent remain unresolved. In a separate arm remove a suspension endpoint/interval record; withhold the complete band and report interval unresolved.

Measure interval/action recognition, false continuity, the false claim that U-1 was the only action, evidence access, and task completion with keyboard, switch, screen reader and zoomed reflow. Falsify this recommendation if the current route already exposes these typed relations, or the static summary increases false claims against the matched accessible scrubber condition. This proposed experiment has not been run on people.

## Pattern pass

Relevant risks: P02, P03, P04, P05, P08, P09, P10, P13, P37 and P38. The missing chain is a source-bound relation, projection and semantic test, not an interpolation rule. Until then, show explicit unknown coverage as a candidate explanation. No adjudication or feed backfill is proposed.
