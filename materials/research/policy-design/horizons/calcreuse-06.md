# Reuse SAT learning only within a pinned guarded policy base

## Decision

For repeated finite policy-rule checks, compare rebuilding active clauses after a rule change with varying assumptions over a guarded formula. Keep reconstruction as the correctness reference and fallback. Trial persistent guards only for repeated what-if queries on one compiled base, and rebuild after a changed authority or evidence edition. Solver status does not decide which institutional edition is current.

## Confirmed PolicyOS path

The closest inspected owner is `scientist/policy_design/objectives.py::ObjectiveStack.evaluate`. It calls `assess_period_capacity` in `_period_capacity.py`, which checks scheduled loads against named capacity. The result becomes a typed `program_period_capacity_constraint`, blocking reason, and `PolicyEvaluationVector` metadata. `test_three_costs_must_fit_both_the_selected_week_and_the_year` persists and reloads its candidate before evaluation. Allocations of 28, 28, and 28.000000000000000001 in one week exceed capacity 84. Moving the last to the next week makes it feasible while aggregate `budget_ratio` stays the same. This is the existing arithmetic constraint path and a candidate reuse point for later solver work.

`PolicyArtifactBuilder._build_constraint_report` persists a `ConstraintSatisfactionReport` with the evaluation’s hard constraint statuses, values, thresholds, sources, and blocking reasons. `build_policy_output_bundle` places its reference in workflow state. `TranslatorCompliancePass` turns report entries into `reported_constraint_evaluation` claim-basis rows and records their limits. The report has no full SAT assumption vector, solver version, or failed-assumption core. Thus the current capacity capability is wired. A SAT-specific `producer_missing`, `artifact_missing`, `bridge_missing`, and `semantic_test_missing` remain on this inspected path. This is not a repository-wide absence claim.

## IPASIR contract and implementation

The IPASIR header and original [SAT Race 2015 interface description, §4](https://cca.informatik.uni-freiburg.de/papers/BalyoBiereIserSinz-AI-16.pdf#page=12) say clauses passed to `ipasir_add` cannot be removed, but optional clauses can be guarded by activation literals and assumptions. Each `ipasir_assume` applies to the next solve. `ipasir_solve` returns SAT, UNSAT, or interrupted. Failed-assumption queries are available only after UNSAT and before another add or assume call. Their returned set is sufficient for that conflict, with no minimality or legal status promised. [IPASIR header](https://github.com/biotomas/ipasir/blob/master/ipasir.h#L73-L134).

The [SAT Competition 2020 incremental track](https://satcompetition.github.io/2020/track_incremental.html) explains why independent solves may repeat work that a solver can retain, including learned clauses. This is an opportunity, not a latency guarantee. CaDiCaL’s IPASIR wrapper forwards `add`, `assume`, `solve`, and `failed` to its solver API. Its `test/api/example.cpp` gets SAT, then assumes `TIE` and gets UNSAT, with `TIE` reported in the failed set and `SHIRT` absent. A later `¬SHIRT` assumption returns UNSAT with a different failed literal. This actual API test does not measure PolicyOS rule-deletion performance. [CaDiCaL IPASIR wrapper](https://github.com/arminbiere/cadical/blob/rel-3.0.1/src/ipasir.cpp#L17-L34), [CaDiCaL API example test](https://github.com/arminbiere/cadical/blob/rel-3.0.1/test/api/example.cpp#L16-L60), and [CaDiCaL 3.0.1 API header](https://github.com/arminbiere/cadical/blob/rel-3.0.1/src/cadical.hpp#L268-L312).

## Competing approaches

Rebuilding encodes only the active rules for each exact rule and evidence version. It costs a fresh solver setup and forfeits cross-query learning. Its advantage is a simple replay record and no disabled clauses accumulating in the solver. Keep this as the oracle for correctness and use it when a rule’s content, compiler, or source basis changes.

A guarded base encodes each optional clause `C` as `(¬a_r ∨ C)`. Every solve explicitly assumes `a_r` when the rule is active and `¬a_r` when inactive. Omitting a rule’s activation assumption leaves the solver free to deactivate it, so a partial vector is not an admissible query. A retained solver can then reuse internal consequences across assumption sets while the guarded formula and encoder remain fixed. The cost is one guard per optional rule, a larger clause base, and a requirement to bind the complete assumption vector to the query. Rebuild if the base changes unless every old clause was guarded and the changed version can be safely represented by new guarded clauses.

Prefer this guarded trial only where repeated same-base checks are common and a same-budget benchmark shows lower end-to-end cost. Capture the rule manifest, compiler and formula fingerprint, solver/version, complete assumptions, result, and any failed assumptions before the next solve invalidates access to the prior core. Preserve `unknown` separately from SAT and UNSAT.

## Distinguishing sequence and authority boundary

Use the fixed base `F = {(¬a1 ∨ x), (¬a2 ∨ ¬x), (¬a3 ∨ y)}`. With assumptions `(a1, a2, a3)`, expect UNSAT. With `(a1, ¬a2, a3)`, expect SAT and a model with `x=true, y=true`. Re-enable `a2` and expect UNSAT again. Run the same calls on a fresh rebuilt solver and compare statuses. For every returned core, replay only its reported assumptions against the same base and require UNSAT. Keep the unrelated `a3` rule active through the sequence. Toggling `a2` must not change `y`; toggling `a3` alone must not change the `x` conflict. Do not require a cross-solver core to be minimal. This proposed experiment was not run.

A rule retraction is an institutionally sourced successor rule edition with scope and effective time. The solver may use that admission to deactivate a clause in a candidate query. Evidence withdrawal changes the support/currentness of a fact and its dependent claim through the evidence lifecycle. An UNSAT core identifies assumptions sufficient for one encoded contradiction. It does not revoke evidence, interpret a law, establish an objection, or replace the current authority reader. P04, P05, P07, and P10 apply, with P01/P02 for the missing SAT producer and bridge and P13 for guard-storage cost.

The guarded recommendation is falsified if warm and fresh runs disagree on SAT/UNSAT, a core replay is satisfiable, or repeated same-base workloads show no meaningful gain after guard overhead. Keep reconstruction if changed rule/evidence bases dominate.
