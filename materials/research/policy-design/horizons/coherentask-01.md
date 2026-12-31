# Keep same-turn interpretations as complete candidate frames

## Decision

For one mandate utterance with two coherent readings, preserve each as a complete typed frame and compare the candidate programs produced under the same evidence boundary. Ask a focused clarification only when those candidate sets differ. Do not create a hybrid by choosing one frame’s metric and another’s denominator or time scope. The analyst may explain the utterance. A selected frame and its N4 result remain candidate-only and do not authorize an institutional action or public claim.

## Confirmed local path and limits

`ProblemFramingRepository.resolve_for_n4` reopens one revision and checks actor, exact question, `frame_id`, and `frame_scope_ref`. It persists a run-bound selection receipt, then `read_selected_problem` rebuilds `DesignProblem` from exactly one frame. `generation_cycle.py` passes that problem to `N4GenerationPort`. The served framing test checks that the emitted N4 request carries the selected goal, actor, metric, time scope, evidence need, and assumption. This prevents mixing fields from two stored frames through the selection request.

`ProblemFramingDraft.scope_ref()` hashes the statement, objectives, population eligibility, jurisdiction and time, outcome, measurement version, levers, evidence, constraints, and unknowns. `ProblemFramingSubmission._bind_question` checks distinct frame scopes and decision signatures and requires excerpts in the submitted question. These bind content. I found no validator here that checks unit, denominator, metric, and period coherence or proves all readings were proposed. A structurally valid hand-authored cross-frame candidate is a design risk, not an observed producer failure.

The ordinary `_drafts` producer derives alternatives from one compiled problem and `candidate_targets(question)`. It varies relative percent versus percentage points while reusing the compiled population, levers, and other fields. That is a narrow same-turn ambiguity path. `ProblemFramingSubmission.common_basis()` exists, but I found no call site in the searched Runtime, dashboard, and served-test paths. The missing link for broader mandate readings is a producer of coupled whole frames and a bridge that compares their N4 outputs. The single-frame consumer already exists.

Prior work covers neighboring questions. `firstmark-04.md` asks which rule fits examples, `meaning-00.md` concerns public claim use, `returnloop-02.md` composes premises with distinct owners, and `reformulate-00.md` revisits a downstream model result. The collection synthesis warns that individually feasible outputs need not form a joint decision. This case fixes one author, one utterance, and one turn.

## Witness

Consider the request, “Increase accessible transit service by 20% in River Ward during FY2027.” One reading is a weekend-capacity goal for wheelchair users in the ward: increase from 1,000 to 1,200 accessible seat-hours per weekend, with 200 added seat-hours as the candidate intervention. Another is an annual-reach goal: increase distinct ward residents receiving at least one ride during all of FY2027 from 100 to 120, which needs person-level rider counts. Each binds a different objective, population definition, metric, period, measurement version, and lever.

A cross that keeps the weekend period and seat-hour metric but borrows the annual distinct-rider denominator is type-shaped yet unit-incoherent. With schedule data alone, the capacity reading can be evaluated while the rider outcome stays unavailable. The readings can create different candidate programs and evidence needs. No legal or program authority follows from this illustrative case.

## Evidence, interaction, and falsifier

AmbiQT modifies Spider schemas to create four types of ambiguity and gives one question two valid SQL readings. Its §6.2 separates “either reading in top-k” from coverage of both. The [paired evaluator](https://github.com/tomartushar/AmbiQT/blob/master/benchmark/col-synonyms/evaluate.py#L935-L1068) scores each alternative and counts joint coverage. This is a useful set-coverage test. Its altered database schemas and SQL semantics do not validate policy meaning ([Bhaskar et al., EMNLP 2023](https://aclanthology.org/2023.emnlp-main.436/)).

AmbigQA pairs plausible answers with minimal rewrites that make each answer unambiguous. Its 14,042 NQ-Open questions and annotator process show how alternatives can be represented and how hard completeness is. Its open-domain QA task does not establish completeness for policy mandates ([Min et al., EMNLP 2020](https://aclanthology.org/2020.emnlp-main.466/)). Bruns and Godefroid’s generalized model checking returns unknown only when completions of a partial Kripke structure disagree on a property. This supports the analogy of asking only when candidate consequences diverge. Their formal systems are transition models, not policy-frame semantics, and their CONCUR paper is an extended abstract with proofs omitted ([Bruns and Godefroid, CONCUR 2000](https://patricegodefroid.github.io/public_psfiles/concur2000.pdf)).

Show the exact utterance, both complete frames, differing fields, and candidate output under each. If outputs match, display the shared candidate with both frame references and defer the question. If they differ, ask one question naming the decisive field and consequence, with “keep both unresolved” available. Use a labelled keyboard-operable choice and announce status changes without moving focus.

A proposed synthetic replay should pass the ambiguous request through the ordinary producer and compare fresh-read N4 candidate sets for two curated frames. The cross should stay unresolved or be rejected by a semantic verifier. The control adds “weekend seat-hours” to the request, yielding only the first frame and the same result as that frame in the ambiguous case. Reordering frames must leave each frame’s result unchanged. The recommendation is falsified if the current route already emits both coupled readings, compares their N4 candidates, and prevents the cross, or if per-field clarification yields equal decisions with fewer false hybrids. This replay was not run.

Pattern pass: P02 for the comparison bridge, P04 for unresolved branches, P05 and P15 for candidate authority, and P10 for semantic adequacy. For general multi-field readings, `producer_missing`, `bridge_missing`, `verification_missing`, and `semantic_test_missing` remain. The proposed interaction surface was not inspected, so no surface label is claimed. No tests, builds, or product experiments were run.
