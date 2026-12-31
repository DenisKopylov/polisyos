# Preserve an individual causal estimate before projection reveal

## Decision

In one studio session, let each participant save a scoped causal direction and interval before seeing the model projection, or explicitly skip and reveal it. Keep the first mark private to its author until they choose to share. Do not require an estimate to access the projection or combine individual entries into consensus.

Show the candidate, outcome, cohort, contrast, unit, scenario, and horizon before the form. Ask for expected direction and a signed interval with an optional short rationale. `Save prediction and reveal` freezes the entry. `Skip prediction and reveal` stores a distinct skip with optional reason. A later edit becomes a linked post-reveal reflection. Do not prefetch the model result to the client. Log failed attempts and retries separately. If storage fails, keep the draft and withhold the projection until the failure and retry can be recorded. A refusal leaves the participant entry intact. This route records ordering, not earlier exposure through another route, share, or reconnect. Unknown prior exposure stays `not_established`. Later writing is an exposed reaction.

## Confirmed path and missing link

`foundry/methods/catalog/causal/cate.py` builds an `HTEResult` with ATE, interval, CATE values, and subgroup effects. `runtime/http/services/candidate_hte_packet_projection.py::CandidateDecisionPacketHTEProjection` is `candidate_only`, keeps publication authorization `not_established`, and requires the exact packet profile and owner association. `HTEOutcomeView.tsx` renders point and conditional interval, requested and computed scope and estimand, limitations, provenance, and refusal or legacy-unavailable states. It has no participant-first mark or reveal gate.

`distributional_analysis_subgroups.py` derives income quintiles from baseline values and aligned geography groups from employer IDs. It skips mismatched snapshots and geography groups under ten observations. `run_distributional_analysis.py::_persist_subgroup_comparison` persists baseline/counterfactual refs, sample sizes, and assumptions in `SubgroupDistributionComparison`. `SubgroupDeltaMatrix.tsx` currently renders a title and note that the compare contract does not identify the breakdown. This is a scoped surface limit.

No participant-first producer, stored attempt, bridge, or reader was found in these paths. The new interaction is `absent/unallocated` for this scope. `ForecastCalibrationRecord` is a different contract. It binds a prediction to an observed-outcome ref, implementation and evaluation evidence, and time roles. A person’s mark against a model projection has no resolved outcome and cannot be calibration evidence.

## Useful discrepancy

Compare intervals only when candidate, outcome and unit, cohort, estimand, contrast, scenario, and horizon match. If an axis differs, preserve both entries with their scope and show `not comparable`. Do not calculate error or interval overlap. A same-sign difference can still cue a scoped question about effect modification, treatment version, or transportability. A matched direction conflict remains a contested candidate judgment.

Synthetic trace: a participant expects an evening-clinic shuttle to raise 30-day attendance by 6–10 percentage points among rural low-income shift workers in the rainy season. The model projects +2–5 points for all eligible applicants in an average season. Both point upward for distinct targets, so retain both and ask whether the rural subgroup or season explains the gap. A later matched projection can answer a new question if evidence supports it. The original values stay non-comparable and unscored.

## Evidence and rival

Immediate reveal is the strongest rival. It reduces form friction and supports shared discussion. Mellers et al. reported improved Brier accuracy with training, teaming, and tracking in a two-year geopolitical tournament against resolved events. Teams shared information and rationales, but the study did not test a one-session policy-effect estimate before or after a model projection. ([Mellers et al., “Psychological Strategies for Winning a Geopolitical Forecasting Tournament”](https://faculty.wharton.upenn.edu/wp-content/uploads/2015/07/2014---psychological-strategies-for-winning-a-tournament.pdf#page=1))

Fischhoff’s randomized studies found outcome exposure changed likelihood and relevance judgments, and asking participants to ignore an outcome did not restore their earlier view. The short historical and clinical vignettes support preserving a pre-exposure record. Applying that result to model exposure is an inference. ([Fischhoff, “Hindsight ≠ Foresight”](https://web.mit.edu/curhan/www/docs/Articles/15341_Readings/Behavioral_Decision_Theory/Fischhoff_1975_Hindsight_is_not_equal_to_foresight.pdf#page=1)) Robertson and colleagues develop subgroup-specific transport estimators around an explicit target population and covariates. Their clinical CASS example supports treating cohort mismatch as a transport question, not a numeric miss. ([Robertson et al., “Estimating Subgroup Effects in Generalizability and Transportability Analyses”](https://academic.oup.com/aje/article/193/1/149/6539242)) Gneiting and Raftery define forecast scores against values that materialize. The model projection is not a verification outcome. ([“Strictly Proper Scoring Rules, Prediction, and Estimation”](https://sites.stat.washington.edu/raftery/Research/PDF/Gneiting2007jasa.pdf#page=1))

Unlike `discern-07` (retrospective exposure), `firstmark-02` (examples), `reconsider-01` (private rationale), `refute-02` (assumption tests), and `meaning-04` (later HTE applicability), this is a pre-reveal candidate prediction. `synthesis.md` and `followup.md` cover broader workflow questions.

## Semantic check, accessibility, and pattern pass

A synthetic end-to-end check should persist an estimate and explicit skip, then reveal and reload the actual HTE projection. Change cohort, estimand, and scenario independently. Each mismatch preserves both records and suppresses numeric comparison. Readback keeps failed attempts distinct from a successful retry. A refused projection cannot erase the mark. Changing only a display title is the negative control. Check API ordering and persisted readback, not just a screenshot.

Use a text-first order of candidate scope, participant controls, save or skip, and projection status. Keep units and signed bounds visible in text. Keyboard and screen-reader users should hear whether the mark saved, was skipped, or is non-comparable. Use a native disclosure for the optional rationale. W3C’s [disclosure pattern](https://www.w3.org/WAI/ARIA/apg/patterns/disclosure/) specifies Enter and Space activation with `aria-expanded`. [WCAG focus order](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html) requires a sequence that preserves meaning and operation. No animation is needed.

Pattern pass. P04 covers mixed states, P05/P15 candidate authority, P08 reveal time, P10/P37 scope adequacy, P13 form cost, and P14/P19 individual marks versus consensus. Producer, artifact, bridge, consumer, surface, and semantic test remain missing. No human study, product test, or implementation was run.
