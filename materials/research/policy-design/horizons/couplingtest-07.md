# Joint acquisition needs supported arms and decision value

*Candidate research. Primary sources and code were inspected. No experiment was run.*

## Decision

Should PolicyOS spend finite evidence budget on an acquisition that separates program components when its required assignment arm is outside the documented support, or when separation cannot change the current candidate choice?

## Evidence and identification

HUD reports that Moving to Opportunity randomized 4,604 eligible volunteer households in five cities (1994–98) among an experimental offer, a Section 8 comparison, and control. The experimental offer bundled a voucher restricted to initial moves into tracts below 10 percent poverty with mobility counseling. The comparison offered an unrestricted voucher without special mobility counseling; control received no MTO voucher. These arms identify package contrasts for that population and period. The reported design has no factorial cell independently varying restriction and counseling. That is a limit of this assignment support, not proof that a later agency cannot authorize another design. Katz, Kling, and Liebman describe the same experiment, so their paper is corroboration from the same evidence lineage. [HUD, *Moving to Opportunity Final Impacts Evaluation*, Executive Summary](https://www.huduser.gov/portal/publications/MTOFHD_fullreport.pdf#page=15) · [NBER Working Paper 7973](https://www.nber.org/papers/w7973)

Peters, Janzing, and Schölkopf give the identification boundary: with strict positivity and causal minimality, agreement under full-support single-node interventions implies interventional equivalence; support holes can let models agree under separate interventions and disagree under simultaneous ones. This is a formal result and constructed example, not evidence that MTO’s components interact. It explains why repeats on supported arms cannot identify an unsupported component cell. [*Elements of Causal Inference*, §6.8, Proposition 6.48 and Problem 6.59](https://web.math.ku.dk/~peters/jonas_files/ElementsOfCausalInference.pdf#page=138)

This focuses the open question in `resolution-00.md` on support and decision value. It differs from `resolution-05.md` on adaptive learner rules and `../interactions/versions-04.md` on assignment versus uptake. The EVSI examples in `../followup.md` do not bind probes to a bundled program’s allowed assignment set.

## Rival models and control

Synthetic binary harm risks below are an oracle, not MTO estimates. On the documented menu—control, ordinary voucher, and restricted voucher plus counseling—both models give risks 0.50, 0.40, and 0.30 respectively. They agree on each observable outcome distribution. On the absent restricted-voucher-only arm, Model A predicts 0.20 and Model B 0.45. The unrestricted-voucher-plus-counseling cell is 0.45 under both.

With the menu frozen, both models choose the bundle at 0.30. Any admissible repeat has identical likelihood under both, so it cannot separate them; separation has zero value for this choice. With 10 budget units, a proposed component-isolation study costing 12 is infeasible. A repeat costing 2 has net value −2; even a free repeat does not change the choice. Sample information matters through its effect on terminal decisions and losses, not model separation alone. [Raiffa and Schlaifer, *Applied Statistical Decision Theory*, §5.4.6](https://gwern.net/doc/statistics/decision/1961-raiffa-appliedstatisticaldecisiontheory.pdf#page=143)

If an institution authorizes restricted-voucher-only assignment, the pair predicts 0.20 versus 0.45; that arm could change the choice. This is the falsifier for the current no-acquisition recommendation. Until then, the bundle supports a package claim, not an isolated component claim.

## Existing path and recommendation

`runtime/quality/conditional_model_decision.py::ConditionalModelDecisionRequest` accepts one costed probe with group, arm, threshold, deadline, timeliness, cost, and addressee. `_assess_probe` discounts gross value by timeliness and subtracts cost; `_recompute` requests only positive-net probes. `read_conditional_model_decision` replays persisted results. Output keeps law and mandate unestablished, publishability blocked, and authority candidate-analysis-only. Its unit test covers a positive discriminating probe and a delayed negative-value probe that retains the conditional comparison. The bounded missing link for this case is `verification_missing`: the probe is not bound to a complete verified allowed-arm set. `study_protocol.py::StudyRegistration` freezes treatment and comparison assignments but uses binary arms. This does not establish a repository-wide gap.

BoTorch v0.14 `optimize_acqf_discrete` searches a supplied finite `choices` tensor and can exclude infeasible choices; for q>1 it conditions selections sequentially. Its maintainer’s finite-choice example puts construction of valid choices at the caller. This is a useful candidate-search mechanism, with no institutional authority semantics. [BoTorch v0.14 optimizer](https://botorch.readthedocs.io/en/v0.14.0/_modules/botorch/optim/optimize.html#optimize_acqf_discrete) · [Maintainer example](https://github.com/meta-pytorch/botorch/discussions/2242)

Two paths compete. Decomposing the bundled effect from assumptions risks treating a model conjecture as a supported intervention. Keeping the current menu and exposing the missing cell preserves the evidence boundary until an institution authorizes assignment. Reuse the existing conditional-decision and study-protocol owners: resolve a signed, versioned menu with intervention versions, assignment unit/probabilities, population, outcome/horizon, legal or institutional basis, capacity, cost, and deadline; intersect it with budget and timing; then test whether surviving arms distinguish rivals and can change a permitted choice or hard limit. Request a probe only when authority, support, timely positive net value, and decision impact all hold.

Show authorized arms before the missing cell and label unknown authority/feasibility `not_established`. Otherwise retain `retain_conditional_comparison` with visible limitation `structural interaction not identified under current authorized support; no decision-valued distinguishing acquisition established`. Keep publication, deployment, and claim authority blocked. Agencies approve and assign programs; PolicyOS discloses the scoped evidence boundary.

Pattern pass: P02 (acquisition bridge), P05/P32/P37 (authority and recomputed gates), P10/P17 (semantic adequacy and interactions), P21/P23/P25 (capacity, stakes, finite search), and P38 (proxy divergence). Proposed negative control: hold observed arms/outcomes fixed and remove authorization for the missing cell; a `request_probe` must disappear. Restore verified authorization, distinct predictions, and positive timely value; it may reappear. These semantic checks were not run.
