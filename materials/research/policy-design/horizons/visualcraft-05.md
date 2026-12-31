# A Quiet, Aligned Placeholder for the Cycle-Board Health Readout

*Candidate research.*

## Decision

When the main Cycle Board is ready while its independent health readout is pending, what should that card show? Use a reserved five-row table layout and a concise localized status. Reveal static row shapes only if the request remains pending at 300 ms. Clear the status as soon as a valid readout or explicit error arrives. Treat 300 ms as a replay candidate, not an established PolicyOS threshold.

## Confirmed path and boundary

`policy-engine/apps/runtime-dashboard/src/features/runs/routes/CycleBoardPage.tsx::AuthorizedCycleBoardPage` mounts `CycleBoardQueryPanel`, `CycleBoardHealth`, and `ConfidenceLedgerRiskSpendQueryPanel` as separate surfaces. The health fetch does not hold the main report. With the main packet ready, `CycleBoard.tsx::CycleBoard` exposes a keyboard-operable “Export packet” action while health data is pending.

`useCycleBoardHealth` uses the key `["governed-projection", "cycle-board-health"]` with `never_cache_authority`. That policy forbids retained and placeholder data. `CycleBoardHealth` treats `isLoading` and `isFetching` as waiting, hides any old `query.data`, and renders a skeleton. A paused or failed request renders `EmptyState`. An accepted response renders five signals, including reported measurements and explicit `not_established` rows. Its authority is limited to a stored G1 report readout or local owner history. The packet prohibits campaign qualification, source verification, freshness, causal interpretation, closeout, and publication uses. A placeholder describes transport state only.

The current `PanelSkeleton rows={5}` adds an inner panel, title and subtitle bars, then five full-width bars. Ready content has a scope line, two metadata columns, and a five-column table. `SkeletonBlock` uses `bg-muted/60` and `animate-pulse`. Normal motion still pulses, while `docs/brand/MOTION.md` specifies static skeletons and bans shimmer. The localized “Loading system health” status is hidden inside the same `Card aria-busy` subtree. WAI-ARIA allows assistive technology to defer changes owned by a busy element. `CycleBoardHealth.test.tsx` covers a mixed five-signal response and verifies that a same-key refresh hides a previous `1 / 1` value before a 503. It does not exercise a delayed cue or status announcement.

## Alternatives and evidence

Keeping the generic animated `PanelSkeleton` reuses one primitive and gives an immediate cue. Its bars suggest a different card, and its pulse conflicts with the motion rule. A text-only placeholder uses less visual weight but leaves the data area without a structure cue during a longer wait.

A quiet, delayed table-shaped placeholder better fits this readout. Primer React’s `SkeletonBox` at commit `838859d` returns `null` until a timer, supports 300 ms and 1000 ms delays, and accepts width and height. Its CSS permits a looping shimmer for `prefers-reduced-motion: no-preference`; PolicyOS’s static rule should control here. Primer’s timer does not reserve layout by itself. [Primer React `SkeletonBox` source](https://github.com/primer/react/blob/838859d/packages/react/src/Skeleton/SkeletonBox.tsx#L297-L350) · [Primer React skeleton CSS](https://github.com/primer/react/blob/838859d/packages/react/src/Skeleton/SkeletonBox.module.css#L251-L274).

Mejtoft, Långström and Söderström tested 14 people on a fictional news site with 2.75-second waits. Spinner users found the first article slightly faster on average, 13.60 versus 15.01 seconds, without a significant timing difference, p=.69. Perceived speed also had no significant difference, p=.16. The small first-visit study does not establish that skeletons make this operator readout feel faster. [ECCE ’18 study, DOI 10.1145/3232078.3232086](https://doi.org/10.1145/3232078.3232086).

## Interaction and replay

Keep the outer card and heading. Reserve five row slots at mount so a delayed reveal does not move the report or neighboring panels. If still pending at 300 ms, show muted header and cell shapes aligned to the final columns, plus space for the scope and metadata. Use `bg-muted/60`, `border-border`, and the existing `--radius-panel`. Set these local skeleton blocks to no animation. The final table replaces them immediately without a fade.

Keep an empty `role="status"` region outside the busy data slot. After the delay, populate it with localized copy such as “Loading the cycle-board health readout.” Mark only the data slot busy and keep shapes `aria-hidden`. WAI-ARIA defines `status` as polite and says `aria-busy` may defer descendant changes. WCAG 2.2 SC 4.1.3 requires status messages to be available without focus movement. Clear pending text on success, including partial success, or update it to the localized unavailable message on failure. Keep previous table values hidden during refresh. [WAI-ARIA 1.2 `aria-busy`](https://www.w3.org/TR/wai-aria-1.2/#aria-busy) · [WAI-ARIA 1.2 `status`](https://www.w3.org/TR/wai-aria-1.2/#status) · [WCAG 2.2 SC 4.1.3](https://www.w3.org/TR/WCAG22/#status-messages).

Replay 0, 150, 299, 301, and 900 ms responses. The skeleton should not paint for the first three timings, then stay static at 301 and 900 ms. After 900 ms, return one reported `1 / 1` search signal with four `not_established` rows and verify the real table replaces the placeholder. Return a 503 in a separate run and verify the unavailable state with no old value. Inspect layout shift in neighboring panels, computed animation, accessibility-tree status location, and focus. As a negative control, hold the health response while exporting the already loaded Cycle Board packet by keyboard. The action and packet must remain unchanged. Toggle reduced motion and verify the same geometry and values. I did not run this replay or an assistive-technology session.

**Pattern pass.** P04 separates loading, partial success, and failure. P05 keeps the readout inside its declared authority. P10 requires timing, accessibility, and action checks beyond a marker. P13 and P27 keep repair local to `CycleBoardHealth` and existing Atlas primitives. The remaining label is `semantic_test_missing` for delayed reveal and status behavior. Falsify the recommendation if delay creates more shift than an immediate static table placeholder or fails to expose pending state with focus elsewhere.
