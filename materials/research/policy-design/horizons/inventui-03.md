# Bounded wildcards for provisional policy frames

## Decision

Which open facets in `ProblemFramingDraft` should a person vary in parallel, and which need an accountable answer before a selected frame governs work? Extend the existing candidate path with bounded, user-steered exploration of declared alternatives inside a fixed scope envelope. Missing facts remain evidence needs, protected constraints remain fixed, and generated frames remain `candidate_unverified`. Exploration order carries no policy authority.

## Current path

In this checkout, `framing_proposals.py::_drafts` forks only when `candidate_targets()` finds distinct numeric readings. “From a 40% baseline, increase the outcome by 10%” yields 44% and 50% targets. Each draft requires concrete objective, population, jurisdiction/time, outcome, measurement version and lever space. `ProblemFramingSubmission` caps the set at eight, rejects duplicate scopes, and `common_basis()` intersects identical facets while hard unknowns remove affected scope.

The served `ProblemFraming` card shows candidate frames, user-choice options with action/admissibility/group/cost effects, and external facts with next work. Hard user choices require an answer before confirmation. `resolve_for_n4` binds actor, revision and exact scope, then persists a selection for `conditional_n4_planning_only`. The existing `test_ambiguous_percentage_target_keeps_both_candidate_frames` checks both targets, refusal, and explicit percentage-point wording collapsing to 50%.

Two limits are material. Multi-axis expansion with budget and coverage accounting is absent. Also, `ProblemFramingDraft._candidate_basis` only accepts literal request-text constraints and rejects evidence refs. An externally signed mandate cannot be bound as a protected constraint in this draft. Resolve that at its evidence owner; a planner must block on a missing protected binding rather than infer or drop it.

## Research and prior interaction

Voyager 2 lets analysts pin some chart properties and vary selected ones with wildcards. CompassQL reads default field alternatives from the known schema and other alternatives from configured enums. Its README `mark: "?"` example returns fully enumerated specs and can choose by perceptual effectiveness; tests check default enum availability and preservation of supplied enums. This ranking has no policy admissibility meaning. The paper’s 16-person lab study found increased field coverage and comparable targeted question-answering; wildcards were used less often, and the authors call for isolated and longitudinal study. It does not establish value for policy professionals or normative choices. ([Voyager 2 paper](https://idl.cs.washington.edu/files/2017-Voyager2-CHI.pdf#page=7), [CompassQL README](https://github.com/vega/compassql#readme), [wildcard source](https://github.com/vega/compassql/blob/master/src/wildcard.ts#L415-L433), [wildcard tests](https://github.com/vega/compassql/blob/master/test/wildcard.test.ts#L108-L122).)

`interactions/studio-01.md` rightly preserves alternative readings and delays full specification. `interactions/studio-05.md` warns against scoring across different populations, baselines or objectives; generated comparisons must share a fixed envelope.

## Slot rule

| Facet | Vary when… | Hold or ask when… |
| --- | --- | --- |
| Objective/outcome | The wording supports distinct interpretations with different consequences. | A decision needs one accountable objective or value rule. |
| Population | The user requests distributional scenarios over declared cohorts. | Eligibility or claim coverage is binding or unresolved. |
| Jurisdiction/time | The user names planning regions/windows and policy, evidence and valid times stay distinct. | Governing scope comes from a protected source. |
| Lever space | Alternatives are explicitly proposed and typed within the envelope. | Feasibility, authority or causal evidence remains unvalidated. |
| Constraints | Never as a free wildcard; carry each verified restriction across all branches. | Missing, stale or contested protected sources block the affected comparison. |
| Evidence needs | Never as guessed values; show conditional results only when their inputs exist. | Missing/stale facts remain unknown and route to evidence acquisition. |
| Workflow state | Never. | Proposal, answer, selection and launch are explicit transitions. |

A person should be asked only for a choice they own and only when the next action depends on it. A missing measurement is not a choice. Objective, population and jurisdiction may be explored as candidate scenarios, but cannot become a single public scope by planner ranking.

## Interaction, audit and oracle

Add a user-invoked “Explore alternatives” action to the existing candidate surface. Let the person mark eligible facets as fixed or varied, inspect sourced options and the combination count, then review grouped concrete frame cards. Keep a single-frame path for already-scoped work. Show unavailable/stale evidence with its source time and next work; do not put it in a choice menu. Preserve keyboard order, visible focus, live status/errors and a no-motion reading path.

Audit the original question and spans, axis/options and provenance, fixed constraints and source status, rule/schema and relevant times, budget, pruning reason and uncovered combinations, exact scope refs, evidence freshness, actor and later selection.

Synthetic oracle: “From a 40% baseline, increase the outcome by 10%, while keeping accessible evening service,” plus two user-supplied levers. Two interpretations (44% relative, 50% percentage points) crossed with two levers yield four candidate frames. Mark the 40% baseline stale: show arithmetic targets but emit no effect estimate or preferred lever. Carry a separately supplied protected accessibility floor through all four; unresolved binding blocks comparison.

Assert four frames, same constraint binding, stale evidence, no recommendation, and exact selection/readback. Removing the evidence binding suppresses effect output; removing protected binding blocks; editing the question invalidates selection. Keep the served explicit “10 percentage points” control at one 50% target. These are proposed checks, not run results. Falsify the planner recommendation if the current explicit-choice flow already exposes all decision-changing cross-axis interactions within the same budget.

## Pattern pass

P04/P05/P15 cover status composition and candidate authority; P10 requires a semantic removal case; P13 rejects mandatory questions without decision effect; P03 requires visible uncertainty and coverage. The proposed planner remains `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `surface_missing` and `semantic_test_missing` until wired and exercised.
