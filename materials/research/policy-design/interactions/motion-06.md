# Motion-06 — Separate snapshot navigation from sample playback

## Decision

Keep the run-level `TemporalScrubber` manual. If PolicyOS later mounts a grounded HOP ensemble, make playback an explicit local action over identified draw IDs. HOP frame index and `validAt` must remain separate. Timeline navigation selects a requested temporal scope. HOP playback inspects a hypothetical draw within that scope. Neither interaction promotes evidence or policy status.

## Observed path

`apps/runtime-dashboard/src/app/layout/ConnectedTemporalScrubber.tsx` requests a run’s temporal range and mounts `TemporalScrubber` only after a successful settled response for that run. Dragging previews a requested scope, then commits after 150 ms through `TemporalCursorProvider.commitScope`, which updates the URL. Run timeline, lineage, quantities, and other hooks consume `committedScope`. The control shows a date, “Now,” and keyboard day, week, hour, and month steps. `nearestValidTime` returns the requested target when no in-range event point exists, so a committed scope does not prove data exists at that instant. The observed/simulated labels accompany a fixed 72% strip, not a data-derived coverage measure.

`apps/runtime-dashboard/src/shared/charts/HypotheticalOutcomePlot.tsx` accepts `SampleRealization[]` and automatically cycles `frameIndex` at 2 fps. It emphasizes one path over faint sample paths and a p10–p90 envelope, but has no user playback or frame controls. `toX` uses array position and `x` appears only in endpoint labels. The sample type has IDs and `x`/`y` points, but no evidence artifact, draw law, or time role. Reduced motion returns a `FanChart` by default.

In the searched dashboard source, `UncertaintyDisplay` permits `type="hops"`, but no non-test production call site supplies it. The HOP path is `absent/unallocated` here. Its producer and artifact binding are unestablished, so do not describe it as a wired model view.

## Evidence and scope

The first HOP study used individual draws as frames and gave readers play, pause, and step controls. It notes finite-frame sampling error and says fixed axes ease frame integration. HOPs improved bivariate and trivariate probability judgments in that study. Most univariate judgments were similar to error bars and violin plots. That supports joint-distribution inspection, not policy authority. [Hullman, Resnick, and Adar, “Hypothetical Outcome Plots,” PLOS ONE (2015), §§1 and 3.1–3.2](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0142444)

Two later experiments compared HOPs with error bars and static line ensembles for judgments about which trend better explained sampled time-series data. Observers identified the underlying trend at lower evidence levels with HOPs in that task. This does not establish causal reasoning or policy admissibility. [Kale et al., “Hypothetical Outcome Plots Help Untrained Observers Judge Trends in Ambiguous Data,” IEEE TVCG (2019)](https://idl.uw.edu/papers/hops-trends)

A separate experiment tested eight uncertainty designs, including HOPs, density, quantile dotplots, and containment intervals, with and without means. Adding means slightly biased magnitude and decision judgments. The least biased effect-size design did not yield the best decisions. Keep uncertainty visible and label its basis and task. [Kale, Kay, and Hullman, “Visual Reasoning Strategies for Effect Size Judgments and Decisions,” IEEE TVCG (2021)](https://pubmed.ncbi.nlm.nih.gov/33048681/)

Observable’s open `Scrubber` uses play/pause and a range input, with explicit autoplay, looping, and delay options. Automatic start and looping are selectable behavior. [Mike Bostock, “Scrubber,” Observable](https://observablehq.com/@mbostock/scrubber). WCAG 2.2 requires a pause, stop, or hide mechanism for qualifying automatic movement and advises disabling non-essential motion triggered by interaction or respecting reduced-motion settings. [W3C WCAG 2.2, SC 2.2.2](https://www.w3.org/WAI/WCAG22/Understanding/pause-stop-hide.html) [W3C WCAG 2.2, SC 2.3.3](https://www.w3.org/WAI/WCAG22/Understanding/animation-from-interactions.html)

## Recommendation and falsifier

Keep the current timeline manual. If chronological playback becomes a demonstrated need, extend the cursor preview path and commit once after the user pauses and selects “Use this snapshot.” Do not write each tick to the URL or invoke committed-scope consumers. Use an API-provided availability set, keep transaction time visible and stable while valid time moves, and stop at unavailable gaps rather than implying data there.

For HOP, first resolve the producer and bind draw-set identity, model/run version, snapshot scope, common x grid, draw count, and dependence structure. Start paused. Keep the fan and static ensemble visible, then add play/pause, previous/next, and a native range input labelled “draw n of N.” Stop at the final draw. Optional slow/normal speed changes dwell time only. Label the active frame as one sampled realization and keep valid and transaction times separate. Frame changes cannot change scope, claim, or authority.

For partial inputs, suppose 40 draws are expected but only 17 have a value at one shared array index. The current quantile builder computes from 17 and exposes no denominator. An interior deletion can shift later points into that index, mixing `x` values because the plot does not align or validate them. Show “17 of 40 available” and mark that band partial, or suppress it until a common grid exists. Do not fill missing draws with zero.

A distinguishing semantic test uses 40 shared draw IDs and two correlated outcomes, then removes one period from 23 draws. Play, pause, step, and speed may change only the highlighted draw. The envelope, draw-set identity, committed URL scope, and downstream policy result remain fixed, while the missing-period count stays visible. The recommendation is falsified if sample controls change scope or status, dates appear to advance when only draw ID changes, or the static view claims joint dependence it has discarded.

Pattern pass: P01 applies because no HOP producer or persisted draw artifact is established here. P05 keeps a chart projection from becoming authority. P08 separates valid time, transaction time, and sample index. P10 requires semantic checks for missing draws and x alignment, beyond a render-only check.
