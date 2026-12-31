# Evidence-qualified exceptions must control default rules

## Decision

Decide when a qualified exception may defeat an active base obligation in Lex’s exact-edition comparison, and how missing or conflicting facts affect the result. Recommend an explicit, scoped defeater relation in the existing rule path. Keep predicate status separate from priority. Two incomparable applicable exceptions remain a conflict until competent interpretation orders them.

## Checkout evidence

`policy-engine/src/polisyos/lex/legal_evaluation/edition_comparison.py::_selected_rules` evaluates `when` expressions over strict boolean, integer, and string facts. It skips unresolved conditions with a limitation. It also marks `NormApplicability.conditions` and recursive `exceptions` as `unsupported_rule_scope`. `evaluate_legal_edition_case` sends the selected rules to `LegalPass`; a resolved blocker sets `candidate_blocked` even when another rule added a limitation. An independent exception therefore has no relation to suppress its baseline rule in this path. A missing exception predicate can leave the base blocker active alongside an unresolved limitation. This is an observed composition boundary, not a shipped failure.

The integration test `policy-engine/tests/integration/lex_ir_foundry/test_legal_edition_comparison.py::test_exact_editions_competing_sources_and_scoped_exception_removal` demonstrates the current manual guard. The transfer rule’s `when` excludes the `specialist` group. A source provision for the exception is a required dependency, and its removal makes transfer rows conditional. The test establishes exact-edition replay, scoped removal, and candidate projection. It does not test an independent exception suppressing an active blocker or conflicting predicate evidence.

`NormApplicability` already has recursive `exceptions` and typed `ConditionExpr` in `policy-engine/src/polisyos/ir/analytics/applicability.py`. Reuse is plausible. `LegalEditionCase.facts` carries no per-fact source, verification, freshness, or contested state, so evidence sources are flattened before evaluation.

## Enacted rule and exact outcomes

Federal law sets the ordinary minimum at $7.25 per hour and permits an employer to use a $4.25 youth rate for the first 90 consecutive calendar days after initial employment. It applies only to an employee under 20. The Department of Labor explains that the clock begins on the first day worked and counts calendar days. Its fact sheet is nonbinding guidance. Assume a covered employee and no higher state or local minimum. [29 U.S.C. §206(a)(1)(C), (g)(1), (g)(5)](https://uscode.house.gov/us/usc/119-118/t29/s206/) · [WHD Fact Sheet #32](https://www.dol.gov/agencies/whd/fact-sheets/32-minimum-wage-youth)

With verified age 19 and first workday October 1, 2026, December 29 is day 90, so the $4.25 floor is permitted. December 30 is day 91, so the federal $7.25 floor applies. If first-day records conflict between September 30 and October 1, December 29 could be day 91 or day 90. Preserve a contested predicate and conditional candidate result until evidence is reconciled. A missing first-day fact is unresolved. A priority number cannot settle either evidence case.

Section 206(g)(3) separately prohibits displacement to hire at the youth rate. DOL says a violation does not remove the employer’s eligibility to pay the youth rate to other otherwise eligible employees. Represent displacement as its own obligation. It does not defeat every youth-rate calculation. The example’s rate outcome is a statutory reading under the stated federal-only assumption.

## Runtime comparison and recommendation

Catala’s exception tree lets one exception defeat its base rule, and two applicable exceptions without an ordering produce a conflict. Its guide calls that ordering a legal interpretation. In the 0.9.0 runtime, `handle_default` treats an empty exception as absent and takes a boolean base condition. Two exception values raise `ConflictError`. Clerk can run scope tests through the interpreter and compiled backends. These sources support deterministic conflict behavior; they do not bind facts to evidence or authority. [Catala exceptions and conflicts](https://book.catala-lang.org/en/2-2-conditionals-exceptions.html) · [Catala 0.9.0 runtime source](https://ocaml.org/p/catala/0.9.0/src/catala.runtime_ocaml/runtime.ml.html) · [Clerk reference](https://assets.catala-lang.org/clerk.html)

One approach requires authors to make every `when` guard mutually exclusive. It reuses the current backend, but an omitted guard leaves the base blocker active. A second approach evaluates an explicit exception relation after resolving each predicate against content-bound, versioned evidence. Recommend the second. Extend the existing `NormApplicability` and Lex path where relation semantics are explicit. Preserve `true`, `false`, `unknown`, and `contested` predicate states before deterministic rule execution. Unknown evidence cannot silently become an absent exception. Multiple applicable exceptions without a source-backed ordering return conflict.

Inputs include jurisdiction, rule version and effective time, age evidence, first-workday evidence, wage, and any higher local floor. The persisted candidate result should identify active and defeated rules, evidence refs, limitations, and the conditional or conflict reason. PolicyOS can custody provenance and replay for that explanation. It cannot establish a payroll fact from an employer assertion or sign an employer’s determination.

## Distinguishing replay and patterns

Proposed and unrun replay: day 90 permits the $4.25 option, day 91 returns to $7.25, and a job-title-only change leaves the result unchanged. Removing first-day evidence produces a conditional result. Conflicting first-day sources produce a contested predicate. Two independently applicable, differently valued exceptions produce conflict in either input order. Removing the exception source while keeping its label cannot retain an accepted exception. Clerk can compare interpreter and compiled scope-test results after the facts are admitted.

Relevant patterns are P01/P02 for the missing defeater bridge, P04 for mixed unresolved states, P05 for candidate authority, P07/P08 for rule and time replay, P10 for semantic adequacy, P32/P37 for evidence-bound predicates, and P38 for the divergent base-plus-exception case. The independent-defeater extension has `bridge_missing` and `semantic_test_missing` in this path. Falsify this recommendation if a canonical consumer already resolves `NormApplicability.exceptions` against bound predicate evidence and passes the missing, conflict, order, and removal cases. No PolicyOS test or Catala experiment was run.
