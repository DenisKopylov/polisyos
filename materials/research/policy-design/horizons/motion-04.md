# Motion 04: uncertainty comparison after interruption on narrow screens

## Decision

Use two static interval rows on one declared numerical scale when the producer supplies the same comparison signature for both estimates. Keep the outcome, population, contrast, estimand, time window, unit, interval level, source, and status visible with the estimates. An optional user-controlled focus toggle may emphasize one row at a time, but both rows and exact values remain available. Do not autoplay or tween interval geometry.

When the comparison signatures differ or are unknown, preserve the two separately titled scales and mark the pair “not comparable” for the stated question. A shared pixel axis must not imply a shared estimand. This distinction matters more than the mobile layout: a chart can aid visual comparison only after the producer has established what is being compared. Labels inferred from chart text are not a semantic binding.

## Current product anchor

The closest mounted interval surface is `RunDetailLayout.tsx`, which renders one `primaryInterval` with its semantics, interval level, method, source, unit, and an `UncertaintyBand`. `MetricsPanel.tsx` renders an uncertainty band for each metric. Neither is a mounted paired effect comparison.

`EffectComparisonForest.tsx` is defined but has no non-test production caller. Its two `ForestPlot` calls independently derive padded ranges. `ForestPlot.tsx` currently has no explicit domain input, and `EffectEstimate` has no typed unit, population, outcome, estimand, time, or pairing signature. The plot also renders endpoint ticks and an exact accessible table. So unequal numerical scales are a risk for visual inference, not evidence that the current surface hides the values. The existing comparison is implemented but not orchestrated; its matched-comparison bridge and semantic test are missing.

## Candidate contrast and reference answers

For a matched-signature control, show:

- A: missed visits avoided per 100 eligible adults over six months, estimate (+0.4), 95% interval ([+0.1,+0.7]).
- B: the same outcome, population, contrast, estimand, window, and unit, estimate (+0.6), 95% interval ([+0.3,+0.9]).

On the shared scale the reference answer is that B's point estimate is greater by (0.2) avoided visits per 100 eligible adults. The intervals overlap; that fact alone does not settle a hypothesis test or establish that the effects are equivalent.

For a semantic negative control, show identical numeric intervals for both rows, (+0.4 [ +0.1,+0.7]), while A is intention-to-treat among all eligible people and B is as-treated among service users. If the question is the effect of offering the policy to all eligible people, A answers that question. B is “not comparable” without a grounded transport link. Matching marginal intervals do not establish matching estimands or person-level pairing.

A scale trap isolates alignment from estimand matching. If one independent plot spans ([0.1,0.7]), 15% padding yields ([0.01,0.79]); another spanning ([1,7]) yields ([0.1,7.9]). Each interval occupies (0.6/0.78=6/7.8), about 77% of its plot width, and estimates (0.4) and (4) both land at the center. Equal-looking marks therefore encode different magnitudes. Existing endpoint ticks and tables should let a careful reader recover the values. The test is whether layout makes readers mistakenly treat the scales as shared, not whether the values are literally hidden.

## Evidence and limits

Brehmer et al. compared animated trends with small multiples on mobile phones across nine tasks. Small multiples were faster on seven tasks and generally retained accuracy; animation increased confidence. The authors excluded nine trials with browser focus loss, so the result does not answer whether either display supports memory after interruption. Their trend tasks also are not interval judgments. [Study and methods](https://www.microsoft.com/en-us/research/wp-content/uploads/2020/02/TrendVisOnMobilePhones-InfoVis2019.pdf#page=5)

Kale, Kay, and Hullman found that means modestly but reliably biased effect-size judgments, and that the format best for effect-size judgments differed from the format best for decisions. This supports testing a pixel-proximity shortcut separately from a decision answer. [Study](https://idl.cs.washington.edu/files/2021-EffectSizeJudgments-VIS.pdf) Ondov et al. found arrangement and animation benefits depended on the comparison task: animation helped maximum-difference judgments, while mirrored small multiples helped correlation judgments. Their controlled primitive displays do not validate interval charts. [Study](https://www.cs.au.dk/~elm/pdf/face2face.pdf)

Bae and Luck found that a visual discrimination interruption made a remembered orientation less precise and more categorical; an auditory interruption had little effect in their task. This motivates checking what readers retain after a visual interruption, but does not predict chart-memory accuracy. [Study](https://pmc.ncbi.nlm.nih.gov/articles/PMC6358517/)

As an implementation precedent, Recharts v2.15.4 defaults an X axis to automatic scaling, while its XAxis tests exercise explicit numeric domains such as `[40, 140]`. That demonstrates a configurable axis mechanism, not evidence for a perceptual benefit. [Function](https://github.com/recharts/recharts/blob/v2.15.4/src/cartesian/XAxis.tsx) · [test](https://github.com/recharts/recharts/blob/v2.15.4/test/cartesian/XAxis.spec.tsx#L184-L195)

## Discriminator and falsifier

A future controlled evaluation can compare a static two-row view with a user-controlled A/B emphasis toggle on the same fixed axis. Keep dimensions, labels, values, source, status, and exact-value access identical; counterbalance order; insert a short neutral interruption; ask for point ordering, bounds, and whether the estimands answer the same question. Record false equivalence separately from numeric recall. No human study was run for this note.

A rival explanation is that any static-view advantage comes from the label and pixel area available at once, while a toggle's larger focused row improves legibility. Hold the plot dimensions and visible metadata constant to separate memory from area. A useful negative control is mode-only change: it must not alter values, status, authority, or comparability. Dropping an estimand binding must change the pair to “not comparable,” even when numbers are identical.

The proposal is falsified if an already mounted, producer-bound consumer supplies these comparison signatures and an equally sized, controlled post-interruption evaluation shows the toggle is just as accurate without extra false-equivalence errors. Pattern pass: P01/P02 (producer and orchestration), P03 (semantic surface), P04/P05 (status and authority), P08 (time roles), P10 (semantic adequacy), P13 (reuse cost), and P38 (axis-scale proxy). Current state: `EffectComparisonForest` is `implemented_but_not_orchestrated`; the semantic comparison bridge is `bridge_missing`, and the comparison test is `semantic_test_missing`.
