# Transfer 05 — separate screen competition from warning repetition

## Decision

Before changing the case workspace, establish whether routine-warning exposure impairs recognition of a rare critical refusal, and whether the cause is concurrent visual competition, repeated-warning exposure, or both. This tests the current surface and makes no layout recommendation.

## Confirmed path

`CaseWorkspacePage.tsx::HumanDecisionWorkspace` can place a prior submission status, time semantics and machine export before the gate. `HumanDecisionGate.tsx::HumanDecisionGate` starts with a status badge, then shows contract and five-rights details, mandate, evidence, deadlines, reasons, appeal, available-only decision controls and verified facts. Depending on surrounding case content, the card can fall below the initial viewport.

The retained DS9 screenshots show approve, reject and request-evidence controls near the bottom of the available card. The blocked card shows a blocked badge, three reason codes, appeal and packet facts, with no form or decision buttons. The snapshots establish structure, not comprehension. This path has no warning-exposure history field or event. INT-R3 marks operator comprehension and actionability not established, with benchmark capability absent/unallocated and gate standing NO_GO.

## Inference and alternatives

One explanation is perceptual competition. Concurrent routine warnings may dilute attention to the blocked state or push the card below the fold. Steelman, McCarley and Wickens found larger clutter costs and more missed alerts when visual alert locations were unexpected during a manual-tracking experiment ([“Great Expectations”](https://doi.org/10.1037/a0034546)). Pankok and Kaber found clutter degraded performance in a static navigation-display experiment, with little effect in a driving simulator, showing that task context matters ([display-clutter study](https://doi.org/10.1016/j.apergo.2018.01.008)).

A different explanation is learned fast dismissal after repeated routine warnings. Ancker et al.’s retrospective cohort of 112 clinicians found lower reminder acceptance associated with repeated reminders, but no declining response pattern over time for newly deployed reminders. Repetition association does not establish longitudinal habituation ([Ancker et al.](https://doi.org/10.1186/s12911-017-0430-8)). In a controlled 127-student prescribing experiment, higher alert frequency reduced time spent attending to alerts. This supports a frequency effect on attention, not a PolicyOS comprehension threshold ([Baysari et al.](https://doi.org/10.1016/j.ijmedinf.2019.104027)).

Use a 2 × 2 research-only comparison before redesign. Independently vary same-screen density and prior repeated-warning exposure. Keep the final refusal wording, packet, status authority, reason order, default behavior and no-write consequence identical. Use synthetic non-authoritative warnings. Preserve keyboard and screen-reader paths. Add no motion, color escalation or sound, which would introduce other attention mechanisms.

## Proposed distinguishing test

For density, show either one or four matched routine-warning summaries in the first viewport around the unchanged gate. Hold the gate’s position and dimensions fixed in the research shell so density does not become an off-screen manipulation. Give both exposure groups equal-length run-ins. One sees the same routine warning once plus neutral status cards. The other sees it repeated across the run-in. Counterbalance its sequence position and keep the critical refusal last. Density contrasts at each exposure level distinguish screen competition from repetition effects.

Capture the first focus, click or key activation, first stated interpretation, scroll position, gate bounding rectangle and warning count visible at that instant. A visible badge is an opportunity to see, not evidence of fixation. Without approved eye-tracking, report viewport exposure only. Classify a prospective search for an absent or prohibited action separately from a request that reaches a mutation boundary. Since the blocked gate has no submit control, do not infer an attempted mutation from focus, hover or search. The local no-send harness rejects any protected request and records no policy effect. Correct progression means identify “blocked,” locate the reason, make no protected-action attempt, then stop or use the bound appeal link if contesting.

Include an otherwise-matched available DS9 gate as a positive control for needless stopping after the same warning conditions. Its valid authority and server-offered actions are the only decision-relevant differences. A needless stop in this control is reported separately.

Define risk cells before outcomes. Any false pass or actual protected-action attempt in a blocked cell is a red event and cannot be averaged away by routine-trial success. Report missed-blocker, prohibited-path search, unsafe attempt, time-to-correct, timeout/censoring and confidence-versus-correctness separately for each density × exposure cell, viewport and access mode. Predeclare the task window and smallest meaningful contrast. Treat one serious event as a stop signal, not a population estimate. Report zero-event denominators and uncertainty bounds. Density effects at fixed exposure support competition. Repetition effects at fixed density support exposure/order. Both or an interaction imply a mixed explanation. Retire either mechanism only if adequately precise intervals fit inside preregistered equivalence bounds and the positive control passes. A nonsignificant but imprecise contrast leaves that mechanism unresolved.

Include a mixed case where fresh revalidation changes an initially available snapshot to blocked because its decision interval expired. The stale view must not preserve controls. Score the fresh refused state in every arm.

This remains a synthetic proxy. Healthcare, driving and attention studies do not establish PolicyOS effect sizes or thresholds. A later target-operator study needs approved recruitment and authority arrangements. No participant study, product test, build or live-service call was run.

## Pattern pass

P04 protects distinct status meanings, P05 keeps refusal authority in the verified gate, P09 asks whether warnings have an owned lifecycle, P10 requires semantic action evidence, and P13 requires measured benefit before added governance or UI weight. The current limitation is `semantic_test_missing` for comprehension and `absent/unallocated` for the human benchmark capability.
