# Stable Evidence Anchors After a Glance Away

Candidate research.

## Decision

Keep metric name, value, time window, source and authority state co-located; commit admitted values immediately. Numbers snap to the accepted reading. Do not flash a changed field in the current Cycle Board reader. Interruption studies suggest location cues can help resumption, but this reader discards its prior authority-bearing observation during refresh and cannot identify changed fields without a content-bound comparison. A highlight would claim more than the path knows.

## Confirmed path

The closest supported mixed-state reader is `policy-engine/apps/runtime-dashboard/src/features/runs/components/CycleBoardHealth.tsx:9::HealthSignals`, fed by `policy-engine/apps/runtime-dashboard/src/features/runs/api/useCycleBoardHealth.ts:164::useCycleBoardHealth`. The query uses `never_cache_authority`; it can refresh on invalidation but has no polling interval. `HealthSignals` keeps five metric identities in a table with value, window, source and uncertainty columns. Reported numbers use `tabular-nums` and a localized “reported” label; missing signals say “not established.” The projection limits authority to stored G1 or local owner history and prohibits campaign qualification, source verification, freshness and publication uses.

`policy-engine/apps/runtime-dashboard/src/features/runs/components/CycleBoardHealth.test.tsx:302` starts with one known-seed reading at `1 / 1` and four unavailable signals, invalidates the query, then verifies the old value disappears while loading and after a 503. Its separate Ukrainian case at line 258 reports `0 / 1` with scope and verification limits. This is a mixed update, but not a signed or unit-bearing measure. The sibling route `policy-engine/apps/runtime-dashboard/src/features/runs/routes/CycleBoardPage.tsx:39::ConfidenceLedgerRiskSpendQueryPanel` also hides its prior response while fetching, then mounts `policy-engine/apps/runtime-dashboard/src/features/runs/components/ConfidenceLedgerRiskSpend.tsx::ConfidenceLedgerRiskSpend`. Its figure is `ConditionalDeltaFigure` in `policy-engine/apps/runtime-dashboard/src/features/runs/components/ConditionalDeltaFigure.tsx:139`; `policy-engine/src/polisyos/runtime/quality/confidence_ledger_surface.py:79::ConditionalDeltaAmount` has no unit field and its rational display is unsigned. Neither reader exposes a predecessor/current field diff.

## Evidence and alternatives

Cane, Cauchard and Weger interrupted reading with spoken news and tracked gaze. A visual cue marking the interruption location aided resumption in Experiment 2. This supports location anchors, with uncertain transfer to numeric evidence tables. [Cane et al., 2012](https://doi.org/10.1080/17470218.2012.656666)

Lleras, Rensink and Enns found that rapid search resumption survived distractor relocation but broke when response-relevant target features changed. Sign, unit and authority are response-relevant here. Keep them together and replace an accepted field atomically rather than animating digits. [Lleras et al., 2007](https://doi.org/10.3758/BF03193936)

Cue strength matters. In a 44-student resource-allocation task, Trafton, Altmann and Brock found a red arrow improved resumption; a cursor did no better than no cue. EyeBookmark found faster resumption for block and sentence highlights in a nine-person pilot, but its 13-person follow-up found no significant eye-movement differences. Neither tests signed-value or authority recovery. [Trafton et al., 2005](https://gregtrafton.com/papers/trafton.hfes05_0.pdf), [Jo et al., CHI 2015](https://doi.org/10.1145/2702123.2702340)

A CHI study of moving tablet maps found many updates went unnoticed even when instant; gradual changes were harder to detect. The moving-device task differs from this dashboard but argues against tweening a critical value. AG Grid’s open-source `CellFlashService.flashCell` marks changed cells with flash and fade phases, and its update demo exposes duration controls. That is an implementation example, not evidence of recovery benefit or fit for authority-bearing data. [Brock et al., CHI 2018](https://www.pokristensson.com/pubs/BrockEtAlCHI2018.pdf), [AG Grid source](https://github.com/ag-grid/ag-grid/blob/latest/packages/ag-grid-community/src/rendering/cell/cellFlashService.ts), [AG Grid change example](https://www.ag-grid.com/react-data-grid/change-cell-renderers/)

Keep row identity and column order, display each accepted reading immediately, and preserve textual status. Allow locale and zoom reflow. Reuse the table rather than adding shared motion or number tokens. A future static field cue is testable only if producer and consumer bind prior and current observations to the same metric and scope. It must not imply authority. The product motion rule already requires numbers to snap; any cue would need an owner, lifecycle and semantic test.

## Distinguishing replay

Replay the mixed fixture with one reported `1 / 1` row and four `not established` rows. After a glance away, invalidate the query and require the old value to disappear. In a success branch, commit `0 / 1` for that metric while the other four stay unavailable; in a separate branch, return 503. Compare current layout with a variant that preserves the row and value slot through each state. Only with a content-bound diff, compare no cue with one static, non-color-only outline; never derive it from retained stale data.

Check row/value/status association at 100% and 200% zoom and in English and Ukrainian. Text may wrap, but labels remain attached to value, source and uncertainty. As a negative control, change only source or observation time; the number must not be marked as changed. Preserve table headers, keyboard navigation and non-focus-stealing status. A screenshot alone cannot show recovery.

**Pattern pass.** `P04` keeps loading, reported, not-established and failed states distinct. `P05` prevents emphasis from implying authority. `P10` requires semantic evidence; `P13` and `P27` favor the current owner. A new cue would be `semantic_test_missing` until its semantic replay exists; no replay or study was run. Falsify stable anchors if a value moves away from its label after update or zoom. Falsify a cue if wrong-sign, wrong-unit or wrong-authority readings increase, or unchanged values are marked after provenance-only changes.

**Practical consequence.** Keep stable semantic anchors and instant accepted values; leave transient emphasis out until an admitted field diff exists. The evidence does not yet show that a cue improves recovery of PolicyOS numeric authority.
