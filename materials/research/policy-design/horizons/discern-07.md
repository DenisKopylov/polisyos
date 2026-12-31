# Review the grounds before revealing a rollout outcome

## Decision

Should a retrospective reviewer grade the grounds for a rollout before seeing its result, then separately assess the current claim with outcomes available? Recommend basis-first for the historical process finding. The outcome monitor should receive results immediately in either presentation order. Keep original grounds immutable. Later evidence may append a process defect when it establishes an earlier missed signal or execution failure. If a reviewer has already seen the outcome, record that exposure and use an unexposed reviewer for the historical finding when available. If none is available, label the finding outcome-exposed and limit its process judgment.

This isolates reviewer exposure order. `materials/research/policy-design/interactions/refute-07.md` covers when endpoint evidence reopens a causal premise. `materials/research/policy-design/interactions/vintage-00.md` separates historical replay from present status. `materials/research/policy-design/followup.md` covers late corrections to an earlier basis.

## Confirmed PolicyOS path

`policy-engine/src/polisyos/core/contracts/decision_validity.py:140` defines `DecisionValidityEnvelope` with a policy fingerprint, dependency bases, watched triggers, and `built_at`. `policy-engine/src/polisyos/scientist/validation/decision_validity.py:321` retains the packet, validity evaluation, triggers, and reissue references.

The post-deployment path is wired. `policy-engine/src/polisyos/scientist/feedback/core.py:90` (`compare_observed_metric`) checks an actual metric and observation count against confirmation and refutation ranges. `DecisionFeedbackService.evaluate_packet` at `:261` persists a report. A refuted metric creates a `POST_DEPLOYMENT_REFUTATION` trigger requiring human review at `:488`, then linked compare and reissue artifacts. `DecisionReissuePlan` is human-gated in `policy-engine/src/polisyos/core/contracts/feedback.py:195`. `FeedbackService.get_run_feedback` at `policy-engine/src/polisyos/runtime/http/services/feedback.py:67` reads back reports only when packet, contract, and source-read lineage resolves. `prepare_reissue` at `:437` prepares a new run payload. The readout exposes `claim_level_impact_not_available`, and monitoring source currentness is labeled `consumer_asserted` at `feedback/core.py:419`.

This path can pause PolicyOS’s own claim for review. The rollout institution retains authority over physical continuation. The gap is a persisted process-quality finding against the exact ex ante information set before outcome exposure. In this route, `built_at` is not a decision-information cutoff. This is a scoped observation.

## Evidence

Baron and Hershey’s five experiments held decision probabilities available to evaluators while varying outcomes. Favorable results improved ratings of reasoning, competence, and willingness to delegate. In one case a learner who lost after sampling an unknown deck had made the better second choice, yet evaluators still trusted the winner more. These undergraduate medical and gamble scenarios isolate a luck effect, though they do not establish its size in public policy review. ([“Outcome Bias in Decision Evaluation”](https://bear.warrington.ufl.edu/brenner/mar7588/Papers/baron-hershey-jpsp1988.pdf))

Fischhoff’s 1975 experiments, reprinted in *Quality and Safety in Health Care*, assigned reviewers no outcome or one of four mutually exclusive reports, three false. Outcome knowledge changed estimated likelihoods and the relevance assigned to facts. Telling reviewers to answer as if they had not seen the result did little to restore the original estimates. This supports recording a first judgment before disclosure rather than relying on memory or a date label. ([“Hindsight ≠ Foresight”](https://qualitysafety.bmj.com/content/qhc/12/4/304.full.pdf))

A randomized survey of 587 emergency physicians found that good or bad outcomes shifted quality-of-care ratings by about one step for intermediate-quality cases. The study used hypothetical short summaries, not complete records. In a smaller study of 42 independent GPs, outcome knowledge reduced support for the clinician’s course of action, but the difference was not statistically significant and experts varied. The risk is credible, while its prevalence across expert audiences remains uncertain. ([Emergency physician study](https://doi.org/10.1016/j.annemergmed.2010.10.004), [clinical negligence experts](https://discovery.ucl.ac.uk/id/eprint/10089628/))

Outcome evidence can also diagnose an earlier process defect. The Presidential Commission’s Challenger report found the launch decision flawed because decisionmakers lacked a written recommendation against launching below 53°F and continuing engineering opposition. The process finding relied on records about communication and information available at decision time. A causal link to a contemporaneous omission can revise a process assessment. ([Rogers Commission, Chapter V](https://www.nasa.gov/history/rogersrep/v1ch5.htm))

## Recommendation and unrun discriminator

Randomly assign synthetic case variants to two review orders. In the outcome-visible-first arm, show the outcome before the historical finding. In the basis-first arm, require submission of the historical finding before revealing it. In both arms, send the outcome to current monitoring immediately. Score the submitted historical finding and selected current next action. Use a fixed semantic oracle, not human participants. This checks workflow behavior and cannot estimate human bias.

Include matched cases with the same rule, source, and 10% predicted event risk, varying only a favorable or unfavorable draw. Historical findings should match across draws. Add an unfavorable case whose source was stale at decision time; a correction already available then raises risk to 25%, so the process finding should change. For current action, use a synthetic cohort of 200 with a confirmation range of 8–12% and refutation range of 5–15%. Twenty events is 10% and confirms. Thirty-two is 16% and should trigger current review when source and denominator resolve. Twelve observations, a missing source, or a result from another population must not produce that update. The thresholds are illustrative, not calibrated. No experiment was run.

Falsify the recommendation if order alone changes a historical finding in the matched draw cases, basis-first delays the current review, the stale-source fault is missed, or verified 32/200 evidence fails to change the current next action. If no unexposed reviewer is available, an outcome-exposed process finding must remain explicitly limited.

Pattern pass: P02, P04/P05, P07/P08, P09, P10, P13, and P32/P37/P38. The separate ex ante review capability is `producer_missing`, `artifact_missing`, `bridge_missing`, `verification_missing`, `consumer_missing`, `surface_missing`, and `semantic_test_missing`. Existing monitoring can trigger review, but consumer-asserted source currentness cannot establish a high-authority update.

Practical consequence: assess yesterday’s process against yesterday’s evidence while verified outcomes govern today’s claim.
