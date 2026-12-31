# Let urgent review reorder work at the next safe boundary

*Candidate research.*

## Decision

Give an urgent human request first place among work that has not started, and let active candidate work yield at its next verified checkpoint. Hold one action-bound custody write until committed, refused, or explicitly recovery-required before admitting another operation on the same governed action. Keep unrelated evidence reads and candidate work moving when they do not depend on that action. Queue urgency changes scheduling. It cannot switch the reviewer, extend a validity interval, or authorize an effect.

Adjacent notes address retry after interruption (`followup.md`), UI interruption (`interactions/interruption-00.md`), and delayed results after replacement (`horizons/dispatch-04.md`). This note examines the in-flight custody boundary before the next admission.

## Confirmed local path

`ControlPlaneStore.lease_next_job` leases under an execution profile and takes no priority argument. `ControlWorker._run_with_lease_heartbeat` renews the exact job, owner, and attempt. `JobExecutionInterrupt` is cooperative signaling for lost ownership. `ControlPlaneStore.cancel_job` records a publication fence and `physical_stop_status: not_established`; its route binds permission to the job and expected attempt. `test_pg_completion_and_cancellation_use_one_row_first_order` verifies that completion and cancellation serialize on one row. These controls cover dispatch and publication, not physical process or external-effect shutdown.

Reuse the narrower candidate pause. `request_nl_job_pause` binds one natural-language job and attempt. `job_nl_execution.py` writes and reads back a profile-bound N5 checkpoint, then `pause_nl_job_at_n5_checkpoint` marks the job paused and releases its lease. Resume reopens that exact checkpoint. `ControlPreAdmissionRecoveryNotice` shows `pause_requested`, `paused`, and the checkpoint. This is candidate-stage continuation, not general preemption.

`HumanDecisionService.create_record` re-resolves the gate, checks `now < valid_until`, reserves one governed action for 60 seconds, writes and signs a CAS record, verifies and reads it back, reconciles a durable event, then commits the reservation fence. Its route returns the record and event receipt. The principal is bound in the record, so reviewer switching needs a separately admitted decision.

## Failure order

`test_human_decision_hard_crash_reconciles_null_ref_signed_orphan_before_v2` injects process death after signature creation and before `HumanDecisionWriteFence.commit`. At time 0, an exact command acquires reservation version 1. After the crash, a signed CAS record exists, but the reservation has a null record ref and the durable event is absent from the event log.

At +61 seconds, retry does not create another record. It returns `DS9-RESERVATION-RECOVERY-REQUIRED`. Reconciliation verifies tenant, cell, run, job, signer, key, and reservation version, records the event once, and marks the orphan `reconciled_orphan`. A later retry receives the next reservation version. This failure-order test was inspected, not run.

If urgent request H arrives after the signature but before reconciliation, the review request and independent evidence reads can proceed. A same-action mutation waits for reconciliation. Reviewer change requires a fresh actor binding and current permissions. If `valid_until` passes, recovery can account for bytes already written but cannot admit a new decision under the old interval.

## Alternatives and evidence

Immediate termination followed by replay is fast but conflates a stop request with completed work. Microsoft Durable Task documents queued termination, a later `Terminated` state, and activities that can still finish. Its separate suspend/resume lifecycle supports keeping pause distinct from termination. [Manage orchestration instances](https://learn.microsoft.com/en-us/azure/durable-task/common/durable-task-instance-management)

Draining the whole workflow protects order but stalls independent review. Kubernetes distinguishes queue priority from preemption. A non-preempting high-priority pod moves ahead of lower-priority queued pods and waits for capacity. Ordinary preemption gives victims a termination period while the scheduler continues trying other pending work. These are resource rules, not policy authority. [Pod Priority and Preemption](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-priority-preemption/)

A custody write resembles a transaction more than a whole workflow. SQLite says a `COMMIT` returning `SQLITE_BUSY` leaves the transaction active and retryable. PolicyOS also spans CAS, signatures, events, and a reservation, so SQLite alone does not establish its recovery path. [SQLite transactions](https://www.sqlite.org/lang_transaction.html)

`systemd.service(5)` allows `SIGTERM`, then `SIGKILL` after `TimeoutStopSec`. Process termination does not settle a record or establish an institutional effect. [systemd.service(5)](https://www.freedesktop.org/software/systemd/man/260/systemd.service.html)

## Discriminator and boundary

Compare checkpoint yielding with immediate cancellation on a synthetic two-job sequence. Job A is at attempt 7. H arrives before N5, then in another branch after the human record is signed but before its reservation commits. A should park at its verified checkpoint. The same-action successor stays blocked until reconciliation. Unrelated job B remains eligible. In a third branch, expire the authority interval before recovery and offer no new effect action.

Keep B's inputs and result unchanged as the negative control. Remove the checkpoint ref and resume must refuse. Remove the orphan verifier binding and reconciliation must refuse. Change only reviewer identity and the prior record and event must remain unchanged. Record request, checkpoint, reservation generation, event count, validity state, and offered action. These replays were designed and not run. A screenshot or HTTP `202` cannot establish the ordering property.

Pattern pass: P02 asks whether the request reaches dispatch and checkpoint consumption. P04 composes `pause_requested`, `paused`, `cancelled`, `recovery_required`, and `expired`. P05 separates candidate continuation, custody receipt, publication fence, and effect authority. P08 keeps request, transaction, and validity times distinct. P09 assigns an owner and closure condition to recovery-required state. A typed priority-request producer and dispatch bridge are `producer_missing` and `bridge_missing` in the traced path; the cross-order test is `semantic_test_missing`. The existing N5 pause remains a bounded candidate capability.

The recommendation is falsified if a current source-bound consumer proves this order across checkpoint, custody settlement, and expiry without a duplicate event or changed sibling result. Reuse the N5 pause and action-reservation owners before adding general scheduling. The institution that authorizes or executes the policy action retains that authority.
