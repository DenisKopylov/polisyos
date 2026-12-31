# Bind design objections to a versioned comparison cell

## Decision

A QOC critique should reopen a comparison only when its target resolves to the exact question, criterion edition, option edition or pair, and comparison basis. Its first action is a review request. Unbound comments do not invalidate calculated cells.

## What the current path does

`RunComparePage` mounts `PolicyDiffView`. `selectMetric` stores a `metric_id` in the URL, and `OutcomeDelta` renders the selected A value, B value, and difference. `useDiffData::toDisplayQuantity` carries artifact references but explicitly sets `profile_binding_status` to `not_established`. The row is a metric display, not a bound policy criterion. I found no criterion edition, option edition, critique action, persisted cell event, or cell-specific recomputation bridge on this route.

`PolicyRevisionEditor::reviewFile` accepts bounded JSON. `PolicyRevisionService::_document` validates `policy_revision.document.v1`; `_effect` permits only `title` and `maximum_wait_days`. `preview` checks the exact current base and retains a proposal. `confirm` appends the edition; a threshold edit also calls the native comparison owner. This is a useful exact-base and preview pattern, but its editable fields do not include QOC criteria.

`runtime/quality/design_feedback.py` is the closest reusable owner. `DesignObjection` binds a signed reviewer, case, search, candidate, joint result, hard `constraint_id`, and measured observation. `execute_design_feedback` reassesses it; `_reassess` can rerun candidate-frontier selection while preserving unchanged sibling results, and `read_design_feedback` replays the artifact. Its unit test checks a signed counterexample and unchanged candidates. The unit is one candidate against one hard constraint, with no inspected reader into the pairwise `PolicyDiffView` row or a soft QOC criterion.

Nearby surfaces stay at other scopes. `DisputeRegistryPanel` stores a local decision-targeted note; `HumanDecisionReviewEffectivenessPanel` is report-only. `RunPaperObjection` is a typed, source-bound case issue, while `_resolve_case_record` can return unavailable or capacity-specific states. Its rendered list does not establish a general QOC producer.

## QOC target and two approaches

The original QOC paper represents questions, options, criteria, and justifications alongside a design. It presents redesign and communication as goals, not measured workflow outcomes. [MacLean et al., “Questions, Options, and Criteria”](https://doi.org/10.1080/07370024.1991.9667168). `studio-00.md` studies selected-cell readback. `../interactions/studio-09.md` handles outside-review receipts; `../followup.md` separates claim pause and public projection. `plural-00.md` already proposes criterion-by-criterion comparisons under common scenarios. This case adds the targeted review transition.

A free-form note cannot tell the consumer which result is stale. A typed `QocCellReviewRequest` should bind question, criterion edition, option edition(s), comparison artifact/profile, evaluator version, evidence and scope cut, reviewer remit, and source refs. W3C annotations target resource segments with selectors; GitHub review comments bind a location to a commit and can become outdated after changes. These are anchoring precedents, not policy authority. [W3C Web Annotation Data Model](https://www.w3.org/TR/annotation-model/), [GitHub review comment API](https://docs.github.com/en/rest/pulls/comments).

Reuse `DesignFeedback` for a verified hard-constraint counterexample when the QOC cell genuinely maps to its existing `constraint_id` and candidate. Extend that owner only if a real paired-cell path needs a different dependency unit. Keep qualitative or normative critique as an attributed review request until its competent owner resolves it. An accepted criterion change should create a new criterion edition. It should leave prior results readable under the edition that produced them.

## Interaction and transition semantics

Place **Review this comparison** on the selected row. The panel should name the question, criterion edition, both option editions, values, scope, evidence cut, and rule. Show `current`, `review requested`, `stale`, `unavailable`, or `unbound` as text with the prior value and basis still visible. If any target ref fails to resolve, save no computational effect and show `unbound`. A reviewer request is a workflow status; it does not silently become an evidence `contested` result or a changed policy claim. A resolved source or owner-approved criterion edition can trigger the affected recomputation. Other criteria and options remain stable.

Label the action with its criterion and option pair, move focus into the panel, and return focus to the row action on close. Announce submission and binding failures. Keep states legible without color or animation, including with reduced motion. [WCAG 2.2 focus order](https://www.w3.org/TR/WCAG22/#focus-order), [WCAG 2.2 status messages](https://www.w3.org/TR/WCAG22/#status-messages). Use an exact-base precondition so a delayed review cannot attach to a newer edition; HTTP `If-Match` is the standard stale-write pattern. [RFC 9110 §13.1.1](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.1).

## Distinguishing replay

Use options A7 and B4 with criteria C1-v2 and C2-v5. Give C1 values 64% and 68%, and C2 values 41% and 43%. Submit a signed objection scoped to B4 × C1-v2 with an unavailable district denominator. Keep the C1 historical delta visible with review pending; C2 cells remain unchanged. Then issue C1-v3 with the same options. Recompute only C1 cells under v3, retain v2 history, and reject a late v2 response as a v3 resolution. Removing reviewer verification or changing the target digest must yield `unbound`. This replay was not run.

The recommendation is falsified if an existing consumer already binds the same exact identities and reopens only their dependent cells, or if a generic thread plus manual reread produces the same reliable dependency behavior at lower cost. Relevant patterns are P01/P02 for the missing producer-to-consumer bridge, P04/P09 for composed review state and lifecycle, P05/P15 for candidate authority, P07/P08 for edition and time replay, P10/P38 for semantic testing, and P13 for proportional scope. The QOC cell capability in this UI remains `artifact_missing`, `bridge_missing`, `consumer_missing`, `surface_missing`, and `semantic_test_missing`. Scope is the authenticated analyst workbench. Floor-time procedure, PolicyOS claim pause, and public projection keep their own owners.
