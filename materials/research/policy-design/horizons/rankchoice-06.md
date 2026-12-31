# Same paired draws need an order-invariant decision summary

## Decision

Should HOP order change a rank from paired draws? Keep playback diagnostic and bind choice to the full paired set and an authorized rule. Compare it with a static summary before exposing HOP to reviewers. This extends `interactions/motion-06.md`. Unlike `followup.md`’s TOPSIS example, alternatives and rule stay fixed.

## Confirmed local path

`apps/runtime-dashboard/src/shared/charts/HypotheticalOutcomePlot.tsx::HypotheticalOutcomePlot` cycles array index from zero every 500 ms modulo sample count, highlighting that sample. With complete common x grids, `buildFanData` sorts y values per position, so its envelope is permutation invariant. The highlight is not. `linePath` and `toX` use point position, with endpoint labels from sample zero. A missing interior point shifts later values and changes an envelope with no per-point denominator. `SampleRealization` has id and points but no draw-set or paired-comparator binding.

The `role="img"` label gives chart name, point count, and range. The test covers rendering and reduced-motion fallback. `UncertaintyDisplay` allows `type="hops"`, but no production site uses it. The widget is `implemented_but_not_orchestrated`; paired producer and bridge are unestablished. `MonteCarloDrawOutcomeLedger` stores inputs and success/failure indices, not numeric output paths. Order coverage is `semantic_test_missing`. `MOTION.md` separately specifies a reduced-motion render with all paths, while the component returns `FanChart` or an optional last-point `QuantileDotplot`.

## Evidence and limit

I read the full HOP paper’s sampling, frame-rate, and extension sections, the 2019 paper’s abstract and results, and the 2021 paper’s abstract and decision results. I checked the Brehmer abstract only. Hullman, Resnick, and Adar describe finite-frame sampling error, use 400 ms frames with pause, step, and frame numbers, and leave draw ordering for future study. They report random order and propose minimizing frame changes or counterbalancing. They did not test same-set order effects. [Hullman et al., “Hypothetical Outcome Plots,” PLOS ONE (2015), §§1, 6.2–6.5](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0142444)

Two HOP experiments found more accurate ambiguous-trend judgments at lower evidence levels than static aggregates for their time-series task, without permuting a fixed draw set. [Kale et al., “Hypothetical Outcome Plots Help Untrained Observers Judge Trends in Ambiguous Data” (2019)](https://idl.uw.edu/papers/hops-trends) A later HOP-inclusive study found that adding means could bias magnitude estimates and decisions, without isolating order. [Kale, Kay, and Hullman, “Visual Reasoning Strategies for Effect Size Judgments and Decisions” (2021)](https://idl.uw.edu/papers/effect-size-judgments)

Brehmer et al. report small multiples were faster than animation on phones, with task-dependent accuracy. Their trend task did not reorder HOPs. [Brehmer et al. (2020)](https://arxiv.org/abs/1907.03919)

## Distinguishing case

Use 40 paired draws at one decision horizon. Let Δ = outcome(A) − outcome(B). The set has 26 values of +2 and 14 of −3. Mean is +0.25, 65% favor A, and 35% favor B. A synthetic rule selects A when mean Δ is positive and loss share is at most 40%. The full-set reference selects A. This fixture rule is not a PolicyOS value judgment.

Preserving pair ids and x values, compare 14 losses then 26 gains, 26 gains then 14 losses, and 14 loss/gain pairs followed by 12 gains. At frame 20, the first prefix has 14 losses, mean −1.5, and 70% losses. The second has 20 gains and no losses. The interleaved prefix has 10 of each, mean −0.5, and 50% losses. All 40 frames yield the same reference choice. Ask for choice after frames 20 and 40 against a full-set static summary. Hold frame count fixed at 250, 500, and 1,000 ms dwell. Analyze fixed-time exposure separately because dwell changes frame count.

Test a path task beyond terminal statistics. Give 13 final-gain draws an interim value of −4, 13 an interim +1, and all 14 final-loss draws an interim −1. Ask how many cross below −2 and finish above zero. Ground truth is 13/40. Compare playback with a full-set static paired-path summary. Playback earns a place only if it helps this task beyond that summary, full-cycle choices match the benchmark, and mid-cycle interruption stays visibly partial.

For partial input, mark 7/40 pairs unavailable, with 4 missing gains and 3 missing losses. The 33 observed pairs have 22 gains and 11 losses, mean +0.333 and loss share 33.3%. If all missing pairs were losses, the full-set share would be 45%, crossing the threshold. Show `33/40 available`, retain unmatched ids, and keep the full-set choice limited. Never fill missing values with zero or pair rows by position.

The negative control permutes presentation order alone. Full-set statistics, rule, and machine choice stay fixed. For screen readers, expose the static summary and paired-draw table. If playback remains, start paused, label draw `n of N`, support keyboard play/pause and step, and stop at N. WCAG 2.2 SC 2.2.2 calls for pause, stop, hide, or update-rate control for qualifying automatic movement. The 2 Hz loop has none outside the reduced-motion branch. [W3C WCAG 2.2, SC 2.2.2](https://www.w3.org/TR/WCAG22/#pause-stop-hide) Observable’s open `Scrubber` is a code precedent for play/pause, range input, and explicit autoplay, loop, and delay options. [Mike Bostock, “Scrubber”](https://observablehq.com/@mbostock/scrubber)

The reader study was not run and involved no participants. Existing HOP results establish neither PolicyOS choice effects nor accessibility adequacy. If playback helps path inspection and preserves the full-set choice through complete cycles and interruptions, keep it as optional inspection with recorded presentation order. Preserve sampler order when it carries dependence; use a reproducible display permutation when it does not. A frame cannot establish admissibility or publication authority. P01/P03 identify missing producer and decision surface, P05 protects authority, P08 separates draw index from time, P10 requires semantic checks, and P13 keeps verification proportional.
