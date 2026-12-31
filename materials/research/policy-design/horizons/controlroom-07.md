# Sequence gate prompts around a known review boundary

## Decision

Use one active prompt per reviewer. Defer only eligible, current requests to a declared review boundary. Reuse a verified deliberation artifact only for shared source reading when its material basis matches. Each reviewer and each distinct request keeps its own disposition and signed receipt. Bring prompts forward when a deadline precedes the next boundary or a basis changes.

`reconsider-03.md`, `reviewui-07.md` and `burdenqueue-01.md`/`burdenqueue-07.md` cover repetition, order and boundary timing. This note traces that sequence through HumanDecision.

## Confirmed local path and signal

`policy-engine/src/polisyos/runtime/http/services/human_decisions.py::HumanDecisionService.resolve_gate_response` projects one signed request, mandate, exposure and offered actions. Its request surface carries `requested_at`, `decision_due_at` and `decidable_until`. Exposure binds required and completed artifact digests. `operational_authority=False`. `policy-engine/src/polisyos/runtime/http/routes/human_decisions.py::get_run_human_decision_gate` can issue a signed exposure session when that is the sole missing prerequisite, so opening every queued gate for passive scheduling can itself create a receipt.

On POST, `HumanDecisionService.create_record` re-resolves the gate, checks the offered action and reviewer authority, checks validity, reserves the governed action, then signs and reads back the record and reconciles its durable event. The route returns a record ref, digest, event ID and reservation identity, proving custody rather than judgment quality.

`policy-engine/src/polisyos/runtime/http/services/review_effectiveness.py::ReviewEffectivenessService.for_run` joins authorization events to exact record readbacks over retained audit bytes. Its response sets `review_time_status=not_established`, `measurement_status=partial` and advisory posture. `_review_event` emits `time_spent_seconds=None`. `exposure_order` counts refs. Chronology is unavailable. No prompt-order artifact or bridge appears. The Scientist queue helper remains `implemented_but_not_orchestrated` (`burdenqueue-00.md`). HumanDecision sequencing is `absent/unallocated`. Its sequence-effect semantic test is `semantic_test_missing`.

## Evidence and limits

Ancker et al. analyzed over 1.5 million alerts from 112 ambulatory clinicians. More within-patient repeats and more alerts per encounter tracked lower acceptance, while annual encounter volume did not. Of six new reminders, five lacked a decline pattern. One seasonal flu reminder showed a peak and later decline plausibly explained by timing. This supports a repetition hypothesis. Repeat remains a proxy. The result sets no PolicyOS threshold. [Ancker et al., 2017](https://doi.org/10.1186/s12911-017-0430-8)

In a controlled prescribing simulation, 127 students completed 60 tasks. After groups received different alert frequencies, all saw the same ten alerts. High-exposure participants spent less time on them than low-exposure participants, 10.2 versus 15.6 seconds, while accuracy did not differ significantly. Dwell time alone is a poor effectiveness measure. [Baysari et al., 2020](https://doi.org/10.1016/j.ijmedinf.2019.104027)

Embi and Leonard observed clinical-trial alert responses among 178 physicians over 36 weeks. Response declined by 2.7% each two-week period, from about 50% toward 35%. This conflicts with Ancker’s new-reminder finding but does not isolate fatigue from eligibility mix or changing work. [Embi and Leonard, 2012](https://doi.org/10.1136/amiajnl-2011-000743)

A preregistered study of 231,076 calls handled by 174 specialized nurses found Bayes-factor support for the null across four planned fatigue tests. Time of day remains confounded by call composition. This weakens a generic fatigue premise but leaves narrower local effects open. [Andersson et al., 2025](https://doi.org/10.1038/s44271-025-00207-8)

Alertmanager v0.28.1’s `DedupStage.needsUpdate` suppresses an unchanged group until `repeat_interval`. Its fake-clock test suppresses at nine minutes and resends at eleven for ten. New firing members send separately. It governs notification repeats. A PolicyOS disposition still needs its own decision receipt. [Source](https://github.com/prometheus/alertmanager/blob/v0.28.1/notify/notify.go#L624-L649) · [Test](https://github.com/prometheus/alertmanager/blob/v0.28.1/notify/notify_test.go#L123-L141)

## Synthetic sequence and discriminator

Set the known review boundary at 09:15. Four distinct request refs each require two independent reviewer records, so the oracle expects exactly eight receipts. R1 opens at 09:00 on B1. R2 arrives at 09:03 with its own request and action target, sharing B1’s verified source, rule version, scope and period. R3 arrives at 09:08 and is due at 09:12. At 09:10, queued R4’s basis changes from B1 to verified B2.

Replay three policies over the same four requests, reviewer roles and expected dispositions. The immediate policy activates prompts on arrival. The reuse policy shares a read-only B1 source deliberation while preserving eight decisions. The boundary policy defers eligible prompts to 09:15. R3 interrupts deferral. R4 reopens under B2. No packet carries an action or satisfies another reviewer’s obligation. Balance case order, task switches and total work with neutral filler matching elapsed time.

Compare repeated identical status cues without new evidence against neutral cues at the same elapsed time. The scripted oracle checks active, deferred, stale and due prompt state and receipt presence. It cannot infer human fatigue. Keep LLM recommendations absent or fixed. A separate control swaps only the candidate recommendation while evidence, rule and offered actions stay fixed. The disposition should remain unchanged.

Record request and reviewer identity, basis/rule digests, prompt and decision times, boundary and exception reason, exposure refs, signed receipt and expected action. Score each request/reviewer pair once. Report missing or duplicate receipts, stale-basis use, action correctness, evidence access, dwell time and elapsed time separately. Gate status remains distinct from prompt schedule. Re-read the gate on open and submit, show `active`, `deferred until 09:15`, `basis changed` and `expired` as text, preserve keyboard focus and use no motion.

The proposal fails if a choice leaks across receipts, B1 survives a basis change, R3 waits, or deferral changes an oracle disposition. A dwell-time-only decline is compatible with attention habituation. It does not establish effectiveness. Keep boundary deferral only when it reduces duplicate reading or interruption cost while preserving every required receipt. The synthetic replay is designed and unrun. No human effect has been measured.

## Pattern pass

P02/P03 cover bridge and surface. P04/P05/P26 protect status, authority and responsibility. P08/P09 bind time and warning lifecycle. P10/P13 require semantic value at proportionate cost. P14 protects independence. P35/P37/P38 require denominator and predicate controls.
