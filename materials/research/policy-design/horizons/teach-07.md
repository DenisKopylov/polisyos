# A refused slot does not prove the amended plan infeasible

## Decision

Should a policy design UI teach the difference between a failed placement and an infeasible plan? Yes. One slot refusal rejects that placement. Call a whole plan infeasible only after a proven no-solution result for the exact constraint snapshot. A feasible amendment is a result under a changed snapshot. Approval is a separate authority question.

## Confirmed local path

`ParticipantResponseSpec` in `policy-engine/src/polisyos/foundry/agent_sim/world/models.py` carries offers, availability, response thresholds, groups, priorities, and shared capacity. `allocate_participant_responses` in `policy-engine/src/polisyos/foundry/agent_sim/world/operators/interventions.py` applies thresholds and queue rules. If equal priority crosses the last place, it returns `not_established` with `allocation_priority_tie_unresolved`; it does not call the case infeasible or invent a tie break. `materialize_spatio_temporal_world` consumes this result, raises on unresolved allocation, and feeds resolved service into treatment and output tables. `policy-engine/tests/unit/foundry/agent_sim/world/test_intervention_assignments.py` covers the producer’s cutoff tie. `policy-engine/tests/unit/foundry/agent_sim/world/test_seed_worlds.py` checks the consumer’s status and outcome path.

This synthetic world path has no appointment UI, amended-plan witness, or deadline authority. `ScheduleSpec` validates inclusive steps, not feasibility. The teaching capability is `surface_missing`.

## Small exact control

One provider has one slot in each window, 09:00–10:00 and 10:00–11:00, with capacity one per hour. A and B each need one hour and the original deadline makes only the 09:00–10:00 slot eligible for both. The unchanged plan requires `xA = 1`, `xB = 1`, and `xA + xB <= 1`, so `2 <= 1` is false. With complete inputs and proof, infeasibility is scoped to this provider, windows, obligations, and constraint version.

Change only B’s deadline to 11:00. The witness `A 09:00–10:00; B 10:00–11:00` proves feasibility under the amended snapshot, while the original deadline remains unmet. If a second independent provider is already available, the unchanged plan may be feasible. A failed attempt to place A at the first provider must not become plan-wide failure. That is the negative control.

The same distinction transfers to a budget geometry. Two mandatory obligations cost 6 each under a cap of 10, so `12 <= 10` fails. Raising the cap to 12 gives an arithmetic witness only if the extra funding is available at the relevant time. A schedule, a budget, and an acceptable reallocation are different facts.

## Interaction and competing approaches

Option A shows a conflict set for manual edits. Option B proposes a minimal relaxation with a witness. Prefer B as a user-approved candidate while retaining A for inspection. A solver conflict set is sufficient, not necessarily minimal. OR-Tools v9.11 separates `INFEASIBLE` from `UNKNOWN` and warns that an assumptions core may not be minimal. Its [`assumptions_sample_sat.py`](https://github.com/google/or-tools/blob/v9.11/ortools/sat/samples/assumptions_sample_sat.py#L37-L57) demonstrates the core-return path; the [troubleshooting guide](https://github.com/google/or-tools/blob/v9.11/ortools/sat/docs/troubleshooting.md#L42-L80) defines statuses and limits.

Show `placement rejected`, `plan infeasible under original constraints`, `amendment proposed`, `feasible witness under amended constraints`, and `amendment not authorized` or `authority not established`. Timeout or missing capacity stays unresolved. Offer `show why`, `test amendment`, `compare`, `revert`, and `send for authorized review`. Keep both snapshots visible. Support keyboard and screen-reader use, label states in text, and make reduced-motion changes immediate.

A solver proves a property of encoded inputs. It cannot grant permission to move a deadline, reallocate funds, or publish a commitment. Show approving role and evidence status outside the solver badge.

## Research and prior work

Scott, Lesh, and Klau’s CHI 2002 vehicle-routing study found three experienced participants focused search usefully over short intervals, with weaker results over longer runs. A novice training pilot is also reported. This supports short, reversible interaction, not a claim that users understand infeasibility explanations ([CHI paper](https://www.eng.uwaterloo.ca/~s9scott/wiki/uploads/Main/scott_chi2002.pdf)). Chevalier and Cegarra studied 15 website designers. Their accessible abstract reports that constraint validity was more tied to the addressee than the source. I read only the abstract, which supports showing affected party and decision owner, not a learning effect ([article abstract](https://pubmed.ncbi.nlm.nih.gov/17153818/)).

Gupta, Genç, and O’Sullivan define conflicts and multi-point relaxations, then demonstrate item configuration. A knowledge engineer supplies the relaxation ordering, and user evaluation remains future work. This supports offering a witnessed edit while treating its ranking as a design choice ([paper, v1](https://arxiv.org/html/2204.03429)).

`materials/research/policy-design/followup.md` counts 16 booking cases: 9 have a common guaranteed choice, 3 work with full information but lack a common choice, and 4 have no full-information solution. `../interactions/clearing-00.md` adds X/Y providers, a 09:00 hold cutoff, a 10:00 referral, and funding/credit timing. They test nonanticipative choice and resource evidence, not whether users distinguish a failed slot from plan infeasibility, an exact amended re-solve, or feasibility from authorization.

## Distinguishing acceptance signal

Replay three cases through producer and consumer: refused placement with a feasible alternate, proven original conflict, amended schedule with witness. Removing the witness must remove amended feasibility. Removing approval must preserve the arithmetic witness but block authority. Unrelated row reordering must not change results. Proposed checks were not run. Falsify this if an existing surface binds results to exact versions, separates unresolved search from proof, shows the witness, and enforces approval.

Pattern pass: P02/P27 keep behavior at its owner; P03/P10 require a visible semantic result; P04/P07/P08 keep status, rule version, and clocks distinct; P05/P21/P26 separate feasibility from authority and grounded capacity; P37/P38 prevent a supplied or single-slot proxy. The amended path is `bridge_missing` and `surface_missing`. The synthetic allocator already has producer, consumer, and semantic tests for tie refusal.
