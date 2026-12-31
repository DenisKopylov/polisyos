# Observed-arm forecast scoring and portfolio widening

*Candidate research. No policy experiment was run.*

## Decision

A score validates only the issued policy, actor, context, outcome definition and horizon represented by its labels. It cannot authorize widening to arms or populations whose outcomes were not observed. Keep calibration, causal effect and policy value claims separate. Off-policy evaluation estimates average target-rule value under its assumptions, not individual counterfactual forecasts or interval calibration for unobserved arms.

Lakkaraju et al. show that observed-label metrics can misstate broader performance. Their contraction method needs similar pools randomly assigned across varied-threshold decision makers, so it is not a general fix for missing policy-arm outcomes. ([Lakkaraju et al., “The Selective Labels Problem” (KDD 2017)](https://www.cs.cornell.edu/home/kleinber/kdd17-selective.pdf))

## Observed PolicyOS path

`scientist/methods/backtesting/forecast_owner.py` runs ETS on one series with explicit training and holdout, persisting coverage counts, diagnostics, uncertainty and backtest artifacts. Its estimand is `predictive_interval_coverage`; suitability is `supported`, `limited` or `blocked`, authority is `predictive_only`, and bridge is `bridge_pending`. `trust_scorer.py` aggregates coverage, MAPE, bias and completeness across compared scenarios, but has no action-support denominator. The denominator counts heldout observations, not arms or actors.

`dated_replay.py` compares an exact issued forecast and baseline with outcomes under source revisions and availability cutoffs. It requires matching metric, population and unit, and records unavailable values rather than imputing them. A better vintage comparison improves replayability but supplies no action support.

Contra an authority-leak claim, `ForecastProfileMemberV1` binds one unit and series but marks assignment unresolved and population, completeness, source relation and time as `not_established`. S10 checks definition, scope and years, while `PredictiveCalibrationResponse` checks the holdout count against the series denominator. The association keeps assessment `limited`, population and counterfactual status `not_established`, and bars promotion, publication and policy selection in `may_not_use_for`. The old direct `RunPolicyPromotionNode` route is disabled. Blueprint promotion uses a distinct selection, hidden-holdout, adversarial and governance evidence bundle. I found no promotion escape from this predictive association.

The gap is no assignment, propensity or target-cell label-coverage binding. Model and policy refs do not show actions assigned in each context. For a future widening capability, the inspected path has `verification_missing` for that scope question and `bridge_missing` to promotion. These labels describe the proposed extension, not a defect in the existing predictive-only boundary.

## Approaches and evidence

**Scoped descriptive scoring** keeps the score conditional on its exact series or observed arm. It answers whether this forecast covered these outcomes and cannot authorize another policy, actor or context.

**Support-aware deployment evaluation** freezes the target population and policy, then resolves outcomes and assignment evidence for each policy-by-context cell. With logged propensities and adequate overlap, inverse-propensity or doubly robust estimators can compare expected value for a target rule. Variance and logging-model assumptions still matter. The original doubly robust paper notes high variance when the target policy differs substantially from the logging policy. Counterfactual Risk Minimization bounds propensity-weighted variance. The logged-feedback setup implies neither can reweight an arm never assigned in a target stratum. ([Dudík, Langford and Li, “Doubly Robust Policy Evaluation and Learning” (ICML 2011)](https://icml.cc/2011/papers/554_icmlpaper.pdf); [Swaminathan and Joachims, “Counterfactual Risk Minimization” (ICML 2015)](https://proceedings.mlr.press/v37/swaminathan15.html))

For predictive distributions, require an independently labeled holdout in each proposed scope or retain only the support-aware policy-value claim. With no overlap, abstain from point validation. If outcomes have defensible bounds, partial-identification bounds can preserve a range that may be too wide to select an action. Manski derives bounds from observed outcomes, selection rates and bounded outcomes without identifying missing potential outcomes. ([Manski, “Nonparametric Bounds on Treatment Effects” (AER 1990)](https://ipcid.org/evaluation/outros_temas/Manski%20-%20Nonparametric%20Bounds.pdf))

## Interaction and distinguishing test

Show the observed score first with exact scope, such as `90/100 intervals covered · policy A · actor group G · 2022–2024`, then a separate widening decision. A cell table shows target policy, context, outcome count, assignment evidence, overlap and disposition. Offer `Keep observed scope` or `Review widening evidence`. Changed scope or rules create a new replayable evaluation. Use text labels, keyboard and screen-reader access, and never rely on color or motion for a hold.

A proposed offline semantic test uses two fixtures with identical forecast, observed labels, cutoff and 90/100 issued-arm coverage. In one, policy B has no assigned cases in a target context. In the other, policy B has independently captured outcomes under recorded random assignment across that context, complete for each assigned case. Coverage must stay identical. Widening remains `not_established` for the first fixture and can be reconsidered only for supported cells in the second. Removing assignment evidence or withholding a later-released outcome restores the limitation. This control changes scope evidence, not the earlier score.

A model covers 90 of 100 intervals for policy A in two districts. A portfolio adds policy B in a third district where only A was assigned. The score remains valid for A while B stays unsupported. A randomized, independently measured B cohort can support a new cell evaluation. Without overlap, show a justified bound or abstain.

## Pattern pass and falsifier

P04/P05 keep conditional `supported` separate from promotion authority. P10 requires target-population semantic evidence. P14 requires label independence. P35 keeps the holdout-row denominator separate from action-by-context support. P37 requires recomputed selection evidence. P38 requires a no-overlap case that makes widening fail. No related anti-pattern was found in the inspected owner-to-association path. The proposal remains `verification_missing` until the real consumer exercises that discriminator. It is falsified if independent randomized evaluations across target cells show the original score predicts calibration and policy performance within a predeclared decision tolerance, with no decision-changing difference from support-aware evaluation.
