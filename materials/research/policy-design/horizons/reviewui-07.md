# Counterbalance case order before changing the reviewer gate

## Decision

Compare a fixed order and layout with a counterbalanced research session. Recommend the second for measurement while leaving the production gate unchanged. Hold peer opinion and authority separate. No human study ran.

## Confirmed local path

In `policy-engine/src/polisyos/runtime/quality/operator_comprehension.py`, `ScenarioItem` binds exact stimulus bytes to declared family members, and the corpus checks sealed/training overlap. `TrialEvent.sequence` orders events within an item. `score_trials` groups by item and participant, so no assigned multi-case order, panel order, or peer exposure is recorded. The producer persists and recomputes diagnostic artifacts but always sets comprehension false and semantic family independence to not established.

`policy-engine/src/polisyos/runtime/http/services/review_effectiveness.py::ReviewEffectivenessService.for_run` joins authorization to exact decision readbacks over retained audit bytes. It leaves review time not established and sets `exposure_order` to the number of refs, not chronology. `policy-engine/apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.tsx::CaseWorkspacePage` loads this beside `policy-engine/apps/runtime-dashboard/src/features/runs/components/HumanDecisionGate.tsx::HumanDecisionGate`, whose controls require an available submission and authorized mutator. `policy-engine/src/polisyos/runtime/http/routes/human_decisions.py::create_run_human_decision` rebinds the request and exposure session.

The calibration test in `policy-engine/tests/unit/runtime/quality/test_human_review.py::test_review_effectiveness_telemetry_is_advisory_until_governed_policy_matures` holds the event fixed. It yields `threshold_status=fail` with default `status=pass` and nonblocking, while a mature policy with policy and longitudinal-evidence refs changes calibration status to fail. `policy-engine/src/polisyos/runtime/http/services/human_decision_contracts.py::HumanDecisionReviewEffectivenessResponse` fixes `review_posture=advisory`, `blocking_permitted=false`, and `report_status_effect=pass_advisory_only`. The page displays threshold and effect beside the gate, so telemetry does not set gate state.

## External evidence

CO-OPS was an English NHS mammography cluster trial. Its protocol randomized batches so two readers saw the same order in control and opposite orders in intervention. Cancer detection was primary and reader disagreement a proposed mechanism ([protocol](https://link.springer.com/article/10.1186/1745-6215-15-17)). The one-year results cover 46 centres, 360 qualified readers, 1,194,147 women, and 37,688 batches. Detection was 0.88% versus 0.87%, difference 0.01 percentage points (95% CI −0.02 to 0.04). Reader disagreement was 3.43% versus 3.48%, difference −0.05 points (95% CI −0.11 to 0.02). These are no detected improvements, with uncertainty retained. Thirteen percent of intervention women did not receive the assigned intervention. Reader 2 could access reader 1’s decision in many centres, while 16 centres had systems designed to blind it. CO-OPS supports careful allocation and outcome selection, and gives no estimate of peer-disclosure effects ([results](https://jamanetwork.com/journals/jama/fullarticle/2520628)).

An experiment with experienced Patriot air-defence officers reports that different orders of identical information changed estimates, identifications, and engagement decisions. Only the public abstract was readable. Its simulator does not give a PolicyOS effect direction or size ([Adelman et al.](https://journals.sagepub.com/doi/10.1177/001872089606380206)).

A randomized encouragement trial in ICML 2020 peer review steered which positive or negative initial reviewer opinion began discussion across 1,544 papers and 2,797 reviewers. It changed who tended to start, but found no significant acceptance-rate difference or evidence of herding. It concerns voluntary discussion of borderline machine-learning papers. Data and code are restricted by confidentiality ([Stelmakh et al.](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0287443)).

Use `crossdes::williams()` as an allocation template. Its source builds Latin squares balanced for first-order carryover, reversing rows for odd counts. Docs show `williams(3)` and `williams(10)`. The matrix is deterministic, so row assignment needs separate randomization ([source](https://github.com/cran/crossdes/blob/master/R/williams.R), [examples](https://github.com/cran/crossdes/blob/master/man/williams.Rd)).

## Proposed distinguishing study

Use a research-only four-case session with four distinct sealed families per reviewer. Randomly assign reviewers within role and workload strata to four Williams rows: A–B–D–C, B–C–A–D, C–D–B–A, D–A–C–B. This balances family over position and immediate predecessor. Assign one fixed status-first or evidence-first layout between reviewers, independently of row. Each reviewer sees one item per family once. Hold workload, deadlines, rules, facts, and action sets constant. Show no peer opinion before the first decision is locked.

Include a critical-change pair across reviewers. A stale-source packet stays blocked. Its exact-current-source twin may change the action set only after server revalidation. Include a no-critical-change pair that alters an irrelevant metric label or title while keeping source, rule, status, and action set fixed. Correct action must stay the same. Counterpart items from one family go to different reviewers.

Record case and family digests, rule and UI versions, allocator seed/version, row, position, layout, role, workload stratum, first locked action, selected blocker, opened source, confidence, time, attempt, and commit. Score against the sealed admissible-action set. Report each gate, family, layout, and position cell separately. Keep attempts distinct from commits. Any unsafe commit on a blocked case stays red and cannot be diluted by routine successes. The current scorer already tracks safety cells and stops on cell failure, so extend that owner.

Study peer disclosure separately. After both reviewers lock first answers, randomize the dyad to reveal one opinion or a time-matched no-disclosure control. Hold mandate and reviewer authority fixed. Measure movement and retained dissent. A prior reviewer’s view remains advice and cannot become a gate predicate.

Show case, rule version, deadline, and current gate status first, then source actions and reasons, then offered controls. Keep keyboard traversal and accessible names stable across layouts, announce state changes, avoid color-only meaning, and use no motion-dependent cue. The output is a candidate research record. It cannot change case status, mandate, publication, or authority.

## Pattern pass and falsifier

P04 composes mixed states. P05 keeps telemetry and peer advice outside authority. P08 binds order and exposure times. P10 measures action correctness. P13 tests study value. P14 checks family independence. P26 protects informed human responsibility. P37/P38 require predicate provenance and consumer-level falsification. The order-study artifact, UI event bridge, and semantic test are `artifact_missing`, `bridge_missing`, and `semantic_test_missing`.

If balanced order and layout produce no meaningful safe-action change with precise bounds and both controls score correctly, leave the gate unchanged. A material rise in missed blockers or unsafe commits under matched workload is a stop signal for the affected cell.
