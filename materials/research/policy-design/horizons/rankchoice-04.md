# Compare action-relevant mass when outcomes have distinct modes

*Candidate research. Can threshold-crossing mass change a choice or justify waiting?*

## Decision

Report `P(Y >= T | condition)` only when a producer supplies a probability distribution for the same outcome, population, intervention, unit, and time. Show “advance” or “wait” only with a versioned owner-supplied probability cutoff; otherwise show mass without recommendation. Keep unweighted model branches separate rather than inventing mixture weights.

`interactions/charts-02.md` covers one HTE effect interval against a threshold and leaves distributions out of scope. `followup.md` shows how one mean hides 0/10 versus 3/10 above a burden threshold. This case adds the same conventional interval and tests whether tail mass changes the action.

## Observed path and boundary

`HTEIntervalOutcome` in `policy-engine/src/polisyos/ir/analytics/hte.py` is a conditionally qualified native mean confidence interval. `policy-engine/src/polisyos/scientist/compute/hte_outcome_bridge.py` carries point, endpoints, confidence level, and `native_mean_confidence_interval` semantics. In `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/DecisionCardView.tsx`, `DecisionCardView` routes the candidate projection to `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/HTEOutcomeView.tsx`, which displays point and textual interval; it receives no draws or predictive distribution. Separately, `policy-engine/apps/runtime-dashboard/src/shared/charts/UncertaintyBand.tsx` → `GradedErrorBar.tsx` accepts a point and scalar bands, and `policy-engine/apps/runtime-dashboard/src/features/runs/routes/tabs/CausalTab.tsx` uses it. HTE does not call this shared renderer. Neither path accepts threshold-event mass.

A separate source-bound path exists for income. `DistributionalHistogramPreview` in `policy-engine/src/polisyos/core/contracts/runtime.py` validates ordered bins summing to one, retains snapshot and weighting mode, and declares `authority_scope="descriptive_only"`. `distributional_histogram_preview()` in `policy-engine/src/polisyos/runtime/http/services/distributional_histogram.py` admits a selected run and source basis. It could answer a matching income threshold, but cannot stand for an HTE effect distribution or a mismatched condition.

Pattern pass targets P03 external uncertainty projection, P04 composed missing/stale/contested status, P05 purpose-scoped descriptive authority, P08 bound valid time, P10 semantic adequacy, and P20 authorized threshold provenance. HTE effect mass is `producer_missing`; joining a distribution to the decision condition is `bridge_missing`; the threshold reader is `consumer_missing` / `surface_missing`; verification and a distinguishing test are `verification_missing` / `semantic_test_missing`.

## Display choice and evidence

A point and interval show whether endpoints lie across a threshold, not the mass on either side. SciPy 1.18 `rv_generic.interval` uses equal-tail percentiles `(1-c)/2` and `(1+c)/2`. Its original hypergeometric regression test returns identical endpoints at .95 and .945, showing discrete intervals can hide tail-mass differences ([function](https://github.com/scipy/scipy/blob/v1.18.0/scipy/stats/_distn_infrastructure.py#L1359-L1399), [test](https://github.com/scipy/scipy/blob/v1.18.0/scipy/stats/tests/test_distributions.py#L8183-L8194)). An HTE confidence interval states repeated-sampling coverage, not posterior probability inside the realized interval. An identification set lists compatible values without mass.

A multimodal highest-density interval shows separated high-density regions. ArviZ Stats offers a multimodal HDI and a `mode` dimension for posterior samples; `prob` is credible mass. Its maintainers’ open issue discusses sensitivity to KDE bandwidth, grid resolution, and bins. This is an estimation concern, not a verified failure. HDI shape helps interpretation but does not directly answer mass at an action threshold ([ArviZ HDI](https://python.arviz.org/projects/stats/en/latest/api/generated/arviz_stats.hdi.html), [issue #2394](https://github.com/arviz-devs/arviz/issues/2394)).

Prefer a static ECDF or exact discrete mass table with the threshold marked. SciPy ECDF is a step estimate from a sample. For inclusive `Y >= T`, calculate `1 - F(T-)`; `sf(T)` usually means strict `Y > T`. Its example ties steps to observations and sample size ([SciPy ECDF](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats/ecdf.html)). Weighted samples or probability bins require cumulative calculation using declared weights, not unweighted ECDF semantics.

## Exact counterexample and interaction

Two synthetic normalized conditional distributions describe net service-days saved per 100 households. A has 100 draws at −2 and 100 at +2; B has 25 at −2, 150 at 0, and 25 at +2. Both have mean 0 and equal-tailed 95% interval [−2, +2]. At `T=1`, between B’s central and positive modes and in A’s gap, `P(Y >= T)` is .50 for A and .125 for B. Under an illustrative owner rule “advance iff mass ≥ .30,” A advances and B waits. These are semantic controls, not empirical findings. If A and B instead represent unweighted model alternatives, show separate branches and no aggregate mass.

Show conditioning and epistemic meaning, then a static step curve or mass table, threshold, event mass, and any owner rule. Include mode/interval, mass, units, and source in a plain HTML table; do not rely on hover or color. Missing or stale data means “mass not established” / “not comparable”; conflicting sources stay separate and contested. The view exposes candidate descriptive evidence and does not choose the cutoff.

Bind probability source, population, outcome, contrast, unit, condition, model/run, and valid time; preserve weights and their meaning. If a threshold falls inside a coarse bin, give lower/upper mass using fully-above bins and the straddler, with no uniform-within-bin assumption. For inclusive `>=`, an interior edge with known left-closed bins can answer the event; a terminal edge or strict `>` with possible mass at the edge may remain unidentified.

## Acceptance signal and falsifier

The semantic check is the counterexample: same point and interval, different event mass, different result only with an owner rule. Permuting draws or changing display bins/KDE bandwidth must leave exact mass and action unchanged. A confidence interval or identified set alone yields no probability. These checks are proposed, not run.

Falsify this recommendation if the current producer and reader already bind a resolved distribution and version-matched threshold, preserve mass/status through readback, and distinguish this pair. Reuse the income histogram only for its bound quantity; infer no probability from an HTE interval.
