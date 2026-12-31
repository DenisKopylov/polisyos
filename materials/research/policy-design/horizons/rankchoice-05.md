# Keep the quantile plot, but require a frequency witness for rare harm

**Candidate research.**

## Decision

Keep `QuantileDotplot` for distribution browsing. When a named severe event is judged against a threshold finer than the plot’s probability grid, the dots cannot carry the comparison alone. Keep the plot as context and add a static event-frequency row. If the measure or threshold is unavailable, stale, or incomparable, withhold the scoped recommendation. Only the rule issuer can impose a hold.

At the default 20 dots, each dot represents about 5 percentage points of rank. Midpoint quantiles run from 0.025 to 0.975, so a severe upper-tail mass below 2.5% can leave no severe dot.

## Observed path and closest owner

`policy-engine/apps/runtime-dashboard/src/shared/charts/QuantileDotplot.tsx:7-14` accepts numeric samples and an optional bin count. `buildQuantileDots` at lines 42-73 creates midpoint quantiles. The chart at lines 124-132 is one `role="img"`; its accessible name gives sample count, minimum, maximum, and median, not an event count or threshold relation. Empty input says “No samples available” at lines 86-101.

`policy-engine/apps/runtime-dashboard/src/shared/charts/QuantileDotplot.test.tsx:16-34` checks dot count, a tail flag, and a broad label. The story at `policy-engine/apps/runtime-dashboard/src/shared/charts/QuantileDotplot.stories.tsx:8-14` uses VAT multipliers. A bounded dashboard search found no production route call. `UncertaintyDisplay` exposes the branch but has no caller. Its sibling `FrequencyDots` receives rounded confidence at `policy-engine/apps/runtime-dashboard/src/shared/charts/UncertaintyDisplay.tsx:63,155`, so it is not an event-rate fallback.

Nearby, `policy-engine/src/polisyos/foundry/methods/catalog/causal/density_ratio.py::_tail_risk_result` uses baseline-quantile cutoffs (default q=.90/.95) over binned support. `policy-engine/src/polisyos/scientist/nodes/builtins/simulate/run_distributional_analysis.py:555-569` persists an income ref, but `policy-engine/src/polisyos/scientist/governance/accountability.py::_build_risk_summary` consumes `GovernanceAccountabilityInput.tail_risk_summary`, with no production bridge from the persisted ref found. The reachable `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/simulation/DistributionalHistogramPreview.tsx:222-250` offers a static table/status pattern. It is descriptive and lacks a named harm threshold.

## Evidence and alternatives

Kay et al.’s bus study found quantile dots improved probability-estimate precision over density plots. Fernandes et al. found better bus-catching decisions with 20- and 50-outcome dotplots and CDFs. Keep the plot for ordinary tasks. These studies do not test rare severe harms or sub-percent thresholds. [Kay et al., “When (ish) is My Bus?”, CHI 2016](https://users.eecs.northwestern.edu/~jhullman/busUncertaintyVis.pdf) · [Fernandes et al., “Uncertainty Displays Using Quantile Dotplots or CDFs Improve Transit Decision-Making,” CHI 2018](https://users.eecs.northwestern.edu/~jhullman/pn1957-fernandes.pdf)

A preregistered effect-size study found the display least biased for magnitude estimates was not necessarily least biased for decisions, supporting tests of the actual threshold task. [Kale, Kay, and Hullman, “Visual Reasoning Strategies for Effect Size Judgments and Decisions,” IEEE TVCG 2021](https://www.hullmanlab.northwestern.edu/assets/papers/2020-vis-effect-size-judgements.pdf)

The OSS function `ggdist::compute_slab_dots` accepts a quantile count and uses midpoint probabilities. Its `stat_dots(quantiles = 100)` example gives about 1 percentage point per dot. More dots can reveal a 1% tail, but do not bind event identity, denominator, or threshold. [ggdist source at commit 17c4698](https://github.com/mjskay/ggdist/blob/17c4698f3cf3b2d1a258edf0b144740849ed4ca6/R/stat_dotsinterval.R#L507-L618) · [ggdist `stat_dots` example and docs](https://mjskay.github.io/ggdist/reference/stat_dots.html)

CDC’s 2026 guidance recommends absolute natural frequencies, consistent denominators, and visuals that supplement numerical risk information. It supports a visible count row. [CDC, “Use and Explain Numbers Clearly,” Public Health Risk Communication](https://www.cdc.gov/public-health-risk-communication/php/about/understanding-and-applying-risk-communication-principles.html)

## Exact case and display

Take 10,000 equally weighted model runs for one named first-year rollout and population. Let severity `S=1` mean at least one fatal injury and define event `H` as `S >= 1`. A finite distribution with 9,900 runs at `S=0` and 100 at `S=1` gives model-implied `P(H)=100/10,000=1%`. An illustrative ceiling of 0.5% is 50/10,000, so a binding rule would reject this candidate. With 20 bins, the last quantile is 0.975 while severe ranks start at 0.99. Every dot is zero. The maximum label is 1, but it does not show frequency.

Keep a static accessible row visible without hover. Name the harm, population, and time window, then show `100 / 10,000 model runs (1.00%)`, `ceiling 50 / 10,000 (0.50%)`, their relation, and the bound source/version. Provide table text because the chart has a single image label. Expert detail should expose weighting, dependence, and model limits. Public copy retains the simulation denominator. Only admitted evidence and rule authority support policy claims.

Empty input is not measured. `0 / 10,000` means zero observed in those runs, not true zero. Under independent binomial sampling, zero hits in 10,000 still has an approximate one-sided 95% upper bound of 0.03%. A structural model can state an exact model-implied zero only within its declared scope. None establishes zero real-world risk.

## Acceptance signal

More dots or a threshold-focused CDF can expose some tails, but a 100-dot grid still has about 1% resolution. The current fixed-height SVG may need a new layout. Prefer the static row with the overview. Test 50/10,000 at the ceiling, 51/10,000 above it, and 100/10,000 with no severe dots at 20 bins. Missing event identity or empty samples must leave the comparison not established. Zero observed must stay distinct from structural zero. As an unchanged negative control, shift the 9,900 non-harm severities from 0 to 0.25 while preserving the event cutoff `S >= 1`, event flags, denominator, threshold, and scope. Frequency and policy status must stay unchanged. Tests were not run.

Pattern pass: P03 requires a visible multi-audience projection, P04 separates unavailable, observed-zero, and model-zero, P05 keeps the display from becoming authority, P08 binds horizon and rule vintage, and P10 requires a threshold-specific semantic test. The existing tail producer is persisted, but its accountability bridge is `bridge_missing`; the named-event threshold surface is `surface_missing` and its distinguishing test is `semantic_test_missing`. Practical consequence: keep the plot secondary until the event row is bound. This recommendation is falsified if a selected production consumer already carries the same event identity, denominator, scope, time, and rule threshold through a current exact producer and accessible reader.
