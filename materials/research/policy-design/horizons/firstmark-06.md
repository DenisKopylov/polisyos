# Find a contradiction while constraints can still be repaired

**Decision.** Prefer independently recomputing the relevant authored set after a short edit pause over waiting for launch preflight or simulating the full policy. Offer this only when constraints compile into a fully instantiated, versioned model. Use MiniZinc FindMUS as a scout for small discrete models. Bind every result to the exact draft digest and scope. A model-level conflict can block an inconsistent candidate from submission. It cannot decide legality or publication.

## Confirmed local path

The first authoring surface is `ComposerModeSections.tsx::GovernanceConstraintsEditor`. Each row has free-text scope and rule fields plus info, warning, or blocker severity. `forms.ts::toGovernanceConstraintSpecs` carries these as a kind, a `value.rule` string, and notes. It does not resolve a slot, operator, unit, capacity source, or time period into an executable constraint.

`buildWorkflowLaunchRequest` puts rows in request parameters. `BuildExecutionPlanNode.execute` copies them to `ExecutionPlan.governance_constraints`. Launch-time `RunPreflightNode.execute` resolves the plan and method-catalog snapshot; `preflight_execution_plan` checks method identities, dependencies, and candidate bindings, not satisfiability of governance rows. The graph’s `check_constraints` op compares lowered rules against `visible_state` after launch and can persist a `ConstraintReport`. A draft diagnostic currently has no producer, bridge, or visible surface.

`PolicyRevisionEditor.tsx::LocalConflictResolution` lets authors choose current or local text for same-field concurrent edits, a different conflict class. `LaunchRunPage.test.tsx` covers composer drafts and row editing; `test_run_preflight.py` covers plan/catalog binding. Neither establishes draft-time semantic conflict detection.

## What FindMUS can tell the editor

MiniZinc Handbook 2.11.1 documents FindMUS 0.6.0. It requires a fully instantiated model, uses model hierarchy to guide search, returns one MUS by default, and supports `-n` for a count or `-a` for all. Without `--no-leftover`, timeout can print a still-unsatisfiable set that has not finished shrinking, labeled as a MUS. Recheck that set as unsatisfiable, call it partial, and withhold minimality and exhaustiveness. A timeout cannot establish no conflict. [MiniZinc FindMUS handbook](https://docs.minizinc.dev/en/stable/find_mus.html)

A MUS is set-minimal, not necessarily smallest by row count: every member is needed for that subset to remain unsatisfiable. Liffiton et al. show separate three- and two-clause MUSes in one model. Leo and Tack use model structure to keep explanations close to authored constraints, while noting compiler-level conflicts can be hard to interpret. [MUS enumeration paper, §2](https://markliffiton.com/publications/cpaior13_liffiton_MARCO.pdf#page=3) [Original MiniZinc debugging paper, §1](https://cp2016.a4cp.org/program/workshops/ws-modref-papers/Leo.pdf#page=1)

MiniZinc.jl calls `MOI.compute_conflict!`, checks `MOI.ConflictStatus`, and maps participating constraints. Its README notes the FindMUS dependency, omitted variable bounds, a Chuffed-only path, and that unsupported models such as floating-point models may return no conflict. MathOptInterface’s `test_solve_conflict_two_affine` verifies that both inequalities in an infeasible pair participate. PolicyOS model support remains unproven. [MiniZinc.jl conflict example and limits](https://github.com/jump-dev/MiniZinc.jl#conflicts-iis) [MathOptInterface conflict test](https://github.com/jump-dev/MathOptInterface.jl/blob/master/src/Test/test_solve.jl#L3916-L3970)

## Recommendation and interaction

Inputs should include row IDs, exact scope, units and operators, capacity source and validity interval, rule/compiler versions, and a local draft digest. Reuse canonical constraint lowering if it represents these fields. Do not solve free text or unresolved source claims. Recompute the entire relevant authored set because edits, deletions, or scope changes can remove a conflict elsewhere in that set.

Show four states. “Checking current draft” is a waiting state. Only a complete feasibility check of the entire scoped model can say “No conflict found in the checked constraints.” A verified subset can say “One contradiction found.” Add “additional conflicts unknown” when enumeration is partial. A late result names the earlier draft it belongs to. An unavailable result says none was established. Neither can overwrite the current edit or imply feasibility.

A keyboard-operable “Review conflict” disclosure lists exact inequalities, row labels, scope, source, and model version. “Edit this row” moves focus to that existing control. Preserve authored rows and let the author decide what to change, then recheck. Announce each result once without moving focus. W3C treats waiting and search-result messages as status messages when context stays in place. [WCAG 4.1.3 status messages](https://www.w3.org/WAI/WCAG21/Understanding/status-messages) If disclosure animates, reuse the existing accordion token; reduced motion snaps it open or closed with the same text and keyboard actions. [WCAG 2.3.3 animation from interactions](https://www.w3.org/WAI/WCAG22/Understanding/animation-from-interactions)

## Discriminator and boundary

For a fictional cooling-room allocation, integer rooms East = E and West = W have five rules: E ≥ 2, W ≥ 2, E + W ≤ 3, E ≤ 1, and unrelated gloves inventory ≤ 9. Conflicts include the pair {E ≥ 2, E ≤ 1} and the three-row set {E ≥ 2, W ≥ 2, E + W ≤ 3}; the first returned three-row MUS is not the smallest conflict. Removing E ≤ 1 removes only the pair. Raising the shared cap to 4 removes the three-row conflict. The gloves rule is a negative control.

Compare FindMUS with exhaustive subset checks on this small model, then replay a result after a newer draft digest. Check persisted rows, model inputs, conflict members, and current API readback, not just the card. Include a satisfiable control, row reorder and deletion, unavailable evidence, timeout and late-result cases, keyboard/focus, status, and reduced-motion controls. This experiment was not run. The recommendation is falsified if lowering cannot preserve stable row identity or instantiate validated capacity premises within authoring latency; bound it to a supported subset or end it.

The result is a candidate explanation over explicit constraints. Actual capacity and any hard-rule standing need their own source and authority. Existing whole-policy joint-feasibility work evaluates obligations over shared scenario paths and a horizon. This proposal addresses deterministic authored-rule satisfiability earlier. Relevant patterns: P01, P02, P04, P05, P10, P13, P25, P27, P37, and P38.
