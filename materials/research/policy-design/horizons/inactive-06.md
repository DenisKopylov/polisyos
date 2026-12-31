# Candidate Research: When an ensemble range reflects causal uncertainty

Candidate research. No experiment was run.

## Decision

Should the ensemble percentile interval change readiness for a named policy effect? Keep it candidate-only. Treat member comparison as sensitivity conditional on declared models. A range can affect a decision only after the exact query, compatible model set, target population, and support evidence bind to the same result. Identification refusal and unsupported target strata remain refusal or partial bounds.

Scope pass: `modelcode-03.md` gives an observationally indistinguishable bow-graph witness. `causal-02.md` and `interactions/refute-03.md` cover target weighting and partial bounds; `interactions/motion-06.md` and `interactions/charts-02.md` distinguish missing draws and sampled distributions from identification sets. `followup.md` calls for decision-changing consumer evidence. This note follows the range into the decision card and separates member/draw multiplicity from supported causal alternatives.

## Confirmed PolicyOS path

`RunCausalEnsembleNode.execute` in `scientist/nodes/builtins/causal/run_causal_ensemble.py` checks capacity and processes every declared member. Capacity, graph-reconciliation, contrast, or query failure fails the node; it does not drop failed members and renormalize survivors. After all succeed, it normalizes declared weights and persists the ensemble and envelope.

`CausalModelEnsemble.to_uncertainty_envelope` in `ir/analytics/causal_ensemble.py` pools finite member draws into a median and empirical 2.5–97.5 percentile range, ignores weights, and marks it `heuristic_range`, `gate_eligible=false`. Metadata calls weights structural model weights, not pooled draw probabilities; duplicate draws can move this display, so it is not a model posterior. The empty-estimate branch stores numeric zero with `empty_estimates`, but `decision_packet/uncertainty_sections.py::_load_selected_interval` rejects that marker before projection. I found no missing-effect-to-zero path.

`_conditional_model_comparison` records a member mean for the permitted difference result kind even when comparability fails; it aggregates only if query/result kind, graph/SCM, and selected observation bases match. Otherwise it records `scope_unmatched` with no range. Member means are diagnostic. The packet binds each member SCM/graph ref to manifest inputs. `decision_card.py::_extract_conditional_model_range` and dashboard `DecisionCardView` project the range only when metric, units, semantics, scope, and non-gating flag match. Existing tests cover opposite means, observation-basis mismatch, and omitted or foreign manifest edges, but not full model-set compatibility or target-support binding.

The range has a producer, persisted artifact, packet reader, and decision-card projection. The full-target claim still has `bridge_missing`: its consumer does not resolve target-support evidence from the separate transport result. Compatibility of supplied models remains conditional. Target-support removal is `semantic_test_missing`.

## Evidence and limits

DoWhy v0.13's `CausalModel.identify_effect` passes graph, action, outcome, and observed nodes to an identifier and returns its estimand; its tutorial says unobserved confounding remains an assumption. Identification or an opt-through flag cannot certify the graph. ([DoWhy v0.13 source](https://github.com/py-why/dowhy/blob/4d9b3b1109fd0656555c88260ed36ac7c715d9c0/dowhy/causal_model.py#L194-L226); [DoWhy v0.13 tutorial](https://www.pywhy.org/dowhy/v0.13/example_notebooks/tutorial-causalinference-machinelearning-using-dowhy-econml.html))

Shpitser and Pearl show that a hedge witnesses non-identifiability under graph-class assumptions: refusal concerns the query and graph, not a zero effect. Manski derives bounds when observed outcomes and treatment selection leave counterfactual outcomes unknown; bound members have no probability. ([Complete Identification Methods for the Causal Hierarchy, JMLR 9, 2008](https://jmlr.org/papers/v9/shpitser08a.html)) ([Nonparametric Bounds on Treatment Effects, AER 80, 1990](https://ipcid.org/evaluation/outros_temas/Manski%20-%20Nonparametric%20Bounds.pdf#page=1))

Transport needs a named target and separate identification. Pearl and Bareinboim use selection diagrams; Westreich and colleagues require conditional exchangeability and positivity for inverse-odds transport; Crump and colleagues formalize trimming as a restricted-population estimand. ([External Validity, 2014](https://doi.org/10.1214/14-STS486); [inverse-odds transport, 2017](https://pmc.ncbi.nlm.nih.gov/articles/PMC5860052/); [limited overlap, 2009](https://doi.org/10.1093/biomet/asn055))

## Discriminator

A known flip control uses `U ~ Bernoulli(0.5)`, `X=U`, and two SCMs with the same bow graph: `U → X`, `U → Y`, and `X → Y`. Model A has `Y=X(1-U)`; Model B has `Y=(1-X)U`. Observationally both give `Y=0` for every case, so their `(X,Y)` laws are identical. For the contrast `E[Y|do(X=1)] - E[Y|do(X=0)]`, A gives +0.5 and B gives −0.5. If both distinct SCM references remain admissible for the same evidence and target, the range `[-0.5,+0.5]` crosses zero: this is functional-mechanism ambiguity within one graph, not a padded member. In this local witness the counts are `structural_count=1` and `model_count=2`.

Support control: evidence covers 75% of a target with effect `+0.20`; the unsupported 25% has binary-outcome effect bound `[-1,+1]`. The full-target bound is `0.75×0.20 + 0.25×[-1,+1] = [-0.10,+0.40]`. Renormalization reports `+0.20` for the overlap population; zero-fill reports `+0.15`. New target evidence establishing `-0.80` in the missing stratum changes the full-target effect to `-0.05`. Keep the denominator and new evidence visible.

Pooling all draws or retaining successful members makes draw count and eligibility look like causal probability. Keep the heuristic ensemble summary non-gating and compose the conditional range with exact target-support evidence. Partial support means a supported-population estimand or a bound. Bayesian averaging needs a separate prior and data-conditioned posterior; structural weights do not supply it.

Controls: an opposite-effect compatible-model flip; duplicate draws that leave structural range and readiness unchanged; and the new-support control above. Draw duplication may move pooled percentiles, so they stay outside readiness. The recommendation is falsified if persisted readers already bind model compatibility and target support for the same query and removing either premise degrades the card. No experiment was run. PolicyOS can report and limit its causal justification; institutions own target-population records and the final choice.

Pattern pass: P02 for the missing target-support join, P04/P05 for status and authority composition, P08 for observation and target time, P10/P37/P38 for semantic and predicate adequacy, and P14 for duplicate draws or models that inflate apparent support.
