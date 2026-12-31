# Show a modeled group effect without promising an individual outcome

## Decision

Should a reviewer select a fictional beneficiary and inspect the modeled effect for that person’s named stratum? Extend the existing HTE view only if the producer binds the group to the same selected rows and produces a supported group estimate. A group mean can flag an exception to a policy-wide result. It gives no person-specific counterfactual and cannot decide eligibility.

## Observed path

`policy-engine/src/polisyos/ir/analytics/hte.py::HTEPointResult` persists per-row CATE values and source and row-order digests. Its scalar is validated as their mean. `policy-engine/src/polisyos/scientist/compute/hte_outcome_bridge.py::persist_runtime_hte_outcome` projects that mean as `mean_effect_over_selected_x` over `selected_evaluation_rows`. `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/HTEOutcomeView.tsx::HTEOutcomeView` renders the candidate, scope, guarantee status, interval limits and provenance. `DecisionCardView` and `MonographLayout` mount it. The inspected `policy-engine/apps/runtime-dashboard/src/features/artifacts/components/HTEOutcomeView.test.tsx` preserves the population-request and selected-row mismatch. No named-group selector reaches this consumer.

`policy-engine/src/polisyos/foundry/methods/catalog/causal/_econml_adapter.py::build_cate_quantile_subgroups` bins predicted CATEs by their own quantiles. Its `cate_ci_*` fields are within-bucket percentiles, not inference for a named group mean. Older `HTEResult` carries these buckets, but `policy-engine/src/polisyos/scientist/nodes/builtins/decide/decision_packet/outcome_sections.py::_build_hte_section` projects only `n_subgroups`. Exposing them as a named cohort conflates model ranking with target membership. The checked path lacks a target-bound group consumer. No production failure is established.

## Evidence and inference

The PATH panel recommends differential absolute effects when supported and warns that exploratory interactions can overfit and create false subgroup findings. Its clinical trial context needs a method and estimand suited to each policy domain. [PATH Statement](https://pmc.ncbi.nlm.nih.gov/articles/PMC7531587/)

An interview study of 76 patients and 26 physicians used a hypothetical HTE vignette. Both groups said subgroup results could affect decisions, while preferred scales differed and relative effects seemed larger. Put an absolute difference and unit first. [Mostofsky et al.](https://journals.stfm.org/media/2376/mostofsky-2018-0384.pdf)

McDowell and Kause compared tables, bars and icon arrays for point, imprecise, conflicting and unavailable effect evidence. Their online experiment found no material display-format differences. The fictional medication task does not test subgroup selection, but supports a static table as a serious baseline. [Risk communication experiment](https://doi.org/10.1111/risa.13739)

A secondary analysis of a cluster-randomized goals-of-care communication trial found interactions by income and self-assessed health, then called the HTE findings exploratory and hypothesis-generating. This is evidence of group-level effect variation, not a dashboard test. [MOB HTE analysis](https://pmc.ncbi.nlm.nih.gov/articles/PMC9378632/)

The GRF ACIC example calls `average_treatment_effect(cf, subset=...)` for high and low predicted-CATE groups. It is a real estimator example. Score-defined groups do not bind a named beneficiary stratum or authority. [GRF reference](https://github.com/grf-labs/grf/blob/master/REFERENCE.md#rank-weighted-average-treatment-effects) · [ACIC example](https://github.com/grf-labs/grf/blob/master/experiments/acic18/script.R#L1044-L1059)

## Proposed interaction

Two options are exposing existing quantile buckets as a ranking view or extending the typed HTE artifact with a source-bound named group. Choose the latter because only it binds the stratum to these rows.

Keep the current static result as the default. Add a labelled scope selector inside `HTEOutcomeView` when a source-bound cohort exists. A fictional record selects a named, predeclared stratum through baseline attributes. The same route shows whole selected rows and the chosen group with policy version, contrast, outcome, unit and time fixed. Put absolute effect, supported uncertainty, row count and group definition together. Label the value as a candidate group average. Offer keyboard selection, return-to-whole-set and existing source and method links. Announce scope changes as text. Keep the view static and honor reduced motion if a later transition adds motion.

Use an opaque group reference and server-side recipient checks. Do not send person identifiers to the chart or expose row-level effects. Protected groups stay unavailable under source access policy. Counts describe selected model rows unless a target-population frame is verified. The institution owns eligibility and service decisions. PolicyOS owns the evidence scope and its limits.

## Discriminator and pattern pass

Synthetic fixture only. In one frozen set of 100 evaluation rows, the whole-set change in missed-appointment risk is −2 percentage points. A predeclared group of 20 has +10 points with a supported 95% interval of +4 to +16. The other 80 average −5 points, giving 0.2 × 10 + 0.8 × (−5) = −2. A fictional beneficiary in the 20-row group sees the group average and whole-set context, never a personal guarantee. Four unavailable group links make the result `not_established`, rather than an estimate on 16. If a second group overlaps by five rows, show overlap and do not claim a partition. Selecting the whole set preserves the −2 control. Renaming a group changes no value. A same-count membership swap or row-order mismatch withholds the group result.

Proposed but unrun matched-reader task. Compare the selector with a direct two-row table using identical source scope, 100-row set, 20-row group and values. Ask for the next review action. Correct action is to verify group membership and inference support before applying the result. Score correct action, false personal guarantees, false sample shrink and time to a correct answer. The selector loses if it adds no accuracy or time benefit while causing either error or slower completion.

Falsify the group-specific recommendation if held-out evaluation under the same predeclared group makes the effect difference disappear or its supported interval include zero. Falsify the bridge gap if the current consumer already binds group membership, row order, denominator, overlap and inference provenance and distinguishes unavailable rows. No tests or experiments were run.

Relevant patterns are P03, P04, P05, P07, P08, P10, P14, P35, P37 and P38. Missing links are `producer_missing` for a target-bound group effect, `artifact_missing` for membership bound to row order, `bridge_missing` into the packet projection, `verification_missing` for group support and overlap, `surface_missing` for scope selection, and `semantic_test_missing` for row-removal and held-out controls. Reuse the existing HTE artifact and `HTEOutcomeView`.
