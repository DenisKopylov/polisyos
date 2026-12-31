# Treatment-specific measurement error can reverse a policy outcome contrast

*Candidate research note.*

## Decision

When a recommendation relies on a measured proxy for a policy outcome, admit the measured contrast to the action comparison only with a declared measurement limitation until a reference check can distinguish differential misclassification from a genuine outcome effect. PolicyOS can custody that evidence and scope its claim. The institution still owns its decision and any claim it signs.

## Confirmed local path

`policy-engine/src/polisyos/runtime/quality/acquisition_measurement_handoff.py:74 (MeasurementAcquisitionRequestProjection)` declares measurement method, source version, sample plan and extraction quality unestablished. `:392 (project_measurement_acquisition_request)` emits a `recommendation_only` request bound to variable, unit, population, year, estimand, denominator, horizon, precision and cost. `policy-engine/src/polisyos/runtime/quality/acquisition_world_growth.py:7318 (project_measurement_outcome)` reads one activated observation, reopens the bound request and checks agreement with the selected world. This is an acquisition/readback path, but it does not estimate assignment-specific sensitivity or specificity.

`policy-engine/src/polisyos/runtime/quality/study_protocol.py:833 (_window)` checks roster, policy, scope, metric and window before producing assignment-arm means. `StudyOutcomeUnit` stores observed bounds and time (`policy-engine/src/polisyos/runtime/quality/study_protocol.py:219`); there is no typed reference outcome or error-channel record. The claimant `policy-engine/src/polisyos/scientist/evidence/claims/source_semantics.py:110 (CausalEstimate)` binds intervention, comparison, measure, population, window, horizon and value. `_project_scoped_source_claim` checks that a supported assertion matches its target (`policy-engine/src/polisyos/scientist/evidence/claims/source_semantics.py:589`), but does not recompute whether the measurement bridge reaches the true endpoint. This projection is semantic evidence for a scoped source claim, not institutional authority to act. A nearby `ForecastObservedOutcomeLevelSupport` is explicitly `predictive_only`, with counterfactual credibility `not_established` (`policy-engine/src/polisyos/runtime/quality/design_axes/outcome_prediction.py:189 (ForecastObservedOutcomeLevelSupport)`). It calibrates predictive coverage, not causal measurement error. The bounded gaps are `artifact_missing`, `verification_missing`, `bridge_missing` and `semantic_test_missing` in this inspected chain.

## Exact finite pair

Freeze assignment mechanism, intervention version, population, endpoint, horizon and intended action. Each arm has 20 equally weighted observations. Both worlds show measured-positive rates of 8/20 under control and 10/20 under treatment, so the available measured contrast is +0.10.

| World | Control true / measured positives | Treatment true / measured positives | True contrast |
| --- | ---: | ---: | ---: |
| A | 8 / 8 | 12 / 10 | +0.20 |
| B | 12 / 8 | 8 / 10 | −0.20 |

In A, control measurement is perfect and treatment sensitivity is 10/12 with specificity 1. In B, control sensitivity is 8/12 with specificity 1, while treatment sensitivity is 1 and specificity 10/12. The finite potential-outcome populations can realize these arm margins under the same randomization. The unknown potential-outcome law must differ for true effects to be opposite. Holding every potential outcome fixed would make that request logically impossible. The assignment, versions, endpoint, horizon and use remain fixed. The observed law cannot select the policy direction. Prentice’s operational criterion treats a surrogate as meaningful only when it captures the treatment relation to the true endpoint, a separate requirement from accurate measurement ([Prentice, 1989](https://onlinelibrary.wiley.com/doi/10.1002/sim.4780080407)).

## Discriminator and options

Request blinded, arm-stratified reference remeasurement of the same records at the same horizon. Bind each row to assignment, source, instrument version and timestamps. Dual-checking all 40 toy records recovers each world’s error matrix. A real random validation sample estimates those rates with uncertainty. Without a credible reference endpoint, repeating the same pipeline cannot separate the pair, so retain the true-effect limitation.

A pre-treatment endpoint through the same collection path is a negative control and should remain balanced under randomized assignment. A blinded duplicate should keep its classification when its displayed treatment label is swapped. Stable arm-specific reference rates plus a matching reference-outcome contrast support a genuine outcome effect. A changed error matrix and a disagreeing reference contrast support measurement mismatch. Imprecise evidence remains contested.

A common-error correction is cheaper but assumes the property at issue. With shared sensitivity and specificity of 0.9, measured risks .40 and .50 correct to .375 and .50, leaving +.125. `episensr` 1.3.0’s `misclassification()` accepts explicit error parameters and constructs an adjusted table. Its matching tests check adjusted ratios for supplied parameters, including outcome misclassification. They do not establish the parameters’ provenance or arm stability ([function](https://rdrr.io/github/dhaine/episensr/src/R/misclassification.R#L147), [test](https://rdrr.io/github/dhaine/episensr/src/tests/testthat/test-misclass.R#L124)).

Hernán and Robins define differential outcome measurement by dependence on treatment and describe validation samples as one correction route ([*What If*, ch. 9](https://www.hsph.harvard.edu/miguel-hernan/wp-content/uploads/sites/1268/2024/01/hernanrobins_WhatIf_2jan24.pdf#page=129)). Hróbjartsson et al.’s review of 21 randomized trials found a pooled odds-ratio ratio of 0.64 and median 3% assessor reclassification. It is evidence from clinical outcomes, not a public-policy error prior ([BMJ 2012](https://www.bmj.com/content/344/bmj.e1119)). The `episensr` code and test are an OSS sensitivity-analysis precedent, not causal authority. No product replay or test was run.

The pattern pass is P01/P02 for the missing artifact-to-consumer bridge, P05 for authority, P08 for time roles, P10/P38 for semantic adequacy versus a method label, P14 for independent reference provenance and P37 for recomputing rather than declaring validity. This differs from `surrogates-00.md` (identification under a shared measurement regime), `indistinguishable-00.md` (evaluation contact changing effects) and `interactions/versions-00.md` (treatment-version identity). The discriminator varies the observation channel with those scopes fixed.

**Practical consequence and falsifier.** Reuse the acquisition request and exact-scope claimant, then require a content-bound, independently verified arm-specific reference record before an unqualified true-outcome contrast. This finding is falsified if the current claimant already resolves that record and removing it changes only the affected claim. The evidence reviewed supports caution, not a universal error rate.
