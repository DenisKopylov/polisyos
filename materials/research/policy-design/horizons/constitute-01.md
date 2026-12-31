# One question can expose a missing feasibility constraint

**Decision.** For a fixed goal and action set, recommend one source-bound question only when two mutually exclusive candidate constraints produce different action sets. This extends the goal-pivot question in `../service-01.md` with a feasibility predicate. The objective and preference stay fixed.

## Confirmed PolicyOS path

The module-level `framing_proposals.py::_drafts` creates a hard user-choice question for two deterministic percentage readings and separate `external_fact` questions from existing evidence needs. `_answered_submission` binds an answer to case, revision, frame and scope. A `select` resolves only `user_choice`. An external fact can receive `refuse_source`, which projects a restrictive planning input while leaving the need required and unobserved. The existing `test_refuse_source_keeps_need_unknown_and_blocks_acquisition_permission` checks that result. I read it but did not run it.

`ComposerModeSections.tsx::launchWithProblemFraming` forwards an accepted exact frame to launch. `generation_cycle.py` rechecks currentness, then `ProblemFramingRepository.resolve_for_n4` rebuilds the selected `DesignProblem` under `conditional_n4_planning_only`. `ConstraintContextAssembler.build` in `scientist/agent/constraint_context.py` normalizes supplied constraints and extracts a budget only from a typed comparable money ceiling. It does not discover omitted operational constraints. The missing link is a producer for competing constraints and a verified institutional evidence bridge into the selected launch. Current labels are `producer_missing`, `bridge_missing`, `verification_missing`, and `semantic_test_missing`.

## Constraint acquisition precedent

QUACQ starts with a constraint bias, generates an assignment that distinguishes remaining candidate networks, and asks a membership query. A positive answer removes candidate constraints that reject the assignment. A negative answer invokes `FindScope` and `FindC`. The original five-variable example uses domains 1–5 and equality/inequality constraints. Its target is `x1 = x5` and `x3 != x4`. The negative example `(1,1,1,1,1)` narrows to `x3,x4` and identifies inequality; the paper then separates the constraint on `x1,x5`. ([Bessiere et al., IJCAI 2013, §§3–3.2](https://ijcai.org/proceedings/2013/78))

I examined the QuAcq2 C++ loop and `Query::ask()`. The loop updates its candidate bias from Boolean answers and runs scope and constraint search after a negative result. The input accepts only “y” or “n”; invalid strings prompt again. There is no unavailable, contested, stale-source or authority state. ([QuAcq2 `quacq.cpp`](https://github.com/Dimosts/QuAcq2/blob/main/quacq.cpp#L298-L322), [`Query::ask()`](https://github.com/Dimosts/QuAcq2/blob/main/query.cpp#L118-L201)) QUACQ is a useful query-discrimination precedent under a complete candidate bias and truthful oracle. It cannot supply PolicyOS authority semantics. The source link follows mutable `main`.

## Small reference discriminator

Leicestershire County Council’s 2015 report describes an HGV that became stuck in Enderby on 27 August 2014. The road was in a 7.5-tonne restriction zone and the vehicle had legitimate access, while the chosen road was unsuitable for its size. The report distinguishes structural weight limits, which prohibit any vehicle above the displayed weight, from zone restrictions with local delivery exceptions. The County’s 2020 Network Management Plan repeats that split and points to route-specific records for a particular restriction. These dated records ground the case. They do not establish a current order or physical suitability for another route. ([2015 Highways Forum report, §§2–22](https://democracy.leics.gov.uk/documents/s101341/OW%20HF%20-%20HGVs%20using%20unsuitable%20roads%20Dec%202014.pdf#page=1), [2020 Network Management Plan, §5.3.4](https://www.leicestershire.gov.uk/sites/default/files/field/pdf/2020/12/21/Network-Management-Plan.pdf#page=80))

For one exact 7.5-tonne control object, hold objective, route, destination and vehicle fixed. Let `H_zone` mean an environmental zone restriction with a qualifying local delivery exception. Let `H_bridge` mean a structural bridge limit with no exception above 7.5 tonnes. The hypotheses are exclusive for that control object. Other route constraints can coexist.

| Candidate action | `H_zone` weight-rule result | `H_bridge` weight-rule result |
| --- | --- | --- |
| 9-tonne HGV delivers to a premise inside the zone | Passes if destination and order are verified. Road safety stays open | Excluded |
| 7-tonne vehicle makes the same delivery | Passes under either hypothesis | Passes under either hypothesis |
| 9-tonne through-trip with no local delivery | Excluded under either hypothesis | Excluded under either hypothesis |

Prompt “For this exact signed control, does the current order allow a 9-tonne delivery to this premise inside the zone, or does a structural bridge limit prohibit it? Attach the effective order or bridge record. If missing, stale or conflicting, mark unresolved.”

The question earns attention only when the 9-tonne delivery changes the next decision. The 7-tonne row is the negative control. If it is the only action in scope, ask nothing. A bare “no” or no response cannot select `H_bridge` or grant the delivery. Without resolved source evidence, output `branch=unresolved`, `9t_delivery=unestablished`, with no authorization. A verified zone order can make the delivery a candidate under the weight rule while physical safety remains unresolved. The Enderby incident shows why these checks stay separate.

## Recommendation and falsifier

A checklist supports a completeness claim when its denominator is defined. A passive log explains an observed failure. Parameter clarification refines a known constraint. The discriminator instead chooses one missing predicate by comparing its effect on today’s action set. Reuse the existing framing surface to show both hypotheses, the affected action and source need. Keep current select-frame, begin-revision and launch actions. External-fact entries stay read-only. Readback marks verified, stale, conflicting and unavailable states with provenance. A verified official artifact, issuer, rule version and effective time must bind to the selected frame before the constraint affects planning. Preserve that binding through downstream constraint projections.

**Pattern pass.** Relevant patterns are P01/P02 for the producer-to-consumer chain, P04/P05/P15/P32 for status and authority, P07/P08 for rule and time binding, P10/P37/P38 for a recomputed decision difference and its evidence source, and P13 for question cost. Falsify the recommendation if a live consumer already performs this source-bound recomputation, the 7-tonne control triggers a question, or removal of the official source leaves the 9-tonne candidate promoted. No algorithm run, replay or product test was performed.
