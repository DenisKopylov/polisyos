# Eligibility Sets Must Precede Slot-Level Learning

*Candidate research. Replay proposal not run.*

## Decision

Log each opportunity's source-owned eligible set and resource slot count separately. Keep CG5's deterministic, gate-aware router for now. A sleeping-bandit ranker could help only after repeated authorized choices have current eligibility records and independently resolved outcomes. It may rank eligible candidates within actual capacity. It cannot change eligibility or publication.

Kleinberg et al.'s sleeping-bandit model varies the available set by round and compares performance with the best ordering that selects its highest-ranked available action. It assumes one action per round. One slot can fit that shape when availability is logged before selection. Multiple coupled slots need a joint feasible allocation and shared budget. [Kleinberg et al., *Regret Bounds for Sleeping Experts and Bandits* (COLT 2008)](https://www.cs.cornell.edu/~rdk/papers/colt08.pdf#page=1)

## Confirmed checkout path

`policy-engine/src/polisyos/runtime/quality/grounding_active_controller.py::GroundingActiveController._select` sorts typed blocker actions by ordinal cost, family, and blocker ID. It picks the cheapest decisive candidate within budget and abstains on cross-family ties. `DEFAULT_ACTION_BUDGET=3` is an ordinal cost ceiling, since verify costs 1, adversarial validation 2, acquisition 3, and human elicitation 4. It is not a slot count. `certificate_for` records candidates, blockers, source refs, the selection reason, and reference epoch/hash. Its `(0,1)` success-probability interval is cold-start uncertainty, not assignment propensity. The certificate is explicitly non-authoritative. `design_generation.py::_cg5_action_certificate` includes it in a grounding certificate chain and retained replay.

`policy-engine/src/polisyos/foundry/methods/catalog/causal/causal_rl.py::CausalBandit.pure_step` accepts `n_arms>2` but rounds `linspace(0,1,3)` to `[0,0,1]` when `n_arms=3`. Duplicate action-0 indices receive separate UCB counts, then collide in label-keyed `arm_estimates`, `arm_cis`, and `arm_pull_counts`. With every recorded Y value 0.4 under action 0 and 0.6 under action 1, `c=2`, and one initial pull per index, the first three treatment actions are `[1,0,1]` for two arms and `[1,0,0]` for three. The three-arm index sequence is `[2,0,1]`. This is method arithmetic. Production use and a real slot experiment are unestablished. `TestCausalBandit.test_finds_best_arm` checks a synthetic two-arm ranking. No per-round eligible set, slot, or propensity enters this method.

`policy-engine/src/polisyos/scientist/methods/search/measurement_voi.py::_rank_request` checks one experiment's access, cost, deadline, and decision-changing signal. It does not allocate shared slots. No current route defect is established. Outcome learning lacks a record binding eligibility, capacity, assignment probability, and outcome.

## Evidence and limits

Kleinberg et al. (2008) and Kanade et al. (PMLR 2009) were read directly at their availability and regret models. Kanade et al. separate stochastic and adversarial availability/reward assumptions. These theories do not determine PolicyOS institutional eligibility. [Kanade et al., formal sleeping-bandit model](https://proceedings.mlr.press/v5/kanade09a/kanade09a.pdf#page=2)

Dudík, Langford, and Li's ICML 2011 paper was read directly at its logged context/action/reward setup and IPS/DR equations. Small behavior probabilities raise IPS variance. This estimates average value for logged contextual feedback. It does not establish causal identification under unmeasured confounding or authority to deploy. Zero-support actions cannot be evaluated from logged rewards alone. [Dudík et al., *Doubly Robust Policy Evaluation and Learning*](https://icml.cc/2011/papers/554_icmlpaper.pdf#page=2)

Ray RLlib's pinned 2023 source was read directly. `ActionMaskEnv` emits each step's mask and raises on invalid actions. `ActionMaskModel.forward` sends masked logits far below valid ones before sampling. The example has a `--no-masking` negative path. It verifies discrete legality, not propensities. [Ray action-mask environment](https://github.com/ray-project/ray/blob/7f1bacc7dc9caf6d0ec042e39499bbf1d9a7d065/rllib/examples/env/action_mask_env.py#L6-L38), [masked model](https://github.com/ray-project/ray/blob/7f1bacc7dc9caf6d0ec042e39499bbf1d9a7d065/rllib/examples/models/action_mask_model.py#L97-L112), [example and negative path](https://github.com/ray-project/ray/blob/7f1bacc7dc9caf6d0ec042e39499bbf1d9a7d065/rllib/examples/action_masking.py#L22-L28)

## Proposed receipt and replay

Freeze the candidate set and exclusion reasons against source, rule version, and cutoff. Record slot count and institutional source separately. Persist context, set digest, policy version, slot ID, conditional probability, selection, delivery/refusal, outcome definition, and independent resolver. Show reviewers capacity and eligibility before the `eligible`, `stale`, `ineligible`, `capacity_exhausted`, `selected`, and `outcome_pending` states. Provide source and assignment trace links in a keyboard-operable table. Keep ranking candidate-only.

A synthetic one-slot replay gives a known support result. At 09:00, A and B are current and C is stale, so the set is `{A,B}` with probabilities `(0.5,0.5,0)`. Addressed draw `u=0.8` selects B and its observed outcome is 4. A target choosing C has zero support here, so its value is `not_established`, not zero. At 09:10, a current C record arrives. The set becomes `{A,B,C}` with probabilities `(0.50,0.25,0.25)`. Draw `u=0.90` selects C and the observed outcome is 8. C's support begins at 09:10 and cannot backfill the earlier cutoff.

Append a stored row for another case with no A/B/C action ID, slot ID, or eligibility reference. The opportunity denominator, set digest, probabilities, and choice must stay unchanged. This inert storage-row no-op distinguishes storage growth from C's real late eligibility. Address draws by opportunity ID and policy version with canonical action IDs. Candidate reordering must preserve probabilities and choice. Removing C's current evidence must remove it from the later set and set its probability to zero while preserving the earlier record. These controls expose RNG shifts and eligibility laundering.

`horizons/unsampled-03.md` covers context requeue, `horizons/retrain-03.md` worker qualification, and `horizons/formation-03.md` plus `interactions/frontiers-05.md` logged support. `followup.md` covers comparison-set rank changes. This note isolates exact set and slot logging.

## Pattern pass

P02/P12 cover the eligibility-to-assignment bridge. P04 keeps stale, ineligible, and capacity-exhausted distinct. P05 keeps ranking away from institutional authority. P07/P08 bind rule versions and time roles. P10 requires semantic outcome checks. P14 requires effective independence accounting. P35 preserves distinct-action counts and the complete opportunity denominator. P37 requires recomputed membership. P38 is exercised by duplicate labels and removing C's evidence. For the proposed learning extension, the states are `bridge_missing`, `verification_missing`, `surface_missing`, and `semantic_test_missing`. Falsify the gap if a live consumer already binds these fields and refuses zero-support targets. Falsify the ranker if candidate-order permutation changes selection. Acceptance requires consumer replay to preserve the zero-support, storage-row, alias, and order controls. No promotion is recommended.
