# Verified veto feedback may help only in some tasks

## Decision

Keep the existing decision and gate path. Add no production control for feedback timing yet. Test whether verified outcomes on rare vetoes improve held-out discrimination beyond cue repetition. `discern-00.md` and `discern-01.md` cover base-rate misses and review cues. `interactions/veto-00.md` fixes when a veto binds. `interactions/transfer-05.md` separates display competition from repeated warnings. This case isolates timing after a candidate disposition. `reread-00.md` covers recovery of a prior basis after handoff.

## Observed path

`policy-engine/src/polisyos/runtime/quality/operator_comprehension.py::score_trials` scores sealed synthetic items from selected blockers, confidence, attempts and commits. Any `feedback` event on a sealed item is an integrity failure, including after a terminal action. Events on training items are also rejected because this scorer accepts sealed item IDs only. Training exposure and held-out scoring therefore need separate event streams. The function derives participants from observed events, so the complete assigned denominator needs a fixed assignment roster. Report missing responses, timeouts and environment failures separately.

`ReviewEffectivenessService.for_run` in `policy-engine/src/polisyos/runtime/http/services/review_effectiveness.py` joins decision-creation audit events to signed human-decision records. The inspected path has no join from feedback exposure and timing to an independently verified outcome. Timing feedback is `producer_missing`, `artifact_missing`, `bridge_missing`, and `semantic_test_missing`. Tests preserve the separation between conformance and human comprehension and reject training-to-sealed leakage. The instrument cannot establish human learning.

Moodle v4.5.0 is a mechanics example. `qbehaviour_deferredfeedback::process_action` saves responses. `process_finish` grades them after the attempt ends. Its walkthrough test verifies no feedback after submission and a graded state after `finish_all_questions`. The immediate behavior grades on submit. These paths show timing mechanics. [Deferred behavior](https://github.com/moodle/moodle/blob/v4.5.0/question/behaviour/deferredfeedback/behaviour.php#L465-L590) · [Deferred walkthrough](https://github.com/moodle/moodle/blob/v4.5.0/question/behaviour/deferredfeedback/tests/walkthrough_test.php#L830-L928) · [Immediate submit behavior](https://github.com/moodle/moodle/blob/v4.5.0/question/behaviour/immediatefeedback/behaviour.php#L589-L647)

## What timing studies establish

Opitz and colleagues found that a one-second delay reduced learning in artificial grammar classification. They attributed the effect to working-memory interference in a demanding task. [Opitz et al., full text and results](https://pmc.ncbi.nlm.nih.gov/articles/PMC3034228/#sec3)

Maddox, Ashby and Bohil found no timing effect for rule-based category learning. Delayed feedback harmed information-integration learning. Sinha and Glass found no effect on a later multiple-choice test, while delayed feedback improved a short-answer test. Transfer measure changed the result. [Maddox et al.](https://doi.org/10.1037/0278-7393.29.4.650) · [Sinha and Glass](https://pubmed.ncbi.nlm.nih.gov/25832741/)

Corral, Carpenter and Clingan-Siverly found no post-test difference in two complex-concept experiments, then a delayed-feedback advantage after a longer interval in a third. Attali and van der Kleij found timing effects depended on initial correctness. Immediate feedback helped after incorrect answers. Delayed feedback helped after correct answers. Record initial dispositions and distinguish missed from correctly identified vetoes. I read the Opitz full text and the other four abstracts. Student and lab tasks do not establish effects for policy vetoes. [Corral et al.](https://doi.org/10.1177/1747021820977739) · [Attali and van der Kleij](https://doi.org/10.1016/j.compedu.2017.03.012)

## Distinguishing replay

Use an isolated synthetic historical pack. Give each timing arm 2,000 training cases at a natural 1% veto rate, with 20 verified vetoes and 1,980 verified non-vetoes. Deliver the same 2,000 source-bound reference cards in both arms, covering both outcomes and sharing the same source bytes, rule edition, scope, time fields, verifier and reading time. Immediate feedback follows each case. Delayed feedback arrives after a fixed block. Assess both arms 24 hours after the final card. Use a separate sealed cohort of 2,000 cases with 20 vetoes and 1,980 non-vetoes. Keep feedback events off sealed items.

A cue-only control exposes the same number of equally prominent status cards without outcomes. In this synthetic replay, label its state `verified result held by replay schedule`. Keep that state distinct from `awaiting verification` or `no verdict yet`. Those states mean no reference exists and feedback is ineligible. Never label an unresolved case incorrect. Report assigned cases, eligible verified feedback, pending or contested references, cards received and held-out outcomes separately.

Keep rule resolution, gate behavior and current operational notifications identical. Include a current binding veto paraphrase, a same-language advisory objection from another plane, a stale superseded veto, an absent veto and a matched current non-veto. These decoys and controls measure false blocking. Stale or contested references receive no correctness label. Expose source, version, institution, plane, scope and valid interval in accessible text. Announce a state change once without motion. Historical correction appends provenance and supersedes the old label. It never rewrites a live verdict.

At 1% prevalence, hypothetical 90% sensitivity and 95% specificity yield 18 found vetoes out of 20, 2 misses out of 20, 99 false alerts out of 1,980 non-vetoes, and 1,881 cleared cases. Precision is 18/117, or 15.4%. Report these exact counts and each arm’s denominator with sensitivity, false-positive rate and precision. Balanced accuracy alone hides the burden from decoys. Synthetic replay can verify eligibility, timing and unchanged gates. It cannot establish human learning. A causal behavioral claim requires a pre-existing randomized timing assignment with retained outcomes. An observational archive supports descriptive association.

## Keep or drop

Keep this as a replay-only candidate. Revisit a user-facing feature only if an admissible randomized archive shows better sealed-set sensitivity without materially more false blocking, and the gain survives the cue-only comparison. Drop it if timing estimates fit a predeclared equivalence interval or delayed feedback raises false positives. Any decoy that changes a gate falsifies the authority boundary.

Pattern pass: P04 preserves pending, stale and contested states. P05/P32 keep historical feedback outside authority. P07/P08 bind replay and time roles. P09 separates cue exposure from verdict lifecycle. P10/P14 require semantic outcomes and independent references. P35 requires the assignment denominator. P37/P38 require a grounded reference and named decoys. No human study or product test was run.
