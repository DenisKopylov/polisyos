# Recourses 02 — Keep a feasible incumbent separate from a checked bound

## Decision

Use `BudgetMILP` for incumbents and bounds; keep feasibility, solver-reported bounds and independently checked certificates separate. `SearchLedger` and finite frontiers remain candidate records. The compute owner authorizes same-digest reruns within delegated budget; the budget authority grants more. The model owner revises objective/constraints as a new digest. The decision owner routes a feasibility-checked incumbent to scoped appraisal with optimality unresolved. The solver cannot approve or publish policy.

## Confirmed local path

`policy-engine/src/polisyos/foundry/methods/catalog/optimization/milp.py::BudgetMILP._solve` reads `Objective().BestBound()` on `FEASIBLE`/`OPTIMAL` and records bound/incumbent status, solver ID, target gap, method version and `_problem_fingerprint`. That fingerprint binds objective direction, budget, item domains/coefficients and constraints, but not policy claim, threshold or authority rules. `SolverRunner.execute` records backend versions in a runtime fingerprint that must stay with the result.

`test_budget_milp_matches_independent_complete_enumeration` checks a small optimum against a separate enumerator. `test_budget_milp_stopped_incumbent_has_no_invented_exact_bound` keeps incumbent 29 with unknown bound. I read, did not run them; neither tests a bound crossing a policy threshold or a proof artifact.

`core/contracts/search.py::SearchLedger` holds candidate, corpus and completeness fields. `run_finite_program_search` records evaluated, open, limited and excluded trials; the portfolio computes a Pareto frontier from feasible observations. The governed S2 operation persists its ledger as candidate-only. None represents a global objective bound. The existing solver result has `surface_missing`: `ArtifactViewerRegistry.tsx::hasTypedViewer` finds no typed viewer, so the inspector falls back to JSON, and Composer has no bound action panel. Independent proof production/checking is `absent/unallocated` end to end on this path: no proof artifact, producer, verifier or orchestration bridge is wired.

## Solver evidence and limits

The OR-Tools v9.15 `MPObjective::BestBound` function delegates to the selected solver interface. The API limits the bound to discrete problems. Its v9.15 `SharedResponseManagerTest.BestBound` is a CP-SAT test, not MPSolver. It keeps objective 12 and bound 2 at `FEASIBLE`, then closes at 12/12. This is a status example, not a SCIP backend guarantee. [OR-Tools v9.15 function](https://github.com/google/or-tools/blob/v9.15/ortools/linear_solver/linear_solver.cc#L2638-L2644) · [OR-Tools v9.15 test](https://github.com/google/or-tools/blob/v9.15/ortools/sat/synchronization_test.cc#L3014-L3055) · [MIP solver choices](https://developers.google.com/optimization/mip)

Gurobi documents the distinction between best feasible `ObjVal` and best known `ObjBound`. Its `MIPFocus` separates effort toward feasible solutions from effort toward proof. SCIP exact mode can produce logs checked by VIPR or a formally verified checker, but needs an exact build and may require completing logs when default cuts are enabled. Neither path is wired to PolicyOS’s current result. [Gurobi model attributes](https://docs.gurobi.com/projects/optimizer/en/current/reference/attributes/model.html) · [Gurobi MIPFocus and MIPGap](https://docs.gurobi.com/projects/optimizer/en/current/reference/parameters.html) · [SCIP 10 exact solving](https://scipopt.org/doc-10.0.1/html/EXACT.php) · [VIPR verifier project](https://github.com/scipopt/vipr)

## Action and status design

| State | Show first | Available action |
| --- | --- | --- |
| Timeout, no incumbent or bound | No feasible result, no bound, reason and run reference. | Budget owner may request another run. Model edits create a new revision. No accept action. |
| Feasible incumbent, bound unavailable | Assignment, model digest and `feasible; optimality unresolved`. | Decision owner may route it to appraisal if its separate threshold is met. Compute owner may continue the same digest. |
| Bound checked against current model | Incumbent and one-sided bound on the same scale, beside threshold, verifier, revision and rule. Mark threshold met, ruled out or unresolved. | Continue only if more search can change this scoped result. A feasible option can enter review without an optimality claim. |
| Model, constraint, threshold or rule stale | Historical result and exact changed binding. | Open current revision or request new search. Old bounds cannot close current claims. |

An incumbent-first list risks making “best so far” look like “best possible.” Prefer a paired incumbent/bound row with threshold and collapsible model/proof trace. Tab reaches **Inspect model**, **Use feasible candidate in appraisal**, then **Authorize more search**. Enter opens a same-digest budget confirmation; a second confirmation records the request. Constraint edits open a new revision. Escape cancels. Use status text and focus announcements without motion. This route ends at appraisal, not publication.

## Distinguishing probe

Maximize `6x + 4y` for binary `x,y`, with `x + y ≤ 1` and `x = 0`. The checkable upper bound is 4 (`6x + 4y = 4y ≤ 4`); feasible `y=1` attains 4, so the optimum is 4. At threshold 5, an incumbent of 4 without a bound leaves attainability unresolved; the checked bound rules it out. Remove the proof but retain its numbers and the state must downgrade. Remove `x = 0`: the new optimum is 6, so the old result is stale and cannot rule out 5.

Compare incumbent-first and paired cards. In a keyboard run, Tab to **Authorize more search** and press Enter; confirm the request is tied to the original digest and persists only after confirmation. Unaffected control: keep digest, proof, threshold and rule fixed while changing only presentation (for example, card order); status and available actions must stay the same. Proof removal and stale-model reuse are separate negative controls. Falsify this recommendation if a missing or mismatched certificate closes the threshold, or the current surface already provides the distinction and role-bound action. No solver experiment or user study was run.

**Pattern pass.** P03/P25 cover the missing semantic surface and frontier boundary. P04/P05 separate status and authority. P07/P08 bind formulation and time. P10/P29/P32 require recomputation and resolved evidence. P37/P38 require construction of the threshold predicate. P13 keeps proof cost proportional. `frontier-02.md` concerns benchmark score leakage; `feasible-02.md` concerns weighted scenario rosters. `../interactions/frontiers-00.md` bounds claim scope and `../interactions/studio-00.md` preserves revision and review actions. `synthesis.md` favors exact small subproblems. `followup.md` treats a `frontier_stable` stop separately from complete search.
