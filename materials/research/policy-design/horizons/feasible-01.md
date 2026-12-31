# Close Temporal Verdicts Only on Reconciled Finite Traces

## Decision

Decide when a temporal policy constraint may change a candidate’s admissibility. Extend the existing formula and step evidence paths with an explicitly closed finite trace evaluator. Keep every scheduled step index, group simultaneous propositions into one valuation, and leave unresolved cells unknown. Return satisfaction, observed violation, deadline failure, or inconclusive with its evidence chain. A simulated schedule closes from its admitted producer schedule, exact census, and terminal semantics. Real institutional case closure needs resolved evidence from the responsible institution. The monitor reports formula truth. Existing gates govern publication and implementation.

## Existing path and gap

`policy-engine/src/polisyos/ir/governance/temporal_logic.py::TemporalPolicyConstraint` checks LTL/CTL/MTL family consistency, formula shape, recursion budgets, and an MTL `finite_horizon`. `TemporalBoundedFormula.validate_bounded_shape` checks bound order and operands. These contracts do not define trace truth, atom trust, closure, partial valuations, or whether bounds include endpoints. `PolicySpec.temporal_constraints` stores them. `policy-engine/src/polisyos/policy_grammar/_impl/compiler.py::_compile_components` marks cross-component temporal constraints unsupported with `bridge_missing`. `policy-engine/src/polisyos/foundry/compile/_lowering.py` classifies the field as `governance_only`. The candidate registry hashes normalized constraints in `_classify` and refuses to merge them in `_compose_policy_sequence`. The inspected tests establish construction and preflight limits, not formula evaluation.

`bind_generic_program_graph_n5_content_observation` records incomplete physical work or a missing `(physical_spec_ref, seed, step)` census as `not_established`. `read_generic_program_graph_n5_content_observation` rebuilds the exact census and admits each saved chain through `admit_semantic_horizon_step_chain`. This is a complete-chain reader. A partial witness needs a separate resolvable prefix artifact, preserving this reader’s contract. Prior `horizon-05.md` and `interactions/clearing-05.md` cover maintenance expiry and event-window completeness. `followup.md` mentions Temporal around worker-version changes. I found no direct overlap on finite-trace formula evaluation or unknown atomic propositions.

## Research and recommendation

Bauer, Leucker, and Schallhart classify an open LTL prefix as true when every continuation satisfies, false when none does, and inconclusive otherwise. Their positions have complete atomic valuations. Their timed-word discussion says elapsed silence must reach a monitor as time progress. This supports open-prefix monitoring while leaving PolicyOS’s missing positions and lawful closure to its input contract. ([“Runtime Verification for LTL and TLTL,” §§I–II, IV](https://staff.um.edu.mt/afra1/seminar/RV-LTL-TLTL.pdf))

De Giacomo and Vardi define `last` over finite traces, giving a complete trace a meaningful endpoint. ([“Linear Temporal Logic and Linear Dynamic Logic on Finite Traces,” §2](https://www.cs.rice.edu/~vardi/papers/ijcai13.pdf)) Deshmukh et al. compute robust intervals for partial numeric signals whose Boolean result is undecided. That is a useful partial-input analogy. Its numeric margin is not evidence provenance or policy authority. ([“Robust online monitoring of signal temporal logic,” §§1, 4](https://escholarship.org/uc/item/0sh5f5d0))

I inspected RTAMT’s `AbstractDiscreteTimeOnlineInterpreter.update` and its README update example. The function updates supplied variables, evaluates online operators, and counts sampling-period deviations. Its README describes bounded-future STL output after a formula-dependent delay. It is a numeric signal monitor, without PolicyOS’s verified unknown state or institutional closure contract. Its stated Python range is 3.8–3.12, while this checkout targets Python 3.14, so it is a comparator rather than a drop-in. ([RTAMT source](https://github.com/nickovic/rtamt/blob/master/rtamt/semantics/abstract_discrete_time_online_interpreter.py), [README online example](https://github.com/nickovic/rtamt/blob/master/README.md#discrete-time-online-monitor), [Nickovic and Yamaguchi, “RTAMT: Online Robustness Monitors from STL,” §2](https://arxiv.org/abs/2005.11827))

A two-valued evaluator can treat the last row as a closed trace and missing atoms as false. It confuses an unfinished read with an ended obligation. Prefer an evaluator that computes over all consistent completions of missing cells and unknown future steps, then uses finite-trace semantics after resolved closure. Preserve shared atom identity. `p ∨ ¬p` with one unknown `p` is true under every consistent completion. `p ∨ q` with two independent unknowns stays inconclusive. Strong-Kleene propagation alone loses the tautology.

## Exact semantic probe

Use one housing-award obligation, `accepted@0 → (appeal_open U_[0,2] permit_verified)`, proposing inclusive step bounds. At step 0, `accepted` and `appeal_open` are both true. At step 2, `permit_verified` and `payment_released` may be simultaneous. Represent one valuation per step and preserve any internal gap.

| Evidence | Expected result |
|---|---|
| Trace is open through step 1, with no permit witness and deadline not reached | Inconclusive because future steps can still satisfy the until. |
| Step 1 is missing, then a resolved permit witness appears at step 2 | Inconclusive because `appeal_open@1` remains unknown before the witness. |
| `appeal_open@1=false`, followed by a trusted permit witness at step 2 | Observed violation. The witness cannot repair the earlier break. |
| Admitted coverage is complete through step 2, with no permit witness at steps 0–2 | Deadline failure. |
| `appeal_open@0=true` and a trusted permit witness appears at step 1 | Satisfied, even if later steps remain open. |

Permuting same-step atom order is a negative control and must not change the result. Also evaluate `p ∨ ¬p` with one unknown `(trace, step, proposition_id)` and `p ∨ q` with distinct unknown IDs. I did not run this probe. A witness is trusted only when its source resolves and a verifier binds it to this policy and step. Unresolved evidence remains unknown. A persisted result should bind the policy/rule version, expected index grid, atom values and witness refs, `observed_through`, and closure or deadline evidence. The admitted producer schedule and terminal semantics supply simulated-horizon closure. Real-world case closure requires resolved institutional evidence. The runtime recomputes formula truth.

Pattern pass: P01/P02 for the contract-to-consumer bridge, P04/P08 for verdict composition and time roles, P10 for semantic adequacy, and P32/P37 for resolved witnesses and closure predicates. For runtime finite-trace evaluation the state is `contract_only`, `bridge_missing`, and `semantic_test_missing`. Falsify this recommendation if an existing consumer resolves the full step census, trusted atom assignments, and lawful horizon closure and distinguishes all five cases above. The complete N5 reader is a control that should remain unchanged.
