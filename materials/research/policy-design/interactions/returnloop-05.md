# A lower cost ceiling needs a deferred, reconciled stop

Candidate research.

## Decision

When the effective ceiling falls mid-run, stop new admissions at the next verified budget revision. Keep positive-upside work that has not started explicitly deferred. Fence publication and request cancellation for a running attempt, but retain its hold until worker quiescence and cost or no-effect are reconciled. A stop request does not prove physical stop. A terminal run does not prove investigation completion.

## Confirmed PolicyOS path

`BudgetState.remaining` subtracts spend and reservations. `BudgetLedgerComputeReservation` persists `reserved`, `unknown` or `settled`, with request identity, actual amount and selected receipt. `reserve_compute_once` checks availability under lock and only a new reservation grants dispatch. `mark_compute_unknown` retains the hold. `settle_compute` releases the original hold and records actual cost atomically, without comparing it to the current ceiling. The inspected `BudgetLedger` protocol has no operation to lower an existing limit. `load_or_bootstrap` keeps the persisted snapshot. The cap-change-to-live-admission bridge is missing here.

`ControlPlaneStore.cancel_job` fences publication and records `physical_stop_status="not_established"` although state becomes `cancelled` and the lease clears. A late provider effect can still cost money. `workspace.loop.select_search_terminal` puts a supplied budget stop ahead of `frontier_stable`. Canonical N6 verifies the matching blocked VOI, simulation and value ports before returning scheduler `budget_exhausted`, meaning the next level was deferred. The cold N6 route projection and `OverviewTab` show terminal, next action, grounding, value and blockers, but omit current cap, holds, settlement and physical quiescence. E02's Native R34 record separately tracks resource abort, observed quiescence and N5 execution.

## Evidence and recommendation

One approach freezes the budget at launch and lets work finish. It ignores a later owner decision. Another cancels and releases all holds immediately. That can admit replacement work while the original call still runs and lose a late charge.

Extend the existing ledger and attempt path with a monotone, versioned ceiling update. Kueue v0.20.5 marks preemptors as waiting and reserves capacity while evictions complete ([scheduler source](https://github.com/kubernetes-sigs/kueue/blob/v0.20.5/pkg/scheduler/scheduler.go#L546), [capacity while waiting](https://github.com/kubernetes-sigs/kueue/blob/v0.20.5/pkg/scheduler/scheduler.go#L635)). Its workload conditions separate eviction reason from admission state ([preemption status](https://kueue.sigs.k8s.io/v0.21/docs/concepts/preemption/)). Temporal cancellation is cooperative and long activities need heartbeats. Its Go SDK distinguishes waiting for completion from cancellation acceptance ([cancellation semantics](https://docs.temporal.io/encyclopedia/workflow/cancellation-and-termination), [Go SDK v1.53.0 options](https://github.com/temporalio/sdk-go/blob/v1.53.0/internal/activity.go#L116-L124)). The Saga paper treats compensation as a later action that amends partial execution, not erasure of committed history ([Garcia-Molina and Salem, SIGMOD 1987](https://dl.acm.org/doi/10.1145/38713.38742)).

On a lower cap, park or elide work not yet started while preserving its action ref, cost basis, scope and recheck trigger. For running work, fence publication and request idempotent stop with the exact job, attempt and operation identity. Hold its reservation until a selected settlement or independently checked no-effect plus quiescence. A late or repriced charge belongs to the original reservation. If it exceeds the new cap, preserve the result and charge as historical, report the overrun, block fresh work, and require a current scoped read before use. Compensation is a separate authorized action. Unknown settlement cannot free capacity.

Persist the ceiling issuer, effective time and revision. A worker enforces the deadline with a monotonic clock. Recovery uses the durable UTC deadline and current revision. Deadline expiry starts a stop request, not a quiescence claim. The cold reader joins the exact budget owner and snapshot, pending-set denominator, attempt and lease, cancellation event, provider receipt, charges and compensation. An unverified decisive predicate stays `not_established`.

## Cold read and interaction

Say `stable within covered scope` only when the decision basis and rule version are current, required branches are covered, and no positive-upside in-scope action remains pending. An unaffordable action is `economically deferred` with its reason and preserved ref. Do not map it to `frontier_stable` or investigation-complete. Say a finite run stopped only after all active attempts are quiescent and charges or no-effect outcomes are reconciled under the current ceiling revision. Otherwise show `physical stop unestablished`, `settlement unknown` or `budget exceeded`.

Show cap and effective time first, then settled, held and unknown totals, then action rows. Identify queued/elidable, in-flight/cancel requested, quiescent, settled, unknown and historical/compensating states with attempt and receipt refs. Offer inspection and the existing stop request. Disable retry while the old outcome is unknown. Reissue only as a new attempt under the current revision. Announce changes in text, retain keyboard focus on the changed row, and avoid colour-only or motion cues.

## Distinguishing experiment

Start at $120 settled, a $160 active reservation and a queued $80 heat-risk acquisition under a $400 cap. Lower the cap to $200 while the acquisition still has positive upside. Keep it deferred and the active hold intact. A cold read must refuse `complete` and unqualified `stable`. Let the cancelled attempt return late with a selected $190 receipt. The reader preserves result and charge as historical, computes $310 against $200, shows the overrun and admits no replacement. A no-change control keeps its outcome, ledger and sibling job unchanged. Falsify the recommendation if an independent consumer already binds ceiling revision, full pending set, quiescence, settlement and late success into one scoped verdict, or if the late-success case cannot change that verdict.

## Pattern pass

P02, P04, P05, P07, P08, P09, P10, P25, P37 and P38 apply. The ceiling-change producer is `producer_missing`, its live-attempt bridge is `bridge_missing`, the money/quiescence view is `surface_missing`, and the late-success distinction is `semantic_test_missing`. The cap is institutionally supplied. Actual cost and quiescence require independent reconciliation. Extend the existing ledger and lifecycle as a scoped change.
