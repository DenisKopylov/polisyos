# Compare policy effects with thresholds without flattening uncertainty

Candidate research. The artifact remains candidate evidence.

## Decision

Use the existing HTE result and reader to compare one named effect with one owner-bound threshold. Require matching estimand, target population, contrast, outcome, unit, policy version, and relevant time. Keep separate rows for distinct inferential meanings. Scope covers one policy effect. Subgroup outcome distributions and longitudinal simulator dynamics are separate cases.

The choice is a chart-only overlay or an extension of the existing typed HTE projection. A chart-only overlay needs less wiring and has no reliable stale or mismatch state. Extend the projection and `HTEOutcomeView` with the owner threshold reference and a comparability state. Reusing the HTE path retains inference semantics, provenance, and candidate status. The view stays descriptive.

## Observed path and overlap

Closest prior work is `estimands-00.md`, `estimands-02.md`, and `causal-00.md`. They separate population effects from selected subgroups, missing outcomes from undefined outcomes, statistical uncertainty from identification bounds, and estimates from authorized claims.

`HTEIntervalOutcome` in `policy-engine/src/polisyos/ir/analytics/hte.py` names `native_mean_confidence_interval`, checks its level against a declared alpha, and records a backend-conditional guarantee. `policy-engine/src/polisyos/scientist/compute/hte_outcome_bridge.py` persists the outcome and inference basis. `project_candidate_hte_packet()` in `policy-engine/src/polisyos/runtime/http/services/candidate_hte_packet_projection.py` returns a strict candidate projection whose publication authorization remains `not_established`. `HTEOutcomeView` shows selected-row scope, conditional interval wording, provenance links, and limitations. Point-only, refusal, and legacy-null states remain distinct. The reachable CausalTab draws a band only when point, ordered endpoints, confidence semantics, and level are present.

The IR distinguishes confidence intervals, credible intervals, deterministic bounds, and heuristic ranges. `BoundsBundle.to_value_uncertainty()` emits deterministic bounds with no confidence level. The public `QuantityUncertainty` DTO in `policy-engine/src/polisyos/core/contracts/runtime.py` carries `ci_80`, `ci_95`, method, and quantiles without interval semantics. Shared `EffectEstimate.ci` assumes a confidence interval. `UncertaintyBand` labels scalar bands as confidence intervals and its time-series `resolveRequestedBand()` guesses levels from endpoint width, which has no coverage meaning. Legacy `UncertaintyDisplay` maps generic `confidence` to a meter and defaults to “X out of 100 scenarios.” Repo search found no feature caller, so this is a reusable-surface hazard. Reachable MetricsPanel filters chart bands to confidence semantics.

A failed `CausalEffectReport.to_uncertainty_envelope()` may use point 0.0 inside a wide, heuristic, gate-ineligible failure envelope. Keep that failure status across any read projection. Flattening the placeholder would make missing look like zero.

## Display choice and evidence

Use a horizontal effect row with a labelled policy-threshold line and a text relation. Say whether the reported set lies below, crosses, or lies above the threshold. Keep the zero-effect reference separate. Label a confidence procedure and its level. A 95% level describes procedure coverage under its assumptions. It gives no probability for the realized effect. A credible interval may show posterior mass above the threshold when posterior draws or a distribution support it. Identification bounds are an identified range with no implied probability or midpoint. An unavailable estimand has no point, interval, or threshold comparison.

The IPCC separates qualitative confidence in a finding from quantified probabilistic uncertainty. ONS discusses confidence intervals in its survey-sampling context and describes non-sampling errors separately. NOAA's risk-communication guide says display choice depends on audience, purpose, source, and decision context. It reports that relating uncertainty to a decision threshold can help decisions. [IPCC guidance](https://www.ipcc.ch/site/assets/uploads/2018/03/doc12_add2_p33_guidance_note_consistent_treatm_uncertainties.pdf#page=4), [ONS uncertainty guide](https://www.ons.gov.uk/methodology/methodologytopicsandstatisticalconcepts/uncertaintyandhowwemeasureit), [NOAA practical guide](https://noaa.gov/sites/default/files/2022-08/Natural_Hazard_Risk_Communication_Practical_Guide.pdf#page=15).

Kale, Kay, and Hullman compare intervals, densities, hypothetical-outcome plots, and quantile dotplots for effect-size judgments and decisions. Mean markers can lead readers to discount uncertainty, and the best display differs by task. Fernandes et al. find quantile dotplots and CDFs improve transit decisions from predictive arrival-time distributions. This supports frequency displays when a probability distribution exists. Do not synthesize draws from an effect confidence interval or identification set. First-party `ggdist` docs keep sample draws, analytical distributions, and interval functions explicit. [Kale et al.](https://idl.uw.edu/papers/effect-size-judgments), [Fernandes et al.](https://idl.uw.edu/papers/uncertainty-bus), [`ggdist` dots and interval docs](https://mjskay.github.io/ggdist/reference/stat_dotsinterval.html).

For example, show a candidate effect of +0.12 with a 95% confidence interval [0.02, 0.18], identification bounds [-0.04, 0.22], and threshold +0.10 as separate rows crossing the threshold. A row with no estimand says “not established” and has no marker. A stale or mismatched threshold yields “not comparable.” Conflicting inferential inputs stay contested and keep links to their bases.

## Scope and acceptance signal

Bind the threshold as typed evidence with issuer, authority purpose, rule version, valid time, value, and unit. The view reports a geometric relation and leaves candidate authority and publication status to existing consumers. Keep conflicting evidence contested and link to its basis. Actions open the method and inference-basis evidence already linked from the HTE view. Keep the plot static. Use labels and line styles as well as color, and provide an accessible table with effect, target, semantics, level when applicable, threshold, and relation.

Relevant patterns are P03 for external access to semantic detail, P04 for status composition, P05 for the authority boundary, P08 for matching evidence and threshold epochs, and P10 for semantic adequacy. The owner-threshold join is `bridge_missing` because no current HTE projection binds the threshold to its estimand. The comparison state is `surface_missing` in the reachable HTE reader. Mixed-input verification is `semantic_test_missing`.

For a negative control, remove the estimand and verify that the row becomes not comparable with no zero marker. With endpoints fixed, change interval semantics. Labels change while numbers and authority stay fixed. Replay the persisted producer artifact through API to reader with a stale threshold and conflicting interval inputs. The gap is falsified if the current HTE projection already binds an owner-verified threshold to its exact estimand and preserves these states through adversarial readback.
