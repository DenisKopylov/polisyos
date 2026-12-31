# Learn scoped PolicyOS methods from contrasted project traces

## Decision

Test whether verified success and failure traces can propose applicability guards for existing registered methods. Keep an individually authored typed recipe as the baseline and current route. An induced guard may suggest when to consider a method, then the existing method checks still run. It cannot establish a method result, make evidence admissible, or authorize publication.

The nearest horizon work is typed fragment reuse in [craft-01.md](craft-01.md), graph search in [craft-02.md](craft-02.md), and consumer replay in [craft-03.md](craft-03.md). `agentscale-05.md` covers skill and memory lifecycle. `followup.md` and `interactions/` examine trace-dependent handoffs and decision scope. The open seam is whether contrasted, verified episodes reveal a necessary method precondition while excluding case labels that happened to travel with it.

## Confirmed PolicyOS path

`MethodValidityRequirementCompiler.compile()` emits claim-bound requirements with source precondition refs, method families, assumption, uncertainty, and limitation needs. `select_method_candidates_for_requirements()` in `policy-engine/src/polisyos/foundry/methods/selection/requirements.py` checks method family and identification mode, runtime assumption gates, negative certificates, output refs, uncertainty, and limitations. Registered methods enter its planning list as `planning_only`, `not_run`, and `not_established`. Unit tests reject absent or conflicting assumption gates. This is a substantive baseline. The inspected chooser does not derive a case-specific guard from trace history or consume a lesson as a method precondition.

`ScientistWorkflowFunnelOrchestrator._maybe_record_lessons()` creates failure lessons from typed failure cards and success lessons from a promising, admitted terminal result. `CalibrationValidationLessonPublisher.publish()` also maps a C5b bundle to a success, failure, or opportunity card. In the reflexive-memory path, `evaluate_lesson_applicability()` admits failure lessons using task family, domain, tenant, optional workflow and method-family scope, and expiry. `retrieve_reflexive_lessons()` returns warning-only anti-patterns. This reader does not turn success outcomes into method guards, and the inspected memory path is not bridged into the Foundry chooser. This is a scoped observation, not a full-repository absence claim.

## What planning research contributes

HDL learns HTN method preconditions from decomposition traces. A selected applicable method supplies a positive example. A matched method whose preconditions fail supplies a negative example. Its reported convergence uses Blocks World and simulated evacuation domains, commonly within about 70 to 200 traces. The trace must expose state at the decomposition point, so an action motif alone cannot identify the guard. These planner benchmarks do not establish policy transfer. [Ilghami, Nau, and Muñoz-Avila, “Learning to Do HTN Planning”](https://cdn.aaai.org/ICAPS/2006/ICAPS06-048.pdf#page=1).

HTN-learner and HTNLearn infer method conditions from decomposition trees and partially observed state. HTN-learner jointly learns action preconditions and effects through weighted MAX-SAT. Missing or inconsistent intermediate facts can widen the candidate explanation rather than identify a safe guard. [Zhuo et al., IJCAI 2009](https://ijcai.org/proceedings/2009/300), [Zhuo, Muñoz-Avila, and Yang, HTNLearn 2014](https://www.sciencedirect.com/science/article/pii/S0004370214000447).

Macro-FF analyzes operators and previous problem structure to generate and filter macros that reduce search effort on planning-competition benchmarks. Its sequence macros do not answer which jurisdiction, population, source window, or evidence conditions make a policy method applicable. [Botea et al., “Macro-FF”](https://webdocs.cs.ualberta.ca/~jonathan/PREVIOUS/Papers/Papers/jair05.pdf#page=1).

A small hand-authored method can already encode a guard. Pyhop’s `get_m` decomposes only when `state.clear[b1]` holds, then returns failure otherwise. Its bundled `run1.py` marks `get(b)` as failing and `get(c)` as succeeding on the same state. This is an appropriate comparator for one known rule. [Pyhop method and example](https://github.com/PCfVW/Simple-HTN-Planner/blob/master/MyPyHop.py#L1866-L1993).

## Matched scope experiment

Use synthetic difference-in-differences cases. In City A, treatment rates are 8%, 10%, and 18% across 2018, 2019, and 2020. An untreated control has 9%, 11%, and 14%. Both groups rise two points before the program. The reference result is `(+8) - (+3) = +5 percentage points`. A paired failure has the same graph, method name, labels, and rates, but the supposed control also received the program in 2020. A separate supported case changes city and program labels while preserving the untreated comparator and valid pre-period pattern. These cases distinguish the comparator condition from spurious metadata. A fourth case lacks a current 2020 control record. Its applicability is unresolved, so it is neither a positive example nor a verified failure.

Compare a manually authored typed recipe with a candidate guard induced from resolved trace states and independently checked outcomes. Hold registry, source bytes, rule version, evaluator, and output consumer fixed. Give the learner matched positives and negatives, then replay held-out counterfactual twins through the ordinary method chooser and a fresh result reader. Bind the candidate guard to method FQN and version, scope facts, supporting and contradicting trace refs, verifier provenance, and the selected method’s usual runtime evidence. Keep it advisory to method routing. A memo-tag rename is the no-op control. A stale or unavailable source must preserve the unresolved limitation. No proposed experiment was run.

The simple recipe wins when its explicit precondition makes the same supported, unsupported, and unresolved distinctions with less review burden. The learning proposal is falsified if it accepts the treated-control near miss, rejects the label-renamed positive, treats the stale case as a negative, or adds no held-out distinction beyond the authored recipe. Do not select a learned guard from trace count alone.

## Pattern pass

Relevant patterns are P01/P02 for the producer and chooser bridge, P08 for source and rule time, P10/P29 for semantic replay, P11 for success and failure memory, P13 for complexity, P14 for independent trace support, P15 for candidate-only LLM output, P17 for composition boundaries, and P37/P38 for recomputed preconditions and a property-divergent control. For learned guards in this inspected path, the state is `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, and `semantic_test_missing`. The offline experiment has `surface_out_of_scope`.
