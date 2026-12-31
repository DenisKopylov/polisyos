# Interrupted chart motion can invent an observation

Candidate research. Decision: should live dashboard refreshes interpolate chart marks, or replace the snapshot and accent only the same identified record? Recommend a static step for run-status counts and the recent-run duration chart. Motion is defensible only when old and new marks share a resolved identity and basis. These marks summarize sampled records, so the path between snapshots is not itself an observation.

## Confirmed path

`policy-engine/apps/runtime-dashboard/src/features/dashboard/routes/DashboardPage.tsx:325 :: DashboardStatusChartContent` groups the 24-run sample by `run.status` and renders an animated Recharts `Bar`. `policy-engine/apps/runtime-dashboard/src/features/runs/domain/status.ts:32 :: groupRunsByStatus` sorts categories by count, so their array positions can change. `DashboardPage.tsx:386 :: DashboardDurationTrendContent` takes up to eight finite durations, labels points with the last four characters of each `run_id`, and renders an animated monotone `Line` on an ordinal ID axis. Both charts appear in the default dashboard at `DashboardPage.tsx:699` and are available as widgets. Each disables animation only when reduced motion is preferred.

`policy-engine/pnpm-lock.yaml:5752` pins Recharts 2.15.4. In that exact source, `Bar` interpolates previous and next geometry by array index while retaining the new entry's other fields; its default is 400 ms. `Line` maps previous points to current positions by index and array-length ratio, not by `run_id`; its default is 1500 ms. Neither chart supplies a stable mark mapping. A sorted status group can animate from the old category at the same rank, and a prepended run can move a new duration from a different run's coordinates. The code path is confirmed; user interpretation remains an inference. ([Recharts 2.15.4 Bar source](https://github.com/recharts/recharts/blob/v2.15.4/src/cartesian/Bar.tsx) and [Line source](https://github.com/recharts/recharts/blob/v2.15.4/src/cartesian/Line.tsx))

`policy-engine/apps/runtime-dashboard/src/api/validators.ts:5878 :: runSummarySchema` carries optional `decision_validity_status` and `run_terminality`, but both chart projections omit them. Stale or review-required runs could therefore mix with active ones without per-point disclosure; this is a projection limit, not a claim about a live response. `PipelineProgressViz` is only defined/exported, `AnimatedNumber` only defined/exported and tested, and `AnimatedProgress` is only called by that unmounted pipeline component. If that primitive is wired later, it exposes the target `aria-valuenow` while its fill moves from zero; WAI-ARIA defines that property as the current range value and says to omit it when unknown. ([WAI-ARIA 1.2](https://www.w3.org/TR/wai-aria-1.2/#aria-valuenow))

## Evidence and choice

Heer and Robertson's controlled studies found animation improved tracking and some change-estimation tasks over equivalent static views. Their marks came from a shared data table and represented corresponding objects. They did not test live sample replacement, category reorder, stale basis, or interruption. This supports motion where identity correspondence is real, not a generic case for interpolation. ([Heer and Robertson, Animated Transitions in Statistical Data Graphics, InfoVis 2007](https://idl.uw.edu/papers/animated-transitions))

Tversky, Morrison, and Betrancourt's review warns that animation comparisons often give the moving view extra information, that fast or complex motion is hard to apprehend, and that many processes are conceived as discrete steps. This cautions against animating counts; it does not show all motion harms comprehension. ([Tversky et al., Animation: can it facilitate?, 2002](https://doi.org/10.1006/ijhc.2002.1017))

Option A retains interpolation only for stable IDs, units, scope, source basis, and one-to-one point mapping. Missing IDs, reordered categories, changed scope, stale inputs, or retargeting before settle snap to the new endpoint.

Option B immediately replaces the snapshot and gives a short outline or label only to a changed run with the same stable ID. New, removed, stale, and unavailable IDs are labeled as such, never morphed into another record. Recommend B for these charts. Keep run lifecycle, evidence validity, and publishability distinct; visual motion confers no authority.

## Deterministic oracle

Inject 24 summaries: A has 14 running, 7 completed, 3 failed; B swaps the last two counts, changing sort order; C restores A's counts and final bar screenshot but uses different run IDs and includes one `decision_validity_status=stale`. Inject B then C within 400 ms. Separately prepend a run and drop the oldest during the 1500 ms line transition. Step a browser animation clock at start, midpoint, retarget, cancellation, and settle; compare SVG geometry and line paths with the admitted snapshots and IDs.

At each frame, hover the visible mark and capture tooltip, active category, and AX tree. A tooltip cannot announce a target count while the mark shows a different count. A keyboard-reachable text/table summary should equal the committed snapshot, retain run identity and stale/review status, and never announce interpolated frames. The current chart components do not render that exact-value table. Keep endpoint values, labels, and source fields identical across treatments. A and C's status-chart screenshots should match even though the transition history differs.

A separate, unrun comprehension check could ask which status changed, which run a hovered mark denotes, and whether an intermediate count was reported. Reverse the recommendation for a stable-ID path if motion beats the static counterpart on exact comprehension while pointer and AX outputs remain equivalent to committed data. Keep the static recommendation if animation creates a false category/run relation or any pointer/AX divergence.

## Pattern pass

P04 keeps run status distinct from validity; P05 bounds the chart as descriptive; P08 requires actual temporal meaning for a run sequence; P10 requires semantic frame, pointer, and accessible-output checks. The missing relation is stable identity-to-identity transition binding. Refresh/cancel semantics remain `semantic_test_missing`; an exact accessible-value surface is `surface_missing`. `charts-08.md` covers simulated-time paths; this case covers interrupted transitions of mounted run summaries with identical final bars.

Practical consequence: keep chart marks discrete and accent only changed records with resolved identity. Reconsider interpolation after stable basis mapping passes the midpoint pointer and AX oracle.
