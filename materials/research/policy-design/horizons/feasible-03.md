# Select one nonanticipative policy against a joint path event

## Decision and current path

Choose among evaluating a named adaptive policy, selecting after each full scenario path, and selecting one rule from decision-time observations. The decision should be the last. Score named policies with a joint path event and show hindsight as an unattainable upper bound.

`policy-engine/src/polisyos/runtime/quality/policy_trajectory.py::PolicyTrajectoryRequest` accepts two to twelve alternatives. `_project` receives one Foundry simulation result per alternative, builds its calendar, then `_transition` projects a candidate path. The reader excludes empirical causal validation, external execution, protected-action authorization, and publication authorization. `TrajectoryObservation` separates `measured_at`, `received_at`, and `verified_at`; `_observation` treats a signpost verified after `request.as_of` as unavailable for switching. `ir/governance/temporal_logic.py::TemporalPolicyConstraint` validates formula family, scope, time domain, and clock field. Candidate identity binds it, but explicit component compilation reports `bridge_missing` for cross-component temporal constraints. The scenario selector itself is `absent/unallocated` in this route.

This differs from [multi-institution local histories](fractures-01.md), where controllers have distinct observations, and [preserving a rail return option](optionvalue-02.md), where a future branch awaits a later act. Here one rule maps its observable history to a future action.

## Research and design choice

Steinbach defines nonanticipativity through measurability against time-varying information fields and covers delayed observations and foresight. In mpi-sppy 0.14.0, `create_EF` equates variables declared nonanticipative at shared scenario-tree nodes. The tree encodes which histories share a decision. `add_chance_constraint` aggregates binary scenario indicators over EF probability weights. One scalar indicator can encode the AND of all required measures and dates. An indexed indicator yields one constraint per index, so marginals can pass while their conjunction fails. The aggregator is unconditional over EF weights. `P(joint success | history h)` needs a separate conditional event and normalized probability mass. [Steinbach, *General Information Constraints in Stochastic Programs*](https://webdoc.sub.gwdg.de/ebook/e/2003/zib_2/reports/ZR-01-24.pdf#page=3), [mpi-sppy 0.14.0 `create_EF` source](https://mpi-sppy.readthedocs.io/en/stable/_modules/mpisppy/utils/sputils.html), [mpi-sppy `add_chance_constraint` source](https://github.com/Pyomo/mpi-sppy/blob/main/mpisppy/utils/chance_constraint.py#L35-L101).

The mpi-sppy test uses a four-scenario closed form. It checks the scalar EF constraint and robust `alpha=0`, then shows that indexed indicators choose their own cheapest scenarios. That assertion exposes separate marginal support. The official `cc_capacity` example uses shared root capacity and per-scenario `served` indicators; ten ramp demands with `alpha=0.2` yield capacity 80. These establish a finite EF pattern, not PolicyOS integration or conditional policy evaluation. [mpi-sppy `test_chance_constraint`](https://github.com/Pyomo/mpi-sppy/blob/main/mpisppy/tests/test_chance_constraint.py#L28-L175), [mpi-sppy `cc_capacity` example](https://github.com/Pyomo/mpi-sppy/blob/main/examples/chance_constraint/cc_capacity.py#L355-L425).

A simple route scores supplied policies on their selection sample and reports marginal rates. A stronger route enumerates a bounded set of contingent rules, enforces nonanticipativity per observation history, then applies one pathwise indicator to all constraints. Prefer it for small finite cases. SAA optimizes over sampled scenarios. Wang and Ahmed’s CVaR portfolio method uses an independent sample for feasibility assessment. That is a validation discipline, not a theorem for this joint chance gate. Exhaustive declared support allows exact verification of that finite model. A simulated selection sample cannot establish out-of-sample reliability. [Kleywegt, Shapiro, and Homem-de-Mello, *The Sample Average Approximation Method for Stochastic Discrete Optimization*](https://doi.org/10.1137/S1052623499363220), [Wang and Ahmed, *Sample Average Approximation of Expected Value Constrained Stochastic Programs*](https://optimization-online.org/wp-content/uploads/2007/11/1835.pdf#page=1).

## Small public oracle

Four equiprobable paths have a verified decision-time signal: `red={s1,s2}` and `blue={s3,s4}`. Event `J=1` means both budget and service limits hold over the whole path. Require `P(J=1) >= 3/4`.

| Path | Available signal | Named policy action | Budget | Service |
| --- | --- | --- | --- | --- |
| s1 | red | A | fail | pass |
| s2 | red | A | pass | fail |
| s3 | blue | B | pass | pass |
| s4 | blue | B | pass | pass |

Named rule `red→A, blue→B` passes each marginal on three paths, but the joint event on two, so its rate is `1/2` and it fails. Nonanticipative rule `red→B, blue→B` passes both on s1, fails service on s2, and passes both on s3 and s4. Its joint rate is `3/4`. Hindsight chooses B on s1, C on s2, then B on s3 and s4, reaching `1`. C repairs s2, which shares the red history with s1, so that assignment is not executable as one rule. This is an exact hand oracle for its declared support and probabilities.

## Discriminator and limits

Replay rows through named-policy evaluation, hindsight, and nonanticipative selection. Joint rates are `1/2`, `1`, and `3/4`. If red is measured before a decision but received or verified afterward, assert scenarios with the same predecision history receive one action and the selected map has no `red`/`blue` branches. This catches leakage even when a constant B rule preserves the `3/4` score. Row permutation is a neutral control and must preserve rates. Keep policy, path indicators, denominator, rule version, and decision-time evidence refs together. Use separate validation trajectories for fitted or sampled probabilities. The result is candidate feasibility under a declared model, not evidence about the real distribution or permission to act.

Pattern pass: P01/P02 for the missing scenario producer-to-reader chain, P04/P05 for composed status and candidate authority, P07/P08 for replay and decision-time clocks, P10/P23 for semantic adequacy under consequential commitments, and P29/P32/P37/P38 for replayable bindings, predicate provenance, and the divergent hindsight case. Falsify this proposal if a current consumer already enforces one rule per available history and evaluates a conjunctive path indicator against independently checked probabilities. No experiment was run.
