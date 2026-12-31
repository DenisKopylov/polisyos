# Keep effect axes fixed across matched causal corrections

*Candidate research.*

## Decision

Compare a correction only after a producer persists a revised candidate report bound to the corrected graph revision. When outcome definition, unit and conversion, population, time support, treatment contrast, and estimand match, show a static before/after pair on one declared shared domain with exact values and interval semantics in a table. Label changed model, method, source, and report identities. If quantity meaning or scope changed or is unknown, use separate results without mark continuity. If a matched pair needs a wider domain, disclose it before redrawing values. The motion rule prohibits tweening data geometry.

## Confirmed path and gap

In `CausalTab.tsx`, `CausalTabContent` edits and persists `draftGraph`; `MethodVisualization` receives existing `draftGraph.methodData`, which an edge edit does not recompute. Separately, `CandidateCausalReportSummary` reads the selected `scientist.decision_packet` through `useArtifactContent` and renders its `selectedBasis`. The projection is descriptive candidate only, with currentness and active time scope not established. A graph edit therefore produces no paired new estimate.

`GradedErrorBar.tsx` and `ForestPlot.tsx` recompute domains from each estimate set with 15% padding. `ForestPlot` has no domain prop. `EffectComparisonForest.tsx` gives base and target separate plots, but has no production caller. These static SVGs use light/dark `--chart-*` tokens and have no motion or reduced-motion props. `docs/brand/MOTION.md` forbids data geometry and bounds from tweening; global CSS makes transitions instant under reduced motion. This is a scale-comparison risk, not a verified correction defect.

## Evidence and limits

Heer and Robertson’s two experiments used 24 chart-familiar participants. In Experiment 2, staging axis rescale before value change did not significantly beat direct animation for scatterplots or grouped bars. Rescaling increased “unknown” responses, and one short scatterplot sequence had higher tracking error under staging. These chart tasks do not establish an effect for causal model correction. [The original 2007 study](https://idl.cs.washington.edu/files/2007-AnimatedTransitions-InfoVis.pdf)

Robertson and colleagues compared animated trends with static traces and small multiples. In analysis, small multiples were more accurate and both static views were faster. Animation was faster in a presentation condition but made more errors. The task tracked country bubbles over time, not causal estimates. [Their 2008 experiment](https://faculty.cc.gatech.edu/~stasko/papers/infovis08-anim.pdf) supports inspectable analysis, not a universal motion ban.

Gemini separates axes, marks, and legends into transition operations. Its study with eight experienced developers measured authoring coverage, not end-user estimate accuracy. Gemini² recommends scale and encoding changes together when they form one field change. Its 50-person study ranked stages by preference, with several nonsignificant differences. Neither system binds a semantic match between model revisions. [Gemini](https://idl.uw.edu/papers/gemini) · [Gemini²](https://idl.cs.washington.edu/files/2021-Gemini2-VIS.pdf)

Kale, Kay, and Hullman found that adding means to uncertainty displays can bias magnitude judgments and decisions, with different displays best for each task. Keep interval semantics beside the point estimate. Their experiment did not test updates. [Effect-size judgments and decisions](https://idl.uw.edu/papers/effect-size-judgments)

Pinned Recharts 2.15.4 sets `XAxis` to category and automatic scale by default. Matching tests exercise numeric and explicit fixed domains. The current candidate scalar chart is handwritten SVG. [Versioned source](https://raw.githubusercontent.com/recharts/recharts/v2.15.4/src/cartesian/XAxis.tsx) · [matching tests](https://raw.githubusercontent.com/recharts/recharts/v2.15.4/test/cartesian/XAxis.spec.tsx)

## Proposed interaction and discriminator

A synthetic same-quantity pair illustrates scale drift. Revision A reports 0.02 with 95% interval [0.00, 0.04]. Revision B reports 0.06 with [0.04, 0.08]. Current per-chart padding centers both estimates, hiding the 0.04-unit shift. A shared domain of [-0.02, 0.10] places them at 33% and 67% of plot width. If an owner-bound 0.05 threshold exists, it stays fixed while the interval relation changes. The chart establishes no threshold or recommendation.

Load packet A and graph revision A, edit one edge, and keep A’s estimate labeled with A because no new report exists. After a producer persists packet B for the edited revision, compare only when the quantity signature matches. Show report refs, values, interval semantics, unit, population, time support, method, and source freshness. A keyboard action opens the same comparison; one status announces the completed candidate update and a table gives exact values. A changed unit, scale factor, population, or time scope gets a separate labeled result. If the new point has no interval or has stale source, mark it partial and stale without inheriting A’s interval. Under reduced motion, the same final chart and table appear immediately, following [WAI technique C39](https://www.w3.org/WAI/WCAG22/Techniques/css/C39.html).

As a negative control, rename or reorder nodes without changing producer inputs. Estimate, interval, report ref, and domain must stay unchanged. A unit-only change should read as mapping or scope change. A task study could falsify the static recommendation if a staged axis-only transition reduces wrong effect-versus-scale readings without increasing false matches or hiding interval changes. No experiment or product test was run.

## Pattern pass

P01/P02 identify the missing correction-to-producer bridge as `bridge_missing`. P03 identifies the paired comparison surface as `surface_missing`. P04/P07/P08 require composed partial, stale, version, and time states. P05 keeps the plot candidate-only. P10 requires the mixed-input semantic test, currently `semantic_test_missing`. Reuse the existing report and chart owners after binding each persisted result to its exact graph revision and quantity signature.
