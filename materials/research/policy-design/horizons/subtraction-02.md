# Keep a neutral completeness fallback in candidate source ordering

Candidate research. Code and cited sources were inspected directly. No product tests, builds, ranking experiments, or live services were run.

## Decision

Keep the 0.5 completeness fallback while this ranker shortlists sources for composition. Missingness is not a low-completeness finding, and the fallback preserves one shared weight denominator. Treat the value as an uncalibrated ranking fallback. It is not a quality estimate, evidence grade, or uncertainty-aware exploration bonus.

## Confirmed path and boundary

`policy-engine/src/polisyos/fabric/connectors/federation/ranker.py::SourceRanker._calculate_completeness_score` returns 0.5 for an absent report, absent completeness fields, or rejected values. Default weights are trust 0.4, completeness 0.3, freshness 0.2, and latency 0.1 (`federation/types.py::RankingWeights`). Unknown freshness and latency also receive 0.5. `rank_sources` filters stale sources before scoring and stably sorts by total score. The planner discards registry scores but passes registry-ordered metadata, so exact ties inherit that order. `compare_sources` separately calls source B a component winner at an exact tie. `explain_score` prints `Completeness: 0.500` without a basis label.

`FederationPlanner.plan` consumes the rank order for strategy-specific primary selection and bounded fallbacks. Union and join default to three primaries, overlay to four, and consensus to five. `PlannedSource` retains component floats but drops `RankedSource.quality_report`. The package exports the ranker and planner, but `rg` finds constructors only in `tests/unit/fabric/connectors/test_federation.py`, not in product source. `fabric_get_data` passes `fetch_federated` an explicit ordered `FederationFetchRequest.sources` tuple, and the inspected fetcher does not call the planner. The rank-to-fetch bridge and an operational outcome are unestablished here. Ranker tests include absent reports incidentally, but assert freshness ordering and finite latency after NaN input, not a missingness-specific or top-K outcome.

## Operational and scientific comparisons

Lucene 9.1.0’s `TestSort.testIntMissing` places a missing numeric sort value between -1 and 4 by treating it as zero. `testIntMissingLast` sets `Integer.MAX_VALUE` and places it last. `SortField` validates the sentinel’s numeric type. This is a tested ordering convention, not a source-quality judgment. ([Lucene `SortField`](https://github.com/apache/lucene/blob/releases/lucene/9.1.0/lucene/core/src/java/org/apache/lucene/search/SortField.java#L1991-L2048), [Lucene `TestSort`](https://github.com/apache/lucene/blob/releases/lucene/9.1.0/lucene/core/src/test/org/apache/lucene/search/TestSort.java#L2303-L2412))

Elasticsearch exposes missing sort placement as `_first` or `_last` and defaults missing indexed fields to last. PostgreSQL documents per-key `NULLS FIRST` or `NULLS LAST`, with later sort keys resolving ties. These operational systems make missingness and tie rules explicit. Neither establishes the right placement for connector discovery. ([Elasticsearch index sorting](https://www.elastic.co/docs/reference/elasticsearch/index-settings/sorting), [PostgreSQL 19 `ORDER BY`](https://www.postgresql.org/docs/19/queries-order.html))

Auer, Cesa-Bianchi, and Fischer’s UCB1 adds a confidence term to observed reward means that shrinks with observation count. A constant 0.5 has none of that uncertainty machinery. Their regret result assumes repeated bounded reward observations, unlike this one-shot planner. ([Auer et al., 2002](https://people.eecs.berkeley.edu/~russell/classes/cs294/s11/readings/Auer%2Bal%3A2002.pdf)) Sakai’s 2009 tests of pooled relevance judgments found that unjudged items can be concentrated by system and pool depth, so treating them as irrelevant can bias evaluation toward systems represented in the pool. This cautions against equating unassessed with irrelevant, but gives no direct estimate for PolicyOS quality reports. ([Sakai, 2009](https://www.jstage.jst.go.jp/article/imt/4/2/4_2_547/_pdf/-char/ja))

## Distinguishing numerical case

Use a union request with two primary slots, no `CoverageProfile` for any source, and a 30-day staleness limit. A is high-trust at 0.75 with no quality report. B is medium-trust at 0.50 with measured completeness 0.90. C is medium-trust at 0.50 with measured completeness 0.60. Set freshness and latency to 1.0 for all three. Under default weights, A scores 0.75, B 0.77, and C 0.68. The incomplete-input order is B then A. Suppose a later complete report establishes A at 0.80. The fallback then retains the eventual top-two sources. Setting unknown completeness to zero gives A 0.60 and replaces A with C in the primary pair. With zero fallback slots, A leaves the plan; with fallback slots, it moves behind the primaries.

Passing `None` into the existing `WeightedScorer` also changes the rule because it renormalizes remaining per-source weights. A then scores `(0.4×0.75 + 0.2 + 0.1)/0.7 = 0.857`, above B, solely because its report is missing. The costs are visible in order and primary/fallback membership.

Controls: change A’s missing report to measured 0.50 and require its numeric score to stay fixed while the basis changes; permute distinct-score candidates and require the same order; add a fourth source stale beyond 30 days and require its exclusion under every completeness treatment. Falsify retention if frozen replays against later complete reports show that the midpoint repeatedly displaces better measured candidates at the primary cutoff, or if the actual consumer requires a quality threshold instead of a discovery shortlist. This arithmetic is illustrative and was not run through the planner.

## Recommendation and prior-work boundary

Keep the midpoint for bounded candidate retrieval. If wired into an ordinary consumer, carry an explicit assessed/unassessed basis through `PlannedSource`, label the fallback in explanations, and render equal component results as ties. The rank’s scope remains fetch ordering.

`rankchoice-02.md` covers simultaneous rank uncertainty and `rankchoice-07.md` unknown model weights and copied rows. Both concern estimates or model aggregation, while this case concerns connector metadata before fetch. `interactions/meaning-05.md` and `veto-05.md` bound normative policy-choice ranks by authority. `interactions/flight-07.md` separates eligibility from scheduling priority, like staleness filtering before rank. `followup.md` demonstrates TOPSIS rank reversal when a candidate is added, a set-composition effect. `synthesis.md` favors source-bound justifications and candidate limits but does not trace this ranker.

Pattern pass: P10/P38 ask whether the fallback remains an adequate proxy at the consumer cutoff. P37 applies if a consumer turns this order into a gate. P05 keeps retrieval order outside evidence authority. In the inspected product path this ranker is `implemented_but_not_orchestrated`, and a missingness/top-K semantic test is `semantic_test_missing`.
